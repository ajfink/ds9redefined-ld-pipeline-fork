"""sound-tracks + dvd-free-audio with analogue sound (owner, 2026-12-10): one kind of sound is the track; with digital
and analogue the person delivers one, or both as separate tracks. Real FFmpeg on synthetic sound."""
from __future__ import annotations

import json
import shutil
import wave
from pathlib import Path

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.hashing import sha256_file
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.qc.dvdfree import check_dvd_free, exact_audio_samples, target_samples
from fstk.stages.soundtracks import analogue_file, channel_layout, track_title
from fstk.tools.ffmpeg import FFmpeg
from fstk.tools.orc_project import build_single_project, bundled_template
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan

pytestmark = [pytest.mark.media, pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg")]
FILM = EpisodeId.film("Aliens", 1986)
FPS = 30000 / 1001
STACK_FRAMES, OUT_FRAMES = 600, 470


def _samples(equiv_frames: float, mono: bool = False) -> np.ndarray:
    n = round(equiv_frames / FPS * 44100)
    t = np.arange(n)
    left = (np.sin(t * 0.031) * 8000).astype(np.int16)
    right = left if mono else (np.sin(t * 0.047) * 6000).astype(np.int16)
    return np.stack([left, right], axis=1)


def write_pcm(path: Path, equiv_frames: float, mono: bool = False) -> None:
    path.write_bytes(_samples(equiv_frames, mono).tobytes())        # ld-decode's raw s16le stereo 44.1 kHz


def write_wav(path: Path, equiv_frames: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(44100)
        w.writeframes(_samples(equiv_frames).tobytes())


def setup(tmp_path, *, digital: bool, analogue: bool = True, mono: bool = False):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001},
                              "sources": {"downloads_root": str(tmp_path / "dl")}})
    folder = tmp_path / "dl" / "aliens"
    folder.mkdir(parents=True)
    (folder / "ALIENS_A.tbc").write_bytes(b"x" * 64)
    (folder / "ALIENS_A.tbc.json").write_text("{}")
    files = {"tbc": {"name": "ALIENS_A.tbc", "bytes": 64}, "json": {"name": "ALIENS_A.tbc.json", "bytes": 2}}
    if analogue:
        write_pcm(folder / "ALIENS_A.pcm", STACK_FRAMES - 0.3, mono=mono)
        files["analogue"] = {"name": "ALIENS_A.pcm", "bytes": (folder / "ALIENS_A.pcm").stat().st_size}
    stack = prof.root("stack", FILM)
    stack.mkdir(parents=True)
    (stack / "stack.orcprj").write_text(build_single_project(bundled_template(), "C1", folder / "ALIENS_A.tbc",
                                                             Path("/m/master.mkv"), "t"))
    m = Manifest.new(FILM, title="Aliens")
    m.set_sources({"downloads_override": str(folder), "captures": [{"label": "C1", "files": files}]})
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("mode.no_dvd_proceed_approved", True, by="op")
    m.set("stack.reference", "C1", by="t")
    m.set("stack.alignment_map", "1+0", by="t")
    m.set("stack.frames", STACK_FRAMES, by="t")
    m.set_artifact("stack_project", root="stack", name="stack.orcprj")
    if digital:
        audio = prof.root("audio", FILM)
        audio.mkdir(parents=True)
        write_wav(audio / "C1-efm.wav", STACK_FRAMES - 0.4)
        m.set_artifact("ld_native", root="audio", name="C1-efm.wav")
        m.set("audio.capture", "C1", by="t")
        m.set("audio.pad_frames", 0, by="t")
    ws = EpisodeWorkspace(prof, FILM)
    ws.store.create(m, by="t", reason="setup")
    return prof, ws


def run(prof, steps, job):
    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": job, "steps": steps}
    return Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()["steps"]


def sound(params=None):
    return {"id": "sound", "stage": "sound-tracks", "params": params or {}, "after": []}


AUDIO = {"id": "audio", "stage": "dvd-free-audio", "params": {}, "after": ["sound"]}


def _picture(ws):
    with ws.store.transaction(by="t", reason="trim") as m:
        m.set("video.frames", OUT_FRAMES, by="t")
        m.set("video.head_trim", 0, by="t")
        m.set("video.delta_s", 1.0, by="t")


def test_ld_decodes_analogue_file_is_found_beside_its_capture(tmp_path):
    (tmp_path / "a.tbc").write_bytes(b"x")
    assert analogue_file(tmp_path, "a.tbc") == ""
    (tmp_path / "a.efm.pcm").write_bytes(b"x")                 # older ld-decode's decoded digital sound
    assert analogue_file(tmp_path, "a.tbc") == ""
    (tmp_path / "a.pcm").write_bytes(b"x")
    assert analogue_file(tmp_path, "a.tbc") == "a.pcm"
    from fstk.workspace.local_source import inspect_local_source

    (tmp_path / "a.tbc.json").write_text("{}")
    cap = inspect_local_source(tmp_path)["captures"][0]
    assert cap["analogue_file"] == "a.pcm" and cap["efm_file"] == ""


def test_channel_layout_and_titles():
    st = _samples(30).astype(np.float32) / 32768
    assert channel_layout(st) == "stereo"
    assert channel_layout(np.stack([st[:, 0], st[:, 0]], axis=1)) == "mono"
    assert channel_layout(np.stack([st[:, 0], st[:, 0] * 0], axis=1)) == "left"
    assert channel_layout(st * 0) == "silent"
    assert track_title("analogue", "mono") == "LD analogue mono"
    assert track_title("digital", "left") == "LD digital (left channel only)"


