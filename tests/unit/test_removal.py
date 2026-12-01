from __future__ import annotations

import json
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import FstkError
from fstk.core.identity import EpisodeId
from fstk.manifest.v38 import import_v38
from fstk.ui.services import Services
from fstk.workflow.engine import EpisodeWorkspace

FIX = Path(__file__).parents[1] / "fixtures" / "v38" / "manifests" / "S01E20.json"
EP = EpisodeId.parse("DS9:S01E20")


def build(tmp_path, *, override_downloads: str | None = None, roots=None):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "data"),
                              "media_root": str(tmp_path / "media"), "roots": roots or {},
                              "sources": {"downloads_root": str(tmp_path / "dl")},
                              "limits": {"min_free_gb": 0.001}})
    m = import_v38(json.loads(FIX.read_text()))
    if override_downloads:
        m.doc["sources"]["downloads_override"] = override_downloads
    EpisodeWorkspace(prof, EP).store.create(m, by="t", reason="fixture")
    media = prof.episode_media_dir(EP)
    (media / "out").mkdir(parents=True)
    (media / "out" / "final.mkv").write_bytes(b"x" * 1000)
    dl = prof.downloads_dir(EP)
    dl.mkdir(parents=True)
    (dl / "a.tbc").write_bytes(b"y" * 500)
    return prof, Services(prof), media, dl


def test_project_only_keeps_every_file(tmp_path):
    prof, svc, media, dl = build(tmp_path)
    svc.remove_episode("DS9:S01E20", "project")
    assert not prof.episode_state_dir(EP).exists() and svc.episodes() == []
    assert (media / "out" / "final.mkv").exists() and (dl / "a.tbc").exists()


def test_files_scope_deletes_working_media_but_not_the_download(tmp_path):
    prof, svc, media, dl = build(tmp_path)
    plan = svc.removal_plan("DS9:S01E20")
    assert plan.total_bytes("files") >= 1000 and plan.total_bytes("all") >= plan.total_bytes("files") + 500
    svc.remove_episode("DS9:S01E20", "files")
    assert not media.exists() and not prof.episode_state_dir(EP).exists()
    assert (dl / "a.tbc").exists()


def test_everything_deletes_the_downloaded_episode(tmp_path):
    prof, svc, media, dl = build(tmp_path)
    svc.remove_episode("DS9:S01E20", "all")
    assert not media.exists() and not dl.exists() and (tmp_path / "dl").exists()


def test_captures_from_a_chosen_folder_can_be_deleted_with_their_own_checks(tmp_path):
    mine = tmp_path / "X" / "DS9-S01E20-LaserDisc-Copies"
    mine.mkdir(parents=True)
    (mine / "a.tbc").write_bytes(b"orig")
    prof, svc, media, dl = build(tmp_path, override_downloads=str(mine))
    plan = svc.removal_plan("DS9:S01E20")
    assert [i.path for i in plan.captures] == [mine] and plan.captures[0].chosen and "did NOT download" in plan.captures_note
    svc.remove_episode("DS9:S01E20", {"captures"})
    assert not mine.exists() and dl.exists() and media.exists()          # only the chosen folder went


@pytest.mark.parametrize("which", ["data", "root", "dl"])
def test_a_chosen_folder_that_holds_fstks_own_data_is_refused(tmp_path, which):
    target = {"data": tmp_path / "data", "root": tmp_path, "dl": tmp_path / "dl"}[which]
    prof, svc, media, dl = build(tmp_path, override_downloads=str(target))
    plan = svc.removal_plan("DS9:S01E20")
    assert plan.captures == [] and "will not delete" in plan.captures_note
    assert svc.remove_episode("DS9:S01E20", {"captures"}) == []
    assert target.exists() and media.exists() and dl.exists()


