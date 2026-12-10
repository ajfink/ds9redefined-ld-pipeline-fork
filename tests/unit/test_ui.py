from __future__ import annotations

import json
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.v38 import import_v38
from fstk.ui.services import Services
from fstk.workflow.engine import PLAN_SCHEMA, EpisodeWorkspace

FIX = Path(__file__).parents[1] / "fixtures" / "v38" / "manifests"
EP = EpisodeId.parse("DS9:S01E20")


@pytest.fixture
def services(tmp_path):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux",
                              "data_root": str(tmp_path / "data"), "media_root": str(tmp_path / "media"),
                              "limits": {"min_free_gb": 0.001}})
    EpisodeWorkspace(prof, EP).store.create(import_v38(json.loads((FIX / "S01E20.json").read_text())),
                                            by="t", reason="fixture")
    return Services(prof)


def queue_idle(w) -> bool:
    """Every run goes through the queue (ADR 0009): a run is over when the queue has nothing running or waiting."""
    if w.queue_runner.busy() or any(i.status in ("queued", "running", "held") for i in w.queue_runner.store.items):
        return False
    # the run's last signals (finished, review count, log lines) were posted before its thread ended; let the window
    # take them before the test looks (a quicker start made "Reviews (1)" race the check)
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()
    return True


def review_plan(tmp_path) -> Path:
    import tests.unit.test_engine  # noqa: F401  (registers the t-* test stages)

    p = tmp_path / "plan.json"
    p.write_text(json.dumps({"schema": PLAN_SCHEMA, "episode": "DS9:S01E20", "job": "rv",
                             "steps": [{"id": "r", "stage": "t-review", "params": {}, "after": []}]}))
    return p


def test_services_browse_and_review_flow(services, tmp_path):
    assert services.episodes() == [EP]
    rows = {r.key: r for r in services.manifest_rows("S01E20")}
    assert rows["stack.frames"].value == "83335" and rows["stack.frames"].origin == "v38"
    assert not rows["video.head_trim"].set
    _, state = services.run_plan(review_plan(tmp_path), actor="op")
    assert state["steps"]["r"]["status"] == "awaiting-review"
    pending = services.pending_reviews("S01E20")
    assert len(pending) == 1 and pending[0].review == "t-evidence" and pending[0].evidence
    services.decide("S01E20", pending[0], decision="APPROVED", note="checked the sheet", actor="op")
    _, state = services.run_plan(review_plan(tmp_path), actor="op")
    assert state["steps"]["r"]["status"] == "passed"
    assert services.pending_reviews("S01E20") == []


@pytest.mark.gui
def test_main_window_smoke(services, tmp_path, qtbot):
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert w.episodes.count() == 1 and w.title.text().startswith("DS9:S01E20")
    assert 0 < w.values.rowCount() < 114                                     # set fields only, by default
    w.details.show_empty.setChecked(True)
    assert w.values.rowCount() > 60                                          # every declared field
    w.details.search.setText("frames")
    assert 0 < w.values.rowCount() < 20
    w.start_plan(str(review_plan(tmp_path)))
    qtbot.waitUntil(lambda: queue_idle(w), timeout=10000)
    assert w.tabs.tabText(w.tabs.indexOf(w.review_page)) == "Reviews (1)"
    assert "step-awaiting-review" in w.log.toPlainText()


@pytest.mark.gui
def test_progress_panel_follows_a_run_and_persists(services, tmp_path, qtbot):
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert w.progress_panel.table.rowCount() == 0 and w.progress_panel.runs.isHidden()
    w.start_plan(str(review_plan(tmp_path)))                        # it goes through the queue (ADR 0009)
    assert w.tracker is not None and w.progress_panel.table.rowCount() == 1   # its steps show at once
    qtbot.waitUntil(lambda: queue_idle(w), timeout=10000)
    panel = w.progress_panel
    assert panel.table.item(0, 1).text() == "needs you"
    assert "waiting for you" in panel.headline.text().lower()
    assert not w.pause_button.isEnabled() and w.pause_button.isHidden()       # Pause/Cancel only while running
    assert "waiting for you" in w.banner.text().lower() and not w.banner.isHidden()
    # reopening the app later: the saved job state is shown without running anything
    w2 = MainWindow(services, actor="op")
    qtbot.addWidget(w2)
    assert "waiting for you" in w2.progress_panel.headline.text().lower()
    assert w2.progress_panel.table.rowCount() == 1
    assert "needs you" in w2.episodes.item(0).text()                         # the episode list says so too


@pytest.mark.gui
def test_pause_button_drives_the_engine(services, tmp_path, qtbot):
    from fstk.tools.process import PAUSE
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.start_plan(str(review_plan(tmp_path)))
    qtbot.waitUntil(lambda: w._shown_engine() is not None or queue_idle(w), timeout=5000)
    if w._shown_engine() is not None:                     # the Progress tab's Pause drives the queue's run
        w.toggle_pause()
        assert PAUSE.is_paused and w.pause_button.text() == "Resume"
        w.toggle_pause()
        assert not PAUSE.is_paused
    qtbot.waitUntil(lambda: queue_idle(w), timeout=10000)
    assert not PAUSE.is_paused


@pytest.mark.gui
def test_dead_runs_show_interrupted_not_running(services, tmp_path, qtbot):
    from fstk.ui.app import MainWindow

    plan = review_plan(tmp_path)
    services.run_plan(plan, actor="op")
    state_path = services.workspace("DS9:S01E20").job_dir("rv") / "state.json"
    state = json.loads(state_path.read_text())
    state["steps"]["r"]["status"] = "running"            # as left behind by a closed app
    state_path.write_text(json.dumps(state))
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert w.progress_panel.table.item(0, 1).text() == "interrupted"
    assert "interrupted" in w.progress_panel.headline.text()


def test_episode_status_follows_the_queue(services):
    """The episode list reads the queue: running with its live %, waiting, or the item that stopped."""
    from fstk.workflow.queue import FAILED, QUEUED, RUNNING, STOPPED

    store = services.queue_store()
    item = store.add("DS9:S01E20", "intake")
    assert services.episode_status("S01E20") == ("waiting in queue", "quiet")
    item.status, item.job, item.progress, item.step = RUNNING, "q1", 0.42, "download: x"
    store.save()
    assert services.episode_status("S01E20") == ("running intake 42%", "busy")
    item.status, item.step = FAILED, ""
    store.save()
    assert services.episode_status("S01E20") == ("intake failed", "bad")
    item.status = STOPPED
    store.save()
    assert services.episode_status("S01E20") == ("intake stopped", "warn")
    item.status = QUEUED
    store.save()
    assert services.episode_status("S01E20") == ("waiting in queue", "quiet")


@pytest.mark.gui
def test_the_progress_tab_follows_a_queue_run_live(services, qtbot):
    """A queue item running in this process shows its own live tracker (steps, %), not a saved snapshot, and the
    episode list says it is running; when the item settles both go back to its saved result."""
    import tests.unit.test_engine  # noqa: F401  (registers the t-* stages)
    from fstk.ui.app import MainWindow
    from fstk.workflow.engine import PLAN_SCHEMA
    from fstk.workflow.progress import ProgressTracker
    from fstk.workflow.queue import REVIEW, RUNNING

    plan = {"schema": PLAN_SCHEMA, "episode": "DS9:S01E20", "job": "q1",
            "steps": [{"id": "a", "stage": "t-compute", "params": {}, "after": []}]}
    job_dir = services.workspace("DS9:S01E20").job_dir("q1")
    job_dir.mkdir(parents=True)
    (job_dir / "plan.json").write_text(json.dumps(plan))
    state = {"created_utc": "2026-11-29T01:00:00+00:00",
             "steps": {"a": {"status": "running", "started_utc": "2026-11-29T01:00:01+00:00"}}}
    (job_dir / "state.json").write_text(json.dumps(state))

    store = services.queue_store()
    item = store.add("DS9:S01E20", "intake")
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert "waiting in queue" in w.episodes.item(0).text()
    assert "waiting in the queue" in w.progress_panel.detail.text()   # the saved result, not a run

    tracker = ProgressTracker(plan)
    tracker.on_event({"kind": "step-start", "step": "a"})
    tracker.on_event({"kind": "progress", "step": "a", "fraction": 0.42, "message": "downloading"})
    w.queue_runner.trackers[item.id] = tracker
    item.status, item.job, item.progress, item.step = RUNNING, "q1", 0.42, "download: 2.53/2.30 GiB"
    store.save()
    w._queue_changed(item.id)                                  # the queue started this item

    assert w.progress_panel.tracker is tracker and w.tracker is tracker
    assert w.progress_panel.table.item(0, 1).text() == "running"
    assert w.progress_panel.bars["a"].value() == 420
    assert not w.pause_button.isHidden() and not w.progress_panel.allow_restart   # Pause/Cancel drive the queue run
    assert "running in the queue (intake)" in w.progress_panel.detail.text()
    assert "running intake 42%" in w.episodes.item(0).text()

    tracker.on_event({"kind": "progress", "step": "a", "fraction": 0.75, "message": "downloading"})
    w._queue_changed(item.id)                                  # every later event refreshes the same view
    assert w.progress_panel.bars["a"].value() == 750
    assert w.progress_panel.tracker is tracker

    state["steps"]["a"] = {"status": "awaiting-review", "started_utc": state["steps"]["a"]["started_utc"],
                           "finished_utc": "2026-11-29T01:05:00+00:00", "issues": ["look at this"]}
    (job_dir / "state.json").write_text(json.dumps(state))
    item.status = REVIEW
    store.save()
    w._queue_finished("DS9:S01E20", "intake", REVIEW, "a")

    assert w.progress_panel.tracker is not tracker              # back to the saved result
    assert "waiting for you" in w.progress_panel.headline.text().lower()
    assert w.progress_panel.allow_restart
    assert "needs you" in w.episodes.item(0).text()


@pytest.mark.gui
def test_refresh_icon_appears_for_space_blocked_steps_and_applies_to_all(services, tmp_path, qtbot):
    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    plan = {"job": "jx", "episode": "DS9:S01E20",
            "steps": [{"id": "a", "stage": "efm-decode"}, {"id": "b", "stage": "stack-reference"},
                      {"id": "c", "stage": "efm-select"}]}
    t = ProgressTracker(plan)
    calls = []
    services.recheck_space = lambda ep, job, **kw: calls.append((ep, job)) or {}
    w.tracker = t
    w.progress_panel.set_tracker(t)
    space = "SPACE FAIL | target=Z:\\x | free=88.7 GiB"
    t.on_event({"kind": "step-blocked", "step": "a", "issues": [space]})
    t.on_event({"kind": "step-blocked", "step": "b", "issues": [space]})
    t.on_event({"kind": "step-blocked", "step": "c", "issues": ["needs video.frames"]})
    w.progress_panel.refresh()
    p = w.progress_panel
    assert p.table.columnCount() == 6 and p.table.horizontalHeaderItem(5).text() == "What it is doing"
    assert not p.refresh_buttons["a"].isHidden() and not p.refresh_buttons["b"].isHidden()
    assert p.refresh_buttons["c"].isHidden()
    got = []
    p.space_refresh.connect(lambda: got.append(1))
    p.refresh_buttons["b"].click()
    assert got == [1] and calls == [("DS9:S01E20", "jx")]     # one recheck covers every blocked step
    p.set_tracker(t)                    # (the app reloads saved state after an offline recheck)
    t.on_event({"kind": "step-unblocked", "step": "a"})
    t.on_event({"kind": "step-unblocked", "step": "b"})
    p.refresh()
    assert p.refresh_buttons["a"].isHidden() and p.refresh_buttons["b"].isHidden()
    assert p.table.item(0, 1).text() == "pending"                 # not run yet