def test_the_plan_has_the_sound_step_where_it_is_needed(tmp_path):
    prof, ws = setup(tmp_path, digital=False)
    m = ws.store.load()
    steps = {s["id"]: s for s in delivery_plan(m)["steps"]}
    assert steps["sound"]["after"] == ["stack-render"]
    assert steps["cadence"]["after"] == ["stack-render", "sound"]       # it sets where picture and sound start
    assert steps["ld-audio"]["after"] == ["video-trim", "sound"]
    trek = Manifest.new(EpisodeId.parse("DS9:S04E03"), title="t")
    trek.set("mode.dvd_reference_available", False, by="op")
    trek.set("stack.frames", 83000, by="t")
    assert "sound" not in {s["id"] for s in delivery_plan(trek)["steps"]}   # Star Trek, digital only: unchanged


def test_analogue_only_is_the_track_and_sets_where_picture_and_sound_start(tmp_path):
    prof, ws = setup(tmp_path, digital=False)
    st = run(prof, [sound()], "s1")
    assert st["sound"]["status"] == "passed", st["sound"].get("issues")
    m = ws.store.load()
    rec = m.get("audio.sound_tracks")
    assert (rec["choice"], rec["main"], rec["extra"], rec["titles"]) == ("analogue", "analogue", "",
                                                                         {"ld": "LD analogue stereo"})
    assert (m.get("audio.capture"), m.get("audio.pad_frames")) == ("C1", 0)
    wav = prof.root("audio", FILM) / m.artifact("ld_analogue_native")["name"]
    with wave.open(str(wav)) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (44100, 2, 2)
    _picture(ws)
    st = run(prof, [sound(), AUDIO], "s2")
    assert st["audio"]["status"] == "passed", st["audio"].get("issues")
    m = ws.store.load()
    assert m.get("deliverable.mux_tracks") == ["ld"]
    report = json.loads((prof.root("reports", FILM) / m.artifact("audio_timing_report")["name"]).read_text())
    assert report["source_kind"] == "analogue" and report["extra_tracks"] == []


def test_mono_analogue_sound_is_titled_mono(tmp_path):
    prof, ws = setup(tmp_path, digital=False, mono=True)
    assert run(prof, [sound()], "m1")["sound"]["status"] == "passed"
    assert ws.store.load().get("audio.sound_tracks")["titles"] == {"ld": "LD analogue mono"}


def test_both_sounds_wait_for_the_choice_then_both_become_separate_tracks(tmp_path):
    prof, ws = setup(tmp_path, digital=True)
    st = run(prof, [sound()], "b1")
    assert st["sound"]["status"] == "blocked" and "choose the sound" in st["sound"]["issues"][0]
    st = run(prof, [sound({"choice": "all", "chosen_utc": "2026-12-10T12:00:00+00:00"})], "b2")
    assert st["sound"]["status"] == "passed", st["sound"].get("issues")
    m = ws.store.load()
    rec = m.get("audio.sound_tracks")
    assert (rec["main"], rec["extra"]) == ("digital", "analogue")
    assert rec["titles"] == {"ld": "LD digital stereo", "ld2": "LD analogue stereo"}
    _picture(ws)
    st = run(prof, [sound({"choice": "all", "chosen_utc": "2026-12-10T12:00:00+00:00"}), AUDIO], "b3")
    assert st["audio"]["status"] == "passed", st["audio"].get("issues")
    m = ws.store.load()
    assert m.get("deliverable.mux_tracks") == ["ld", "ld2"]
    ff = FFmpeg("ffmpeg", "ffprobe")
    paths = {k: prof.root(m.artifact(k)["root"], FILM) / m.artifact(k)["name"]
             for k in ("ld_native", "ld_corrected", "ld_synced", "ld2_synced", "audio_timing_report")}
    for key in ("ld_synced", "ld2_synced"):
        assert exact_audio_samples(ff.probe(paths[key]).only("audio").raw) == target_samples(OUT_FRAMES)
    report = json.loads(paths["audio_timing_report"].read_text())
    assert report["source_kind"] == "digital" and report["extra_tracks"][0]["kind"] == "analogue"
    keys = ("mode.dvd_reference_available", "mode.no_dvd_proceed_approved", "deliverable.tracks",
            "audio.dvd_free_approved", "audio.rate_method", "audio.origin_verified_by_duration",
            "audio.duration_candidate_rate_hz", "audio.endpoint_tolerance_frames", "video.frames", "video.delta_s",
            "audio.pad_frames", "audio.skip_s", "audio.sound_tracks")
    stream = ff.probe(paths["ld_synced"]).only("audio").raw
    assert check_dvd_free({k: m.get(k) for k in keys}, report, native_sha256=sha256_file(paths["ld_native"]),
                          corrected_sha256=sha256_file(paths["ld_corrected"]),
                          synced_sha256=sha256_file(paths["ld_synced"]), synced_stream=stream,
                          delivered_stream=stream) == []


def test_a_second_ld_sound_is_a_non_default_track_after_the_main_one():
    from fstk.config.output import LD_TITLE, OutputSettings, audio_tracks, default_group

    settings = OutputSettings(video=default_group("video"), audio=default_group("audio"))
    tracks = audio_tracks(settings, has_51=False, second_ld=True,
                          titles={"ld": "LD digital stereo", "ld2": "LD analogue mono"})
    assert [(t.role, t.title, t.default) for t in tracks[:2]] == [("ld", "LD digital stereo", True),
                                                                   ("ld2", "LD analogue mono", False)]
    assert audio_tracks(settings, has_51=False)[0].title == LD_TITLE
