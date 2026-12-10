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

    def decode(self, rf, out_base, *, system, cancel=None, on_progress=None):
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