def test_a_job_running_in_another_process_is_reported_not_edited(services, tmp_path):
    import os
    import socket

    import pytest as _pytest

    from fstk.core.errors import FstkError

    services.run_plan(review_plan(tmp_path), actor="op")
    lock = services.workspace("DS9:S01E20").job_dir("rv") / ".job.lock"
    assert services.job_runner("DS9:S01E20", "rv") is None
    from fstk.core.timeutil import utc_now_iso

    lock.write_text(f"pid={os.getpid()} host={socket.gethostname()} started_utc={utc_now_iso()} purpose=x\n")
    assert services.job_runner("DS9:S01E20", "rv") == os.getpid()
    with _pytest.raises(FstkError, match="another FromStunToKill window"):
        services.recheck_space("DS9:S01E20", "rv")


def test_live_foreign_run_keeps_running_steps_running():
    from fstk.workflow.progress import ProgressTracker

    t = ProgressTracker({"steps": [{"id": "a", "stage": "capture-inventory"}]})
    t.load_state({"steps": {"a": {"status": "running"}}}, live=True)
    assert t.steps["a"].status == "running"
    t.load_state({"steps": {"a": {"status": "running"}}})
    assert t.steps["a"].status == "interrupted"


@pytest.mark.gui
def test_refresh_icons_stay_hidden_on_unblocked_rows_when_the_window_is_shown(services, qtbot):
    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show()
    plan = {"job": "jx", "episode": "DS9:S01E20",
            "steps": [{"id": "a", "stage": "efm-decode"}, {"id": "b", "stage": "capture-inventory"}]}
    t = ProgressTracker(plan)
    w.tracker = t
    w.progress_panel.set_tracker(t)
    t.on_event({"kind": "step-blocked", "step": "a", "issues": ["SPACE FAIL | x"]})
    t.on_event({"kind": "step-passed", "step": "b"})
    w.progress_panel.refresh()
    qtbot.wait(200)                                     # let the table run its layout passes
    p = w.progress_panel
    assert p.refresh_buttons["a"].isVisible() and not p.refresh_buttons["b"].isVisible()


def test_closing_the_window_mid_run_asks_then_stops_the_run(services, monkeypatch):
    from PySide6.QtCore import QEvent
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QApplication, QMessageBox

    from fstk.ui.app import MainWindow

    QApplication.instance() or QApplication([])
    win = MainWindow(services)
    idle = QCloseEvent()
    win.closeEvent(idle)
    assert idle.isAccepted()                                  # nothing running: closes straight away

    class FakeThread:
        def __init__(self):
            self.calls = []

        def quit(self):
            self.calls.append("quit")

        def wait(self, ms):
            self.calls.append("wait")
            return True

    class FakeEngine:
        def __init__(self):
            import threading

            self.cancel = threading.Event()
            self.resumed = False

        def resume(self):
            self.resumed = True

    win.thread, win.worker = FakeThread(), type("W", (), {"engine": FakeEngine()})()
    answers = iter(["Keep running", "Stop and close"])
    monkeypatch.setattr(QMessageBox, "exec", lambda self: None)
    monkeypatch.setattr(QMessageBox, "clickedButton",
                        lambda self: next(b for b in self.buttons() if b.text() == next_answer[0]))
    next_answer = [next(answers)]
    keep = QCloseEvent()
    win.closeEvent(keep)
    assert not keep.isAccepted() and not win.worker.engine.cancel.is_set()
    next_answer[0] = next(answers)
    stop = QCloseEvent()
    win.closeEvent(stop)
    assert stop.isAccepted() and win.worker.engine.cancel.is_set() and win.thread.calls == ["quit", "wait"]
    assert QEvent  # (import kept for Qt type clarity)


def _settings_dialog(services, episode=None):
    from PySide6.QtWidgets import QApplication

    from fstk.ui.settings import SettingsDialog

    QApplication.instance() or QApplication([])
    services._encoders = {"libx265", "libx264", "libsvtav1", "ffv1"}
    return SettingsDialog(services, episode, None, actor="op")


def test_settings_defaults_scope_saves_to_the_profile(services, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(services.profile, "save", lambda *a, **k: None)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: pytest.fail(f"warning: {a[2]}"))
    dlg = _settings_dialog(services)
    v = dlg.video
    assert v.values()["encoder"] == "x265-10" and v.values()["quality"] == 14 and v.values()["tune"] == "grain"
    assert not v.tune.isEnabled()                                    # x265: grain is permanent
    v.encoder.setCurrentIndex(v.encoder.findData("av1-10"))
    assert v.values()["chroma"] == "420" and v.chroma.count() == 1      # SVT-AV1 is 4:2:0 only
    v.quality.setValue(v.quality.value() + 2)                          # two steps towards higher quality
    assert v.values()["quality"] == 18
    dlg.audio.compat.setChecked(False)
    dlg.operator.setText("Andy")
    dlg.save()
    assert services.profile.output["video"]["encoder"] == "av1-10"
    assert services.profile.output["audio"]["compat"] is False
    assert services.app_prefs()["operator"] == "Andy"


def test_settings_episode_scope_overrides_then_returns_to_defaults(services, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: pytest.fail(f"warning: {a[2]}"))
    dlg = _settings_dialog(services, "S01E20")
    dlg.scope.setCurrentIndex(1)
    assert dlg.video.use_defaults.isChecked() and not dlg.pages["General"].isEnabled()
    dlg.audio.use_defaults.setChecked(False)
    codec, rate = dlg.audio.rows["stereo"]
    codec.setCurrentIndex(codec.findData("opus"))
    assert rate.isEnabled() and rate.currentData() == 192
    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: asked.append(1) or QMessageBox.StandardButton.No)
    dlg.save()
    own = services.project_output("S01E20")
    assert own["audio"]["stereo_codec"] == "opus" and "video" not in own
    assert asked == [1] and services.has_encode("S01E20")             # the imported episode is already encoded
    assert "Opus 192 kb/s" in services.output_summary("S01E20")["audio"]
    dlg = _settings_dialog(services, "S01E20")
    dlg.scope.setCurrentIndex(1)
    assert not dlg.audio.use_defaults.isChecked()
    dlg.audio.use_defaults.setChecked(True)
    dlg.save()
    assert services.project_output("S01E20") == {}


def test_reencode_plan_runs_only_encode_onwards(services):
    ws = services.workspace("S01E20")
    if not ws.store.load().artifact("padfixed_video"):
        with ws.store.transaction(by="t", reason="fixture") as m:
            m.set_artifact("padfixed_video", root="out", name="S01E20-23.976-padfixed-video.mkv")
    plan = json.loads(services.write_reencode_plan("S01E20").read_text())
    assert [s["stage"] for s in plan["steps"]] == ["encode-final", "remux", "qc-report", "episode-report"]


