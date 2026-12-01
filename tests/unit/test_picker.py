from __future__ import annotations

from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.ui.services import Services
from tests.integration.test_intake_flow import _local_folder

pytestmark = pytest.mark.gui


@pytest.fixture
def services(tmp_path):
    (tmp_path / "dl").mkdir()
    return Services(Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux",
                                       "data_root": str(tmp_path / "d"), "media_root": str(tmp_path / "m"),
                                       "sources": {"downloads_root": str(tmp_path / "dl")}}))


def _find(tree, code, series="DS9"):
    for i in range(tree.topLevelItemCount()):
        top = tree.topLevelItem(i)
        if top.text(0) != series:
            continue
        for j in range(top.childCount()):
            season = top.child(j)
            for k in range(season.childCount()):
                if season.child(k).text(0) == code:
                    return season.child(k)
    return None


def test_picker_tree_search_and_create(services, qtbot):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    assert dlg.tree.topLevelItemCount() == 3
    dlg.search.setText("DS9 season 1 episode 20")
    item = _find(dlg.tree, "S01E20")
    assert item is not None and item.text(1) == "In the Hands of the Prophets" and item.text(5) == "remote"
    dlg.tree.setCurrentItem(item)
    assert dlg.create_btn.isEnabled() and "918.5 GiB" in dlg.detail.toPlainText()
    dlg.accept_selection()
    assert dlg.chosen.canonical == "DS9:S01E20"
    assert services.episodes()[0].canonical == "DS9:S01E20"


def test_picker_blocks_lookup_only_and_emissary(services, qtbot):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    dlg.search.setText("TNG S04E21")
    item = _find(dlg.tree, "S04E21", "TNG")
    dlg.tree.setCurrentItem(item)
    assert not dlg.create_btn.isEnabled() and "lookup-only" in dlg.detail.toPlainText()
    dlg.search.setText("DS9 S01E01")
    dlg.tree.setCurrentItem(_find(dlg.tree, "S01E01"))
    text = dlg.detail.toPlainText()
    assert not dlg.create_btn.isEnabled() and "Special extended episode" in text and "S01E01 + S01E02" in text


def test_picker_local_folder_and_main_window_integration(services, qtbot, tmp_path):
    from fstk.ui.app import MainWindow
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    dlg.create_local(str(_local_folder(tmp_path)))
    assert dlg.chosen.canonical == "VOY:S01E01"
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.select_episode("VOY:S01E01")
    assert w.episode == "VOY:S01E01"
    plan_path = services.write_intake_plan("VOY:S01E01", include_stack_reference=False)
    w.start_plan(str(plan_path))                                  # through the queue (ADR 0009)
    store = w.queue_runner.store
    qtbot.waitUntil(lambda: not w.queue_runner.busy() and all(i.status not in ("queued", "running", "held")
                                                              for i in store.items), timeout=15000)
    job = services.current_job("VOY:S01E01")
    assert services.job_state("VOY:S01E01", job)["steps"]["inventory"]["status"] == "passed"
    assert "step-passed inventory" in w.log.toPlainText()
    dlg2 = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg2)
    dlg2.only_local.setChecked(True)
    dlg2.search.setText("VOY S01E01")
    assert _find(dlg2.tree, "S01E01", "VOY").text(5) == "workspace"


def test_local_folder_dialog_finds_episode_folders_below_a_share(tmp_path, qtbot):
    from fstk.ui.localfolder import LocalFolderDialog
    from fstk.workspace.local_source import find_capture_folders

    root = tmp_path / "share"
    ep = _local_folder(root)
    assert find_capture_folders(root) == [ep] or ep in find_capture_folders(root)
    dlg = LocalFolderDialog(str(root))
    qtbot.addWidget(dlg)
    dlg.scan()
    assert dlg.found.count() >= 1
    dlg.accept_selection()
    assert Path(dlg.chosen).is_dir()
    dlg2 = LocalFolderDialog(str(tmp_path / "nope"))
    qtbot.addWidget(dlg2)
    dlg2.scan()
    assert "cannot be reached" in dlg2.status.text()


