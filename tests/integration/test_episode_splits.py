"""Several episodes on one side (ADR 0018, CP181): suggested starts at the black between episodes, the person's
choice mapped to output frames through the encode's own chain, a key frame at each in the encode, and one file per
episode once the side is approved."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import ArtifactError
from fstk.manifest.model import Manifest
from fstk.media.encode import final_encode_args
from fstk.stages.remux import episode_stem, final_stem
from fstk.stages.splits import CHOICE_FILE, INDEX, THUMB_DIR, output_frame_for, split_audio_plan, suggest
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan
from fstk.workspace.episodes import ProjectName

NAME = ProjectName.series_episode("COL", 2, 1, series_name="Columbo", episodes=3)
FPS = 24000 / 1001


def side(frames=9000) -> Manifest:
    m = Manifest.new(NAME.episode, title="")
    m.set_sources({**(m.doc.get("sources") or {}), "identity": NAME.sources_identity()})
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", frames, by="t")
    return m


def test_names():
    ident = NAME.sources_identity()
    assert final_stem(NAME.episode, "", ident) == "Columbo - S02E01-E03 - LD"
    assert [episode_stem(NAME.episode, k, ident) for k in range(3)] == [
        "Columbo - S02E01 - LD", "Columbo - S02E02 - LD", "Columbo - S02E03 - LD"]


def test_the_plan_cuts_the_side_into_episodes():
    steps = {s["id"]: s for s in delivery_plan(side())["steps"]}
    assert steps["episode-splits"]["after"] == ["video-trim"]
    assert "episode-splits" in steps["encode"]["after"] and steps["episode-split"]["after"] == ["episode-report"]
    one = Manifest.new(ProjectName.series_episode("COL", 2, 1, series_name="Columbo").episode, title="")
    one.set("mode.dvd_reference_available", False, by="op")
    one.set("stack.frames", 9000, by="t")
    assert not {"episode-splits", "episode-split"} & {s["id"] for s in delivery_plan(one)["steps"]}


def test_suggestions_take_the_longest_black_runs_spread_over_the_side():
    flat = np.zeros(30000, bool)
    flat[9990:10020] = True            # a break
    flat[20000:20045] = True           # a longer break
    flat[10500:10560] = True           # long, but too close to the first break
    flat[29000:29500] = True           # the end credits' black: too near the end
    assert suggest(flat, 2, lo=0, hi=29000, rate=30.0) == [10020, 20045] or \
        suggest(flat, 2, lo=0, hi=29000, rate=30.0) == [10560, 20045]
    assert suggest(flat, 2, lo=0, hi=29000, rate=30.0, near=[333.0, 667.0]) == [10020, 20045]
    assert suggest(np.zeros(9000, bool), 2, lo=0, hi=9000, rate=30.0) == [3000, 6000]   # none: evenly spaced


def test_a_chosen_picture_is_the_first_output_frame_that_shows_it():
    probe = {10: 100, 11: 101, 12: 103, 13: 104}
    assert output_frame_for(102, probe) == 12 and output_frame_for(101, probe) == 11


def test_the_encode_puts_a_closed_key_frame_at_each_start():
    args = final_encode_args(aspect="4:3", frames=100, duration_s=4.2, capture="C1", out="o.mkv", keyframes=[1.0, 2.5])
    assert args[args.index("-force_key_frames") + 1] == "1.000000,2.500000"
    assert "forced-idr=1" in args[args.index("-x265-params") + 1]
    assert "-force_key_frames" not in final_encode_args(aspect="4:3", frames=100, duration_s=4.2, capture="C1",
                                                       out="o.mkv")


def test_the_split_encode_closes_its_groups_of_pictures_and_keeps_b_frames():
    """2026-12-11: x265's open GOPs put a key frame's leading pictures after it in the file, so the segment muxer
    (which counts packets) cut 24/48 instead of 24/24/24. Each encoder that can split closes its GOPs, last so an
    extra setting cannot reopen them; ordinary encodes are unchanged; SVT-AV1 cannot place the key frames."""
    from fstk.config.output import DEFAULTS, OutputSettings

    def args(encoder, keyframes, extra=""):
        video = dict(DEFAULTS["video"], encoder=encoder, extra=extra)
        if encoder == "av1-10":
            video.update(chroma="420", preset=8)
        elif encoder.startswith("x264"):
            video.update(preset="slow")
        return final_encode_args(aspect="4:3", frames=100, duration_s=4.2, capture="C1", out="o.mkv",
                                 keyframes=keyframes, settings=OutputSettings(video, dict(DEFAULTS["audio"])))

    x265 = args("x265-10", [1.0], extra="open-gop=1")
    params = x265[x265.index("-x265-params") + 1]
    assert params.endswith(":open-gop=0") and "bframes=0" not in params and "-bf" not in x265
    x264 = args("x264-10", [1.0])
    assert x264[x264.index("-x264-params") + 1].endswith(":open-gop=0") and "-forced-idr" in x264
    assert "open-gop=0" not in " ".join(args("x265-10", None))            # ordinary encodes unchanged
    with pytest.raises(ArtifactError, match="cannot put a key frame"):
        args("av1-10", [1.0])
    assert "-force_key_frames" not in args("av1-10", None)


def test_lossy_tracks_are_made_again_from_the_lossless_one():
    layout = [{"role": "ld", "codec": "flac", "codec_name": "flac"},
              {"role": "compat", "codec": "aac", "codec_name": "aac", "bitrate_kbps": 256}]
    assert [t["source_index"] for t in split_audio_plan(layout)] == [0, 0]


# ------------------------------------------------------------------------------ the step through the engine
PAD = 18


def master_of(k: int) -> int:
    return PAD + (k // 4) * 5 + [0, 1, 3, 4][k % 4]


class IvtcVS:
    """Writes the IVTC probe map for whatever output frames the probe script asks for."""

    def __init__(self):
        self.scripts = []

    def info(self, script):
        text = Path(script).read_text()
        self.scripts.append(text)
        ts = int(re.search(r"TRIM_START = (\d+)", text).group(1))
        idx = set()
        extra = re.search(r"for _i in (\[[\d, ]+\]) if", text)
        if extra:
            idx |= set(json.loads(extra.group(1)))
        Path(re.search(r"open\('([^']+)', 'w'", text).group(1)).write_text(json.dumps(
            {"frames": 7000, "map": {str(i): master_of(i + ts) for i in sorted(idx)}}))
        return {"frames": 7000, "fps_num": 24000, "fps_den": 1001}


class BreaksFF:
    def __init__(self, frames):
        self.frames, self.asked = frames, []

    def gray_thumbnails(self, path, w, h, *, cancel=None, max_frames=None, **_):
        out = np.random.default_rng(3).integers(0, 255, (self.frames, w * h), np.uint8)
        out[2990:3010] = 16
        out[5990:6020] = 16
        return out

    def frames_by_index(self, path, indices, w, h, *, cancel=None, frame_count=None, grid="descriptor"):
        self.asked = list(indices)
        return {i: np.full((h, w, 3), i % 256, np.uint8) for i in indices}


@pytest.fixture
def prof(tmp_path):
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})


def _setup(prof, stack=9000):
    m = side(stack)
    for k, v in (("audio.pad_frames", PAD), ("video.frames", 7000), ("video.head_trim", 10)):
        m.set(k, v, by="t")
    ep = m.episode
    master = prof.root("prores", ep) / "master.mkv"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"m")
    scripts, reports = prof.root("scripts", ep), prof.root("reports", ep)
    scripts.mkdir(parents=True)
    reports.mkdir(parents=True)
    (scripts / "enc.vpy").write_text("# encode")
    (reports / "video-trim-1.json").write_text(json.dumps({"script": str(scripts / "enc.vpy"), "script_args": {
        "source": str(master), "pad": PAD, "trim_start": 10, "trim_end": 0, "ranges": [], "repair": "none",
        "expected_frames": 7000, "chroma": "422", "video_cycles": {}, "picture": "ivtc"}}))
    m.set_artifact("stack_master", root="prores", name=master.name)
    m.set_artifact("encode_script", root="scripts", name="enc.vpy")
    ws = EpisodeWorkspace(prof, ep)
    ws.store.create(m, by="t", reason="setup")
    return ws


def _run(prof, ep, params, job, vs, ff):
    plan = {"schema": PLAN_SCHEMA, "episode": str(ep), "job": job,
            "steps": [{"id": "splits", "stage": "episode-splits", "params": params, "after": []}]}
    return Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": vs, "ffmpeg": ff}).run()["steps"]["splits"]


def test_suggests_waits_then_records_exact_output_frames(prof):
    ws = _setup(prof)
    ep = ws.episode
    vs, ff = IvtcVS(), BreaksFF(9000)
    st = _run(prof, ep, {}, "s1", vs, ff)
    assert st["status"] == "blocked" and "choose where each episode starts" in st["issues"][0]
    index = json.loads((prof.root("evidence", ep) / THUMB_DIR / INDEX).read_text())
    assert [c["suggested"] for c in index["changes"]] == [3010, 6020]
    assert all(len(c["thumbs"]) == 120 for c in index["changes"])
    st = _run(prof, ep, {"accept": True, "chosen_utc": "2026-12-10T10:00:00Z"}, "s2", vs, ff)
    assert st["status"] == "passed", st.get("issues")
    rec = ws.store.load().get("video.splits")
    assert rec["master_frames"] == [3010, 6020]
    for out, mf in zip(rec["points"], rec["master_frames"], strict=True):
        assert master_of(out + 10) >= mf > master_of(out + 10 - 1)
    assert "TDecimate" in vs.scripts[-1]                     # the encode's own chain was probed
    assert json.loads((prof.root("reports", ep) / CHOICE_FILE).read_text())["points"] == rec["points"]
    st = _run(prof, ep, {"points": [4000, 6100], "chosen_utc": "2026-12-10T11:00:00Z"}, "s3", vs, ff)
    assert ws.store.load().get("video.splits")["master_frames"] == [4000, 6100]


# ------------------------------------------------------------------------------ the split (real FFmpeg)
@pytest.mark.media
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")
def test_an_approved_side_becomes_one_file_per_episode(prof):
    m = side()
    ep = m.episode
    out = prof.root("out", ep)
    out.mkdir(parents=True)
    frames, points = 72, [24, 48]
    keys = ",".join(f"{(p - 0.5) / FPS:.6f}" for p in points)
    name = "Columbo - S02E01-E03 - LD.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24000/1001", "-f",
                    "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-map", "0:v", "-map", "1:a", "-map", "1:a",
                    "-frames:v", str(frames), "-t", f"{frames / FPS:.6f}", "-c:v", "libx265", "-x265-params",
                    "log-level=error:forced-idr=1:open-gop=0", "-force_key_frames", keys, "-pix_fmt", "yuv420p",
                    "-c:a:0", "flac", "-sample_fmt:a:0", "s32", "-c:a:1", "aac", "-b:a:1", "128k", "-ac", "2",
                    "-metadata:s:a:0", "title=LD analogue stereo", "-metadata:s:a:0", "language=eng",
                    "-metadata:s:a:1", "title=compatibility", "-metadata:s:a:1", "language=eng",
                    "-disposition:a:0", "default", "-disposition:a:1", "0", str(out / name)], check=True)
    m.set("video.frames", frames, by="t")
    m.set("video.duration_s", frames / FPS, by="t")
    m.set_artifact("padfixed", root="out", name=name)
    m.set("video.splits", {"points": points, "master_frames": [30, 60], "by": "op",
                           "chosen_utc": "2026-12-10T00:00:00Z"}, by="op")
    m.set("deliverable.audio_layout", [
        {"role": "ld", "codec": "flac", "codec_name": "flac", "channels": 2, "bitrate_kbps": 0,
         "title": "LD analogue stereo", "default": True},
        {"role": "compat", "codec": "aac", "codec_name": "aac", "channels": 2, "bitrate_kbps": 128,
         "title": "compatibility", "default": False}], by="t")
    m.set("qc.video_md5", "x" * 32, by="op")
    EpisodeWorkspace(prof, ep).store.create(m, by="t", reason="setup")
    from fstk.tools.ffmpeg import FFmpeg

    plan = {"schema": PLAN_SCHEMA, "episode": str(ep), "job": "x",
            "steps": [{"id": "split", "stage": "episode-split", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()["steps"]["split"]
    assert st["status"] == "passed", st.get("issues")
    src_info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                          "stream=has_b_frames", "-of", "json", str(out / name)],
                                         capture_output=True, text=True, check=True).stdout)
    assert src_info["streams"][0]["has_b_frames"] > 0                     # B-frames stay on with closed GOPs
    for k in range(3):
        f = out / f"Columbo - S02E0{k + 1} - LD.mkv"
        decoded = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                                  "-show_entries", "stream=nb_read_frames", "-of", "csv=p=0", str(f)],
                                 capture_output=True, text=True, check=True).stdout.strip()
        assert decoded == "24"                                             # whole pictures, not only packets
        info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_streams", "-show_format",
                                          "-of", "json", str(f)], capture_output=True, text=True, check=True).stdout)
        v = next(s for s in info["streams"] if s["codec_type"] == "video")
        a = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert int(v["nb_read_packets"]) == 24
        assert [s["codec_name"] for s in a] == ["flac", "aac"]
        assert a[0]["tags"]["title"] == "LD analogue stereo" and a[0]["disposition"]["default"] == 1
        assert abs(float(info["format"]["duration"]) - 24 / FPS) < 0.1
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out / "Columbo - S02E02 - LD.mkv"), "-map", "0:a:0",
                          "-f", "s32le", "-"], capture_output=True, check=True).stdout
    t0, t1 = Fraction(24 * 1001, 24000), Fraction(48 * 1001, 24000)
    assert len(raw) // 8 == round(t1 * 48000) - round(t0 * 48000)      # the sound cut at the exact sample


@pytest.mark.media
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")
def test_an_open_gop_side_is_refused_and_nothing_is_written(prof):
    """A key frame that opens a GOP (its leading pictures after it in the file) is not packet n: the muxer would cut
    elsewhere, so the split refuses before cutting and publishes nothing (x264 open-gop reproduces it with FFmpeg
    6.1; x265's default did with FFmpeg 9.0.2)."""
    m = side()
    ep = m.episode
    out = prof.root("out", ep)
    out.mkdir(parents=True)
    frames, points = 72, [24, 48]
    keys = ",".join(f"{(p - 0.5) / FPS:.6f}" for p in points)
    name = "Columbo - S02E01-E03 - LD.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24000/1001", "-f",
                    "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-map", "0:v", "-map", "1:a",
                    "-frames:v", str(frames), "-t", f"{frames / FPS:.6f}", "-c:v", "libx264", "-bf", "3",
                    "-x264-params", "open-gop=1:b-pyramid=normal", "-force_key_frames", keys, "-pix_fmt", "yuv420p",
                    "-c:a", "flac", str(out / name)], check=True)
    m.set("video.frames", frames, by="t")
    m.set("video.duration_s", frames / FPS, by="t")
    m.set_artifact("padfixed", root="out", name=name)
    m.set("video.splits", {"points": points, "master_frames": [30, 60], "by": "op",
                           "chosen_utc": "2026-12-10T00:00:00Z"}, by="op")
    m.set("deliverable.audio_layout", [{"role": "ld", "codec": "flac", "codec_name": "flac", "channels": 2,
                                        "bitrate_kbps": 0, "title": "LD", "default": True}], by="t")
    m.set("qc.video_md5", "x" * 32, by="op")
    EpisodeWorkspace(prof, ep).store.create(m, by="t", reason="setup")
    from fstk.tools.ffmpeg import FFmpeg

    plan = {"schema": PLAN_SCHEMA, "episode": str(ep), "job": "x",
            "steps": [{"id": "split", "stage": "episode-split", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()["steps"]["split"]
    assert st["status"] == "failed" and "closed group of pictures" in " ".join(st.get("issues") or [])
    assert sorted(p.name for p in out.glob("*.mkv")) == [name]             # no episode file published