def test_output_folder_override_is_included_and_safety_check_refuses_strays(tmp_path):
    prof, svc, media, dl = build(tmp_path, roots={"out": str(tmp_path / "deliveries")})
    out = prof.root("out", EP)
    out.mkdir(parents=True)
    (out / "final.mkv").write_bytes(b"z")
    svc.remove_episode("DS9:S01E20", "files")
    assert not out.exists() and (tmp_path / "deliveries").exists()      # only the episode's own folder goes


def test_safety_check_refuses_a_path_outside_its_base_and_deletes_nothing(tmp_path, monkeypatch):
    from fstk.workspace import removal

    prof, svc, media, dl = build(tmp_path)
    stray = tmp_path / "precious"
    stray.mkdir()
    real = removal.plan_removal

    def tampered(profile, episode, manifest=None):
        plan = real(profile, episode, manifest)
        plan.files.append(removal.Item("stray", stray, 0))
        return plan

    monkeypatch.setattr(removal, "plan_removal", tampered)
    with pytest.raises(FstkError, match="refusing"):
        svc.remove_episode("DS9:S01E20", "files")
    assert stray.exists() and media.exists() and svc.episodes() == [EP]


@pytest.mark.gui
def test_remove_dialog_flow(tmp_path, qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from fstk.ui.app import MainWindow
    from fstk.ui.remove import RemoveDialog

    prof, svc, media, dl = build(tmp_path)
    w = MainWindow(svc, actor="op")
    qtbot.addWidget(w)
    assert w.remove_button.text() == "Remove episode…"
    dlg = RemoveDialog(svc, "DS9:S01E20")
    qtbot.addWidget(dlg)
    assert dlg.parts == frozenset() and not dlg.remove_button.isEnabled()     # nothing ticked at first
    assert str(prof.episode_state_dir(EP)) in dlg.notes["project"].text()          # where, and how big
    assert str(media) in dlg.notes["files"].text() and str(dl) in dlg.notes["captures"].text()
    dlg.boxes["project"].setChecked(True)
    assert dlg.boxes["entry"].isChecked() and not dlg.boxes["entry"].isEnabled()  # the entry goes with the project
    dlg.boxes["files"].setChecked(True)
    assert dlg.parts == {"entry", "project", "files"} and "Total to free" in dlg.total.text()
    dlg.everything.setChecked(True)
    assert all(not b.isEnabled() and b.isChecked() for b in dlg.boxes.values())
    assert dlg.parts == {"entry", "project", "files", "captures"}
    dlg.everything.setChecked(False)
    dlg.boxes["captures"].setChecked(False)
    # Cancel at the "Are you sure?" box: nothing is deleted
    monkeypatch.setattr(QMessageBox, "exec", lambda self: 0)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda self: self.escapeButton())
    dlg.confirm()
    assert media.exists() and svc.episodes() == [EP]
    # Confirm: deleted
    monkeypatch.setattr(QMessageBox, "clickedButton",
                        lambda self: next(b for b in self.buttons() if b.text() == "Remove"))
    dlg.confirm()
    assert not media.exists() and svc.episodes() == [] and dl.exists()


def test_parts_are_chosen_independently(tmp_path):
    prof, svc, media, dl = build(tmp_path)
    svc.remove_episode("DS9:S01E20", {"captures"})                  # only the download
    assert not dl.exists() and media.exists() and svc.episodes() == [EP]
    prof2, svc2, media2, dl2 = build(tmp_path / "b")
    svc2.remove_episode("DS9:S01E20", {"files", "captures"})        # files, but the project stays listed
    assert not media2.exists() and not dl2.exists() and svc2.episodes() == [EP]
    with pytest.raises(FstkError):
        svc2.remove_episode("DS9:S01E20", {"bogus"})
    with pytest.raises(FstkError):
        svc2.remove_episode("DS9:S01E20", set())


