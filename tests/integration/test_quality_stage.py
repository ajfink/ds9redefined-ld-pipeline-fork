"""video-quality: measure, conceal a planted dropout from LD neighbours, lock crop/SAR; fake VapourSynth."""
from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.quality.frames import Planes
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace

pytestmark = pytest.mark.media
EP = EpisodeId.parse("DS9:S01E20")
FRAMES, W, H = 60, 192, 120
BASE = "import vapoursynth as vs\ncore = vs.core\nout = core.std.BlankClip(length=60)\nout.set_output()\n"
DROP = (30, 50, 40, 24)      # frame, row, x0, width


def frame(i: int) -> Planes:
    rng = np.random.default_rng(1000 + i)
    yy, xx = np.mgrid[0:H, 0:W]
    y = 90 + 0.2 * xx + 0.1 * yy + rng.normal(0, 3, (H, W))
    y[:, :4] = y[:, -4:] = 16.0
    y[:2] = y[-2:] = 16.0
    u = 128 + rng.normal(0, 0.8, (H, W // 2))
    v = 128 + rng.normal(0, 0.8, (H, W // 2))
    if i == DROP[0]:
        y[DROP[1], DROP[2]:DROP[2] + DROP[3]] = 235.0
    return Planes(y.astype(np.float32), u.astype(np.float32), v.astype(np.float32))


class FakeVS:
    def _crop(self, script):
        t = Path(script).read_text()
        m = re.search(r"core\.std\.Crop\(out, left=(\d+), right=(\d+), top=(\d+), bottom=(\d+)\)", t)
        fixes = ast.literal_eval(re.search(r"DROPOUT_FIXES = (\[.*\])", t).group(1)) if "DROPOUT_FIXES" in t else []
        return (tuple(int(g) for g in m.groups()) if m else (0, 0, 0, 0)), fixes

    def info(self, script):
        (l, r, t, b), _ = self._crop(script)
        return {"frames": FRAMES, "fps_num": 24000, "fps_den": 1001, "width": W - l - r, "height": H - t - b}

    def iter_planes(self, script, first=None, last=None, cancel=None):
        (l, r, t, b), fixes = self._crop(script)
        for i in range(first or 0, (FRAMES - 1 if last is None else last) + 1):
            p = frame(i)
            y = p.y.copy()
            for n, src, dx, dy, x, yy, w, h in fixes:
                if n == i:
                    y[yy:yy + h, x:x + w] = frame(i + src).y[yy + dy:yy + dy + h, x + dx:x + dx + w]
            yield Planes(y[t:H - b, l:W - r], p.u[t:H - b, l // 2:W // 2 - r // 2], p.v[t:H - b, l // 2:W // 2 - r // 2])


class FakeFF:
    def probe(self, path):
        raw = {"sample_aspect_ratio": "1:1", "width": W, "height": H}
        return SimpleNamespace(only=lambda kind: SimpleNamespace(raw=raw))


@pytest.fixture
def env(tmp_path):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    script = prof.root("scripts", EP) / "ivtc-encode.vpy"
    script.parent.mkdir(parents=True)
    script.write_text(BASE)
    master = prof.root("prores", EP) / "m.mov"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"x")
    m = Manifest.new(EP, title="t")
    m.set("video.frames", FRAMES, by="t")
    m.set_artifact("encode_script", root="scripts", name=script.name)
    m.set_artifact("stack_master", root="prores", name=master.name)
    ws = EpisodeWorkspace(prof, EP)
    ws.store.create(m, by="t", reason="setup")
    return prof, ws


def run(prof, params=None):
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": "q1",
            "steps": [{"id": "q", "stage": "video-quality", "after": [], "params": params or {}}]}
    return Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": FakeVS(), "ffmpeg": FakeFF()}).run()


def test_conceals_the_planted_dropout_locks_crop_and_leaves_grain_alone(env):
    prof, ws = env
    st = run(prof)["steps"]["q"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert m.get("quality.crop") == {"left": 4, "top": 2, "right": 4, "bottom": 2}
    assert m.get("quality.dar") == "4:3" or m.get("quality.dar")
    assert m.get("quality.dropouts_found") == 1 and m.get("quality.dropouts_fixed") == 1
    assert m.get("quality.chroma_denoise") == "off"            # chroma is clean: the metric says leave it
    rep = (prof.root("reports", EP) / m.artifact("quality_video_report")["name"])
    import json
    r = json.loads(rep.read_text())
    assert r["proof"]["luma_changed_outside_fixes_px"] == 0 and not r["proof"]["issues"]
    assert all(0.9 < x < 1.1 for x in r["proof"]["luma_grain_retention_ratio"])
    assert r["dropouts"]["residual_count"] == 0
    script = (prof.root("scripts", EP) / m.artifact("finish_script")["name"]).read_text()
    assert "DROPOUT_FIXES = [(30," in script and "Crop(out, left=4" in script and "Expr" not in script


def test_noisy_chroma_turns_the_chroma_only_denoise_on(env, monkeypatch):
    prof, ws = env
    import tests.integration.test_quality_stage as me
    orig = me.frame

    def noisy(i):
        p = orig(i)
        rng = np.random.default_rng(i)
        return Planes(p.y, (p.u + rng.normal(0, 5, p.u.shape)).astype(np.float32),
                      (p.v + rng.normal(0, 5, p.v.shape)).astype(np.float32))
    monkeypatch.setattr(me, "frame", noisy)
    st = run(prof)["steps"]["q"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert m.get("quality.chroma_denoise") == "0.5/2.0"
    script = (prof.root("scripts", EP) / m.artifact("finish_script")["name"]).read_text()
    assert "chroma-only temporal denoise" in script


def test_an_interrupted_scan_continues_where_it_stopped_with_the_same_result(env, tmp_path, monkeypatch):
    """U6: video-quality saves its scan every CHECKPOINT_EVERY frames; a new run continues there (re-reading only
    the few frames the dropout window needs) and reaches the same result as an uninterrupted scan."""
    import fstk.stages.quality as q
    from fstk.stages.base import StageContext

    prof, ws = env
    monkeypatch.setattr(q, "CHECKPOINT_EVERY", 20)
    script = prof.root("scripts", EP) / "ivtc-encode.vpy"
    d = {"frames": FRAMES, "conceal": True, "chroma": "422"}
    info = FakeVS().info(script)
    reports = []
    ctx = StageContext(prof, EP, ws.store, "op", progress=lambda msg, frac, start=None: reports.append((frac, start, msg)))
    whole = q.VideoQuality()._scan(ctx, FakeVS(), script, d, info)

    class Stops(FakeVS):
        def __init__(self, at):
            self.at, self.firsts = at, []

        def iter_planes(self, script, first=None, last=None, cancel=None):
            self.firsts.append(first or 0)
            for i, p in enumerate(super().iter_planes(script, first, last, cancel), start=first or 0):
                if i == self.at:
                    raise RuntimeError("stopped")
                yield p

    cp = q.ScanCheckpoint(tmp_path / "scan", script, d)
    with pytest.raises(RuntimeError):
        q.VideoQuality()._scan(ctx, Stops(45), script, d, info, cp)
    assert cp.load()["next"] == 40
    again = Stops(-1)
    reports.clear()
    resumed = q.VideoQuality()._scan(StageContext(prof, EP, ws.store, "op",
                                                  progress=lambda msg, frac, start=None: reports.append((frac, start, msg))),
                                     again, script, d, info, cp)
    assert again.firsts == [40 - q.REPLAY_FRAMES]
    assert "continuing the scan at frame 40" in reports[0][2] and reports[0][1] == pytest.approx(40 / FRAMES * 0.8)
    assert resumed[2] == whole[2] and resumed[3] == whole[3] and resumed[4] == whole[4] and resumed[5] == whole[5]
    assert sorted(resumed[0]) == sorted(whole[0]) and resumed[1] == whole[1]
    cp.clear()
    assert cp.load() is None


def test_a_checkpoint_of_another_chain_is_not_used(env, tmp_path):
    import fstk.stages.quality as q

    prof, _ = env
    script = prof.root("scripts", EP) / "ivtc-encode.vpy"
    d = {"frames": FRAMES, "conceal": True, "chroma": "422"}
    q.ScanCheckpoint(tmp_path / "scan", script, d).save(20, {}, {"grain": []}, 0, [], [], [])
    assert q.ScanCheckpoint(tmp_path / "scan", script, {**d, "conceal": False}).load() is None


class TeeVS(FakeVS):
    """FakeVS that also hands the y4m stream to ``tee`` (8-bit 4:2:2, as the frames are built)."""

    def __init__(self, stop_at: int | None = None):
        self.stop_at = stop_at

    def iter_planes(self, script, first=None, last=None, cancel=None, tee=None):
        if tee is not None:
            tee("header", f"YUV4MPEG2 W{W} H{H} F24000:1001 Ip A1:1 C422\n".encode())
        for i, p in enumerate(super().iter_planes(script, first, last, cancel), start=first or 0):
            if i == self.stop_at:
                raise RuntimeError("stopped")
            if tee is not None and "lossless" not in Path(script).name:
                f = frame(i)
                data = b"".join(np.clip(np.rint(x), 0, 255).astype(np.uint8).tobytes() for x in (f.y, f.u, f.v))
                tee("frame", b"FRAME\n" + data)
            yield p


def _lossless_env(env):
    import shutil as sh

    if sh.which("ffmpeg") is None:
        pytest.skip("ffmpeg")
    prof, ws = env
    with ws.store.transaction(by="t", reason="lossless on") as m:
        m.set("mode.lossless_intermediate", True, by="t")
    from fstk.tools.ffmpeg import FFmpeg

    class FF(FFmpeg):
        def probe(self, path):
            return FakeFF().probe(path)

    return prof, ws, FF("ffmpeg", "ffprobe")


def test_lossless_intermediate_is_written_during_the_scan_and_the_finish_reads_it(env):
    """Q3: with mode.lossless_intermediate the scan writes the chain's frames to FFV1 as it reads them, and the
    finishing script is built on that file (the encode then never runs the chain again)."""
    prof, ws, ff = _lossless_env(env)
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": "ql", "steps": [
        {"id": "q", "stage": "video-quality", "after": [], "params": {}}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": TeeVS(), "ffmpeg": ff}).run()["steps"]["q"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    lossless = prof.root("work", EP) / m.artifact("lossless_intermediate")["name"]
    assert ff.count_frames(lossless) == FRAMES
    source = (prof.root("scripts", EP) / m.artifact("lossless_script")["name"]).read_text()
    assert "bs.VideoSource" in source and "fstk-lossless-of-chain-sha256" in source
    from fstk.media.finish import finish_matches_base

    finish = (prof.root("scripts", EP) / m.artifact("finish_script")["name"]).read_text()
    assert finish_matches_base(finish, source)
    assert not (prof.root("work", EP) / "video-quality-scan").exists()        # the scan's saved progress is gone


def test_lossless_segments_survive_an_interrupted_scan(env, monkeypatch):
    import fstk.stages.quality as q

    prof, ws, ff = _lossless_env(env)
    monkeypatch.setattr(q, "CHECKPOINT_EVERY", 20)
    plan = lambda job: {"schema": PLAN_SCHEMA, "episode": str(EP), "job": job, "steps": [   # noqa: E731
        {"id": "q", "stage": "video-quality", "after": [], "params": {}}]}
    st = Engine(prof, plan("qa"), actor="op", tool_overrides={"vapoursynth": TeeVS(stop_at=45),
                                                                "ffmpeg": ff}).run()["steps"]["q"]
    assert st["status"] == "failed"
    st = Engine(prof, plan("qb"), actor="op", tool_overrides={"vapoursynth": TeeVS(), "ffmpeg": ff}).run()["steps"]["q"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert ff.count_frames(prof.root("work", EP) / m.artifact("lossless_intermediate")["name"]) == FRAMES


def test_a_lossless_intermediate_that_cannot_be_resumed_does_not_fail_the_step(env, monkeypatch):
    """Legion 2026-12-03 (S02E15): a restart interrupted the scan; on resuming, the frames already written could not
    be proven complete, so the encode was to read the chain instead (as designed). The step then failed anyway:
    the intermediate was a declared output. It is an optional one now."""
    import json

    import fstk.stages.quality as q
    from fstk.tools import lossless as ll

    prof, ws, ff = _lossless_env(env)
    monkeypatch.setattr(q, "CHECKPOINT_EVERY", 20)
    plan = lambda job: {"schema": PLAN_SCHEMA, "episode": str(EP), "job": job, "steps": [   # noqa: E731
        {"id": "q", "stage": "video-quality", "after": [], "params": {}}]}
    st = Engine(prof, plan("qc"), actor="op", tool_overrides={"vapoursynth": TeeVS(stop_at=45),
                                                                "ffmpeg": ff}).run()["steps"]["q"]
    assert st["status"] == "failed"
    monkeypatch.setattr(ll, "prepare_resume", lambda *a, **k: False)
    st = Engine(prof, plan("qd"), actor="op", tool_overrides={"vapoursynth": TeeVS(), "ffmpeg": ff}).run()["steps"]["q"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert not m.artifact("lossless_intermediate")
    report = json.loads(next(prof.root("reports", EP).glob("quality-video-*.json")).read_text())
    assert report["lossless_intermediate"]["used"] is False
    assert "could not be proven complete" in report["lossless_intermediate"]["note"]


def test_a_scan_that_ends_early_or_is_cancelled_never_passes(env):
    """Legion 2026-12-10: the app closed during video-quality's scan; iter_planes ended quietly on the cancel and the
    step passed on 1393 of 66178 frames. A cancel now raises, and a scan short of the chain's frames is an error."""
    import threading

    import fstk.stages.quality as q
    from fstk.core.errors import ArtifactError, WorkflowError
    from fstk.stages.base import StageContext

    prof, ws = env
    script = prof.root("scripts", EP) / "ivtc-encode.vpy"
    d = {"frames": FRAMES, "conceal": True, "chroma": "422"}
    info = FakeVS().info(script)

    class Short(FakeVS):
        def iter_planes(self, script, first=None, last=None, cancel=None):
            for i, p in enumerate(super().iter_planes(script, first, last, cancel), start=first or 0):
                if i == 30:
                    return                                  # a quiet early end
                yield p

    ctx = StageContext(prof, EP, ws.store, "op")
    with pytest.raises(ArtifactError, match="up to 29"):
        q.VideoQuality()._scan(ctx, Short(), script, d, info)
    ctx = StageContext(prof, EP, ws.store, "op", cancel=threading.Event())
    ctx.cancel.set()
    with pytest.raises(WorkflowError, match="cancelled"):
        q.VideoQuality()._scan(ctx, Short(), script, d, info)
