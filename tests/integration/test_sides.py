"""A film on several sides (ADR 0017, CP180): one project per side, the cut at each side change chosen from thumbnails
(or only black/blank cut), and the last side's delivery joining the approved sides with a chapter each."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import GateError
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.stages.programme_end import CHOICE_FILE, INDEX, THUMB_DIR, parse_end, thumb_frame
from fstk.stages.trim import side_change_end, side_change_start
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan
from fstk.workspace.episodes import ProjectName
from fstk.workspace.sides import all_sides, side_info

FPS = 24000 / 1001


def side_manifest(side: int, sides: int = 3, *, frames: int = 9000) -> Manifest:
    name = ProjectName.film("Aliens", 1986, side=side, sides=sides)
    m = Manifest.new(name.episode, title="Aliens")
    m.set_sources({**(m.doc.get("sources") or {}), "identity": name.sources_identity()})
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", frames, by="t")
    return m


@pytest.fixture
def prof(tmp_path):
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})


def test_sides_know_each_other_from_their_names():
    m = side_manifest(2)
    assert side_info(m) == {"side": 2, "sides": 3, "programme": "FILM:ALIENS-1986", "title": "Aliens", "year": 1986}
    assert [str(e) for e in all_sides(m)] == [f"FILM:ALIENS-1986-SIDE-{k}" for k in (1, 2, 3)]
    single = Manifest.new(EpisodeId.film("Aliens", 1986), title="Aliens")
    assert side_info(single) is None and all_sides(single) == []


def test_the_plans_cut_at_each_side_change_and_the_last_side_joins():
    first, middle, last = (delivery_plan(side_manifest(k)) for k in (1, 2, 3))
    ids = [{s["id"]: s for s in p["steps"]} for p in (first, middle, last)]
    assert "programme-end" in ids[0] and "programme-end" in ids[1] and "programme-end" not in ids[2]
    assert all("programme-start" in i for i in ids)
    assert "programme-end" in ids[0]["video-trim"]["after"]
    assert "side-join" in ids[2] and "side-join" not in ids[0] and ids[2]["side-join"]["after"] == ["episode-report"]
    single = Manifest.new(EpisodeId.film("Aliens", 1986), title="Aliens")
    single.set("mode.dvd_reference_available", False, by="op")
    single.set("stack.frames", 9000, by="t")
    assert not {"programme-end", "side-join"} & {s["id"] for s in delivery_plan(single)["steps"]}


def test_black_and_blank_at_a_side_change():
    flat = np.array([True] * 5 + [False] * 10 + [True] * 4)
    assert side_change_start(flat, 2) == 5 and side_change_end(flat) == 15
    assert side_change_end(np.array([False] * 5)) is None
    assert parse_end("black") == "auto" and parse_end("7") == 7
    with pytest.raises(GateError):
        parse_end(120)


class LastTwoMinutesFF:
    def __init__(self):
        self.asked = []

    def frames_by_index(self, path, indices, w, h, *, cancel=None, frame_count=None, grid="descriptor"):
        self.asked = list(indices)
        return {i: np.full((h, w, 3), i % 256, np.uint8) for i in indices}


def _workspace(prof, m):
    master = prof.root("prores", m.episode) / "master.mkv"
    master.parent.mkdir(parents=True, exist_ok=True)
    master.write_bytes(b"m")
    m.set_artifact("stack_master", root="prores", name=master.name)
    ws = EpisodeWorkspace(prof, m.episode)
    ws.store.create(m, by="t", reason="setup")
    return ws


def _run(prof, ep, steps, ff, job):
    plan = {"schema": PLAN_SCHEMA, "episode": str(ep), "job": job, "steps": steps}
    return Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": ff}).run()["steps"]


def test_the_side_end_waits_on_thumbnails_of_the_last_two_minutes_then_records_the_choice(prof):
    m = side_manifest(1)
    ws = _workspace(prof, m)
    ff = LastTwoMinutesFF()
    step = {"id": "end", "stage": "programme-end", "after": []}
    st = _run(prof, m.episode, [{**step, "params": {}}], ff, "e1")["end"]
    assert st["status"] == "blocked" and "choose where this side ends" in st["issues"][0]
    rate = 30000 / 1001
    assert ff.asked[0] == 9000 - int(np.ceil(120 * rate)) and len(ff.asked) == 120
    index = json.loads((prof.root("evidence", m.episode) / THUMB_DIR / INDEX).read_text())
    assert index["thumbs"][119]["before_end_s"] < 1.1
    st = _run(prof, m.episode, [{**step, "params": {"end": 100, "chosen_utc": "2026-12-10T10:00:00Z"}}], ff, "e2")
    assert st["end"]["status"] == "passed"
    rec = ws.store.load().get("video.programme_end")
    from fractions import Fraction

    assert rec["end"] == 100 and rec["master_frame"] == thumb_frame(100, 9000, Fraction(30000, 1001))
    assert json.loads((prof.root("reports", m.episode) / CHOICE_FILE).read_text())["end"] == 100
    # an older job's choice does not put back a replaced one
    st = _run(prof, m.episode, [{**step, "params": {"end": "all", "chosen_utc": "2026-12-09T10:00:00Z"}}], ff, "e3")
    assert ws.store.load().get("video.programme_end")["end"] == 100


class PlainVS:
    """No pulldown (25p PAL here): the probe map is arithmetic, as the real plain script writes it."""

    def __init__(self, stack, pad):
        self.n, self.pad = stack - pad, pad

    def info(self, script):
        import re

        text = Path(script).read_text()
        ts = int(re.search(r"TRIM_START = (\d+)", text).group(1))
        te = int(re.search(r"TRIM_END = (\d+)", text).group(1))
        n = self.n - ts - te
        hit = re.search(r"open\('([^']+)', 'w'", text)
        if hit:
            head = int(re.search(r"range\(min\((\d+), _n\)\)", text).group(1))
            tail = int(re.search(r"range\(max\(_n - (\d+), 0\)", text).group(1))
            idx = sorted(set(range(min(head, n))) | set(range(max(n - tail, 0), n)))
            Path(hit.group(1)).write_text(json.dumps({"frames": n, "map": {str(i): self.pad + ts + i for i in idx}}))
        return {"frames": n, "fps_num": 25, "fps_den": 1}


class BlackEndsFF:
    """A side whose first 40 and last 60 frames are black."""

    def __init__(self, frames):
        self.frames = frames

    def gray_thumbnails(self, path, w, h, *, cancel=None, max_frames=None, **_):
        n = max_frames or self.frames
        out = np.random.default_rng(1).integers(0, 255, (n, w * h), np.uint8)
        out[:40] = 16
        if n == self.frames:
            out[-60:] = 16
        return out


def test_a_middle_side_cuts_only_black_at_both_changes(prof):
    stack, pad = 6000, 3
    m = side_manifest(2, frames=stack)
    m.set("mode.no_dvd_proceed_approved", True, by="op")
    m.set("video.system", "PAL", by="t")
    m.set("mode.picture", "film", by="t")
    m.set("audio.pad_frames", pad, by="t")
    m.set("video.repair_frames", 0, by="t")
    m.set("video.programme_start", {"start": "auto", "master_frame": 0, "seconds": 0.0, "by": "op",
                                    "chosen_utc": "2026-12-10T00:00:00Z"}, by="op")
    m.set("video.programme_end", {"end": "auto", "master_frame": stack, "before_end_s": 0.0, "by": "op",
                                  "chosen_utc": "2026-12-10T00:00:00Z"}, by="op")
    probe, reports = prof.root("probe", m.episode), prof.root("reports", m.episode)
    probe.mkdir(parents=True)
    reports.mkdir(parents=True)
    (probe / "di.txt").write_text("# PAL: no 3:2 pulldown, nothing to repair\n")
    m.set_artifact("di_map", root="probe", name="di.txt")
    (reports / "programme-start-choice.json").write_text(json.dumps({"start": "auto", "master_frame": 0}))
    (reports / "programme-end-choice.json").write_text(json.dumps({"end": "auto", "master_frame": stack}))
    (reports / "picture-choice.json").write_text(json.dumps({"choice": "film", "by": "measured"}))
    ws = _workspace(prof, m)
    plan = {"schema": PLAN_SCHEMA, "episode": str(m.episode), "job": "t",
            "steps": [{"id": "trim", "stage": "video-trim", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": PlainVS(stack, pad),
                                                        "ffmpeg": BlackEndsFF(stack)}).run()["steps"]["trim"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert m.get("video.head_trim") == 40 - pad                      # starts at the first picture, frame 40
    assert m.get("video.frames") == (stack - 60) - 40                 # ends before the 60 black frames
    assert m.get("video.delta_s") == 40 / 25


# ------------------------------------------------------------------------------ the join (real FFmpeg)


def make_side(prof, side, frames, *, approved=True):
    m = side_manifest(side, 3, frames=frames)
    ep = m.episode
    out = prof.root("out", ep)
    out.mkdir(parents=True, exist_ok=True)
    name = f"Aliens (1986) - Side {side} - LD.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24000/1001", "-f", "lavfi",
                    "-i", f"sine=frequency={300 + 100 * side}:sample_rate=48000", "-map", "0:v", "-map", "1:a",
                    "-frames:v", str(frames), "-t", f"{frames / FPS:.6f}", "-c:v", "libx265", "-x265-params",
                    "log-level=error", "-pix_fmt", "yuv420p", "-c:a", "flac", "-ac", "2",
                    "-metadata:s:a:0", "title=LD analogue stereo", "-metadata:s:a:0", "language=eng",
                    "-disposition:a:0", "default", "-disposition:v:0", "default", str(out / name)], check=True)
    m.set("video.frames", frames, by="t")
    m.set("video.duration_s", frames / FPS, by="t")
    m.set_artifact("padfixed", root="out", name=name)
    m.set("deliverable.audio_layout", [{"role": "ld", "codec": "flac", "codec_name": "flac", "channels": 2,
                                        "bitrate_kbps": 0, "title": "LD analogue stereo", "default": True}], by="t")
    if approved:
        m.set("qc.video_md5", "x" * 32, by="op")
        m.set("qc.delivered_bytes", (out / name).stat().st_size, by="op")
    EpisodeWorkspace(prof, ep).store.create(m, by="t", reason="setup")
    return ep


def _join(prof, ep, job="j"):
    from fstk.tools.ffmpeg import FFmpeg

    plan = {"schema": PLAN_SCHEMA, "episode": str(ep), "job": job,
            "steps": [{"id": "side-join", "stage": "side-join", "params": {}, "after": []}]}
    return Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()["steps"]


@pytest.mark.media
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")
def test_the_last_side_joins_every_approved_side_with_a_chapter_each(prof):
    make_side(prof, 1, 30)
    make_side(prof, 2, 24)
    last = make_side(prof, 3, 18)
    st = _join(prof, last)["side-join"]
    assert st["status"] == "passed", st.get("issues")
    out = prof.root("out", last) / "Aliens (1986) - LD.mkv"
    assert out.is_file()
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-show_format", "-of", "json",
                                      str(out)], capture_output=True, text=True, check=True).stdout)
    assert [c["tags"]["title"] for c in info["chapters"]] == ["Side 1", "Side 2", "Side 3"]
    assert abs(float(info["chapters"][2]["start_time"]) - 54 / FPS) < 0.01
    report = json.loads((prof.root("reports", last) / "side-join.json").read_text())
    assert report["status"] == "PASS" and len(report["parts"]) == 3


@pytest.mark.media
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")
def test_nothing_is_joined_before_every_side_is_approved(prof):
    make_side(prof, 1, 24)
    make_side(prof, 2, 24, approved=False)
    last = make_side(prof, 3, 24)
    st = _join(prof, last)["side-join"]
    assert st["status"] == "blocked" and "SIDE-2's delivery is not approved yet" in st["issues"][0]


def test_only_the_last_side_joins(prof):
    m = side_manifest(1)
    _workspace(prof, m)
    st = _join(prof, m.episode)["side-join"]
    assert st["status"] == "blocked" and "only the last side" in st["issues"][0]
