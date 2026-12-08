"""``pair-join`` (owner 2026-12-08: two-part stories are delivered as one joined file as well as the two parts)."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.tools.ffmpeg import FFmpeg
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace

pytestmark = [pytest.mark.media, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")]
P1, P2 = EpisodeId.parse("VOY:S01E01"), EpisodeId.parse("VOY:S01E02")
FPS = 24000 / 1001


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", *args], check=True)


def make_part(prof, ep, frames, *, title, part, width=160, approved=True, tone=440, x265="log-level=error", sar=None):
    out = prof.root("out", ep)
    out.mkdir(parents=True, exist_ok=True)
    work = out / "src"
    work.mkdir(exist_ok=True)
    dur = frames / FPS
    (work / "s.srt").write_text("1\n00:00:00,200 --> 00:00:00,800\nOne.\n\n2\n00:00:01,000 --> 00:00:01,500\nTwo.\n")
    name = f"Voyager - {ep.code} - {title} - LD.mkv"
    ff("-f", "lavfi", "-i", f"testsrc2=size={width}x120:rate=24000/1001", "-f", "lavfi",
       "-i", f"sine=frequency={tone}:sample_rate=48000", "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000",
       "-i", str(work / "s.srt"), "-map", "0:v", "-map", "1:a", "-map", "2:a", "-map", "1:a", "-map", "3:s",
       *(["-vf", f"setsar=sar={sar}:max=65535"] if sar else []), "-frames:v", str(frames), "-t", f"{dur:.6f}", "-c:v", "libx265", "-x265-params", x265,
       "-pix_fmt", "yuv420p", "-c:a", "flac", "-metadata:s:a:0", "title=LD 2.0", "-disposition:a:0", "default",
       "-disposition:a:1", "0", "-disposition:s:0", "0", "-disposition:v:0", "default", "-ac:a:0", "2", "-ac:a:1", "6",
       "-c:a:2", "aac", "-b:a:2", "128k", "-ac:a:2", "2", "-metadata:s:a:2", "title=LD 2.0 compatibility",
       "-disposition:a:2", "0", "-c:s", "srt", str(out / name))
    m = Manifest.new(ep, title=title)
    m.set("video.frames", frames, by="t")
    m.set("video.duration_s", dur, by="t")
    m.set_artifact("padfixed", root="out", name=name)
    m.set("deliverable.audio_layout", [   # as remux records it: the compatibility track is made from the LD audio
        {"role": "ld", "codec": "flac", "codec_name": "flac", "channels": 2, "bitrate_kbps": 0, "title": "LD 2.0",
         "default": True},
        {"role": "51", "codec": "flac", "codec_name": "flac", "channels": 6, "bitrate_kbps": 0, "title": "DVD 5.1",
         "default": False},
        {"role": "compat", "codec": "aac", "codec_name": "aac", "channels": 2, "bitrate_kbps": 128,
         "title": "LD 2.0 compatibility", "default": False}], by="t")
    if approved:
        m.set("qc.video_md5", "x" * 32, by="op")
        m.set("qc.delivered_bytes", (out / name).stat().st_size, by="op")
    m.set_sources({**(m.doc.get("sources") or {}),
                   "pair": {"parts": [str(P1), str(P2)], "part": part, "title": "Caretaker"}})
    EpisodeWorkspace(prof, ep).store.create(m, by="t", reason="setup")
    return out / name


@pytest.fixture
def prof(tmp_path):
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})


def run(prof, job="j1"):
    plan = {"schema": PLAN_SCHEMA, "episode": str(P2), "job": job,
            "steps": [{"id": "pair-join", "stage": "pair-join", "params": {}, "after": []}]}
    return Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()


def test_the_two_approved_parts_are_joined_with_a_chapter_each(prof):
    make_part(prof, P1, 60, title="Caretaker, Part I", part=1)
    make_part(prof, P2, 48, title="Caretaker, Part II", part=2, tone=660)
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "passed", st.get("issues")
    joined = prof.root("out", P2) / "Voyager - S01E01-E02 - Caretaker - LD.mkv"
    assert joined.is_file()
    f = FFmpeg("ffmpeg", "ffprobe")
    assert f.count_packets(joined, "v:0") == 108 and f.count_packets(joined, "s:0") == 4
    info = f._probe_json(["-show_chapters", "-show_format"], joined, what="t")
    assert [c["tags"]["title"] for c in info["chapters"]] == ["Part I", "Part II"]
    assert float(info["chapters"][1]["start_time"]) == pytest.approx(60 / FPS, abs=0.01)
    assert info["format"]["tags"]["title"] == "Caretaker"
    streams = f.probe(joined).streams
    assert [s.raw["disposition"]["default"] for s in streams] == [1, 1, 0, 0, 0]    # Flex 2026-12-08: video lost it
    assert streams[3].raw["tags"]["title"] == "LD 2.0 compatibility" and streams[3].codec_name == "aac"
    assert streams[1].raw["tags"]["title"] == "LD 2.0"                     # the LD track stays first and default
    report = json.loads((prof.root("reports", P2) / "pair-join.json").read_text())
    assert report["status"] == "PASS" and {c["name"] for c in report["checks"]} >= {
        "stream layout", "video frames", "duration", "chapters", "subtitles", "picture timing", "sound timing",
        "full decode"}
    assert all(c["ok"] for c in report["checks"]), report["checks"]
    assert EpisodeWorkspace(prof, P2).store.load().artifact("pair_joined")["name"] == joined.name


def test_nothing_is_joined_before_part_one_is_approved(prof):
    make_part(prof, P1, 24, title="Caretaker, Part I", part=1, approved=False)
    make_part(prof, P2, 24, title="Caretaker, Part II", part=2)
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "blocked" and "S01E01's delivery is not approved yet" in st["issues"][0]


def test_parts_that_differ_are_not_joined_by_stream_copy(prof):
    make_part(prof, P1, 24, title="Caretaker, Part I", part=1, width=160)
    make_part(prof, P2, 24, title="Caretaker, Part II", part=2, width=176)
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "blocked" and "width: Part I 160, Part II 176" in st["issues"][0]
    assert not list(prof.root("out", P2).glob("*S01E01-E02*"))


def test_parts_whose_x265_option_text_differs_are_still_joined(prof):
    """Flex 2026-12-08, Caretaker: the parts' video headers hashed differently only because x265 writes its option
    text into the header; the parameter sets a decoder uses were the same, and the join was refused."""
    from fstk.stages.pairjoin import hexdump_bytes, hvcc_nal_units

    a = make_part(prof, P1, 24, title="Caretaker, Part I", part=1, x265="log-level=error:frame-threads=1")
    b = make_part(prof, P2, 24, title="Caretaker, Part II", part=2, x265="log-level=error:frame-threads=2")
    f = FFmpeg("ffmpeg", "ffprobe")
    heads = [hexdump_bytes(f._probe_json(["-select_streams", "v:0", "-show_streams", "-show_data"], p,
                                         what="t")["streams"][0]["extradata"]) for p in (a, b)]
    assert heads[0] != heads[1]                                            # the option text differs...
    sets = [[u for k, u in hvcc_nal_units(h) if k in (32, 33, 34)] for h in heads]
    assert sets[0] == sets[1]                                              # ...the parameter sets do not
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "passed", st.get("issues")


def test_parts_with_different_parameter_sets_are_refused(prof):
    make_part(prof, P1, 24, title="Caretaker, Part I", part=1)
    make_part(prof, P2, 24, title="Caretaker, Part II", part=2, x265="log-level=error:no-wpp=1")
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "blocked" and "PPS differs" in st["issues"][0], st.get("issues")


def test_parts_whose_aspect_ratios_differ_slightly_are_joined_and_it_is_reported(prof):
    """Flex 2026-12-08, Caretaker: "the video's SPS differs" - each part's measured pixel aspect ratio (3131:2410 and
    682:525, 0.02 % apart) is written into its SPS. The joined file shows both with Part I's."""
    make_part(prof, P1, 24, title="Caretaker, Part I", part=1, sar="3131/2410")
    make_part(prof, P2, 24, title="Caretaker, Part II", part=2, sar="682/525")
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "passed", st.get("issues")
    report = json.loads((prof.root("reports", P2) / "pair-join.json").read_text())
    assert "3131:2410 (Part I) and 682:525 (Part II)" in report["aspect"]
    assert not list((prof.root("reports", P2) / "pair-join").glob("*aspect-probe*"))     # the excerpts are gone


