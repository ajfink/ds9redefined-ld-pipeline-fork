"""One episode can download to its own drive without changing the app's downloads folder."""

from __future__ import annotations

import pytest

from fstk.catalog.index import CatalogIndex
from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.workspace import removal
from fstk.workspace.episodes import create_from_catalog

EP = EpisodeId.parse("DS9:S02E18")


@pytest.fixture
def profile(tmp_path):
    (tmp_path / "dl").mkdir()
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "sources": {"downloads_root": str(tmp_path / "dl")},
                              "limits": {"min_free_gb": 0.001}})


def test_an_episode_downloads_under_its_own_parent_and_others_keep_the_app_folder(profile, tmp_path):
    big = tmp_path / "bigdrive"
    big.mkdir()
    default = profile.downloads_dir(EP)
    assert profile.episode_downloads(EP, {}) == default
    assert profile.episode_downloads(EP, {"downloads_base": str(big)}) == big / default.name
    assert profile.episode_downloads(EP, {"downloads_base": str(big), "downloads_override": str(tmp_path / "mine")}) \
        == tmp_path / "mine"                                       # a folder of captures you pointed at still wins


def test_the_choice_is_kept_on_the_project_and_can_change_when_the_project_is_kept(profile, tmp_path):
    index = CatalogIndex.load()
    entry = index.find("DS9", 2, 18)
    big, other = tmp_path / "bigdrive", tmp_path / "other"
    store = create_from_catalog(profile, entry, actor="op", downloads_base=big)
    assert store.load().doc["sources"]["downloads_base"] == str(big)
    create_from_catalog(profile, entry, actor="op", existing="inherit", downloads_base=other)
    assert store.load().doc["sources"]["downloads_base"] == str(other)
    create_from_catalog(profile, entry, actor="op", existing="inherit")
    assert "downloads_base" not in store.load().doc["sources"]


def test_remove_deletes_what_fstk_downloaded_to_the_chosen_drive(profile, tmp_path):
    index = CatalogIndex.load()
    entry = index.find("DS9", 2, 18)
    big = tmp_path / "bigdrive"
    store = create_from_catalog(profile, entry, actor="op", downloads_base=big)
    folder = profile.episode_downloads(EP, store.load().doc["sources"])
    folder.mkdir(parents=True)
    (folder / "x.tbc").write_bytes(b"x" * 10)
    plan = removal.plan_removal(profile, EP, store.load())
    assert [i.path for i in plan.captures] == [folder] and not plan.captures[0].chosen
    removal.remove_episode(profile, EP, {"captures"}, store.load(), actor="op")
    assert not folder.exists()
