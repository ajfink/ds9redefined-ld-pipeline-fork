"""Special extended episode: two consecutive episodes (Emissary, DS9 S01E01 + S01E02) as one linked story."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fstk.catalog.index import CatalogIndex
from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import FstkError
from fstk.core.identity import EpisodeId
from fstk.stages.alignment import part_one_end
from fstk.ui.services import Services
from fstk.workflow.queue import HELD, QUEUED, QueueStore
from fstk.workspace.episodes import adjacent_pair, create_from_catalog, create_pair, pair_title, store_for

P1, P2 = EpisodeId.parse("DS9:S01E01"), EpisodeId.parse("DS9:S01E02")


@pytest.fixture
def profile(tmp_path):
    (tmp_path / "dl").mkdir()
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "sources": {"downloads_root": str(tmp_path / "dl")},
                              "limits": {"min_free_gb": 0.001}})


@pytest.fixture
def index():
    return CatalogIndex.load()


def test_emissary_parts_start_only_as_a_pair(profile, index):
    e1, e2, e3 = (index.find("DS9", 1, n) for n in (1, 2, 3))
    assert e1.pair_only and e2.pair_only and not e3.pair_only and e3.selectable
    with pytest.raises(FstkError, match="two-part"):
        create_from_catalog(profile, e1, actor="op")
    assert adjacent_pair(e2, e1) == (e1, e2)                       # either order: story order back
    assert pair_title(e1, e2) == "Emissary"
    with pytest.raises(FstkError, match="next to each other"):
        adjacent_pair(e1, e3)
    with pytest.raises(FstkError, match="next to each other"):
        adjacent_pair(e1, index.find("DS9", 2, 2))


def test_the_pair_is_two_linked_projects(profile, index):
    a, b = create_pair(profile, index.find("DS9", 1, 2), index.find("DS9", 1, 1), actor="op")
    assert (a, b) == (P1, P2)
    for n, ep in enumerate((P1, P2), start=1):
        m = store_for(profile, ep).load()
        assert m.doc["sources"]["pair"] == {"parts": [str(P1), str(P2)], "part": n, "title": "Emissary"}
        assert m.get("mode.format") == "two_part"
    with pytest.raises(FstkError, match="already has a workspace"):
        create_pair(profile, index.find("DS9", 1, 1), index.find("DS9", 1, 2), actor="op")


def test_the_dvd_chosen_for_one_part_is_used_for_the_other_unless_it_has_its_own(profile, index, tmp_path):
    create_pair(profile, index.find("DS9", 1, 1), index.find("DS9", 1, 2), actor="op")
    svc = Services(profile)
    dvd, other = tmp_path / "Emissary.mkv", tmp_path / "other.mkv"
    dvd.write_bytes(b"x")
    other.write_bytes(b"y")
    svc.set_dvd(P2, dvd, "op")
    assert svc.dvd_status(P1) == {"state": "set", "path": str(dvd)}
    svc.set_dvd(P1, other, "op")                                   # Part II keeps the DVD it already has
    assert svc.dvd_status(P2)["path"] == str(dvd)


def test_part_two_waits_for_part_one_and_starts_on_the_dvd_where_it_ends(profile, index, tmp_path):
    create_pair(profile, index.find("DS9", 1, 1), index.find("DS9", 1, 2), actor="op")
    dvd = tmp_path / "Emissary.mkv"
    dvd.write_bytes(b"x")
    Services(profile).set_dvd(P1, dvd, "op")
    ctx = SimpleNamespace(profile=profile)
    s1, s2 = store_for(profile, P1), store_for(profile, P2)
    assert part_one_end(ctx, s1.load()) == (0, "")                 # Part I searches the whole DVD
    start, why = part_one_end(ctx, s2.load())
    assert start is None and "Part I" in why
    act = {"start_frame": 900, "end_frame": 80000, "knots": [900.0, 80000.0], "values": [-1500.0, -1400.0],
           "samples": 5000, "residual_rms": 0.4}
    with s1.transaction(by="op", reason="test: accepted alignment") as m:
        m.set("video.dvd_alignment", {"acts": [act], "decision": "AUTO-ACCEPTED"}, by="op")
    assert part_one_end(ctx, s2.load())[0] == 80000 - 1400
    with s2.transaction(by="op", reason="test: own DVD") as m:   # a different DVD file: nothing to continue from
        m.set_artifact("dvd", path=str(tmp_path / "part2.mkv"))
    assert part_one_end(ctx, s2.load()) == (0, "")


def test_the_queue_runs_part_two_after_part_one(tmp_path):
    store = QueueStore(tmp_path / "queue.json")
    parts = [str(P1), str(P2)]
    store.pair_resolver = lambda ep: parts if ep in parts else None
    mine = store.add(str(P2), "delivery")                            # asking for Part II queues both, Part I first
    assert mine.episode == str(P2) and [i.episode for i in store.items] == parts
    assert {i.group for i in store.items} == {"pair:DS9:S01E01+DS9:S01E02"}
    assert [i.episode for i in store.eligible(set())] == [str(P1)]
    assert store.items[1].status == HELD
    assert store.eligible({"pair:DS9:S01E01+DS9:S01E02"}) == []     # a part of the pair is running
    store.items[0].status = "done"
    assert [i.episode for i in store.eligible(set())] == [str(P2)] and store.items[1].status == QUEUED
    store.add("DS9:S01E03", "delivery")                              # an ordinary episode is not held by the pair
    store.items[0].status = QUEUED
    assert [i.episode for i in store.eligible(set())] == [str(P1), "DS9:S01E03"]
    again = QueueStore(tmp_path / "queue.json")
    assert [i.group for i in again.items][:2] == ["pair:DS9:S01E01+DS9:S01E02"] * 2


def test_a_dvd_file_holding_both_parts_is_found_for_either(tmp_path):
    from fstk.workspace.dvd import find_dvd, names_episode

    for name in ("Deep Space 9 - S01E01-2 - Emissary.mkv", "Deep Space 9 - S01E03 - Past Prologue.mkv",
                 "Deep Space 9 - S01E04 - A Man Alone.mkv"):
        (tmp_path / name).write_bytes(b"x")
    assert [p.name for p in find_dvd(tmp_path, "S01E02")] == ["Deep Space 9 - S01E01-2 - Emissary.mkv"]
    assert [p.name for p in find_dvd(tmp_path, "S01E01")] == ["Deep Space 9 - S01E01-2 - Emissary.mkv"]
    assert [p.name for p in find_dvd(tmp_path, "S01E03")] == ["Deep Space 9 - S01E03 - Past Prologue.mkv"]
    assert names_episode("x S01E01-E02 y.mkv", "S01E02") and not names_episode("x S01E10.mkv", "S01E01")
    assert not names_episode("S02E01-2.mkv", "S01E02")


def test_a_stopped_item_holds_only_what_was_queued_behind_it(tmp_path):
    """Flex S02E07 2026-11-30: the delivery that failed at 10:11 held the intake and the restarted delivery queued at
    11:44, and nothing ran. A stopped item still holds work queued behind it before it stopped (intake, then
    delivery); work added after it stopped does not wait for it; the same job carries on in the stopped item."""
    from fstk.workflow.queue import FAILED, QUEUED

    store = QueueStore(tmp_path / "queue.json")
    first = store.add("DS9:S02E07", "intake")
    chained = store.add("DS9:S02E07", "delivery")              # queued behind the intake before it stopped
    first.status, first.finished_utc = FAILED, "2099-01-01T00:00:00+00:00"   # it stopped after both were queued
    assert store.eligible(set()) == [] and chained.status == HELD and store.holder(chained) is first
    chained.status = "done"
    first.finished_utc = "2026-11-30T10:11:07+00:00"            # the 10:11 failure; new work comes after it
    later, new = store.add_plan("DS9:S02E07", tmp_path / "intake2.json", "intake-ds9-s02e07-20261130t194434")
    assert new and store.holder(later) is None and store.eligible(set()) == [later]
    again, new = store.add_plan("DS9:S02E07", tmp_path / "intake3.json", "intake-ds9-s02e07-x")
    assert not new and again is later                          # an intake is already waiting
    first.job = "delivery-ds9-s02e07-20261130t043815"
    first.kind = "delivery"
    later.status = "done"
    carried, new = store.add_plan("DS9:S02E07", tmp_path / "d.json", "delivery-ds9-s02e07-20261130t043815")
    assert new and carried is first and first.status == QUEUED and first.plan == str(tmp_path / "d.json")


def test_part_two_delivery_ends_by_joining_the_parts(profile, index):
    """Owner 2026-12-08: a two-part story is delivered as one joined file too (ADR 0008 option C)."""
    from fstk.workflow.plans import delivery_plan

    create_pair(profile, index.find("DS9", 1, 1), index.find("DS9", 1, 2), actor="op")
    plans = {}
    for ep in (P1, P2):
        store = store_for(profile, ep)
        with store.transaction(by="t", reason="setup") as m:
            m.set("mode.dvd_reference_available", True, by="t")
            m.set("stack.frames", 90000, by="t")
        plans[ep] = delivery_plan(store.load())
    ids = {ep: [s["id"] for s in p["steps"]] for ep, p in plans.items()}
    assert "pair-join" not in ids[P1]
    assert ids[P2][-1] == "pair-join" and ids[P2][:-1] == ids[P1]
    assert next(s for s in plans[P2]["steps"] if s["id"] == "pair-join")["after"] == ["episode-report"]


def test_the_join_can_be_run_on_its_own_for_part_two_only(profile, index):
    """CP161: a pair delivered before the join existed (Caretaker) is joined with Episode › Join the two parts."""
    from fstk.workflow.engine import load_plan

    create_pair(profile, index.find("DS9", 1, 1), index.find("DS9", 1, 2), actor="op")
    svc = Services(profile)
    assert svc.is_second_part(P2) and not svc.is_second_part(P1)
    path = svc.write_join_plan(P2)
    plan = load_plan(path)
    assert [s["stage"] for s in plan["steps"]] == ["pair-join"] and plan["job"].startswith("join-")
    svc.enqueue_plan(path)
    assert svc.write_join_plan(P2) == path                     # pressed again: the same join, not a second one
    with pytest.raises(FstkError, match="only Part II"):
        svc.write_join_plan(P1)