def test_picker_downloads_one_episode_to_its_own_folder(services, qtbot, tmp_path):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    big = tmp_path / "bigdrive"
    big.mkdir()
    assert not dlg.dl_default.isEnabled()
    dlg.search.setText("DS9 season 1 episode 20")
    dlg.tree.setCurrentItem(_find(dlg.tree, "S01E20"))
    dlg.set_download_base(str(big))
    text = dlg.dl_label.text()
    assert str(big) in text and "this episode only" in text and "918.5 GiB" in text and "free" in text
    dlg.accept_selection()
    sources = services.profile  # the app's folder is untouched
    assert str(big) not in str(sources.sources.get("downloads_root"))
    ep = services.episodes()[0]
    manifest = services.profile.episode_state_dir(ep) / "manifest" / "manifest.json"
    assert str(big) in manifest.read_text()


def test_special_extended_episode_creates_emissary_as_a_linked_pair(services, qtbot):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    dlg.search.setText("DS9 S01")
    e1, e2, e3 = (_find(dlg.tree, c) for c in ("S01E01", "S01E02", "S01E03"))
    dlg.tree.setCurrentItem(e2)
    assert "Special extended episode" in dlg.detail.toPlainText()    # the note on Part II too
    dlg.extended.setChecked(True)
    assert dlg.create_btn.text() == "Create linked pair"
    dlg.tree.clearSelection()
    e1.setSelected(True)
    assert not dlg.create_btn.isEnabled() and "1 selected" in dlg.detail.toPlainText()
    e3.setSelected(True)
    assert not dlg.create_btn.isEnabled() and "next to each other" in dlg.detail.toPlainText()
    e3.setSelected(False)
    e2.setSelected(True)
    text = dlg.detail.toPlainText()
    assert dlg.create_btn.isEnabled() and "Part 1: DS9:S01E01" in text and "Part 2: DS9:S01E02" in text
    assert "two parts need" in dlg.dl_label.text()
    dlg.accept_selection()
    assert dlg.chosen.canonical == "DS9:S01E01"
    assert sorted(e.canonical for e in services.episodes()) == ["DS9:S01E01", "DS9:S01E02"]
    assert services.pair_parts("DS9:S01E02") == ["DS9:S01E01", "DS9:S01E02"]
    dlg.extended.setChecked(False)
    assert dlg.create_btn.text() == "Create workspace"


def test_a_part_whose_partner_was_removed_is_queued_on_its_own(services, qtbot):
    from fstk.catalog.index import CatalogIndex
    from fstk.core.identity import EpisodeId
    from fstk.workspace.removal import remove_episode

    index = CatalogIndex.load()
    services.create_pair(index.find("DS9", 1, 1), index.find("DS9", 1, 2), actor="op")
    remove_episode(services.profile, EpisodeId.parse("DS9:S01E01"), {"project"}, actor="op")
    assert services.pair_parts("DS9:S01E02") is None
    store = services.queue_store()
    store.add("DS9:S01E02", "intake")
    assert [i.episode for i in store.items] == ["DS9:S01E02"] and store.items[0].group == ""


def test_begin_download_needs_a_selection_and_asks_the_app_to_start_intake(services, qtbot):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    assert dlg.dl_default.text() == "Download to default"
    assert dlg.begin_btn.text() == "Begin download" and not dlg.begin_btn.isEnabled()
    dlg.search.setText("DS9 season 1 episode 20")
    dlg.tree.setCurrentItem(_find(dlg.tree, "S01E20"))
    assert dlg.begin_btn.isEnabled()
    dlg.begin_download()
    assert dlg.begin and dlg.chosen is not None


def test_begin_download_starts_several_selected_episodes(services, qtbot):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    first = _find(dlg.tree, "S01E20")
    second = _find(dlg.tree, "S01E19") or _find(dlg.tree, "S01E21")
    assert first is not None and second is not None
    dlg.tree.setCurrentItem(first)
    second.setSelected(True)
    assert dlg.begin_btn.text() == "Begin download (2)" and dlg.begin_btn.isEnabled()
    assert "the 2 selected episodes need" in dlg.dl_label.text()
    dlg.begin_download()
    assert dlg.begin and len(dlg.begin_list) == 2
