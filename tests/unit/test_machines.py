"""Option 1 of the scheduling proposal: every machine says what it is doing; the hand-off shows the cost there."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.fsio import atomic_write_json
from fstk.ui.services import Services
from fstk.workspace import machines as mc


def test_status_round_trip_and_stale_machines(tmp_path):
    devices = tmp_path / "devices"
    eta = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
    mc.publish(devices, device="FLEX-1", machine="LenovoFlex", os_name="windows",
               running=[mc.Job("DS9:S02E05", "delivery", "video-quality", eta)],
               queued=[mc.Job("DS9:S02E09", "intake")], medians={"encode-final": 18300.0})
    mc.publish(devices, device="LEGION-2", machine="Lenovo-Legion-5", os_name="windows", running=[], queued=[],
               medians={})
    old = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
    atomic_write_json(devices / "MAC-3" / "machine.json", {"schema": mc.SCHEMA, "device": "MAC-3",
                                                           "machine": "Andrews-MacBook-Pro-2.local", "updated_utc": old})
    rows = mc.read_all(devices, me="LEGION-2")
    assert [r.device for r in rows] == ["LEGION-2", "FLEX-1", "MAC-3"]          # this machine first
    me, flex, mac = rows
    assert me.mine and me.state == "idle" and me.free_at is not None
    assert flex.state == "running" and flex.medians == {"encode-final": 18300.0}
    assert "running DS9:S02E05 delivery (video-quality) until about" in flex.describe()
    assert "1 waiting" in flex.describe()
    assert mac.stale and mac.state == "not heard from" and mac.free_at is None
    assert mac.describe().startswith("Andrews-MacBook-Pro-2 — not heard from since")


def test_a_machine_copying_hand_off_media_says_receiving_or_sending(tmp_path):
    """Owner 2026-12-01: the Legion showed "idle" while it brought over a hand-off's media and had its run waiting
    to join the queue."""
    devices = tmp_path / "devices"
    mc.publish(devices, device="LEGION-2", machine="Lenovo-Legion-5", os_name="windows",
               running=[mc.Job("DS9:S02E12", mc.RECEIVING, "19.0 of 382.2 GiB; then joins the queue", "", "window")],
               queued=[mc.Job("DS9:S02E12", "delivery", "after its media arrive", "", "handoff")], medians={})
    mc.publish(devices, device="FLEX-1", machine="LenovoFlex", os_name="windows",
               running=[mc.Job("DS9:S02E13", mc.SENDING, "1.0 of 2.0 GiB"),
                        mc.Job("DS9:S02E07", "delivery", "encode")], queued=[], medians={})
    me, flex = mc.read_all(devices, me="LEGION-2")
    assert me.state == "receiving" and len(me.queued) == 1
    assert me.describe().startswith("Lenovo-Legion-5 — receiving DS9:S02E12 receiving hand-off (19.0 of 382.2 GiB")
    assert flex.state == "running"                                  # other work besides the copy
    flex.running = flex.running[:1]
    assert flex.state == "sending"


def test_estimate_counts_only_what_that_machine_has_measured():
    est = mc.estimate(["video-quality", "encode-final", "qc-report"], {"video-quality": 11000, "encode-final": 7800})
    assert est.seconds == 18800 and est.unmeasured == ["qc-report"]
    assert est.text() == "about 5 h 13 min plus qc-report (never run there)"
    assert mc.estimate(["remux"], {}).text() == "no estimate: it has not run these steps before"
    assert mc.estimate([], {}).text() == "nothing left to run"


@pytest.fixture
def shared(tmp_path):
    (tmp_path / "share").mkdir()
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "Legion", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "shared_root": str(tmp_path / "share")})
    return Services(prof)


def test_services_publish_this_machine_with_its_own_stage_medians(shared):
    t = shared.timings()
    for v in (100.0, 300.0, 200.0):
        t.record("remux", v)
    assert shared.publish_machine_status([], [mc.Job("DS9:S01E03", "delivery")])
    (me,) = shared.machines()
    assert me.mine and me.machine == "Legion" and me.medians == {"remux": 200.0} and len(me.queued) == 1


def test_no_shared_folder_means_nothing_published(tmp_path):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m")})
    svc = Services(prof)
    assert svc.publish_machine_status([], []) is False and svc.machines() == []


@pytest.mark.gui
def test_machines_view_fills_from_a_background_read_on_the_window_thread(qtbot, tmp_path):
    from PySide6.QtCore import QThread

    from fstk.ui.machines_view import MachinesView

    seen = []

    def loader():
        seen.append(threading.current_thread() is threading.main_thread())
        return [mc.MachineStatus("A-1", "LenovoFlex", updated_utc=datetime.now(UTC).isoformat())]

    view = MachinesView(loader)
    qtbot.addWidget(view)
    shown = []
    orig = view.show_statuses
    view.show_statuses = lambda rows: (shown.append(QThread.currentThread() is view.thread()), orig(rows))
    view.refresh()
    qtbot.waitUntil(lambda: view.tree.topLevelItemCount() == 1, timeout=3000)
    assert seen == [False] and shown == [True]          # read off the window thread, shown on it
    assert view.tree.topLevelItem(0).text(1) == "idle" and "Free now: LenovoFlex" in view.note.text()


@pytest.mark.gui
def test_handoff_window_offers_other_machines_with_their_estimate(qtbot):
    from fstk.ui.machines_view import HandoffDialog

    now = datetime.now(UTC).isoformat()
    me = mc.MachineStatus("LEGION-2", "Lenovo-Legion-5", updated_utc=now, mine=True)
    flex = mc.MachineStatus("FLEX-1", "LenovoFlex", updated_utc=now)
    rows = [(me, mc.estimate(["encode-final"], {"encode-final": 7200})),
            (flex, mc.estimate(["encode-final"], {"encode-final": 18000}))]
    dlg = HandoffDialog("DS9:S02E05", "delivery", rows)
    qtbot.addWidget(dlg)
    assert dlg.tree.topLevelItem(0).text(3) == "about 2 h" and dlg.tree.topLevelItem(1).text(3) == "about 5 h"
    assert not dlg.go.isEnabled()
    dlg.tree.topLevelItem(0).setSelected(True)                 # this machine cannot be chosen
    assert not dlg.chosen
    dlg.tree.topLevelItem(1).setSelected(True)
    assert dlg.chosen == "FLEX-1" and dlg.go.isEnabled() and dlg.go.text() == "Hand off to LenovoFlex"
    assert not dlg.send_media.isChecked()                       # no media here: nothing offered by default
    with_media = HandoffDialog("DS9:S02E05", "delivery", rows, media_gib=412.3)
    qtbot.addWidget(with_media)
    assert with_media.send_media.isChecked() and "412.3 GiB" in with_media.send_media.text()
    assert with_media.media_way.currentData() == "direct" and with_media.media_way.isEnabled()   # ADR 0014
    assert [with_media.media_way.itemData(i) for i in range(with_media.media_way.count())] == ["direct", "share"]
    with_media.send_media.setChecked(False)
    assert not with_media.media_way.isEnabled()


def test_the_estimate_covers_what_is_left_of_the_next_run(shared):
    from fstk.catalog.index import CatalogIndex

    entry = CatalogIndex.load().find("DS9", 2, 18)
    shared.create_from_catalog(entry, actor="op")
    kind, stages = shared.remaining_stages("DS9:S02E18")
    assert kind == "intake" and stages[0] == "archive-download" and "stack-reference" in stages
    shared.publish_machine_status([], [])
    kind, rows = shared.handoff_estimates("DS9:S02E18")
    (ms, est), = rows
    assert ms.mine and est.unmeasured == stages


# ------------------------------------------------------------------------ idle machines and waiting work
def _status(device, *, mine=False, running=(), queued=(), stale=False, awaiting=()):
    updated = datetime.now(UTC) - (timedelta(hours=1) if stale else timedelta())
    return mc.MachineStatus(device, device.split("-")[0], updated_utc=updated.isoformat(), mine=mine,
                            running=[mc.Job(e, "delivery") for e in running],
                            queued=[mc.Job(e, "delivery", source=s) for e, s in queued],
                            stale=stale, awaiting=list(awaiting))


def test_an_idle_machine_is_offered_the_episode_that_would_wait_longest():
    me = _status("Legion-1", mine=True, running=["DS9:S02E10"], queued=[("DS9:S02E11", "queue"), ("DS9:S02E12", "queue")])
    flex, mac = _status("Flex-1"), _status("Mac-1")
    offers = mc.idle_offers([me, flex, mac])
    assert [(o.episode, o.device) for o in offers] == [("DS9:S02E12", "Flex-1"), ("DS9:S02E12", "Mac-1")]
    assert offers[0].behind == 2
    assert offers[0].text() == "Flex is idle and S02E12 is waiting behind 2 other jobs here."


def test_no_offer_unless_work_really_waits_and_the_other_machine_is_free():
    busy_flex = _status("Flex-1", running=["DS9:S03E01"])
    cases = {
        "this machine idle": [_status("Legion-1", mine=True, queued=[("DS9:S02E11", "queue")]), _status("Mac-1")],
        "nothing waiting": [_status("Legion-1", mine=True, running=["DS9:S02E10"]), _status("Mac-1")],
        "peer busy": [_status("Legion-1", mine=True, running=["DS9:S02E10"], queued=[("DS9:S02E11", "queue")]), busy_flex],
        "peer has its own queue": [_status("Legion-1", mine=True, running=["DS9:S02E10"], queued=[("DS9:S02E11", "queue")]),
                                   _status("Mac-1", queued=[("DS9:S03E02", "queue")])],
        "peer not heard from": [_status("Legion-1", mine=True, running=["DS9:S02E10"], queued=[("DS9:S02E11", "queue")]),
                                _status("Mac-1", stale=True)],
        "peer waits for a person": [_status("Legion-1", mine=True, running=["DS9:S02E10"],
                                            queued=[("DS9:S02E11", "queue")]),
                                    _status("Mac-1", awaiting=[{"episode": "DS9:S03E02", "review": "av"}])],
    }
    for why, statuses in cases.items():
        assert mc.idle_offers(statuses) == [], why


def test_the_running_episodes_own_later_item_and_runs_waiting_for_media_are_not_offered():
    me = _status("Legion-1", mine=True, running=["DS9:S02E10"],
                 queued=[("DS9:S02E10", "queue"), ("DS9:S02E13", "handoff"), ("DS9:S02E11", "queue")])
    assert [o.episode for o in mc.idle_offers([me, _status("Mac-1")])] == ["DS9:S02E11"]
    assert mc.idle_offers([me, _status("Mac-1")], handed={"DS9:S02E11"}) == []


@pytest.mark.gui
def test_machines_view_shows_the_offer_and_reports_the_choice(qtbot):
    from fstk.ui.machines_view import MachinesView

    view = MachinesView(list)
    qtbot.addWidget(view)
    view.show()
    assert view.offer_row.isHidden()
    offer = mc.IdleOffer("DS9:S02E12", "Flex-1", "Flex", 1)
    view.show_offer(offer)
    assert view.offer_row.isVisible() and "Flex is idle and S02E12 is waiting" in view.offer_text.text()
    with qtbot.waitSignal(view.offer_accepted) as accepted:
        view.offer_go.click()
    assert accepted.args == ["DS9:S02E12"]
    with qtbot.waitSignal(view.offer_dismissed) as dismissed:
        view.offer_no.click()
    assert dismissed.args == ["DS9:S02E12", "Flex-1"] and view.offer_row.isHidden()
    view.show_offer(None)
    assert view.offer_row.isHidden()


def test_a_machine_rings_another_and_only_that_one_hears_it(tmp_path):
    """Owner 2026-12-09: a hand-off reached its target only at the target's next 60 s beat (20 s and more). The
    sender rings a doorbell in its own folder; the target looks at the doorbells addressed to it every 2 s."""
    import os
    import time

    from fstk.workspace.shared import SharedTree

    (tmp_path / "share").mkdir()

    def tree(name):
        return SharedTree(Profile.from_dict({"schema": SCHEMA, "machine": name, "os": "linux",
                                             "data_root": str(tmp_path / name / "d"),
                                             "media_root": str(tmp_path / name / "m"),
                                             "shared_root": str(tmp_path / "share")},
                                            path=tmp_path / name / "machine.json"))

    legion, flex, mac = tree("Legion"), tree("Flex"), tree("Mac")
    assert flex.doorbells()[legion.device] == 0                      # nobody has rung yet
    legion.ring(flex.device, why="handoff")
    first = flex.doorbells()[legion.device]
    assert first and mac.doorbells()[legion.device] == 0            # only the machine it was meant for
    bell = legion.devices / legion.device / f"doorbell-{flex.device}.json"
    assert bell.is_file() and not list((flex.devices / flex.device).glob("doorbell-*"))   # in the sender's folder
    os.utime(bell, ns=(first - 10**9, first - 10**9))                # make the second ring's time differ for sure
    time.sleep(0.01)
    legion.ring(flex.device, why="handoff")
    assert flex.doorbells()[legion.device] != first - 10**9
    legion.ring(legion.device, why="self")                          # never rings itself
    assert not (legion.devices / legion.device / f"doorbell-{legion.device}.json").exists()
    from fstk.core.identity import EpisodeId

    assert legion.doorbells()[flex.device] == 0
    flex.decline(EpisodeId.parse("DS9:S02E25"), source=legion.device, handoff={"utc": "x"}, actor="op")
    assert legion.doorbells()[flex.device]                          # a "no thanks" rings the sender back