@pytest.mark.gui
def test_approving_a_review_carries_the_job_on(services, tmp_path, qtbot, monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    from fstk.ui.app import MainWindow

    services.run_plan(review_plan(tmp_path), actor="op")                     # stops at the review
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    assert w.reviews.count() == 1
    w.reviews.setCurrentRow(0)
    monkeypatch.setattr(QInputDialog, "getMultiLineText", staticmethod(lambda *a, **k: ("looked fine", True)))
    started = []
    monkeypatch.setattr(w, "start_plan", lambda path: started.append(path) or True)
    monkeypatch.setattr(w, "ask_redo", lambda name: False)
    w.decide("REJECTED")
    assert started == [] and "redone the next time" in w.banner.text()       # "Later": nothing restarts now
    w.reviews.setCurrentRow(0)                                                # the refresh cleared the selection
    w.decide("APPROVED")
    assert len(started) == 1 and started[0].endswith("plan.json")             # the saved plan of the job
    assert "continuing" in w.banner.text() and not w.banner.isHidden()             # the main window says so
    started.clear()
    w._running_plan = str(tmp_path / "plans" / "rv" / "plan.json")             # this job is running: it picks it up
    monkeypatch.setattr(w.services, "job_plan_path", lambda ep, job: tmp_path / "plans" / job / "plan.json")
    w.thread = object()
    assert w.continue_job("rv") is True and started == [] and "picks it up" in w.banner.text()
    w.thread = None


@pytest.mark.gui
def test_work_started_from_the_episode_view_goes_through_the_queue_once(services, tmp_path, qtbot):
    """ADR 0009 (Flex 2026-11-30): a run started in the episode view takes its place in the queue and starts at once
    when there is room; starting it again while it is there adds nothing; the end of the run is announced."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("DS9:S01E20")
    plan = str(review_plan(tmp_path))
    assert w.start_plan(plan) is True
    assert w.start_plan(plan) is not None                                  # pressed again while it is there
    items = [i for i in w.queue_runner.store.items if i.episode == "DS9:S01E20"]
    assert len(items) == 1 and items[0].kind == "run" and items[0].plan == plan
    qtbot.waitUntil(lambda: queue_idle(w) and "rv" in services.jobs("S01E20"), timeout=20000)
    assert services.job_state("S01E20", "rv")["steps"]["r"]["status"] == "awaiting-review"
    qtbot.waitUntil(lambda: "Waiting for you" in w.banner.text(), timeout=5000)
    assert w.tabs.currentWidget() is w.review_page and w.reviews.currentRow() == 0


@pytest.mark.gui
def test_another_episode_joins_the_queue_and_a_running_one_is_not_started_twice(services, tmp_path, qtbot,
                                                                                 monkeypatch):
    from fstk.manifest.model import Manifest
    from fstk.ui.app import MainWindow
    from fstk.workflow.engine import EpisodeWorkspace
    from fstk.workflow.queue import RUNNING

    other = EpisodeId.parse("DS9:S01E21")
    EpisodeWorkspace(services.profile, other).store.create(Manifest.new(other, title="t"), by="t", reason="test")
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    store = w.queue_runner.store
    busy = store.add("DS9:S01E20", "delivery")                  # the queue is running S01E20's delivery
    busy.status, busy.step = RUNNING, "encode"
    w.queue_runner._acquire_runner_lock()                       # this window runs the queue (it holds its lock)
    monkeypatch.setattr(w.queue_runner, "start", lambda: None)
    told = []
    monkeypatch.setattr("fstk.ui.app.QMessageBox.information", lambda *a: told.append(a[2]))

    w.select_episode("DS9:S01E20")
    w.run_delivery()                                            # its own second run: says where it is
    assert told and "already in the queue: delivery, running (encode), place 1 of 1" in told[0]
    assert [i.episode for i in store.items] == ["DS9:S01E20"]

    p = tmp_path / "intake.json"
    p.write_text(json.dumps({"schema": PLAN_SCHEMA, "episode": "DS9:S01E21", "job": "intake-ds9-s01e21-x",
                             "steps": [{"id": "r", "stage": "t-review", "params": {}, "after": []}]}))
    import tests.unit.test_engine  # noqa: F401
    monkeypatch.setattr(services, "write_intake_plan", lambda ep, **kw: p)
    w.select_episode("DS9:S01E21")
    w.run_intake()                                              # another episode: takes its place in the queue
    mine = [i for i in store.items if i.episode == "DS9:S01E21"]
    assert len(mine) == 1 and mine[0].kind == "intake" and mine[0].plan == str(p)
    busy.status = "done"
    store.save()


@pytest.mark.gui
def test_approval_really_resumes_and_finishes_the_job(services, tmp_path, qtbot, monkeypatch):
    from PySide6.QtWidgets import QInputDialog

    from fstk.ui.app import MainWindow

    services.run_plan(review_plan(tmp_path), actor="op")
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    w.reviews.setCurrentRow(0)
    monkeypatch.setattr(QInputDialog, "getMultiLineText", staticmethod(lambda *a, **k: ("looked fine", True)))
    w.decide("APPROVED")
    qtbot.waitUntil(lambda: queue_idle(w), timeout=20000)
    assert services.job_state("S01E20", "rv")["steps"]["r"]["status"] == "passed"
    assert services.pending_reviews("S01E20") == []


@pytest.mark.gui
def test_delivery_window_approval_carries_the_job_on(services, tmp_path, qtbot, monkeypatch):
    """The delivery A/V window's own "Approve delivery" must continue the job like the Reviews-tab button."""
    import dataclasses
    import json

    from fstk.ui.app import MainWindow

    services.run_plan(review_plan(tmp_path), actor="op")
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    waiting = [dataclasses.replace(p, review="delivery") for p in services.pending_reviews("S01E20")]
    assert waiting
    monkeypatch.setattr(services, "pending_reviews", lambda episode: waiting)
    started = []
    monkeypatch.setattr(w, "start_plan", lambda path: started.append(path) or True)
    for decision, expect in (("REJECTED", 0), ("APPROVED", 1)):
        f = tmp_path / f"{decision}.json"
        f.write_text(json.dumps({"decision": decision}), encoding="utf-8")
        w.on_delivery_decided(str(f))
        assert len(started) == expect
    assert started[0].endswith("plan.json")


def test_only_the_newest_job_s_review_is_offered(services, tmp_path):
    """Two jobs waiting on the same review: the older one's evidence is out of date, so only the newest is listed."""
    import json as _json

    old = review_plan(tmp_path)
    services.run_plan(old, actor="op")
    newer = tmp_path / "plan2.json"
    newer.write_text(_json.dumps({**_json.loads(old.read_text()), "job": "rw"}))
    services.run_plan(newer, actor="op")
    assert {j for j in services.jobs("S01E20")} >= {"rv", "rw"}
    pending = services.pending_reviews("S01E20")
    assert [p.job for p in pending] == ["rw"]


def test_a_newer_job_that_passed_a_review_settles_the_older_job_s(services, tmp_path):
    """Mac 2026-11-28: the new delivery passed DVD alignment, but the old job's review was still offered; approving
    it tried to resume a job made by an older app and died with "unknown stage". A settled newer stage hides it."""
    import json as _json

    old = review_plan(tmp_path)
    services.run_plan(old, actor="op")
    newer = tmp_path / "plan2.json"
    newer.write_text(_json.dumps({**_json.loads(old.read_text()), "job": "rw"}))
    services.run_plan(newer, actor="op")
    pending = services.pending_reviews("S01E20")
    assert [p.job for p in pending] == ["rw"]
    services.decide("S01E20", pending[0], decision="APPROVED", note="looked right", actor="op")
    services.run_plan(newer, actor="op")                      # rw's step is passed now
    assert services.job_state("S01E20", "rw")["steps"]["r"]["status"] == "passed"
    assert services.job_state("S01E20", "rv")["steps"]["r"]["status"] == "awaiting-review"
    assert services.pending_reviews("S01E20") == []


def test_a_state_file_being_replaced_does_not_break_the_review_scan(services, monkeypatch):
    """CP149: a queue event scanned reviews while the engine replaced state.json; the PermissionError took the
    window down. A tick that cannot read a job's state skips it, and the next event rebuilds the list."""
    from fstk.core.fsio import atomic_write_json

    ws = services.workspace("S01E20")
    atomic_write_json(ws.job_dir("busy") / "state.json", {"steps": {}})

    def busy(episode, job):
        raise PermissionError(13, "sharing violation", "state.json")

    monkeypatch.setattr(services, "job_state", busy)
    assert services.pending_reviews("S01E20") == []           # no raise: the window survives


def test_restart_from_an_older_app_s_plan_is_refused_before_anything_changes(services):
    """A job whose plan names a stage this version no longer has cannot run: say so instead of dying mid-start."""
    from fstk.core.errors import FstkError
    from fstk.core.fsio import atomic_write_json

    ws = services.workspace("S01E20")
    atomic_write_json(ws.job_dir("old-1") / "plan.json", {
        "schema": "fstk-workflow-plan-v1", "episode": "DS9:S01E20", "job": "old-1",
        "steps": [{"id": "pad-audit", "stage": "pad-audit", "after": [], "params": {}},
                  {"id": "frame-fixes", "stage": "t-compute", "after": ["pad-audit"], "params": {}}]})
    atomic_write_json(ws.job_dir("old-1") / "state.json", {
        "schema": "fstk-workflow-state-v1", "job": "old-1", "episode": "DS9:S01E20", "plan_digest": "x",
        "created_utc": "2026-11-24T00:00:00+00:00",
        "steps": {"pad-audit": {"status": "blocked", "stage": "pad-audit"},
                  "frame-fixes": {"status": "blocked", "stage": "t-compute"}}})
    with pytest.raises(FstkError, match="pad-audit"):
        services.restart_from("S01E20", "old-1", "frame-fixes", "op")
    assert services.job_state("S01E20", "old-1")["steps"]["frame-fixes"]["status"] == "blocked"


@pytest.mark.gui
def test_reviews_tab_shows_the_stage_pictures_not_a_file_list(services, tmp_path, qtbot):
    from PIL import Image

    from fstk.ui.app import MainWindow
    from fstk.ui.services import PendingReview

    sheet = tmp_path / "sheet.png"
    Image.new("RGB", (500, 400), (40, 90, 160)).save(sheet)
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"review_summary": "two spots", "review_view": {
        "verdict": "LOOKS GOOD", "tone": "good", "headline": "All 2 picture spot checks agree.", "duration_s": 100.0,
        "timeline": [{"start_s": 0, "end_s": 100, "tone": "info", "label": "act 1"}], "sheet": "sheet.png",
        "how_to_look": "Press Blink.",
        "spots": [{"time_s": 10, "label": "act 1: start", "verdict": "agrees", "tone": "good",
                   "views": [{"name": "LaserDisc", "rect": [0, 0, 240, 180]}, {"name": "DVD", "rect": [250, 0, 240, 180]}]},
                  {"time_s": 60, "label": "act 1: middle", "verdict": "agrees", "tone": "good",
                   "views": [{"name": "LaserDisc", "rect": [0, 200, 240, 180]}, {"name": "DVD", "rect": [250, 200, 240, 180]}]}]}}))
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w._pending = [PendingReview("j", "dvd-alignment", "dvd-alignment", "dvd-alignment", (str(report), str(sheet)), "")]
    w.show_review(0)
    assert "LOOKS GOOD" in w.review_headline.text() and "DVD alignment" in w.review_headline.text()
    assert len(w.review_spots.spots) == 2 and w.review_spots.thumbs.count() == 2
    assert [t["time_s"] for t in w.review_timeline.ticks] == [10, 60] and not w.review_timeline.isHidden()
    assert w.review_detail.isHidden() and w.review_scroll.isHidden()        # no file list, no raw sheet
    w.review_timeline.tick_clicked.emit(1)                                    # clicking the marker shows that spot
    assert w.review_spots.index == 1 and w.review_timeline.selected_key == 1
    w.review_spots.blink.setChecked(True)
    view = w.review_spots.view
    w.review_spots._flip()
    assert w.review_spots.view != view


def test_run_again_resumes_the_unfinished_job_furthest_along(services, tmp_path, monkeypatch):
    """PC-A 2026-11-23: Run to delivery after a failure must not start a new job that redoes finished steps."""
    from fstk.core.fsio import atomic_write_json

    ws = services.workspace("S01E20")
    steps = [{"id": "a", "stage": "t-measure", "after": [], "params": {"planned_gib": 1.0}},
             {"id": "b", "stage": "t-review", "after": ["a"], "params": {}}]

    def job(name, statuses, gib=1.0):
        plan = {"schema": "fstk-workflow-plan-v1", "episode": "DS9:S01E20", "job": name,
                "steps": [{**steps[0], "params": {"planned_gib": gib}}, steps[1]]}
        atomic_write_json(ws.job_dir(name) / "plan.json", plan)
        atomic_write_json(ws.job_dir(name) / "state.json",
                          {"steps": {sid: {"status": st} for sid, st in zip(("a", "b"), statuses, strict=True)}})

    job("delivery-ds9-s01e20-20261123t212519", ["passed", "failed"])          # furthest along
    job("delivery-ds9-s01e20-20261124t052905", ["interrupted", "pending"])    # newer, less done
    job("delivery-ds9-s01e20-20261120t000000", ["passed", "passed"])          # finished: never resumed
    new = {"job": "delivery-ds9-s01e20-20261124t060000",
           "steps": [{**steps[0], "params": {"planned_gib": 2.5}}, steps[1]]}  # estimate moved: still the same job
    found = services.resumable_job("S01E20", new)
    assert found is not None and found.parent.name == "delivery-ds9-s01e20-20261123t212519"
    monkeypatch.setattr(services, "job_runner", lambda ep, j: 4242 if j.endswith("212519") else None)
    assert services.resumable_job("S01E20", new).parent.name == "delivery-ds9-s01e20-20261124t052905"
    other = {"job": "delivery-ds9-s01e20-20261124t060000", "steps": steps[:1]}
    assert services.resumable_job("S01E20", other) is None                     # different steps: start fresh


@pytest.mark.gui
def test_an_update_while_the_app_is_open_is_noticed(services, qtbot, monkeypatch):
    """PC-A 2026-11-23: files synced under a running app; Folders… then crashed silently on mixed code."""
    from fstk.ui import app as app_mod
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert w.check_code_updated() is False
    monkeypatch.setattr(app_mod, "code_stamp", lambda: (999, 1))
    assert w.check_code_updated() is False              # first sight: a sync may still be writing
    assert w.check_code_updated() is True               # the same files two checks running: settled
    assert "newer version" in w.banner.text().lower() and not w.code_watch.isActive()