def test_parts_whose_aspect_ratios_differ_visibly_are_refused(prof):
    make_part(prof, P1, 24, title="Caretaker, Part I", part=1, sar="3131/2410")
    make_part(prof, P2, 24, title="Caretaker, Part II", part=2, sar="4/3")
    st = run(prof)["steps"]["pair-join"]
    assert st["status"] == "blocked" and "would look stretched" in st["issues"][0], st.get("issues")


def test_the_timing_check_catches_moved_or_repeated_pictures():
    """Flex 2026-12-08: the decode check's output complained about timestamps from Part II on; the joined file's own
    picture times are compared with the parts' instead, so a real timing fault is still caught."""
    from pathlib import Path

    from fstk.stages.pairjoin import PairJoin

    step = 1001 / 24000
    a = [round(n * step, 3) for n in range(10)]
    b = [round(n * step, 3) for n in range(10)]
    offset = 10 * step

    class FakeFF:
        def __init__(self, joined):
            self.files = {"a": a, "b": b, "j": joined}

        def _probe_json(self, args, path, what):
            return {"packets": [{"pts_time": str(t)} for t in self.files[Path(path).name]]}

    good = [*a, *(round(t + offset, 3) for t in b)]
    assert PairJoin._timing_check(FakeFF(good), [Path("a"), Path("b")], Path("j"), offset)["ok"]
    late = [*a, *(round(t + offset + 0.040, 3) for t in b)]                        # Part II 40 ms late
    assert not PairJoin._timing_check(FakeFF(late), [Path("a"), Path("b")], Path("j"), offset)["ok"]
    repeated = [*good[:12], good[11], *good[13:]]
    check = PairJoin._timing_check(FakeFF(repeated), [Path("a"), Path("b")], Path("j"), offset)
    assert not check["ok"] and "share or go back" in check["detail"]
