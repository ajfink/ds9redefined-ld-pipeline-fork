"""encode-final with the real x265 recipe and real verification (VapourSynth replaced by a y4m file)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.tools import process
from fstk.tools.ffmpeg import FFmpeg
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace

pytestmark = [pytest.mark.media, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")]
EP = EpisodeId.parse("DS9:S01E20")
FRAMES = 24


class Y4mVapourSynth:
    """Stands in for vspipe: serves a pre-rendered y4m clip of the 'script' output."""

    def __init__(self, y4m: Path, frames: int, source: Path | None = None):
        self.y4m, self.frames, self.source = y4m, frames, source or y4m

    def iter_planes(self, script, first=None, last=None, cancel=None):
        """The 'script' frames for the encode check (``source`` may differ from what was encoded: a broken encode)."""
        from fstk.quality.frames import split_frames

        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(self.source), "-f", "rawvideo",
                              "-pix_fmt", "yuv420p10le", "-"], capture_output=True, check=True).stdout
        frames = split_frames(raw, 160, 120, "yuv420p10le")
        yield from frames[first or 0:(len(frames) if last is None else last + 1)]

    def info(self, script):
        return {"frames": self.frames, "fps_num": 24000, "fps_den": 1001}

    def encode(self, script, args, *, name="", cancel=None, on_line=None):
        return process.run(["ffmpeg", "-y", "-hide_banner", "-nostdin", "-f", "yuv4mpegpipe",
                            "-i", str(self.y4m), *args], cancel=cancel)


@pytest.fixture
def env(tmp_path):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    master = prof.root("prores", EP) / "S01E20-stack-master.mov"
    master.parent.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=30000/1001",
                    "-frames:v", "30", "-vf", "setsar=10/11", "-c:v", "ffv1", str(master)], check=True)
    y4m = tmp_path / "ivtc.y4m"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24000/1001",
                    "-frames:v", str(FRAMES), "-pix_fmt", "yuv420p10le", "-strict", "-1", str(y4m)], check=True)
    script = prof.root("scripts", EP) / "encode.vpy"
    script.parent.mkdir(parents=True)
    script.write_text("# stand-in\n")
    m = Manifest.new(EP, title="t")
    m.set("video.frames", FRAMES, by="t")
    m.set("video.duration_s", FRAMES * 1001 / 24000, by="t")
    m.set("audio.capture", "P2", by="t")
    m.set("mode.chroma_output", "420", by="t")      # the y4m fixture is 4:2:0; the 4:2:2 default has its own test
    m.set_artifact("stack_master", root="prores", name=master.name)
    m.set_artifact("encode_script", root="scripts", name=script.name)
    ws = EpisodeWorkspace(prof, EP)
    ws.store.create(m, by="t", reason="setup")
    return prof, ws, y4m


def run(env, job, frames=FRAMES, source=None):
    prof, ws, y4m = env
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": job, "steps": [
        {"id": "enc", "stage": "encode-final", "after": [],
         "params": {"planned_gib": 0.01, "estimate_basis": "test clip"}}]}
    return Engine(prof, plan, actor="op", tool_overrides={
        "vapoursynth": Y4mVapourSynth(y4m, frames, source), "ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()


def test_real_x265_encode_passes_every_check(env):
    prof, ws, _ = env
    state = run(env, "e1")
    st = state["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")                # no human review (owner, 2026-11-21)
    assert ws.store.load().artifact("padfixed_video")
    out = prof.root("out", EP) / "S01E20-23.976-padfixed-video.mkv"
    assert out.is_file() and not out.with_name(out.stem + ".tmp.mkv").exists()
    info = FFmpeg("ffmpeg", "ffprobe").probe(out).only("video")
    assert info.raw["profile"] == "Main 10" and info.raw.get("display_aspect_ratio") == "40:33"
    report = json.loads((prof.root("reports", EP) / "encode-final.json").read_text())
    assert report["status"] == "PASS"


def test_frame_count_disagreement_stops_before_encoding(env):
    prof, ws, _ = env
    state = run(env, "e2", frames=FRAMES + 1)
    st = state["steps"]["enc"]
    assert st["status"] == "failed" and "video.frames" in st["issues"][0]
    assert not (prof.root("out", EP)).exists() or not any(prof.root("out", EP).iterdir())


def test_default_encode_keeps_422_and_the_checks_know_it(env, tmp_path):
    prof, ws, _ = env
    y422 = tmp_path / "ivtc422.y4m"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24000/1001",
                    "-frames:v", str(FRAMES), "-pix_fmt", "yuv422p10le", "-strict", "-1", str(y422)], check=True)
    with ws.store.transaction(by="t", reason="default chroma") as m:
        m.unset("mode.chroma_output", by="t", reason="default is 4:2:2")
    state = run((prof, ws, y422), "e422")
    st = state["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    out = prof.root("out", EP) / "S01E20-23.976-padfixed-video.mkv"
    raw = FFmpeg("ffmpeg", "ffprobe").probe(out).only("video").raw
    assert raw["pix_fmt"] == "yuv422p10le" and raw["profile"] == "Rext"


def test_a_previous_attempts_leftover_is_set_aside_not_blocking(env):
    prof, ws, _ = env
    out = prof.root("out", EP) / "S01E20-23.976-padfixed-video.mkv"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_name(out.stem + ".tmp.mkv").write_bytes(b"a failed attempt")
    st = run(env, "e-left")["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    kept = out.with_name(out.stem + ".previous-attempt.mkv")
    assert kept.read_bytes() == b"a failed attempt" and out.is_file()
    assert "previous attempt" in st["plan_summary"]


def test_the_encode_is_compared_with_its_source_and_a_different_picture_fails(env, tmp_path):
    """Q5: sampled luma PSNR/SSIM of the encode against its chain; an encode of the wrong pictures fails."""
    import json

    prof, ws, _ = env
    st = run(env, "f1")["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    rep = json.loads((prof.root("reports", EP) / "encode-final.json").read_text())
    fid = rep["fidelity"]
    assert fid["sampled_frames"] >= 3 and fid["median_psnr_y_db"] > 35 and fid["min_ssim_y"] > 0.9

    other = tmp_path / "other.y4m"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "smptebars=size=160x120:rate=24000/1001",
                    "-frames:v", str(FRAMES), "-pix_fmt", "yuv420p10le", "-strict", "-1", str(other)], check=True)
    st = run(env, "f2", source=other)["steps"]["enc"]
    assert st["status"] == "failed" and any("encode check" in i for i in st["issues"]), st.get("issues")


# ---- CP123: a finished encode is reused when only a check after it failed ---------------------------------
class CountingVs(Y4mVapourSynth):
    encodes = 0

    def encode(self, *a, **kw):
        CountingVs.encodes += 1
        return super().encode(*a, **kw)


def _run_counting(env, job, source=None):
    prof, ws, y4m = env
    CountingVs.encodes = 0
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": job, "steps": [
        {"id": "enc", "stage": "encode-final", "after": [],
         "params": {"planned_gib": 0.01, "estimate_basis": "test clip"}}]}
    return Engine(prof, plan, actor="op", tool_overrides={
        "vapoursynth": CountingVs(y4m, FRAMES, source), "ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()


def _fail_after_encoding(env, tmp_path, job="r1"):
    """An encode that finishes and then fails its source comparison (the source read differs), as on a second machine 2026-12-01."""
    other = tmp_path / "other.y4m"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "smptebars=size=160x120:rate=24000/1001",
                    "-frames:v", str(FRAMES), "-pix_fmt", "yuv420p10le", "-strict", "-1", str(other)], check=True)
    st = _run_counting(env, job, source=other)["steps"]["enc"]
    assert st["status"] == "failed" and CountingVs.encodes == 1
    out = env[0].root("out", EP) / "S01E20-23.976-padfixed-video.mkv"
    return out, out.with_name(out.stem + ".tmp.mkv")


def test_a_finished_encode_whose_record_matches_is_reused_not_encoded_again(env, tmp_path):
    out, tmp = _fail_after_encoding(env, tmp_path)
    assert tmp.is_file() and tmp.with_name(tmp.name + ".attempt.json").is_file()
    st = _run_counting(env, "r2")["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    assert CountingVs.encodes == 0 and "reusing the finished encode" in st["plan_summary"]
    assert out.is_file() and not tmp.exists() and not tmp.with_name(tmp.name + ".attempt.json").exists()
    rep = json.loads((env[0].root("reports", EP) / "encode-final.json").read_text())
    assert rep["reused_attempt"] and rep["status"] == "PASS"


def test_a_record_that_disagrees_sets_the_file_aside_and_encodes(env, tmp_path):
    out, tmp = _fail_after_encoding(env, tmp_path)
    rec = tmp.with_name(tmp.name + ".attempt.json")
    doc = json.loads(rec.read_text())
    doc["identity"]["preset"] = "something else"
    rec.write_text(json.dumps(doc))
    st = _run_counting(env, "r2")["steps"]["enc"]
    assert st["status"] == "passed" and CountingVs.encodes == 1
    assert out.with_name(out.stem + ".previous-attempt.mkv").is_file()


def test_an_older_builds_leftover_is_reused_on_the_same_steps_rerun(env, tmp_path):
    """No record (encoded before CP123): the step's own failed run vouches for it — same plan, same input hashes,
    file written during that run."""
    out, tmp = _fail_after_encoding(env, tmp_path, job="legacy")
    tmp.with_name(tmp.name + ".attempt.json").unlink()
    st = _run_counting(env, "legacy")["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    assert CountingVs.encodes == 0 and "previous run" in st["plan_summary"]


def test_without_a_record_or_the_same_steps_run_the_file_is_not_trusted(env, tmp_path):
    out, tmp = _fail_after_encoding(env, tmp_path, job="legacy")
    tmp.with_name(tmp.name + ".attempt.json").unlink()
    st = _run_counting(env, "another-plan")["steps"]["enc"]
    assert st["status"] == "passed" and CountingVs.encodes == 1


def test_a_kept_file_that_fails_its_checks_is_set_aside_and_encoded_again(env, tmp_path):
    from fstk.stages.encode import write_attempt_record

    out, tmp = _fail_after_encoding(env, tmp_path)
    rec = json.loads(tmp.with_name(tmp.name + ".attempt.json").read_text())
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(tmp), "-frames:v", "5", "-c", "copy", str(tmp) + ".mkv"],
                   check=True)
    os.replace(str(tmp) + ".mkv", tmp)              # a short file the record still vouches for
    write_attempt_record(tmp, rec["identity"])
    st = _run_counting(env, "r2")["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    assert CountingVs.encodes == 1 and "failed its checks" in st["result_note"]


def test_restart_from_here_on_a_failed_encode_still_reuses_its_file(env, tmp_path):
    """2026-12-01: "Restart from here" marked the failed step stale, the next run recorded "stale" as how it
    had ended, and a finished encode from before CP123 was set aside and encoded again for six hours."""
    from fstk.workflow.engine import EpisodeWorkspace, restart_from

    prof = env[0]
    out, tmp = _fail_after_encoding(env, tmp_path, job="legacy")
    tmp.with_name(tmp.name + ".attempt.json").unlink()          # as from a build before CP123
    ws = EpisodeWorkspace(prof, EP)
    state_path = ws.job_dir("legacy") / "state.json"
    plan = json.loads((ws.job_dir("legacy") / "plan.json").read_text())
    state = json.loads(state_path.read_text())
    restart_from(plan, state, "enc", ws.store.load(), actor="op")
    state_path.write_text(json.dumps(state))
    st = _run_counting(env, "legacy")["steps"]["enc"]
    assert st["status"] == "passed", st.get("issues")
    assert CountingVs.encodes == 0 and "previous run" in st["plan_summary"]
    assert "restart_outcome" not in st