@pytest.mark.gui
def test_an_update_still_being_copied_in_is_not_acted_on(services, qtbot, monkeypatch):
    """Mac 2026-12-02/03: the app restarted onto files still being synced; the new copy died before logging."""
    from fstk.ui import app as app_mod
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    stamps = iter([(999, 1), (1000, 2), (1001, 3), (1001, 3)])
    monkeypatch.setattr(app_mod, "code_stamp", lambda: next(stamps))
    assert [w.check_code_updated() for _ in range(3)] == [False, False, False]
    assert w.check_code_updated() is True


@pytest.mark.gui
def test_a_restart_onto_code_that_does_not_start_is_not_made(services, qtbot, monkeypatch):
    from fstk.ui import app as app_mod
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(app_mod, "preflight_new_copy", lambda: "SyntaxError: unexpected EOF while parsing")
    closed = []
    monkeypatch.setattr(w, "close", lambda: closed.append(1) or True)
    w.code_watch.stop()
    w.restart_app()
    assert not closed and not getattr(w, "_restarting", False) and w.code_watch.isActive()
    assert "does not start yet" in w.log.toPlainText() and "SyntaxError" in w.banner.text()


def test_the_preflight_imports_the_app_and_reports_why_it_would_not_start(tmp_path, monkeypatch):
    from fstk.ui import app as app_mod

    assert app_mod.preflight_new_copy() == ""
    bad = tmp_path / "python"
    bad.write_text("#!/bin/sh\necho 'SyntaxError: invalid syntax' >&2\nexit 1\n")
    bad.chmod(0o755)
    monkeypatch.setattr(app_mod.sys, "executable", str(bad))
    assert app_mod.preflight_new_copy() == "SyntaxError: invalid syntax"


@pytest.mark.gui
def test_a_newer_build_names_its_checkpoint_and_restarts_once_idle(services, qtbot, monkeypatch):
    """P4: the banner names the new checkpoint; "Restart when idle" holds new queue work and restarts once idle."""
    import fstk.build as build
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(build, "read_build", lambda root=None: build.Build("CP999", "f" * 40))
    busy = {"v": True}
    monkeypatch.setattr(w, "busy_here", lambda **kw: busy["v"])
    restarted = []
    monkeypatch.setattr(w, "restart_app", lambda: restarted.append(1))
    assert w.check_code_updated() is False              # settles first
    assert w.check_code_updated() is True
    assert "CP999" in w.banner.text() and "Restart when the step running now is done" in w.banner.text()
    w.restart_when_idle()
    assert w.queue_runner.hold_new and not restarted
    busy["v"] = False
    w._restart_if_idle()
    assert restarted == [1]


@pytest.mark.gui
def test_rejecting_and_redoing_runs_the_step_again_and_asks_again(services, tmp_path, qtbot, monkeypatch):
    """Mac 2026-11-23: the alignment review had no pictures (extraction bug); after the fix the step must be redone,
    and a rejected step used to stay stuck for good."""
    from PySide6.QtWidgets import QInputDialog

    import tests.unit.test_engine as te
    from fstk.ui.app import MainWindow

    services.run_plan(review_plan(tmp_path), actor="op")
    runs = te.CALLS.get("review", 0)
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    w.reviews.setCurrentRow(0)
    monkeypatch.setattr(QInputDialog, "getMultiLineText", staticmethod(lambda *a, **k: ("no pictures", True)))
    monkeypatch.setattr(w, "ask_redo", lambda name: True)
    w.decide("REJECTED")
    qtbot.waitUntil(lambda: queue_idle(w) and te.CALLS.get("review", 0) == runs + 1, timeout=20000)
    assert "redoing" in w.log.toPlainText() or "rejected" in w.banner.text()
    state = services.job_state("S01E20", "rv")
    assert state["steps"]["r"]["status"] == "awaiting-review"                 # redone once, then asks again
    _, state = services.run_plan(review_plan(tmp_path), actor="op")
    assert te.CALLS.get("review", 0) == runs + 1                             # not redone a second time


@pytest.mark.gui
def test_restart_from_here_icon_confirms_then_reruns(services, tmp_path, qtbot, monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.select_episode(str(EP))
    plan = {"job": "jr", "episode": str(EP),
            "steps": [{"id": "a", "stage": "efm-decode"}, {"id": "b", "stage": "efm-select", "after": ["a"]},
                      {"id": "c", "stage": "stack-reference", "after": ["b"]}]}
    t = ProgressTracker(plan)
    w.tracker = t
    p = w.progress_panel
    p.set_tracker(t)
    for sid in ("a", "b"):
        t.on_event({"kind": "step-start", "step": sid})
    t.on_event({"kind": "step-passed", "step": "a"})
    t.on_event({"kind": "step-failed", "step": "b", "issues": ["x"]})
    t.on_event({"kind": "step-blocked", "step": "c", "issues": ["upstream b has not passed"]})
    p.refresh()
    assert not p.restart_buttons["a"].isHidden() and not p.restart_buttons["b"].isHidden()
    assert p.restart_buttons["c"].isHidden()              # c cannot start: b, which it needs, has not passed
    assert "Restart from here" in p.restart_buttons["a"].toolTip()
    p.set_allow_restart(False)                            # a run is going: no restarts
    assert p.restart_buttons["a"].isHidden()
    p.set_allow_restart(True)

    seen, calls, started = [], [], []

    def answer(button_text):
        def exec_(box):
            seen.append((box.text(), [b.text() for b in box.buttons()]))
            box.clickedButton = lambda: next(b for b in box.buttons() if b.text() == button_text)
            return 0
        return exec_

    services.restart_from = lambda ep, job, sid, actor: calls.append((ep, job, sid, actor)) or (Path("p.json"), [sid])
    w.start_plan = lambda path: started.append(path)
    monkeypatch.setattr(QMessageBox, "exec", answer("Cancel"))
    p.restart_buttons["a"].click()
    assert seen[-1][0] == "Are you sure?  This will overwrite previous work."
    assert sorted(seen[-1][1]) == ["Cancel", "Continue"] and calls == [] and started == []
    monkeypatch.setattr(QMessageBox, "exec", answer("Continue"))
    p.restart_buttons["a"].click()
    assert calls == [(str(EP), "jr", "a", "op")] and started == ["p.json"]



@pytest.mark.gui
def test_run_starts_the_queue_after_a_restart_with_its_running_flag_saved(services, tmp_path, qtbot):
    """Mac/Flex 2026-11-30: the queue's saved "running" flag survived the restart, nothing was waiting, so the window
    never started its dispatcher; Run then said "started" and nothing ran."""
    from fstk.ui.app import MainWindow

    store = services.queue_store()
    with store.lock:
        store.running = True
        store.save()
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert w.queue_runner.running and not w.queue_runner.busy()
    w.start_plan(str(review_plan(tmp_path)))
    qtbot.waitUntil(lambda: "rv" in services.jobs("S01E20") and queue_idle(w), timeout=20000)
    assert services.job_state("S01E20", "rv")["steps"]["r"]["status"] == "awaiting-review"


@pytest.mark.gui
def test_panes_have_a_findable_edge_and_remember_where_it_was_put(services, qtbot):
    """Owner 2026-11-30: every pane resizes by dragging its edge; where it was put survives a restart."""
    from PySide6.QtCore import Qt

    from fstk.ui.app import MainWindow
    from fstk.ui.panes import HANDLE_PX

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.resize(1400, 900)
    w.show()
    for s in (w.main_split, w.split, w.queue_panel.split, w.review_split):
        assert s.handleWidth() == HANDLE_PX and not s.childrenCollapsible()
        assert s.handle(1).cursor().shape() in (Qt.CursorShape.SplitHCursor, Qt.CursorShape.SplitVCursor)
    w.main_split.setSizes([400, 1000])
    w.main_split.splitterMoved.emit(400, 1)                  # as a drag does
    qtbot.waitUntil(lambda: "episodes" in (services.app_prefs().get("pane_sizes") or {}), timeout=3000)
    kept = services.app_prefs()["pane_sizes"]["episodes"]
    w2 = MainWindow(services, actor="op")
    qtbot.addWidget(w2)
    w2.resize(1400, 900)
    w2.show()
    assert abs(w2.main_split.sizes()[0] - kept[0]) <= 2


def test_queue_space_forecast_counts_a_waiting_delivery(services):
    """U2: a waiting delivery is counted from its plan's measured master/encode sizes, or listed as not counted."""
    assert services.space_forecast().line() == ""
    services.queue_store().add("DS9:S01E20", "delivery")
    fc = services.space_forecast()
    counted = [name for d in fc.drives for name, _ in d.items]
    assert any("S01E20 delivery" in n for n in counted) or any("S01E20 delivery" in u for u in fc.unknown)
    assert fc.line().startswith("Space for the waiting work:")


@pytest.mark.gui
def test_begin_download_for_several_episodes_queues_each_intake(services, tmp_path, qtbot, monkeypatch):
    """U1: the picker's Begin download for several episodes puts each intake in the queue, in order."""
    from PySide6.QtWidgets import QMessageBox

    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.queue_runner.pause_new()                       # keep the items waiting: only the queueing is tested
    monkeypatch.setattr(services, "write_intake_plan", lambda ep: review_plan(tmp_path))
    told = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: told.append(a[2]))
    w.start_intakes(["DS9:S01E20", "DS9:S01E20"])
    items = [i for i in w.queue_runner.store.items if i.episode == "DS9:S01E20"]
    assert len(items) == 1 and "intake(s) queued" in w.banner.text()
    assert told and "DS9:S01E20" in told[0]          # the second one is already queued: said, not added twice


