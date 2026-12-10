"""Archive items that do not hold what their names say (Flex CP172 bundle, 2026-12-09): DS9-S03E04's item is S02E04's
captures byte for byte; S02E23 and S02E24 each carry three captures of S02E03 / S02E04."""
from __future__ import annotations

import pytest

from fstk.catalog.index import CatalogIndex
from fstk.catalog.integrity import TBC_FRAME_BYTES, capture_label, foreign_codes, problems
from fstk.core.errors import GateError
from fstk.core.identity import EpisodeId
from fstk.stages.intake import archive_mixups, folder_disagrees
from fstk.tools.archive_http import RemoteFile, Selection


def _item(ep: int, title: str, caps: dict[str, tuple[str, int]], *, named: int | None = None, season: int = 2):
    """caps: label → (md5 stem, frames). ``named``: the episode number the files carry (default: ``ep``)."""
    code = f"S{season:02d}E{named or ep:02d}"
    files = []
    for label, (md5, frames) in caps.items():
        stem = f"DS9-{code}-{title}-{label}"
        files += [{"name": f"{stem}.tbc", "size": frames * TBC_FRAME_BYTES, "md5": f"{md5}t",
                   "selected_by_download_archive": True},
                  {"name": f"{stem}.tbc.json", "size": 10, "md5": f"{md5}j", "selected_by_download_archive": True},
                  {"name": f"{stem}.efm", "size": 5, "md5": f"{md5}e", "selected_by_download_archive": True}]
    return {"identifier": f"DS9-S{season:02d}E{ep:02d}-LaserDisc-Copies", "category": "episode-copy", "series": "DS9",
            "season": season, "episode": ep, "url": "", "files": files, "capture_labels": sorted(caps)}


def _catalog(*items):
    return {"schema": "x", "children": [{"items": list(items)}]}


SIEGE = _item(3, "The Siege", {"L1": ("a1", 83220), "L2": ("a2", 83223), "P1": ("s1", 83247), "P2": ("s2", 83230)})
CROSSOVER = _item(23, "Crossover", {"L1": ("c1", 83062), "L2": ("c2", 83064), "P1": ("c3", 83069),
                                    "P2": ("s1", 83247), "P3": ("s2", 83230)})
INVASIVE = _item(4, "Invasive Procedures", {"L1": ("i1", 83272), "L2": ("i2", 83275), "P1": ("x1", 83278)})
COLLAB = _item(24, "The Collaborator", {"L1": ("k1", 83273), "L2": ("k2", 83274), "P2": ("x1", 83278)})
EQUILIBRIUM = _item(4, "Invasive Procedures", {"L1": ("i1", 83272), "L2": ("i2", 83275), "P1": ("x1", 83278)},
                    season=3, named=4)
EQUILIBRIUM["files"] = [dict(f, name=f["name"].replace("DS9-S03E04", "DS9-S02E04")) for f in EQUILIBRIUM["files"]]


def test_labels_come_from_the_capture_files_only():
    assert capture_label("DS9-S02E23-Crossover-P2.tbc.json") == "P2"
    assert capture_label("x/DS9-S02E23-Crossover-L1.efm") == "L1"
    assert capture_label("DS9-S02E23-LaserDisc-Copies_meta.xml") is None
    assert foreign_codes(["DS9-S02E04-Invasive Procedures-L1.tbc"], "S03E04") == ["S02E04"]
    assert foreign_codes(["DS9-S03E04-Equilibrium-L1.tbc"], "S03E04") == []


def test_an_item_of_another_episodes_captures_is_not_that_episode():
    found = problems(_catalog(INVASIVE, EQUILIBRIUM))
    p = found["DS9-S03E04-LaserDisc-Copies"]
    assert p.foreign == "S02E04" and p.identical_to == "DS9-S02E04-LaserDisc-Copies" and not p.startable
    assert "nothing of S03E04" in p.reason("DS9")
    assert "DS9-S02E04-LaserDisc-Copies" not in found          # the copy is no evidence against the original


