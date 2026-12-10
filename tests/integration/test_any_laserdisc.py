"""Projects for any LaserDisc (ADR 0015): a folder whose names do not say what is on it is named by the person,
as a film or an episode of a series of their own; never taken for DS9."""
from __future__ import annotations

import argparse
import json

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import FstkError
from fstk.core.identity import EpisodeId
from fstk.stages.intake import folder_disagrees
from fstk.stages.remux import final_stem, is_final_output
from fstk.workflow.engine import Engine
from fstk.workflow.plans import intake_plan
from fstk.workspace.episodes import (
    NeedsName,
    ProjectName,
    create_from_local,
    existing_for_local,
    folder_identity,
)


@pytest.fixture
def profile(tmp_path):
    (tmp_path / "dl").mkdir()
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "sources": {"downloads_root": str(tmp_path / "dl")},
                              "limits": {"min_free_gb": 0.001}})


def _folder(tmp_path, name="Aliens 1986 side A", stems=("aliens-c1", "aliens-c2")):
    folder = tmp_path / name
    folder.mkdir(parents=True)
    for stem in stems:
        (folder / f"{stem}.tbc").write_bytes(b"t" * 100)
        (folder / f"{stem}.tbc.json").write_text("{}")
    return folder


def test_a_folder_that_names_nothing_is_never_taken_for_ds9(profile, tmp_path):
    folder = _folder(tmp_path)
    assert folder_identity(folder) is None
    assert existing_for_local(profile, folder) is None
    with pytest.raises(NeedsName, match="name it"):
        create_from_local(profile, folder, actor="op")
    assert not (profile.data_root / "episodes" / "DS9").exists()


def test_a_film_is_added_inventoried_and_named_from_what_the_person_said(profile, tmp_path):
    folder = _folder(tmp_path)
    name = ProjectName.film("Aliens", 1986)
    store = create_from_local(profile, folder, actor="op", name=name)
    m = store.load()
    assert str(m.episode) == "FILM:ALIENS-1986" and m.title == "Aliens"
    assert m.doc["sources"]["identity"] == {"kind": "film", "title": "Aliens", "year": 1986}
    assert m.doc["sources"]["title_source"] == "named when added"
    assert existing_for_local(profile, folder, name) == m.episode
    plan = intake_plan(m.episode, download=False, job="film", include_stack_reference=False)
    state = Engine(profile, plan, actor="op").run()
    assert state["steps"]["inventory"]["status"] == "passed", state
    assert store.load().capture_labels == ["c1", "c2"]
    assert final_stem(m.episode, m.title, m.doc["sources"]["identity"]) == "Aliens (1986) - LD"


def test_a_series_of_the_persons_own_is_named_in_its_files(profile, tmp_path):
    folder = _folder(tmp_path, "tp disc 3", ("tp3-a", "tp3-b"))
    name = ProjectName.series_episode("TP", 1, 3, title="Zen, or the Skill to Catch a Killer", series_name="Twin Peaks")
    m = create_from_local(profile, folder, actor="op", name=name).load()
    assert str(m.episode) == "TP:S01E03"
    assert m.doc["sources"]["identity"] == {"kind": "series", "series_name": "Twin Peaks",
                                            "title": "Zen, or the Skill to Catch a Killer"}
    assert final_stem(m.episode, m.title, m.doc["sources"]["identity"]) == \
        "Twin Peaks - S01E03 - Zen, or the Skill to Catch a Killer - LD"
    state = Engine(profile, intake_plan(m.episode, download=False, job="tp", include_stack_reference=False),
                   actor="op").run()
    assert state["steps"]["inventory"]["status"] == "passed", state


def test_a_name_that_contradicts_the_folders_names_is_refused(profile, tmp_path):
    folder = _folder(tmp_path, "voy", ("VOY-S01E03-Parallax-L1", "VOY-S01E03-Parallax-P1"))
    assert folder_identity(folder).episode == EpisodeId.parse("VOY:S01E03")
    with pytest.raises(FstkError, match="say VOY:S01E03"):
        create_from_local(profile, folder, actor="op", name=ProjectName.film("Parallax"))
    m = create_from_local(profile, folder, actor="op").load()          # Trek route unchanged
    assert str(m.episode) == "VOY:S01E03" and m.title == "Parallax" and "identity" not in m.doc["sources"]


def test_the_inventory_checks_only_what_the_names_say():
    film, tp = EpisodeId.parse("FILM:ALIENS-1986"), EpisodeId.parse("TP:S01E03")
    assert folder_disagrees({"series": None, "episode": None, "episode_codes": []}, film) is None
    assert folder_disagrees({"series": None, "episode": None, "episode_codes": ["S01E01"]}, film) is None
    assert "series DS9" in folder_disagrees({"series": "DS9", "episode": None, "episode_codes": []}, film)
    assert folder_disagrees({"series": None, "episode": "S01E03", "episode_codes": ["S01E03"]}, tp) is None
    assert "S01E04" in folder_disagrees({"series": None, "episode": "S01E04", "episode_codes": ["S01E04"]}, tp)
    assert "several" in folder_disagrees({"series": None, "episode": None, "episode_codes": ["S01E03", "S01E04"]},
                                         tp)