def test_removing_only_the_entry_keeps_everything_and_adding_it_again_brings_it_back(tmp_path, monkeypatch):
    from fstk.workspace.episodes import create_from_local, is_hidden

    prof, svc, media, dl = build(tmp_path)
    svc.remove_episode("DS9:S01E20", {"entry"})
    assert svc.episodes() == [] and is_hidden(prof, EP)
    assert prof.episode_state_dir(EP).exists() and media.exists() and dl.exists()
    import fstk.workspace.episodes as episodes

    monkeypatch.setattr(episodes, "inspect_local_source", lambda folder: {"series": "DS9", "episode": "S01E20"})
    create_from_local(prof, tmp_path, actor="t")                      # "add from folder" again
    assert svc.episodes() == [EP] and not is_hidden(prof, EP)


def test_a_chosen_capture_folder_can_be_ticked_but_needs_the_name_typed(tmp_path, qtbot, monkeypatch):
    from PySide6.QtWidgets import QInputDialog, QMessageBox

    from fstk.ui.remove import RemoveDialog

    mine = tmp_path / "X" / "DS9-S01E20-LaserDisc-Copies"
    mine.mkdir(parents=True)
    (mine / "a.tbc").write_bytes(b"orig")
    prof, svc, media, dl = build(tmp_path, override_downloads=str(mine))
    dlg = RemoveDialog(svc, "DS9:S01E20")
    qtbot.addWidget(dlg)
    assert dlg.boxes["captures"].isEnabled()
    assert str(mine) in dlg.notes["captures"].text() and "did NOT download" in dlg.notes["captures"].text()
    dlg.boxes["captures"].setChecked(True)
    assert dlg.parts == {"captures"}
    monkeypatch.setattr(QMessageBox, "exec", lambda self: None)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda self: next(
        b for b in self.buttons() if b.text() == "Remove"))
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: ("wrong", True)))
    dlg.confirm()
    assert mine.exists()                                          # a wrong name deletes nothing
    monkeypatch.setattr(QInputDialog, "getText", staticmethod(lambda *a, **k: (mine.name, True)))
    dlg.confirm()
    assert not mine.exists() and dlg.removed


def test_a_file_held_open_does_not_stop_the_rest_and_the_project_is_kept(tmp_path, monkeypatch):
    mine = tmp_path / "X" / "DS9-S01E20-LaserDisc-Copies"
    mine.mkdir(parents=True)
    (mine / "held.tbc").write_bytes(b"1")
    (mine / "free.tbc").write_bytes(b"2")
    prof, svc, media, dl = build(tmp_path, override_downloads=str(mine))
    real = Path.unlink

    def unlink(self, *a, **k):
        if self.name == "held.tbc":
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    with pytest.raises(FstkError, match=r"held\.tbc"):
        svc.remove_episode("DS9:S01E20", "all")
    assert (mine / "held.tbc").exists() and not (mine / "free.tbc").exists() and not media.exists()
    assert prof.episode_state_dir(EP).exists()                      # kept: retry once the program lets go
    monkeypatch.setattr(Path, "unlink", real)
    svc.remove_episode("DS9:S01E20", "all")
    assert not mine.exists() and not prof.episode_state_dir(EP).exists()


def _fake_folder(monkeypatch, folder):
    import fstk.workspace.episodes as episodes

    monkeypatch.setattr(episodes, "inspect_local_source", lambda f: {
        "series": "DS9", "episode": "S01E20", "source_dir": str(folder), "captures": [], "archive_id_hint": ""})


def test_adding_an_episode_that_has_a_project_can_keep_it_pointed_at_the_new_folder(tmp_path, monkeypatch):
    from fstk.workspace.episodes import create_from_local

    prof, svc, media, dl = build(tmp_path)
    new = tmp_path / "newcaps"
    new.mkdir()
    _fake_folder(monkeypatch, new)
    assert svc.existing_for_local(new) == EP
    with pytest.raises(FstkError, match="already has a workspace"):
        create_from_local(prof, new, actor="t")
    svc.create_from_local(new, actor="t", existing="inherit")
    m = svc.workspace(EP).store.load()
    assert m.doc["sources"]["downloads_override"] == str(new)
    assert media.exists() and svc.episodes() == [EP]                # work kept


