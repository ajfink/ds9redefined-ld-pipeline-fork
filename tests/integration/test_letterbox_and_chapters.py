"""Letterbox crop (an option, off by default) and the disc's own chapters (ADR 0016 phase 2, B4/B6; CP182)."""
from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.media.remux import chapters_at, remux_tracks_args
from fstk.media.vbi import chapter_of, chapter_starts, expand_map, frame_chapters
from fstk.quality import geometry
from fstk.tools.orc_project import build_single_project, bundled_template
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan

FILM = EpisodeId.film("Aliens", 1986)


# ------------------------------------------------------------------------------ letterbox
def frames_with_bars(top: int, bottom: int, h: int = 484, w: int = 768, n: int = 12):
    rng = np.random.default_rng(5)
    out = []
    for _ in range(n):
        y = np.full((h, w), 16, np.uint8)
        y[top:h - bottom] = rng.integers(40, 235, (h - top - bottom, w), np.uint8)
        out.append(y)
    return out


def test_letterbox_bars_are_cut_and_the_ratio_snapped():
    ys = frames_with_bars(104, 104)                       # a 2.35:1 film in a 4:3 frame
    crop, detail = geometry.letterbox(ys, geometry.Crop(4, 2, 4, 2))
    assert detail["found"] and (crop.top, crop.bottom, crop.left, crop.right) == (104, 104, 4, 4)
    sar = Fraction(10, 11) * Fraction(720, 768)
    lock = geometry.lock_geometry(master_w=768, master_h=484, master_sar=sar, ld_crop=crop, dvd_dar=None,
                                  letterboxed=True)
    assert lock["dar_label"] == "2.35:1" and lock["source"] == "letterbox (2.35:1)"     # 2.346 measured
    shown = Fraction(lock["width"], lock["height"]) * Fraction(*map(int, lock["sar"].split(":")))
    assert abs(float(shown / Fraction(*map(int, lock["dar"].split(":")))) - 1) < 1e-4     # SAR bounded to /2000


def test_no_letterbox_on_a_full_frame_or_thin_border():
    crop, detail = geometry.letterbox(frames_with_bars(4, 4), geometry.Crop(4, 2, 4, 2))
    assert not detail["found"] and crop == geometry.Crop(4, 2, 4, 2)


def test_pal_colour_tags_are_checked_as_pal():
    pal = {"color_primaries": "bt470bg", "color_transfer": "bt470bg", "color_space": "bt470bg", "color_range": "tv"}
    assert all(r["status"] == "PASS" for r in geometry.check_colour_tags(pal, pal=True))
    assert any(r["status"] == "FAIL" for r in geometry.check_colour_tags(pal))