@pytest.mark.parametrize("choice", ["send", "back", "again", None])
def test_hand_off_stays_available_on_a_handed_off_episode(services, qtbot, monkeypatch, choice):
    """Flex 2026-12-01: after a hand-off whose media send failed, Hand off… was greyed out with no way to retry."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.select_episode("DS9:S01E20")
    monkeypatch.setattr(services, "frozen_reason", lambda ep: "handed off to mac-1")
    monkeypatch.setattr(services, "handoff_record",
                        lambda ep: {"to": "mac-1", "transfer": "transfer/x", "taken_by": []})
    calls = []
    monkeypatch.setattr(services, "reclaim", lambda ep, actor: calls.append(("reclaim", ep)))
    monkeypatch.setattr(services, "peers", lambda: [])               # the hand-off window would come next
    monkeypatch.setattr(w, "move_media", lambda how, ep: calls.append((how, ep)))
    monkeypatch.setattr(w, "_handoff_choice", lambda ep, rec: choice)
    monkeypatch.setattr("fstk.ui.app.QMessageBox.information", lambda *a: calls.append(("told", a[2])))
    w.show_episode("DS9:S01E20")
    assert w.handoff_button.isEnabled()
    w.ask_handoff()
    expected = {"send": [("send", "DS9:S01E20")], "back": [("reclaim", "DS9:S01E20")],
                "again": [("reclaim", "DS9:S01E20"), "the hand-off window"], None: []}[choice]
    seen = [c if c[0] != "told" else "the hand-off window" for c in calls]   # no peers here: it says so
    assert seen == expected


def test_a_hand_off_already_taken_over_is_not_taken_back(services, qtbot, monkeypatch):
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.select_episode("DS9:S01E20")
    monkeypatch.setattr(services, "frozen_reason", lambda ep: "handed off to mac-1")
    monkeypatch.setattr(services, "handoff_record", lambda ep: {"to": "mac-1", "taken_by": ["mac-1"]})
    monkeypatch.setattr(services, "reclaim", lambda *a, **k: pytest.fail("must not take back an adopted hand-off"))
    told = []
    monkeypatch.setattr("fstk.ui.app.QMessageBox.information", lambda *a: told.append(a[2]))
    w.ask_handoff()
    assert told and "taken over by mac-1" in told[0]


@pytest.mark.parametrize("choice", ["accept", "decline", None])
def test_a_hand_off_to_this_machine_asks_once(services, qtbot, monkeypatch, choice):
    """Owner 2026-12-01: when a hand-off is made to this machine, a popup asks whether to accept it."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    item = {"episode": "DS9:S01E20", "from": "FLEX-1A2B3C4D", "title": "Duet", "blocked": "",
            "handoff": {"utc": "2026-12-01T18:00:00Z", "note": "", "media": [], "direct": {"token": "x"}}}
    calls, asked = [], []
    monkeypatch.setattr(w, "_handoff_choice_incoming", lambda it: asked.append(it["episode"]) or choice)
    monkeypatch.setattr(services, "adopt", lambda ep, source, actor: calls.append(("adopt", ep, source)) or
                        {"media": [{"artifact": "stack_master", "status": "missing", "sender_had_it": True}]})
    monkeypatch.setattr(services, "decline_handoff", lambda ep, **k: calls.append(("decline", ep, k["source"])))
    monkeypatch.setattr(w, "move_media", lambda how, ep: calls.append((how, ep)))
    monkeypatch.setattr(w, "select_episode", lambda ep: None)
    monkeypatch.setattr(w, "_queue_next_run", lambda ep: calls.append(("queue", ep)))
    w._incoming_loaded([item])
    w._incoming_loaded([item])                                   # the next check does not ask again
    assert asked == ["DS9:S01E20"]
    assert calls == {"accept": [("adopt", "DS9:S01E20", "FLEX-1A2B3C4D"), ("bring", "DS9:S01E20")],
                     "decline": [("decline", "DS9:S01E20", "FLEX-1A2B3C4D")], None: []}[choice]


def test_a_declined_hand_off_is_told_on_the_sending_machine_with_take_it_back(services, qtbot, monkeypatch):
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(w, "notify", lambda *a: None)
    taken = []
    monkeypatch.setattr(services, "reclaim", lambda ep, actor: taken.append(ep))
    d = {"episode": "DS9:S01E20", "to": "MAC-11112222", "by": "b", "why": "", "utc": "2026-12-01T18:05:00Z"}
    w._declines_loaded([d])
    assert "MAC declined the hand-off of DS9:S01E20" in w.banner.label.text()
    buttons = [w.banner.buttons.itemAt(i).widget() for i in range(w.banner.buttons.count())]
    next(b for b in buttons if b.text() == "Take it back").click()
    assert taken == ["DS9:S01E20"]
    w.banner.setVisible(False)
    w._declines_loaded([d])                                      # told once
    assert w.banner.isHidden()



def _takeover_window(services, qtbot, monkeypatch, tmp_path):
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(w.queue_runner, "start", lambda: None)            # queued, not run, in the test
    monkeypatch.setattr(w, "select_episode", lambda ep: None)
    monkeypatch.setattr(services, "intake_done", lambda ep: True)
    monkeypatch.setattr(services, "run_blocker", lambda ep: "")
    monkeypatch.setattr(services, "write_delivery_plan", lambda ep: review_plan(tmp_path))
    return w