def test_adding_an_episode_that_has_a_project_can_replace_the_project_record(tmp_path, monkeypatch):
    prof, svc, media, dl = build(tmp_path)
    new = tmp_path / "newcaps"
    new.mkdir()
    _fake_folder(monkeypatch, new)
    old_sha = svc.workspace(EP).store.read().sha256
    svc.create_from_local(new, actor="t", existing="replace")
    store = svc.workspace(EP).store
    assert store.exists() and store.read().sha256 != old_sha
    assert store.load().doc["sources"]["downloads_override"] == str(new)
    assert media.exists()                                            # media is never touched by a replace


def test_adding_a_catalog_episode_that_has_a_project_can_keep_or_replace_it(tmp_path):

    from fstk.workspace.episodes import create_from_catalog, existing_for_catalog

    class Entry:
        series, code, selectable, reason = "DS9", "S01E20", True, ""
        episode_id, title, identifier = EP, "In the Hands of the Prophets", "ds9-s01e20-item"
        url, capture_labels, raw_efm_count, selected_bytes, warnings = "https://x/y", ["L1"], 1, 10, []

    prof, svc, media, dl = build(tmp_path)
    assert existing_for_catalog(prof, Entry) == EP
    with pytest.raises(FstkError, match="already has a workspace"):
        create_from_catalog(prof, Entry, actor="t")
    create_from_catalog(prof, Entry, actor="t", existing="inherit")
    src = svc.workspace(EP).store.load().doc["sources"]
    assert src["archive_item"] == "ds9-s01e20-item" and media.exists()
    old = svc.workspace(EP).store.read().sha256
    create_from_catalog(prof, Entry, actor="t", existing="replace")
    assert svc.workspace(EP).store.read().sha256 != old and media.exists()


def test_a_file_locked_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    """Windows lets go of a file a player just closed (or Defender is still scanning) a moment later: one refusal is
    not final. A file still held after the retries is reported, as before."""
    from fstk.workspace import removal

    folder = tmp_path / "reports" / "av-proxy"
    folder.mkdir(parents=True)
    held = folder / "chunk-08.mp4"
    held.write_bytes(b"x")
    real_unlink, refusals = Path.unlink, {"n": 2}

    def unlink(self, *a, **k):
        if self == held and refusals["n"]:
            refusals["n"] -= 1
            raise PermissionError(32, "The process cannot access the file because it is being used by another process")
        return real_unlink(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(removal.os, "chmod", lambda *a: None)
    left = removal._retry(removal._delete(tmp_path / "reports"), tmp_path / "reports", waits=(0, 0, 0))
    assert left == [] and not held.exists() and not (tmp_path / "reports").exists() and tmp_path.is_dir()

    held.parent.mkdir(parents=True)
    held.write_bytes(b"x")
    refusals["n"] = 99
    left = removal._retry(removal._delete(tmp_path / "reports"), tmp_path / "reports", waits=(0, 0))
    assert [p for p, _ in left] == [held]


@pytest.mark.gui
def test_remove_dialog_says_whether_a_handed_off_episode_can_go(tmp_path, qtbot, monkeypatch):
    from fstk.ui.remove import RemoveDialog

    _prof, svc, _media, _dl = build(tmp_path)
    monkeypatch.setattr(svc, "frozen_reason", lambda ep: "DS9:S01E20 was handed off to LEGION-1")
    monkeypatch.setattr(svc, "taken_over_by", lambda ep: "")
    dlg = RemoveDialog(svc, "DS9:S01E20")
    qtbot.addWidget(dlg)
    dlg.boxes["project"].setChecked(True)
    assert not dlg.remove_button.isEnabled()                  # not taken over yet: it would lose what it needs
    monkeypatch.setattr(svc, "taken_over_by", lambda ep: "LEGION-1A2B3C4D")
    dlg = RemoveDialog(svc, "DS9:S01E20")
    qtbot.addWidget(dlg)
    dlg.boxes["project"].setChecked(True)
    assert dlg.remove_button.isEnabled()
