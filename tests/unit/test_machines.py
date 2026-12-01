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
