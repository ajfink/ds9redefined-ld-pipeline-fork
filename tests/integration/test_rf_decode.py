"""Raw RF captures decoded inside fstk (ADR 0019, CP183): ld-decode installed by fstk when needed, NTSC or PAL asked
when the names do not say, each capture decoded once into the project's own folder, the RF files deleted only when
the person says so."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import FstkError
from fstk.core.identity import EpisodeId
from fstk.install import lddecode as inst
from fstk.stages.rfdecode import RF_SUFFIXES, TBC_FRAME_BYTES, decoded, system_from_names
from fstk.ui.services import Services
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import intake_plan
from fstk.workspace.episodes import NeedsName, ProjectName, create_from_local, folder_identity, rf_folder

FILM = EpisodeId.film("Volcanoes", 1986)
NAME = ProjectName.film("Volcanoes", 1986)


def test_the_installer_makes_its_own_environment_with_the_pinned_decoder(tmp_path):
    cmds = inst.install_commands(tmp_path / "v", "linux", python="/py")
    assert cmds[0] == ["/py", "-m", "venv", str(tmp_path / "v")]
    assert cmds[-1][-1] == f"vhs-decode=={inst.VERSION}" and cmds[-1][0] == str(tmp_path / "v" / "bin" / "python")
    ran = []

    def run(cmd):
        ran.append(cmd)
        if cmd[1:3] == ["-m", "venv"]:
            exe = inst.executable(Path(cmd[3]), "linux")
            exe.parent.mkdir(parents=True)
            exe.write_text("")
        return 0

    exe = inst.install(tmp_path / "tools", "linux", run)
    assert exe == tmp_path / "tools" / "ld-decode-venv" / "bin" / "ld-decode"
    assert [c[1:3] for c in ran[:3]] == [["--help"], ["-m", "venv"], ["-m", "pip"]] or ran[0][1:3] == ["-m", "venv"]

    def failing(cmd):
        return 1

    with pytest.raises(RuntimeError, match="installing ld-decode failed"):
        inst.install(tmp_path / "other", "linux", failing)


def test_the_names_may_say_the_system():
    assert system_from_names(["Volcanoes_DD86-DS1_Side1_20191227_CAV_PAL_00001-54000.ldf"]) == "PAL"
    assert system_from_names(["LightYearsAhead-copy2_nib-2021-04-24.ldf"]) is None
    assert system_from_names(["a_NTSC.lds", "b_PAL.lds"]) is None
    assert ".ldf" in RF_SUFFIXES and ".lds" in RF_SUFFIXES


@pytest.fixture
def env(tmp_path):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    rf = tmp_path / "rf"
    rf.mkdir()
    (rf / "Volcanoes_DD86-DS1_Side1_CAV_PAL.ldf").write_bytes(b"R" * 4000)
    (rf / "notes.txt").write_text("x")
    return prof, rf


def test_a_folder_of_rf_captures_becomes_a_project_that_decodes_first(env):
    prof, rf = env
    assert rf_folder(rf) and folder_identity(rf) is None
    with pytest.raises(NeedsName):
        create_from_local(prof, rf, actor="op")
    m = create_from_local(prof, rf, actor="op", name=NAME).load()
    src = m.doc["sources"]
    assert src["rf_folder"] == str(rf) and src["downloads_override"] == str(prof.root("work", FILM) / "decoded")
    assert src["rf"]["system_from_names"] == "PAL" and src["identity"]["kind"] == "film"
    plan = intake_plan(FILM, download=False, rf_decode=True)
    steps = {s["id"]: s for s in plan["steps"]}
    assert steps["rf-decode"]["after"] == [] and steps["inventory"]["after"] == ["rf-decode"]
    path = Services(prof).write_intake_plan(FILM)
    assert json.loads(path.read_text())["steps"][0]["stage"] == "rf-decode"


class FakeLd:
    """Writes what ld-decode writes: the TBC, its JSON (saying the system), the analogue sound and the EFM."""

    def __init__(self, frames=10, says=None):
        self.frames, self.says, self.calls, self.exe = frames, says, [], "/x/ld-decode"

    def decode(self, rf, out_base, *, system, cancel=None, on_progress=None, ac3_tools=None):
        self.calls.append((rf.name, system))
        Path(str(out_base) + ".tbc").write_bytes(b"\0" * TBC_FRAME_BYTES[system] * self.frames)
        Path(str(out_base) + ".tbc.json").write_text(json.dumps({"fields": [], "videoParameters": {
            "system": self.says or system}}))
        Path(str(out_base) + ".pcm").write_bytes(b"\0" * 400)
        Path(str(out_base) + ".efm").write_bytes(b"\1" * 400)
        if on_progress:
            on_progress(self.frames, self.frames)

        class R:
            def describe(self):
                return "ok"
        return R()


def _decode(prof, ld, job):
    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": job,
            "steps": [{"id": "rf", "stage": "rf-decode", "params": {}, "after": []}]}
    return Engine(prof, plan, actor="op", tool_overrides={"lddecode": ld}).run()["steps"]["rf"]


def test_each_capture_is_decoded_once_as_the_names_say(env):
    prof, rf = env
    store = create_from_local(prof, rf, actor="op", name=NAME)
    ld = FakeLd()
    st = _decode(prof, ld, "d1")
    assert st["status"] == "passed", st.get("issues")
    assert ld.calls == [("Volcanoes_DD86-DS1_Side1_CAV_PAL.ldf", "PAL")]
    out = prof.root("work", FILM) / "decoded"
    assert (out / "Volcanoes_DD86-DS1_Side1_CAV_PAL.tbc").is_file()
    assert (out / "Volcanoes_DD86-DS1_Side1_CAV_PAL.pcm").is_file()
    m = store.load()
    assert m.get("mode.rf_system") == "PAL" and decoded(m)
    st = _decode(prof, ld, "d2")
    assert st["status"] == "passed" and len(ld.calls) == 1            # kept, not decoded again


def test_it_asks_ntsc_or_pal_when_the_names_do_not_say(env, tmp_path):
    prof, rf = env
    (rf / "Volcanoes_DD86-DS1_Side1_CAV_PAL.ldf").rename(rf / "side1.lds")
    create_from_local(prof, rf, actor="op", name=NAME)
    st = _decode(prof, FakeLd(), "d1")
    assert st["status"] == "blocked" and "NTSC or PAL" in st["issues"][0]
    Services(prof).set_rf_system(FILM, "NTSC", actor="op")
    ld = FakeLd()
    assert _decode(prof, ld, "d2")["status"] == "passed" and ld.calls == [("side1.lds", "NTSC")]


def test_a_json_that_says_another_system_is_refused(env):
    prof, rf = env
    create_from_local(prof, rf, actor="op", name=NAME)
    st = _decode(prof, FakeLd(says="NTSC"), "d1")
    assert st["status"] == "failed" and "its JSON says NTSC" in str(st.get("issues") or st.get("error"))


def test_the_rf_files_are_deleted_only_when_decoded_and_asked(env):
    prof, rf = env
    create_from_local(prof, rf, actor="op", name=NAME)
    svc = Services(prof)
    with pytest.raises(FstkError, match="not all decoded"):
        svc.delete_rf_captures(FILM, actor="op")
    view = svc.rf_view(FILM)
    assert view["rf"] and not view["decoded"] and view["named"] == "PAL" and view["bytes"] == 4000
    _decode(prof, FakeLd(), "d1")
    assert svc.rf_view(FILM)["decoded"]
    names, freed = svc.delete_rf_captures(FILM, actor="op")
    assert names == ["Volcanoes_DD86-DS1_Side1_CAV_PAL.ldf"] and freed == 4000
    assert not (rf / names[0]).exists() and (rf / "notes.txt").exists()
    svc.keep_rf_captures(FILM, actor="op")
    assert svc.rf_view(FILM)["kept"]


def test_the_adapter_passes_the_system_and_reads_the_progress(tmp_path):
    from fstk.tools.lddecode import LdDecode

    fake = tmp_path / "ld-decode"
    fake.write_text(f"#!{sys.executable}\nimport sys\nprint(' '.join(sys.argv[1:]))\n"
                    "sys.stderr.write('Frame 5/100: File Frame 9: CAV\\rFrame 50/100: File Frame 60: CAV\\n')\n")
    fake.chmod(0o755)
    seen = []
    res = LdDecode(fake).decode(tmp_path / "a.ldf", tmp_path / "a", system="PAL", threads=2,
                                on_progress=lambda f, t: seen.append((f, t)))
    assert res.returncode == 0 and seen == [(5, 100), (50, 100)]
    assert "--PAL -t 2" in " ".join(res.tail)


def test_efm_steps_pass_saying_there_is_no_digital_sound_for_a_disc_without_efm(env):
    from fstk.manifest.model import Manifest

    prof, _ = env
    m = Manifest.new(FILM, title="Volcanoes")
    m.set_sources({"captures": [{"label": "C1", "files": {"tbc": {"name": "a.tbc"}}}]})
    EpisodeWorkspace(prof, FILM).store.create(m, by="t", reason="setup")
    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": "e",
            "steps": [{"id": "efm-decode", "stage": "efm-decode", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op").run()["steps"]["efm-decode"]
    assert st["status"] == "passed", st.get("issues")
    assert EpisodeWorkspace(prof, FILM).store.load().get("audio.efm_provenance") == {}


# ------------------------------------------------------------------------------ Dolby Digital (AC-3) RF (CP184)
class Ac3Ld(FakeLd):
    def __init__(self):
        super().__init__()
        self.tools = None

    def decode(self, rf, out_base, *, system, cancel=None, on_progress=None, ac3_tools=None):
        self.tools = ac3_tools
        res = super().decode(rf, out_base, system=system, cancel=cancel, on_progress=on_progress)
        if ac3_tools:
            Path(str(out_base) + ".ac3").write_bytes(b"\x0b\x77" * 100)
        return res


def test_ac3_needs_its_tools_then_decodes_with_them(env, tmp_path):
    prof, rf = env
    (rf / "Volcanoes_DD86-DS1_Side1_CAV_PAL.ldf").rename(rf / "film_NTSC.ldf")
    create_from_local(prof, rf, actor="op", name=NAME)
    svc = Services(prof)
    svc.set_rf_ac3(FILM, True, actor="op")
    monkey_path = tmp_path / "nothing"
    monkey_path.mkdir()
    import os

    old = os.environ.get("PATH", "")
    os.environ["PATH"] = str(monkey_path)
    try:
        st = _decode(prof, Ac3Ld(), "a1")
    finally:
        os.environ["PATH"] = old
    assert st["status"] == "blocked" and "Dolby Digital (AC-3) needs" in st["issues"][0]
    tools = tmp_path / "ac3tools"
    tools.mkdir()
    for n in ("sox", "ld-ac3-demodulate", "ld-ac3-decode"):
        (tools / n).write_text("")
        (tools / n).chmod(0o755)
    prof.tools.update(sox=str(tools / "sox"), ldac3demodulate=str(tools / "ld-ac3-demodulate"),
                      ldac3decode=str(tools / "ld-ac3-decode"))
    ld = Ac3Ld()
    st = _decode(prof, ld, "a2")
    assert st["status"] == "passed", st.get("issues")
    assert [p.name for p in ld.tools] == ["sox", "ld-ac3-demodulate", "ld-ac3-decode"]
    m = EpisodeWorkspace(prof, FILM).store.load()
    assert decoded(m) and (prof.root("work", FILM) / "decoded" / "film_NTSC.ac3").is_file()


def test_ac3_is_ntsc_only(env):
    prof, rf = env
    create_from_local(prof, rf, actor="op", name=NAME)
    svc = Services(prof)
    svc.set_rf_system(FILM, "PAL", actor="op")
    with pytest.raises(FstkError, match="NTSC discs only"):
        svc.set_rf_ac3(FILM, True, actor="op")
    from fstk.core.errors import ToolError
    from fstk.tools.lddecode import LdDecode

    with pytest.raises(ToolError, match="NTSC"):
        LdDecode("/x").decode(Path("a.ldf"), Path("a"), system="PAL", ac3_tools=[Path("/t/sox")])


def test_the_plan_adds_the_ac3_track_when_asked():
    from fstk.manifest.model import Manifest
    from fstk.workflow.plans import delivery_plan

    m = Manifest.new(FILM, title="Volcanoes")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", 9000, by="t")
    assert "ac3" not in {s["id"] for s in delivery_plan(m)["steps"]}
    m.set("mode.rf_ac3", True, by="op")
    steps = {s["id"]: s for s in delivery_plan(m)["steps"]}
    assert steps["ac3"]["after"] == ["ld-audio"] and steps["audio-quality"]["after"] == ["ac3"]


def _ac3_env(tmp_path, channels: int):
    import shutil
    import subprocess

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg")
    from fstk.manifest.model import Manifest

    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    folder = tmp_path / "dec"
    folder.mkdir()
    (folder / "film.tbc").write_bytes(b"x")
    (folder / "film.tbc.json").write_text("{}")
    layout = "5.1" if channels == 6 else "stereo"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000",
                    "-af", f"aformat=channel_layouts={layout}", "-t", "3", "-c:a", "ac3", "-b:a", "384k",
                    "-f", "ac3", str(folder / "film.ac3")], check=True)
    m = Manifest.new(FILM, title="Volcanoes")
    m.set_sources({"downloads_override": str(folder), "captures": [
        {"label": "C1", "files": {"tbc": {"name": "film.tbc"}, "json": {"name": "film.tbc.json"}}}]})
    for k, v in (("audio.capture", "C1"), ("audio.skip_s", 0.5), ("video.frames", 48),
                 ("deliverable.mux_tracks", ["ld"]), ("mode.rf_ac3", True)):
        m.set(k, v, by="t")
    ws = EpisodeWorkspace(prof, FILM)
    ws.store.create(m, by="t", reason="setup")
    from fstk.tools.ffmpeg import FFmpeg

    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": "x",
            "steps": [{"id": "ac3", "stage": "ac3-sound", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"ffmpeg": FFmpeg("ffmpeg", "ffprobe")}).run()["steps"]["ac3"]
    return prof, ws, st


@pytest.mark.media
def test_a_51_ac3_becomes_the_51_track_cut_to_the_picture(tmp_path):
    import subprocess

    prof, ws, st = _ac3_env(tmp_path, 6)
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert m.get("deliverable.mux_tracks") == ["ld", "51"] and m.get("audio.ac3")["delivered"]
    out = prof.root("audio", FILM) / m.artifact("retimed_51")["name"]
    info = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(out)],
                                     capture_output=True, text=True, check=True).stdout)["streams"][0]
    assert info["channels"] == 6 and info["sample_rate"] == "48000"
    assert int(info["duration_ts"]) == round(48 * 1001 * 48000 / 24000)


@pytest.mark.media
def test_a_stereo_ac3_adds_no_51_track(tmp_path):
    _, ws, st = _ac3_env(tmp_path, 2)
    assert st["status"] == "passed"
    m = ws.store.load()
    assert m.get("deliverable.mux_tracks") == ["ld"] and m.get("audio.ac3")["delivered"] is False