def test_accepting_a_hand_off_with_nothing_to_bring_queues_its_remaining_work(services, qtbot, monkeypatch,
                                                                             tmp_path):
    """Owner 2026-12-01: an accepted episode's remaining stages join the receiving machine's queue and start by
    the queue's own order and load rules."""
    w = _takeover_window(services, qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(services, "adopt", lambda ep, source, actor: {"media": []})
    monkeypatch.setattr(w, "_handoff_choice_incoming", lambda it: "accept")
    w.ask_incoming_handoff({"episode": "DS9:S01E20", "from": "FLEX-1", "handoff": {"utc": "x"}})
    assert [(i.episode, i.status) for i in w.queue_runner.store.items] == [("DS9:S01E20", "queued")]
    assert "its delivery joined this machine's queue" in w.banner.label.text()


def test_an_accepted_episode_with_media_to_bring_is_queued_once_they_are_here(services, qtbot, monkeypatch,
                                                                             tmp_path):
    w = _takeover_window(services, qtbot, monkeypatch, tmp_path)
    missing = [{"artifact": "stack_master", "status": "missing", "sender_had_it": True}]
    monkeypatch.setattr(services, "adopt", lambda ep, source, actor: {"media": missing})
    brought = {"first": True}

    def bring(ep, progress=None, cancel=None):
        if brought.pop("first", False):                    # the first try leaves a file missing
            return {"media": missing}
        return {"media": [{**missing[0], "status": "present"}]}

    monkeypatch.setattr(services, "bring_media", bring)
    monkeypatch.setattr(w, "_handoff_choice_incoming", lambda it: "accept")
    w.ask_incoming_handoff({"episode": "DS9:S01E20", "from": "FLEX-1", "handoff": {"utc": "x"}})
    qtbot.waitUntil(lambda: not (w._media_jobs or {}), timeout=5000)
    assert w.queue_runner.store.items == []                   # not without its media
    running, queued = w.machine_jobs()                        # its run waits for the media in the machine status
    assert running == [] and [(j.episode, j.step, j.source) for j in queued] == [
        ("DS9:S01E20", "after its media arrive", "handoff")]
    w.move_media("bring", "DS9:S01E20")                       # Try again
    qtbot.waitUntil(lambda: bool(w.queue_runner.store.items), timeout=5000)
    assert [(i.episode, i.status) for i in w.queue_runner.store.items] == [("DS9:S01E20", "queued")]


def test_the_machine_status_shows_a_hand_off_being_received(services, qtbot, monkeypatch, tmp_path):
    """Owner 2026-12-01: while a hand-off's media come over, this machine reports "receiving" with how far it is
    and that the run joins the queue after, published at once (not up to a minute later)."""
    import threading

    from fstk.workspace.machines import RECEIVING

    w = _takeover_window(services, qtbot, monkeypatch, tmp_path)
    gate, published = threading.Event(), []
    monkeypatch.setattr(w, "publish_machine_status", lambda: published.append(dict(w._media_progress)))

    def bring(ep, progress=None, cancel=None):
        progress(19 * 2**30, 382 * 2**30, "DS9-S02E12-L1.tbc")
        gate.wait(5)
        return {"media": [{"artifact": "stack_master", "status": "present"}]}

    monkeypatch.setattr(services, "bring_media", bring)
    w._queue_after_bring = {"DS9:S01E20"}
    w.move_media("bring", "DS9:S01E20")
    assert published and "DS9:S01E20" in published[0]          # published when the copy starts
    qtbot.waitUntil(lambda: (w._media_progress.get("DS9:S01E20") or {}).get("total", 0) > 0, timeout=5000)
    running, queued = w.machine_jobs()
    assert [(j.episode, j.kind) for j in running] == [("DS9:S01E20", RECEIVING)]
    assert running[0].step == "19.0 of 382.0 GiB; then joins the queue"
    assert [j.step for j in queued] == ["after its media arrive"]
    gate.set()
    qtbot.waitUntil(lambda: not w._media_jobs, timeout=5000)
    assert w.machine_jobs()[0] == [] and published[-1] == {}   # and again when it ends


def test_a_step_passed_on_a_taken_over_episode_tells_the_sender_once(services, qtbot, monkeypatch):
    """Owner 2026-12-01: once the receiving machine has the media checked and works on the episode, the sender is
    told (and frees its copy)."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    calls, answers = [], [(None, "not every file the sender had is here and checked (stack_master: missing)"),
                          ({"from": "FLEX-1A2B3C4D", "media": []}, "")]
    monkeypatch.setattr(services, "was_adopted", lambda ep: True)
    monkeypatch.setattr(services, "confirm_handoff_received",
                        lambda ep, step, actor: calls.append((ep, step)) or answers.pop(0))
    w.confirm_handoff("DS9:S01E20", "video-quality")
    qtbot.waitUntil(lambda: "keeps its copy for now" in w.log.toPlainText(), timeout=5000)
    w.confirm_handoff("DS9:S01E20", "encode")                     # asked again at the next step
    qtbot.waitUntil(lambda: "told FLEX the hand-off is complete" in w.log.toPlainText(), timeout=5000)
    w.confirm_handoff("DS9:S01E20", "qc-report")                  # told once
    assert calls == [("DS9:S01E20", "video-quality"), ("DS9:S01E20", "encode")]


def test_a_confirmed_hand_off_is_removed_on_the_sender_and_said(services, qtbot, monkeypatch):
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(w, "notify", lambda *a: None)
    monkeypatch.setattr(w, "publish_machine_status", lambda: None)
    done = []
    monkeypatch.setattr(services, "finish_handoff", lambda ep, actor: done.append(ep) or {
        "episode": ep, "to": "Lenovo-Legion-5", "removed": ["x"], "kept": [], "bytes": 382 * 2**30})
    item = {"episode": "DS9:S01E20", "to": "LEGION-1", "receipt": {}}
    w._completed_loaded([item])
    qtbot.waitUntil(lambda: "complete on Lenovo-Legion-5" in w.banner.label.text(), timeout=5000)
    assert "382.0 GiB freed" in w.banner.label.text()
    w._completed_loaded([item])                                   # once
    assert done == ["DS9:S01E20"]


def test_a_removal_that_fails_on_the_sender_offers_try_again(services, qtbot, monkeypatch):
    from fstk.core.errors import FstkError
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    tries = []

    def finish(ep, actor):
        tries.append(ep)
        raise FstkError("1 file(s) could not be deleted")

    monkeypatch.setattr(services, "finish_handoff", finish)
    monkeypatch.setattr(w, "check_peers", lambda: w._completed_loaded([{"episode": "DS9:S01E20", "to": "L"}]))
    w._completed_loaded([{"episode": "DS9:S01E20", "to": "L"}])
    qtbot.waitUntil(lambda: "could not be removed" in w.banner.label.text(), timeout=5000)
    buttons = [w.banner.buttons.itemAt(i).widget() for i in range(w.banner.buttons.count())]
    next(b for b in buttons if b.text() == "Try again").click()
    qtbot.waitUntil(lambda: len(tries) == 2, timeout=5000)


def test_work_added_by_hand_to_a_queue_shown_as_running_starts(services, qtbot, monkeypatch, tmp_path):
    """Legion 2026-12-01: the Queue tab said "Queue running · 0 running · 4 waiting" and nothing started: the
    queue was saved as running, but this window's dispatcher had never started (the queue was empty at start)."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    started = []
    monkeypatch.setattr(w.queue_runner, "start", lambda: started.append(True))
    store = w.queue_runner.store
    store.running = True
    store.save()
    w.queue_panel.add("DS9:S01E20", ("intake",))
    assert started == [True]
    w._adopt_queue()                                     # at start, with nothing waiting: the dispatcher runs too
    assert started == [True, True]


def test_an_episode_already_queued_by_hand_still_gets_the_queue_going(services, qtbot, monkeypatch, tmp_path):
    w = _takeover_window(services, qtbot, monkeypatch, tmp_path)
    started = []
    monkeypatch.setattr(w.queue_runner, "start", lambda: started.append(True))
    monkeypatch.setattr(services, "run_blocker", lambda ep: f"{ep} is already in the queue: intake, waiting its turn")
    assert w._queue_next_run("DS9:S01E20") is None
    assert started == [True]


def test_media_not_there_yet_are_brought_again_until_they_are_then_queued(services, qtbot, monkeypatch, tmp_path):
    """Legion 2026-12-01: S02E11's captures were not in the shared folder yet (Flex still copying); the bring
    stopped and nothing tried again. Now it is tried again every few minutes, quietly, also after a restart."""
    w = _takeover_window(services, qtbot, monkeypatch, tmp_path)
    monkeypatch.setattr(services, "awaiting_media", lambda: ["DS9:S01E20"])
    missing = {"artifact": "capture:L1:tbc", "status": "missing", "sender_had_it": True,
               "how": "not in the shared folder yet"}
    answers = [{"media": [missing]}, {"media": [missing]}, {"media": [{**missing, "status": "present"}]}]
    monkeypatch.setattr(services, "bring_media", lambda ep, progress=None, cancel=None: answers.pop(0))
    for name in ("machines", "incoming_handoffs", "declined_handoffs", "completed_handoffs"):
        monkeypatch.setattr(services, name, lambda: [])
    w.check_peers()                                        # seeded from the records, brought at once
    qtbot.waitUntil(lambda: len(answers) == 2 and not w._media_jobs, timeout=5000)
    assert "still missing" in w.log.toPlainText() and w.queue_runner.store.items == []
    w.check_peers()                                        # too soon: not again yet
    assert len(answers) == 2
    w._bring_tries["DS9:S01E20"] -= w.BRING_RETRY_S
    w.check_peers()
    qtbot.waitUntil(lambda: len(answers) == 1 and not w._media_jobs, timeout=5000)
    assert w.log.toPlainText().count("still missing") == 1     # a retry that brought nothing says nothing
    assert w.bring_retry_after("DS9:S01E20") == 2 * w.BRING_RETRY_S   # and the next one waits longer
    w._bring_tries["DS9:S01E20"] -= w.bring_retry_after("DS9:S01E20")
    w.check_peers()
    qtbot.waitUntil(lambda: bool(w.queue_runner.store.items), timeout=5000)
    assert [(i.episode, i.status) for i in w.queue_runner.store.items] == [("DS9:S01E20", "queued")]


@pytest.mark.gui
def test_bring_retries_back_off_to_half_an_hour_and_reset_when_something_arrives(services, qtbot):
    """Legion 2026-12-03: one file that could not come was tried every two minutes for seven hours."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert w.bring_retry_after("DS9:S01E20") == w.BRING_RETRY_S
    w._bring_stalls = {"DS9:S01E20": 3}
    assert w.bring_retry_after("DS9:S01E20") == 8 * w.BRING_RETRY_S
    w._bring_stalls["DS9:S01E20"] = 40
    assert w.bring_retry_after("DS9:S01E20") == w.BRING_RETRY_MAX_S


@pytest.mark.gui
def test_an_idle_machine_while_work_waits_here_is_suggested_once_and_can_be_dismissed(services, qtbot, monkeypatch):
    from datetime import UTC, datetime

    from fstk.ui.app import MainWindow
    from fstk.workspace import machines as mc

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show()
    monkeypatch.setattr(w, "notify", lambda *a: None)
    now = datetime.now(UTC).isoformat()
    me = mc.MachineStatus("L-1", "Legion", updated_utc=now, mine=True, running=[mc.Job("DS9:S02E10", "delivery")],
                          queued=[mc.Job("DS9:S01E20", "delivery")])
    peer = mc.MachineStatus("F-1", "Flex", updated_utc=now)
    monkeypatch.setattr(services, "frozen_reason", lambda ep: None)
    w._peers_loaded([me, peer])
    qtbot.waitUntil(lambda: not w.machines_view.offer_row.isHidden(), timeout=3000)
    assert "Flex is idle and S01E20 is waiting" in w.machines_view.offer_text.text()
    assert w.log.toPlainText().count("suggestion — Flex is idle") == 1
    w._peers_loaded([me, peer])                                       # the next heartbeat: shown, not announced again
    qtbot.wait(200)
    assert w.log.toPlainText().count("suggestion — Flex is idle") == 1
    asked = []
    monkeypatch.setattr(w, "ask_handoff", lambda: asked.append(w.episode))
    w.machines_view.offer_go.click()
    assert asked == ["DS9:S01E20"]                                    # the hand-off window opens for that episode
    w.machines_view.offer_no.click()
    w._peers_loaded([me, peer])
    qtbot.wait(200)
    assert w.machines_view.offer_row.isHidden()                       # "Not now" holds for the session
    other = mc.MachineStatus("M-1", "Mac", updated_utc=now)
    w._peers_loaded([me, peer, other])
    qtbot.waitUntil(lambda: not w.machines_view.offer_row.isHidden(), timeout=3000)
    assert "Mac is idle" in w.machines_view.offer_text.text()


@pytest.mark.gui
def test_no_suggestion_for_an_episode_that_is_already_handed_off(services, qtbot, monkeypatch):
    from datetime import UTC, datetime

    from fstk.ui.app import MainWindow
    from fstk.workspace import machines as mc

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show()
    now = datetime.now(UTC).isoformat()
    me = mc.MachineStatus("L-1", "Legion", updated_utc=now, mine=True, running=[mc.Job("DS9:S02E10", "delivery")],
                          queued=[mc.Job("DS9:S02E12", "delivery")])
    monkeypatch.setattr(services, "frozen_reason", lambda ep: "handed off to F-1")
    w._peers_loaded([me, mc.MachineStatus("F-1", "Flex", updated_utc=now)])
    qtbot.wait(300)
    assert w.machines_view.offer_row.isHidden() and "suggestion —" not in w.log.toPlainText()


def test_recheck_queue_space_requeues_what_fits_and_updates_what_does_not(services, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from fstk.core.errors import FstkError
    from fstk.workflow.queue import BLOCKED, QUEUED, QueueStore

    store = QueueStore(tmp_path / "q.json")
    items = []
    for k, why, job in (("intake", "SPACE FAIL | a", "intake-1"), ("delivery", "SPACE FAIL | b", "delivery-1"),
                        ("reencode", "SPACE FAIL | c", ""), ("run", "SPACE FAIL | d", "run-1"),
                        ("intake", "a review is waiting", "intake-2")):
        it = store.add("DS9:S01E20", k)
        it.status, it.detail, it.job = BLOCKED, why, job            # blocked at once: a second intake can be added
        items.append(it)
    fits, short, nojob, locked, other = items
    store.save()
    answers = {"intake-1": {"s": SimpleNamespace(ok=True, describe=lambda: "ok")},
               "delivery-1": {"s": SimpleNamespace(ok=False, describe=lambda: "SPACE FAIL | still short")}}

    def fake(ep, job, **kw):
        if job == "run-1":
            raise FstkError("running in another window")
        return answers[job]

    monkeypatch.setattr(services, "recheck_space", fake)
    out = {r["item"]: r for r in services.recheck_queue_space(SimpleNamespace(store=store))}
    assert fits.status == QUEUED and out[fits.id]["ok"]
    assert short.status == BLOCKED and short.detail == "SPACE FAIL | still short" and not out[short.id]["ok"]
    assert nojob.status == QUEUED and out[nojob.id]["ok"]          # no saved job: it waits again, the run checks space
    assert locked.status == BLOCKED and "another window" in out[locked.id]["text"]
    assert other.status == BLOCKED and other.id not in out          # blocked for another reason: left alone


@pytest.mark.gui
def test_a_progress_tab_space_recheck_that_fits_puts_the_blocked_queue_item_back(services, qtbot, monkeypatch):
    """Legion 2026-12-02 (S02E15): the re-check said "enough space now, step is pending again", but its queue item
    stayed blocked and nothing started."""
    from types import SimpleNamespace

    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker
    from fstk.workflow.queue import BLOCKED, QUEUED

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    store = services.queue_store()
    it = store.add("DS9:S01E20", "intake")
    it.status, it.detail, it.job = BLOCKED, "download: SPACE FAIL | planned=303 GiB", "jx"
    store.save()
    monkeypatch.setattr(type(w), "episode", property(lambda self: "DS9:S01E20"))
    monkeypatch.setattr(w, "show_episode", lambda ep: None)
    w.tracker = ProgressTracker({"job": "jx", "episode": "DS9:S01E20",
                                 "steps": [{"id": "download", "stage": "archive-download"}]})
    monkeypatch.setattr(services, "recheck_space",
                        lambda ep, job, **kw: {"download": SimpleNamespace(ok=True, describe=lambda: "SPACE PASS")})
    started = []
    monkeypatch.setattr(w.queue_runner, "start", lambda: started.append(1))
    w.recheck_space()
    assert store.get(it.id).status == QUEUED and started
    assert "waits in the queue again" in w.log.toPlainText()


@pytest.mark.gui
def test_the_banner_does_not_announce_a_step_blocked_only_because_an_earlier_one_has_not_run(services, qtbot):
    """Owner 2026-12-01: "Encode is blocked." on the banner while Video quality was still running. The table keeps
    the status; the banner names a step that holds the run up for a reason of its own."""
    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show()
    w.banner.setVisible(False)
    plan = {"job": "jx", "episode": "DS9:S01E20",
            "steps": [{"id": "a", "stage": "efm-decode", "after": []},
                      {"id": "b", "stage": "capture-inventory", "after": ["a"]},
                      {"id": "c", "stage": "stack-render", "after": ["b"]}]}
    t = ProgressTracker(plan)
    w.tracker = t
    w.progress_panel.set_tracker(t)
    t.on_event({"kind": "step-start", "step": "a"})
    t.on_event({"kind": "step-blocked", "step": "b", "issues": ["waiting for a"]})
    t.on_event({"kind": "step-blocked", "step": "c", "issues": ["waiting for b"]})
    w._needs_you("DS9:S01E20")
    assert w.banner.isHidden()                                                      # nothing is wrong yet
    assert t.steps["b"].status == "blocked" and t.steps["c"].status == "blocked"    # the table still says so
    # the step before really is blocked (space): the banner names that one, not the ones waiting behind it
    t2 = ProgressTracker(plan)
    w.tracker = t2
    t2.on_event({"kind": "step-blocked", "step": "a", "issues": ["SPACE FAIL | target=D:\\"]})
    t2.on_event({"kind": "step-blocked", "step": "b", "issues": ["waiting for a"]})
    w._needs_you("DS9:S01E20")
    assert not w.banner.isHidden() and w.banner.text().startswith("EFM audio decode is blocked")


def test_the_app_has_an_icon_so_its_tray_and_notifications_can_show(services, qtbot):
    """Windows shows neither a tray icon without an image nor its messages (2026-12-01: "No Icon set")."""
    from fstk.ui.app import MainWindow, app_icon

    icon = app_icon()
    assert not icon.isNull() and icon.availableSizes()
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    assert not w.tray.icon().isNull() and not w.windowIcon().isNull()


def test_running_log_lines_start_with_the_time(services, qtbot):
    import re

    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.append_log("hello there")
    last = w.log.toPlainText().splitlines()[-1]
    assert re.match(r"^\d\d:\d\d:\d\d  hello there$", last)
    assert w.log_last.text() == "hello there"


def test_a_handed_over_episode_says_where_it_came_from(services, qtbot, monkeypatch):
    from fstk.ui.app import MainWindow
    from fstk.workspace.shared import Presence

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    peers = [Presence("PEER-45519584", "released", "", "", None, {"machine": "Laptop2"}, False),
             Presence("PEER-2", "active", "", "", None, {}, False)]
    monkeypatch.setattr(services, "presence", lambda ep: peers)
    w.show_episode("DS9:S01E20")
    text = w.title.text()
    assert "[Originally on Laptop2]" in text and "released" not in text
    assert "[also on: PEER-2 (active)]" in text


def test_details_lists_where_the_episodes_files_are(services, qtbot, tmp_path):
    from fstk.ui.details import DetailsPanel
    from fstk.workspace.dvd import record_dvd

    ep = "DS9:S01E20"
    ws = services.workspace(ep)
    dvd = tmp_path / "DS9 S01E20.mkv"
    dvd.write_bytes(b"x")
    record_dvd(ws.store, "op", dvd)
    assert services.location_rows(ep)[1].value.startswith("not set: no downloads folder")
    services.profile.sources["downloads_root"] = str(tmp_path / "dl")
    rows = {r.key: r for r in services.location_rows(ep)}
    assert rows["paths.dvd"].value == str(dvd) and rows["paths.dvd"].set
    for key in ("paths.ld_downloads", "paths.working_folder", "paths.output_folder", "paths.episode_data"):
        assert key in rows and rows[key].set and rows[key].by, key
    assert rows["paths.episode_data"].value.startswith(str(ws.state_dir))
    assert "S01E20" in rows["paths.ld_downloads"].value
    record_dvd(ws.store, "op", None)
    assert services.location_rows(ep)[0].value == "none: LaserDisc only"

    panel = DetailsPanel()
    qtbot.addWidget(panel)
    panel.set_rows(services.location_rows(ep) + services.manifest_rows(ep))
    assert panel.table.item(0, 0).text() == "Locations"
    labels = [panel.table.item(i, 0).text() for i in range(1, 6)]
    assert labels[:2] == ["DVD", "LaserDisc downloads"] and "Working folder" in labels


def test_a_banner_button_calls_its_action_with_its_own_values(services, qtbot):
    """2026-12-02: "Restart from here" said "step False is not in job …": clicked(bool) passed checked=False over
    the lambda's bound step id."""
    from PySide6.QtWidgets import QPushButton

    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    got = []
    w.set_banner("Stopped", "bad", [("Restart from here", lambda sid="qc": got.append(sid)),
                                    ("Plain", lambda: got.append("plain"))], kind="needs")
    for b in w.banner.findChildren(QPushButton):
        if b.text() in ("Restart from here", "Plain"):
            b.click()
    assert got == ["qc", "plain"]


def test_a_decided_review_is_not_offered_again_before_its_run_applies_it(services, tmp_path):
    """Mac 2026-12-02: DVD alignment stayed in the Reviews list after it was approved (the queue had not applied it
    yet); later, with Retimed 5.1 waiting unseen, Approve recorded a second DVD alignment approval."""
    services.run_plan(review_plan(tmp_path), actor="op")
    pending = services.pending_reviews("S01E20")
    assert len(pending) == 1
    services.decide("S01E20", pending[0], decision="APPROVED", note="fine", actor="op")
    assert services.job_state("S01E20", "rv")["steps"]["r"]["status"] == "awaiting-review"   # not applied yet
    assert services.pending_reviews("S01E20") == []
    _, state = services.run_plan(review_plan(tmp_path), actor="op")
    assert state["steps"]["r"]["status"] == "passed"


@pytest.mark.gui
def test_the_reviews_list_follows_queue_runs_and_a_stale_choice_records_nothing(services, tmp_path, qtbot,
                                                                                  monkeypatch):
    from PySide6.QtWidgets import QMessageBox

    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    assert w.reviews.count() == 0
    services.run_plan(review_plan(tmp_path), actor="op")      # a queue run reaches the review
    it = w.queue_runner.store.add(w.episode, "delivery")
    w._queue_event(it.id, {"kind": "step-awaiting-review", "step": "r"})
    assert w.reviews.count() == 1
    stale = w._selected_review()
    services.decide("S01E20", stale, decision="APPROVED", note="decided elsewhere", actor="op")
    told = []
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: told.append(a[1])))
    before = len(list((services.workspace("S01E20").state_dir / "approvals").glob("*.json")))
    w.decide("APPROVED")                                     # the list still showed it: nothing is recorded
    after = len(list((services.workspace("S01E20").state_dir / "approvals").glob("*.json")))
    assert told == ["Review list updated"] and after == before and w.reviews.count() == 0