def test_delivered_names_and_their_revisions():
    film = EpisodeId.film("Aliens", 1986)
    assert final_stem(film, "Aliens: Special Edition", {"year": 1986}) == "Aliens - Special Edition (1986) - LD"
    assert final_stem(film, "", {}) == "ALIENS-1986 - LD"
    stem = "Aliens (1986) - LD"
    assert is_final_output(f"{stem}.mkv", film.code, stem) and is_final_output(f"{stem}-r2.mkv", film.code, stem)
    assert not is_final_output("Aliens (1986) - LD trailer.mkv", film.code, stem)
    ds9 = EpisodeId.parse("DS9:S02E08")
    assert final_stem(ds9, "Necessary Evil") == "Deep Space 9 - S02E08 - Necessary Evil - LD"
    assert final_stem(EpisodeId.parse("XYZ:S01E01"), "Pilot") == "XYZ - S01E01 - Pilot - LD"


def test_the_command_line_names_a_folder(profile, tmp_path, capsys):
    from fstk.cli.main import _project_name

    def ns(**kw):
        base = dict(film=None, year=None, series=None, series_name=None, season=None, number=None, title=None)
        return argparse.Namespace(**{**base, **kw})

    assert _project_name(ns()) is None
    assert _project_name(ns(film="Aliens", year=1986)).episode == EpisodeId.parse("FILM:ALIENS-1986")
    assert str(_project_name(ns(series="tp", season=2, number=7, series_name="Twin Peaks")).episode) == "TP:S02E07"
    for bad in (ns(film="A", series="TP"), ns(series="TP"), ns(film="A", season=1), ns(year=1986),
                ns(series="FILM", season=1, number=1)):
        with pytest.raises(FstkError):
            _project_name(bad)


def test_the_naming_window_suggests_and_previews():
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from fstk.ui.namedialog import NameDialog, guess_from_folder

    assert guess_from_folder("Aliens (1986) side A") == ("Aliens", 1986)
    assert guess_from_folder("tp_disc_3") == ("tp", None)
    d = NameDialog("Aliens (1986) side A", series={"TP": "Twin Peaks"})
    assert "FILM:ALIENS-1986" in d.preview.text() and "Aliens (1986) - LD.mkv" in d.preview.text()
    d.series_btn.setChecked(True)
    d.series_name.setCurrentText("Twin Peaks")
    assert d.series_code.text() == "TP"                     # a series already named here keeps its code
    d.series_name.setCurrentText("Columbo")
    assert d.series_code.text() == "COLUMBO"
    d.series_code.setText("TP")
    d._code_typed("TP")
    assert "already 'Twin Peaks'" in d.preview.text()
    d.series_code.setText("COL")
    d._code_typed("COL")
    d.season.setValue(2)
    d.number.setValue(1)
    d.accept()
    assert str(d.name.episode) == "COL:S02E01" and d.name.series_name == "Columbo"
    assert json.dumps(d.name.sources_identity())


def test_capture_labels_come_from_any_file_names(tmp_path):
    """Deliberate change (owner 2026-12-10): names without a unique "-L1"-style ending are numbered C1, C2, … instead
    of being refused ("ALIENS_A.tbc" was "cannot derive a safe capture label")."""
    from fstk.workspace.local_source import capture_labels, inspect_local_source

    assert capture_labels(["DS9-S01E20-X-L1", "DS9-S01E20-X-P1"]) == {"DS9-S01E20-X-L1": "L1", "DS9-S01E20-X-P1": "P1"}
    assert capture_labels(["ALIENS_B", "ALIENS_A"]) == {"ALIENS_A": "C1", "ALIENS_B": "C2"}
    assert capture_labels(["a-final", "b-final"]) == {"a-final": "C1", "b-final": "C2"}
    assert capture_labels(["Movie-L1", "movie2"]) == {"Movie-L1": "C1", "movie2": "C2"}
    scan = inspect_local_source(_folder(tmp_path, "aliens", ("ALIENS_A", "ALIENS_B")))
    assert [c["label"] for c in scan["captures"]] == ["C1", "C2"]
    assert [c["tbc_file"] for c in scan["captures"]] == ["ALIENS_A.tbc", "ALIENS_B.tbc"]


def test_the_naming_window_names_one_side_of_a_film_on_several_sides():
    """ADR 0017: a film on several sides is one project per side, "FILM:<CODE>-SIDE-<n>", delivered as
    "<Title> (<Year>) - Side <n> - LD.mkv"; "side B" in the folder name suggests side 2."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from fstk.ui.namedialog import NameDialog, guess_side

    assert (guess_side("Aliens side B"), guess_side("aliens_side_3"), guess_side("Aliens")) == (2, 3, None)
    d = NameDialog("Aliens (1986) side B")
    assert d.film_sides.value() == 2 and d.film_side.value() == 2
    assert "FILM:ALIENS-1986-SIDE-2" in d.preview.text() and "Aliens (1986) - Side 2 - LD.mkv" in d.preview.text()
    d.film_sides.setValue(3)
    d.film_side.setValue(1)
    d.accept()
    ident = d.name.sources_identity()
    assert str(d.name.episode) == "FILM:ALIENS-1986-SIDE-1"
    assert ident == {"kind": "film", "title": "Aliens", "year": 1986, "side": 1, "sides": 3,
                     "programme": "FILM:ALIENS-1986"}


def test_the_naming_window_takes_several_episodes_on_one_side():
    """ADR 0018: a series side with several episodes is one project named for its first episode, delivered as
    "<Series> - S02E01-E03 - LD.mkv" and then one file per episode."""
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from fstk.ui.namedialog import NameDialog

    d = NameDialog("columbo disc 2")
    d.series_btn.setChecked(True)
    d.series_name.setCurrentText("Columbo")
    d.season.setValue(2)
    d.episodes.setValue(3)
    assert "Columbo - S02E01-E03 - LD.mkv" in d.preview.text() and not d.ep_title.isEnabled()
    d.accept()
    assert d.name.sources_identity()["episodes"] == 3 and str(d.name.episode) == "COLUMBO:S02E01"