def test_shared_captures_go_to_the_episode_whose_length_they_have():
    found = problems(_catalog(SIEGE, CROSSOVER))
    assert set(found["DS9-S02E23-LaserDisc-Copies"].excluded) == {"P2", "P3"}
    assert set(found["DS9-S02E03-LaserDisc-Copies"].kept) == {"P1", "P2"}
    assert not found["DS9-S02E03-LaserDisc-Copies"].excluded
    assert "S02E03's by its length" in found["DS9-S02E23-LaserDisc-Copies"].excluded["P2"]


def test_shared_captures_of_two_equal_length_episodes_are_left_out_of_both():
    found = problems(_catalog(INVASIVE, COLLAB))
    assert set(found["DS9-S02E04-LaserDisc-Copies"].excluded) == {"P1"}
    assert set(found["DS9-S02E24-LaserDisc-Copies"].excluded) == {"P2"}
    assert "left out of both" in found["DS9-S02E24-LaserDisc-Copies"].excluded["P2"]


def test_the_bundled_catalog_shows_the_three_mixups():
    ix = CatalogIndex.load()
    e = ix.find("DS9", 3, 4)
    assert not e.selectable and "S02E04's captures" in e.reason
    assert ix.find("DS9", 2, 3).capture_labels == ("L1", "L2", "L3", "M1", "P1", "P2", "P3", "P4")
    assert ix.find("DS9", 2, 23).capture_labels == ("L1", "L2", "L3", "M1", "P1")
    assert ix.find("DS9", 2, 4).capture_labels == ("L1", "L2", "L3", "M1", "P4")
    assert ix.find("DS9", 2, 24).capture_labels == ("L1", "L2", "L3", "M1", "P1")
    assert not any("P2" in f["name"] for f in ix.find("DS9", 2, 23).selected_files)
    assert ix.find("DS9", 3, 5).selectable and ix.find("DS9", 3, 5).capture_labels == ("L1", "L2", "L3", "P1", "P2")


class _Ctx:
    def __init__(self, code):
        self.episode = EpisodeId.parse(f"DS9:{code}")
        self.notes = []

    def report(self, _fraction, message, **_kw):
        self.notes.append(message)


def _sel(identifier, names):
    return Selection(identifier, identifier, tuple(RemoteFile(n, 1, "m") for n in names))


def test_the_download_refuses_another_episodes_item_before_a_byte():
    sel = _sel("DS9-S03E04-LaserDisc-Copies", ["DS9-S02E04-Invasive Procedures-L1.tbc",
                                               "DS9-S02E04-Invasive Procedures-L1.tbc.json"])
    with pytest.raises(GateError, match="holds S02E04's captures, not S03E04's"):
        archive_mixups(_Ctx("S03E04"), sel.identifier, sel)


def test_the_download_leaves_out_another_episodes_captures():
    names = [f"DS9-S02E23-Crossover-{lbl}.{ext}" for lbl in ("L1", "P1", "P2", "P3", "P4")
             for ext in ("tbc", "tbc.json", "efm")]
    ctx = _Ctx("S02E23")
    kept = archive_mixups(ctx, "DS9-S02E23-LaserDisc-Copies", _sel("DS9-S02E23-LaserDisc-Copies", names))
    assert sorted({capture_label(f.name) for f in kept.files}) == ["L1", "P1"]
    assert sum("left out" in n for n in ctx.notes) == 3


def test_the_inventory_says_whose_captures_a_folder_holds():
    scan = {"series": "DS9", "episode": None, "episode_codes": ["S02E04", "S03E04"], "file_episode_codes": ["S02E04"]}
    assert folder_disagrees(scan, EpisodeId.parse("DS9:S03E04")) == (
        "the capture files are named S02E04, not S03E04: this folder holds another episode's captures")