def test_the_app_icon_comes_from_its_file_and_falls_back_to_the_drawn_one(services, monkeypatch, tmp_path):
    import sys

    import fstk.ui.app as appmod

    icon = appmod.app_icon()
    assert (appmod.ICON_DIR / "fstk.ico").is_file() and (appmod.ICON_DIR / "fstk.png").is_file()
    assert max(s.width() for s in icon.availableSizes()) >= 256        # the file, not the drawn 16–256 set
    monkeypatch.setattr(appmod, "ICON_DIR", tmp_path)                   # a copy without the files
    assert not appmod.app_icon().isNull()
    assert appmod.set_windows_app_id() is (sys.platform == "win32")


@pytest.mark.gui
def test_an_approved_delivery_continues_its_job_without_it_still_being_listed(services, tmp_path, qtbot,
                                                                            monkeypatch):
    """S02E11 2026-12-02: after CP134 an approved review is no longer listed as waiting, and the QC window's approval
    looked its job up in that list, so the job never continued and stayed at QC. It continues the approval's job."""
    from fstk.ui.app import MainWindow

    services.run_plan(review_plan(tmp_path), actor="op")
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    waiting = services.pending_reviews("S01E20")[0]
    services.decide("S01E20", waiting, decision="APPROVED", note="fine", actor="op")
    assert services.pending_reviews("S01E20") == []                     # approved: not listed any more
    approval = max((services.workspace("S01E20").state_dir / "approvals").glob("*.json"),
                   key=lambda p: p.stat().st_mtime_ns)
    started = []
    monkeypatch.setattr(w, "start_plan", lambda path: started.append(path) or True)
    w.on_delivery_decided(str(approval))
    assert len(started) == 1 and started[0].endswith("plan.json")


@pytest.mark.gui
def test_an_approval_whose_run_never_carried_on_offers_continue(services, tmp_path, qtbot, monkeypatch):
    """S02E11 2026-12-02 (stuck at QC after its delivery was approved): the episode says so and offers Continue."""
    from PySide6.QtWidgets import QPushButton

    from fstk.ui.app import MainWindow

    services.run_plan(review_plan(tmp_path), actor="op")
    services.decide("S01E20", services.pending_reviews("S01E20")[0], decision="APPROVED", note="ok", actor="op")
    assert [j for j, _s, _st in services.approved_not_continued("S01E20")] == ["rv"]
    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    started = []
    monkeypatch.setattr(w, "start_plan", lambda path: started.append(path) or True)
    w.show_episode("S01E20")
    assert "was approved, but its run has not carried on" in w.banner.label.text()
    next(b for b in w.banner.findChildren(QPushButton) if b.text() == "Continue").click()
    assert len(started) == 1
    services.run_plan(review_plan(tmp_path), actor="op")      # the run applies the approval
    assert services.approved_not_continued("S01E20") == []