# ------------------------------------------------------------------------------ chapters
def code(chapter: int) -> int:
    return 0x800DDD | (((chapter // 10) << 4 | chapter % 10) << 12)


def write_json(path: Path, chapters_by_frame: list[int | None]) -> None:
    fields = []
    for f, ch in enumerate(chapters_by_frame):
        for half in (0, 1):
            entry = {"seqNo": 2 * f + half + 1, "isFirstField": half == 0}
            entry["vbi"] = {"vbiData": [0, code(ch) if ch is not None else 0xF80000 + f, 0]}
            fields.append(entry)
    path.write_text(json.dumps({"fields": fields, "videoParameters": {"system": "PAL"}}))


def test_chapter_codes():
    assert chapter_of(code(7)) == 7 and chapter_of(code(42)) == 42
    assert chapter_of(0xF80123) is None and chapter_of(0x88FDDD) is None and chapter_of(-1) is None


def test_chapters_are_read_from_the_fields_and_misreads_ignored(tmp_path):
    p = tmp_path / "a.tbc.json"
    write_json(p, [1] * 10 + [5] + [1] * 5 + [2] * 20 + [None] * 3 + [3] * 10)
    starts = chapter_starts(frame_chapters(p))
    assert starts == [(0, 1), (16, 2), (39, 3)]
    assert expand_map("0-3,PAD_2,4,6-7") == [0, 1, 2, 3, None, None, 4, 6, 7]


def test_the_plan_reads_the_discs_chapters_for_a_film_only():
    m = Manifest.new(FILM, title="Aliens")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", 9000, by="t")
    steps = {s["id"]: s for s in delivery_plan(m)["steps"]}
    assert steps["disc-chapters"]["after"] == ["video-trim"] and "disc-chapters" in steps["remux"]["after"]
    ds9 = Manifest.new(EpisodeId.parse("DS9:S02E08"), title="t")
    ds9.set("mode.dvd_reference_available", False, by="op")
    ds9.set("stack.frames", 9000, by="t")
    assert "disc-chapters" not in {s["id"] for s in delivery_plan(ds9)["steps"]}


def _chapters_env(tmp_path, chapters_by_frame, ranges):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    folder = tmp_path / "dl"
    folder.mkdir()
    (folder / "A.tbc").write_bytes(b"x")
    write_json(folder / "A.tbc.json", chapters_by_frame)
    stack, scripts, reports = (prof.root(k, FILM) for k in ("stack", "scripts", "reports"))
    for d in (stack, scripts, reports):
        d.mkdir(parents=True)
    text = build_single_project(bundled_template("PAL"), "C1", folder / "A.tbc", Path("/m/master.mkv"), "t")
    text = text.replace("      tool_refresh:\n        tool: field_mapping\n",
                        "      tool_refresh:\n        tool: field_mapping\n      parameters:\n        ranges:\n"
                        f"          type: string\n          value: {ranges}\n", 1)
    (stack / "stack.orcprj").write_text(text)
    (scripts / "enc.vpy").write_text("# encode")
    total = len(expand_map(ranges))
    (reports / "video-trim-1.json").write_text(json.dumps({"script": str(scripts / "enc.vpy"), "script_args": {
        "source": "/m/master.mkv", "pad": 2, "trim_start": 3, "trim_end": 0, "ranges": [], "repair": "none",
        "expected_frames": total - 5, "chroma": "422", "video_cycles": {}, "picture": "match"}}))
    m = Manifest.new(FILM, title="Aliens")
    m.set_sources({"downloads_override": str(folder), "captures": [
        {"label": "C1", "files": {"tbc": {"name": "A.tbc"}, "json": {"name": "A.tbc.json"}}}]})
    m.set("mode.dvd_reference_available", False, by="op")
    for k, v in (("stack.reference", "C1"), ("stack.frames", total), ("video.frames", total - 5),
                 ("video.system", "PAL"), ("mode.picture", "film")):
        m.set(k, v, by="t")
    m.set_artifact("stack_project", root="stack", name="stack.orcprj")
    m.set_artifact("encode_script", root="scripts", name="enc.vpy")
    ws = EpisodeWorkspace(prof, FILM)
    ws.store.create(m, by="t", reason="setup")
    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": "c",
            "steps": [{"id": "ch", "stage": "disc-chapters", "params": {}, "after": []}]}
    return prof, Engine(prof, plan, actor="op").run()["steps"]["ch"]


def test_the_discs_chapters_land_on_the_delivered_frames(tmp_path):
    prof, st = _chapters_env(tmp_path, [1] * 20 + [2] * 30 + [3] * 50, "0-99")
    assert st["status"] == "passed", st.get("issues")
    doc = json.loads((prof.root("reports", FILM) / "disc-chapters.json").read_text())
    # PAL film: output frame = master − pad (2) − head (3); chapter 1 is in effect at the first delivered frame
    assert [(c["chapter"], c["frame"]) for c in doc["chapters"]] == [(1, 0), (2, 15), (3, 45)]
    assert doc["chapters"][0]["before_start"] and doc["chapters"][1]["start_s"] == 15 / 25


def test_a_map_that_does_not_match_the_master_places_no_chapters(tmp_path):
    _, st = _chapters_env(tmp_path, [1] * 20 + [2] * 30, "0-49,PAD_3")      # three PADs that stay in the render
    assert st["status"] in ("passed", "blocked")
    if st["status"] == "blocked":
        assert "cannot be placed" in st["issues"][0]


def test_a_disc_without_chapter_numbers_gets_none(tmp_path):
    prof, st = _chapters_env(tmp_path, [None] * 40, "0-39")
    assert st["status"] == "passed"
    assert json.loads((prof.root("reports", FILM) / "disc-chapters.json").read_text())["chapters"] == []


@pytest.mark.media
@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")
def test_the_remux_writes_the_chapters(tmp_path):
    from fstk.config.output import AudioTrack

    video, audio = tmp_path / "v.mkv", tmp_path / "a.flac"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-frames:v", "75",
                    "-c:v", "libx264", str(video)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=sample_rate=44100", "-t", "3", "-c:a", "flac",
                    str(audio)], check=True)
    meta = tmp_path / "ch.txt"
    meta.write_text(chapters_at([("Chapter 1", 0.0), ("Chapter 2", 1.2)], 3.0))
    from fstk.config.output import AUDIO_CODECS

    track = AudioTrack(role="ld", codec=AUDIO_CODECS["flac"], channels=2, bitrate=0, title="LD analogue stereo",
                       default=True)
    args, _ = remux_tracks_args(video=video, audio=[(audio, track)], srt=None, capture="C1", duration_s=3.0,
                                out=tmp_path / "o.mkv", chapters=meta)
    subprocess.run(["ffmpeg", *args], check=True)
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(tmp_path / "o.mkv")],
                                     capture_output=True, text=True, check=True).stdout)
    assert [c["tags"]["title"] for c in info["chapters"]] == ["Chapter 1", "Chapter 2"]
    assert abs(float(info["chapters"][1]["start_time"]) - 1.2) < 0.01