@pytest.mark.gui
def test_the_capture_prompt_is_asked_after_the_stack_and_the_lossless_intermediate(services, qtbot, monkeypatch):
    """CP153: a step's "passed" event names the step, so the offer need not read the state file the engine has not
    saved yet; it is asked when the stack master and when the lossless intermediate (video-quality) pass."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    asked = []
    monkeypatch.setattr(w, "offer_release_captures", lambda ep, passed=None: asked.append((ep, passed)))
    it = w.queue_runner.store.add("S01E20", "delivery")
    for step in ("stack-render", "cadence", "video-quality"):
        w._queue_event(it.id, {"kind": "step-passed", "step": step, "job": "delivery-j"})
    qtbot.waitUntil(lambda: len(asked) == 2, timeout=2000)
    assert asked == [("S01E20", ("delivery-j", "stack-render")), ("S01E20", ("delivery-j", "video-quality"))]


@pytest.mark.gui
def test_the_progress_tab_space_recheck_uses_the_queue_run_engine(services, qtbot, monkeypatch):
    """CP155 (Flex 2026-12-07, VOY S01E02): the Refresh icon on a step blocked by space while the queue ran the job
    said "running in another FromStunToKill window or process" with this window's own pid. The queue's engine holds
    the job lock, so it does the re-check."""
    from types import SimpleNamespace

    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(type(w), "episode", property(lambda self: "DS9:S01E20"))
    monkeypatch.setattr(w, "show_episode", lambda ep: None)
    w.tracker = ProgressTracker({"job": "jx", "episode": "DS9:S01E20",
                                 "steps": [{"id": "stack-render", "stage": "stack-render"}]})
    rechecked = []
    queue_engine = SimpleNamespace(job="jx", recheck_space=lambda: rechecked.append(1) or {
        "stack-render": SimpleNamespace(ok=True, describe=lambda: "SPACE PASS")})
    monkeypatch.setattr(w, "_shown_engine", lambda: queue_engine)
    monkeypatch.setattr(services, "localize_adopted", lambda ep: None)
    w.recheck_space()
    assert rechecked and "enough space now" in w.log.toPlainText()
    other = SimpleNamespace(job="another-job", recheck_space=lambda: rechecked.append(2) or {})
    monkeypatch.setattr(w, "_shown_engine", lambda: other)
    seen = []
    monkeypatch.setattr(services, "recheck_space", lambda ep, job, **kw: seen.append(kw.get("engine")) or {})
    w.recheck_space()
    assert seen == [None]                    # an engine running another job is not used


@pytest.mark.gui
def test_an_interrupted_step_the_queue_carries_on_is_not_on_the_banner(services, qtbot, monkeypatch):
    """CP157 (Legion 2026-12-07, S02E22): after a restart-when-idle the window showed the episode just before the
    queue resumed, said "Film cadence was interrupted." and kept saying it while cadence ran."""
    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker
    from fstk.workflow.queue import QUEUED, STOPPED

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show()
    w.banner.setVisible(False)
    monkeypatch.setattr(type(w), "episode", property(lambda self: "DS9:S01E20"))
    plan = {"job": "jx", "episode": "DS9:S01E20",
            "steps": [{"id": "stack-render", "stage": "stack-render", "after": []},
                      {"id": "cadence", "stage": "cadence-evidence", "after": ["stack-render"]}]}
    t = ProgressTracker(plan)
    w.tracker = t
    w.progress_panel.set_tracker(t)
    t.on_event({"kind": "step-start", "step": "stack-render"})
    t.on_event({"kind": "step-passed", "step": "stack-render"})
    t.on_event({"kind": "step-interrupted", "step": "cadence", "reason": "the app restarts"})
    store = services.queue_store()
    it = store.add("DS9:S01E20", "delivery")
    it.job, it.status = "jx", QUEUED
    store.save()
    w._needs_you("DS9:S01E20")
    assert w.banner.isHidden()                                   # the queue will carry on: nothing to do
    it.status = STOPPED                                         # stopped for good: the person has to act
    store.save()
    w._needs_you("DS9:S01E20")
    assert not w.banner.isHidden() and "was interrupted" in w.banner.text()
    it.status = QUEUED
    store.save()
    w._queue_event(it.id, {"kind": "step-start", "step": "cadence", "job": "jx"})     # the run takes it up
    qtbot.waitUntil(w.banner.isHidden, timeout=2000)


def test_a_half_run_job_that_took_over_less_than_its_donor_has_is_not_resumed(services):
    """CP161 (Flex 2026-12-08, VOY S01E02): a new delivery job took 9 steps over from a finished 15-step job, re-ran
    retime and was stopped; resuming it would redo remux, QC and the encode. A new job takes over from the finished
    one instead."""
    from fstk.core.fsio import atomic_write_json

    ws = services.workspace("S01E20")
    ids = ["a", "b", "c"]

    def job(name, statuses, carried=None):
        plan = {"schema": "fstk-workflow-plan-v1", "episode": "DS9:S01E20", "job": name,
                "steps": [{"id": i, "stage": "t-measure", "after": [], "params": {}} for i in ids[:len(statuses)]]}
        atomic_write_json(ws.job_dir(name) / "plan.json", plan)
        atomic_write_json(ws.job_dir(name) / "state.json", {"steps": {
            i: {"status": st, **({"carried_from": carried} if carried and st == "passed" and i == "a" else {})}
            for i, st in zip(ids, statuses, strict=False)}})

    job("delivery-ds9-s01e20-20261207t172929", ["passed", "passed"])                   # finished, 2 done
    job("delivery-ds9-s01e20-20261208t175526", ["passed", "pending", "pending"],
        carried="delivery-ds9-s01e20-20261207t172929")                                  # took 1 over, stopped
    new = {"job": "delivery-ds9-s01e20-20261208t190000",
           "steps": [{"id": i, "stage": "t-measure", "after": [], "params": {}} for i in ids]}
    assert services.resumable_job("S01E20", new) is None


@pytest.mark.gui
def test_a_machines_read_that_ends_after_the_window_closed_is_dropped_quietly(qtbot):
    """Flex 2026-12-07/08: at each restart the machines read finished after the window was gone and its emit raised
    "Signal source has been deleted" into the crash log."""
    import threading

    import shiboken6
    from PySide6.QtCore import QObject

    from fstk.ui import machines_view

    parent, go, done, errors = QObject(), threading.Event(), threading.Event(), []
    old_hook = threading.excepthook
    threading.excepthook = lambda args: errors.append(args.exc_value)
    try:
        def loader():
            go.wait(5)
            return ["x"]

        real_thread = threading.Thread

        class Tracked(real_thread):
            def run(self):
                try:
                    super().run()
                finally:
                    done.set()

        machines_view.threading.Thread = Tracked
        try:
            machines_view.load_async(loader, lambda r: None, parent)
        finally:
            machines_view.threading.Thread = real_thread
        shiboken6.delete(parent)                   # the window goes away while the read is still running
        go.set()
        assert done.wait(5)
    finally:
        threading.excepthook = old_hook
    assert errors == []


@pytest.mark.gui
def test_a_doorbell_makes_the_window_read_the_shared_folder_at_once(services, qtbot, monkeypatch):
    """Owner 2026-12-09: the hand-off prompt waited for the 60 s beat. A changed doorbell reads the share now; the
    first look only learns where things stand."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    read = []
    monkeypatch.setattr(w, "check_peers", lambda: read.append(1))
    w._bells = None
    w._bells_heard({"Legion": 111})
    assert read == []                                   # first look: nothing announced
    w._bells_heard({"Legion": 111})
    assert read == []                                   # unchanged
    w._bells_heard({"Legion": 222})
    assert read == [1]                                  # rang: read the shared folder now
    w._bells_heard({"Legion": 222, "Mac": 0})
    assert read == [1]                                  # a new machine that never rang is not a ring


@pytest.mark.gui
def test_a_step_start_does_not_take_down_a_banner_put_up_after_it(services, qtbot, monkeypatch):
    """CP169: the step-start look at a standing banner (CP157) ran after the step had gone into review and could
    take down the "Waiting for you" banner; it now leaves a banner that changed since the step started."""
    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show()
    monkeypatch.setattr(type(w), "episode", property(lambda self: "DS9:S01E20"))
    looked = []
    monkeypatch.setattr(w, "_needs_you", lambda ep: looked.append(ep))
    it = w.queue_runner.store.add("DS9:S01E20", "delivery")
    w.set_banner("old standing message", "warn", kind="needs")
    w._queue_event(it.id, {"kind": "step-start", "step": "cadence", "job": "j"})
    w.set_banner("S01E20: Waiting for you", "info", kind="needs")       # the step went straight into review
    qtbot.wait(50)
    assert looked == []
    w._queue_event(it.id, {"kind": "step-start", "step": "dvd-alignment", "job": "j"})
    qtbot.wait(50)
    assert looked == ["DS9:S01E20"]                                    # unchanged since: looked at again


@pytest.mark.gui
def test_run_without_a_dvd_records_it_and_runs_the_next_job(services, qtbot, monkeypatch):
    """Owner 2026-12-10: "Where is the setting to run an intake and run through WITHOUT a DVD? This option/setting
    should be available at intake/run to delivery." Run › Run without a DVD (LaserDisc only); Run to delivery asks
    when nothing is recorded; the picker has a "No DVD (LaserDisc only)" box."""
    from PySide6.QtWidgets import QMessageBox

    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    ran = []
    monkeypatch.setattr(w, "run_intake", lambda: ran.append("intake"))
    monkeypatch.setattr(w, "_run_episode_work", lambda kind, *a: ran.append(kind))
    monkeypatch.setattr(w.services, "intake_done", lambda ep: True)
    assert w.no_dvd_run_action in w.run_menu.actions()
    asked = []
    monkeypatch.setattr(QMessageBox, "question",
                        staticmethod(lambda *a, **k: asked.append(a[2]) or QMessageBox.StandardButton.No))
    before = w.services.dvd_status("S01E20")["state"]
    w.run_without_dvd()
    if before in ("set", "unfiled"):                     # a recorded DVD is only replaced when the person says so
        assert asked and ran == [] and w.services.dvd_status("S01E20")["state"] == before
        monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes))
        w.run_without_dvd()
    assert w.services.dvd_status("S01E20")["state"] == "none" and ran == ["delivery"]
    monkeypatch.setattr(w.services, "intake_done", lambda ep: False)
    w.run_without_dvd()
    assert ran == ["delivery", "intake"]
    # with no choice recorded, Run to delivery asks instead of refusing
    store = w.services.workspace("S01E20").store
    with store.transaction(by="t", reason="unset for the test") as m:
        m.unset("mode.dvd_reference_available", by="t", reason="test")
    assert w.services.dvd_status("S01E20")["state"] == "unset"
    clicked = {}

    def fake_exec(box):
        clicked["buttons"] = [b.text() for b in box.buttons()]
        clicked["which"] = next(b for b in box.buttons() if b.text().startswith("Without a DVD"))
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: clicked["which"])
    w.run_delivery()
    assert "Choose DVD…" in clicked["buttons"] and ran == ["delivery", "intake", "delivery"]
    assert w.services.dvd_status("S01E20")["state"] == "none"


@pytest.mark.gui
def test_the_picker_offers_no_dvd_beside_begin_download(services, qtbot):
    from fstk.ui.picker import EpisodePicker

    dlg = EpisodePicker(services, actor="op")
    qtbot.addWidget(dlg)
    assert dlg.no_dvd.text() == "No DVD (LaserDisc only)" and not dlg.no_dvd.isChecked()


def test_the_picture_choice_is_offered_only_where_it_applies(services, qtbot, monkeypatch):
    """ADR 0016: Episode › Picture… is for discs that are not Star Trek and have no DVD; the choices name their rates,
    the recommended one first; a pick writes the delivery plan with it."""
    from PySide6.QtWidgets import QMessageBox

    from fstk.ui.app import MainWindow

    w = MainWindow(services, actor="op")
    qtbot.addWidget(w)
    w.show_episode("S01E20")
    assert not w.picture_action.isVisible()
    monkeypatch.setattr(w.services, "picture_choice_view", lambda ep: {
        "offered": True, "chosen": None, "recommended": "video", "ask": True, "why": "it looks like video",
        "system": "NTSC", "labels": {"film": "23.976p", "video": "59.94p", "interlaced": "29.97i"}})
    view, choices = w._picture_choices("S01E20")
    assert [p for _, p in choices] == ["video", "film", "interlaced"]
    assert choices[0][0] == "Every field a frame (59.94p) — recommended"
    picked = []
    monkeypatch.setattr(w, "set_picture", lambda ep, p: picked.append(p))
    msg, tone, actions = w._picture_banner("S01E20")
    assert "It looks like video" in msg and [a[0] for a in actions][2] == "Interlaced (29.97i)"
    actions[2][1]()

    def fake_exec(box):
        box._clicked = next(b for b in box.buttons() if b.text().startswith("Film"))
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda box: box._clicked)
    w.choose_picture()
    assert picked == ["interlaced", "film"]
