"""Picking work back up after the app was closed hard, crashed, or the PC restarted (Flex 2026-11-30)."""

from __future__ import annotations

import socket

from fstk.config.profile import SCHEMA, Profile
from fstk.core.fsio import exclusive_lock
from fstk.ui.services import Services


def test_startup_removes_only_locks_whose_process_is_gone(tmp_path):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m")})
    svc = Services(prof)
    state = tmp_path / "d" / "episodes" / "DS9" / "S02E05"
    dead = [state / "plans" / "delivery-x" / ".job.lock", state / ".episode-run.lock", tmp_path / "d" / "queue-runner.lock"]
    for p in dead:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"pid=999999 host={socket.gethostname()} started_utc=2026-11-30T16:09:00+00:00 purpose=job_x\n")
    other_pc = state / "plans" / "delivery-y" / ".job.lock"
    other_pc.parent.mkdir(parents=True)
    other_pc.write_text("pid=4242 host=SOME-OTHER-PC started_utc=2026-11-30T16:09:00+00:00 purpose=job_y\n")
    live = state / "plans" / "delivery-z" / ".job.lock"
    with exclusive_lock(live, purpose="job:delivery-z"):
        removed = svc.sweep_stale_locks()
        assert live.exists()                                          # this process holds it
    assert len(removed) == 3 and all(not p.exists() for p in dead) and "pid 999999" in removed[0]
    assert other_pc.exists()                                          # cannot be judged from here: left alone


def test_the_progress_tab_shows_the_job_the_queue_carries_not_the_newest(tmp_path):
    """Flex 2026-11-30: the queue's job of S02E05 (13 of 15 done) and a newer job started in the window; after a
    restart the tab showed the newer, dead one. The job the queue runs or will carry on speaks for the episode."""
    import json

    import tests.unit.test_engine  # noqa: F401  (the t-* stages)
    from fstk.core.identity import EpisodeId
    from fstk.manifest.model import Manifest
    from fstk.workflow.engine import PLAN_SCHEMA, EpisodeWorkspace
    from fstk.workflow.queue import RUNNING

    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    ep = EpisodeId.parse("DS9:S02E05")
    EpisodeWorkspace(prof, ep).store.create(Manifest.new(ep, title="Cardassians"), by="t", reason="test")
    svc = Services(prof)
    paths = {}
    for job in ("delivery-ds9-s02e05-20261129t164232", "delivery-ds9-s02e05-20261130t160904"):
        p = tmp_path / f"{job}.json"
        p.write_text(json.dumps({"schema": PLAN_SCHEMA, "episode": str(ep), "job": job,
                                 "steps": [{"id": "r", "stage": "t-review", "params": {}, "after": []}]}))
        svc.run_plan(p, actor="op")
        paths[job] = p
    older, newer = paths
    assert svc.current_job(ep) == newer                        # nothing else known: the newest
    item, new = svc.enqueue_plan(paths[older])                 # the queue carries the older job on
    assert new and item.job == older and item.kind == "delivery"
    assert svc.current_job(ep) == older
    item.status = RUNNING
    assert svc.current_job(ep) == older
    again, new = svc.enqueue_plan(paths[newer])                # a delivery is already there: not a second one
    assert not new and again.id == item.id


# ---------------------------------------------------------------- a queue left by a window that was still closing
def _held_by_another_window(lock_path):
    """The queue-runner lock held by another live app process (the window that is still closing). Stop the
    returned process to let go."""
    import subprocess
    import sys
    import time

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-c", (
        "import sys, time\nfrom fstk.core.fsio import exclusive_lock\n"
        f"with exclusive_lock({str(lock_path)!r}, purpose='queue-runner'):\n"
        "    print('held', flush=True)\n    time.sleep(120)\n")], stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    time.sleep(0.1)
    return proc


def _let_go(proc):
    proc.kill()
    proc.wait(10)


def test_work_left_by_a_closing_window_is_picked_up_once_it_lets_go(tmp_path):
    """Mac 2026-11-30: the restarted window started while the old one was still stopping the EFM decode. The old one
    then put the intake back to waiting and let go of the queue, and nothing ran it."""
    from fstk.workflow.queue import QUEUED, RUNNING, QueueStore
    from tests.unit.test_queue import make_runner, wait_for

    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    from fstk.core.identity import EpisodeId
    from fstk.manifest.model import Manifest
    from fstk.workflow.engine import EpisodeWorkspace

    ep = EpisodeId.parse("DS9:S01E20")
    EpisodeWorkspace(prof, ep).store.create(Manifest.new(ep, title="t"), by="t", reason="setup")
    path = tmp_path / "d" / "queue.json"
    old = QueueStore(path)                              # the closing window's view
    item = old.add("DS9:S01E20", "intake")
    item.status, old.running = RUNNING, True
    old.save()
    other = _held_by_another_window(old.runner_lock_path)

    new = make_runner((prof, tmp_path), QueueStore(path))
    assert new.store.items[0].status == RUNNING            # still the other window's
    assert new.orphaned() == []                            # it holds the queue: hands off

    item.status, item.detail = QUEUED, "resumes where it stopped"     # the old window stops and lets go
    old.save()
    _let_go(other)
    waiting = new.orphaned()
    assert [i.id for i in waiting] == [item.id] and new.running
    new.start()
    try:
        assert wait_for(lambda: new.store.get(item.id).status == "done")
    finally:
        new.shutdown(5)


def test_an_item_left_running_by_a_window_that_died_waits_again(tmp_path):
    from fstk.workflow.queue import QUEUED, RUNNING, QueueStore

    path = tmp_path / "queue.json"
    old = QueueStore(path)
    item = old.add("DS9:S01E20", "intake")
    other = _held_by_another_window(old.runner_lock_path)
    item.status = RUNNING
    old.save()
    from tests.unit.test_queue import make_runner

    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m")})
    runner = make_runner((prof, tmp_path), QueueStore(path))
    _let_go(other)                                         # it died without putting the item back
    assert [i.status for i in runner.orphaned()] == [QUEUED]
    assert QueueStore(path).items[0].status == QUEUED      # saved


def _window(tmp_path, qtbot):
    import json
    from pathlib import Path

    from fstk.manifest.v38 import import_v38
    from fstk.ui.app import MainWindow
    from fstk.workflow.engine import EpisodeWorkspace
    from tests.unit.test_ui import EP, FIX, review_plan

    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "data"),
                              "media_root": str(tmp_path / "media"), "limits": {"min_free_gb": 0.001}})
    EpisodeWorkspace(prof, EP).store.create(import_v38(json.loads((Path(FIX) / "S01E20.json").read_text())),
                                            by="t", reason="fixture")
    svc = Services(prof)
    return svc, review_plan(tmp_path), MainWindow, EP


def test_the_window_runs_a_queue_the_closing_window_left(tmp_path, qtbot):
    from fstk.workflow.queue import QueueStore

    svc, plan, MainWindow, ep = _window(tmp_path, qtbot)
    store = QueueStore(svc.profile.data_root / "queue.json")
    item, _ = store.add_plan(ep.canonical, plan, "rv")
    store.running = True
    store.save()
    other = _held_by_another_window(store.runner_lock_path)
    w = MainWindow(svc, actor="op")
    qtbot.addWidget(w)
    w._adopt_queue()
    assert w.queue_watch.isActive() and w.queue_runner.other_runner()        # waits for the other window
    _let_go(other)                                                           # it has closed
    w._adopt_queue()
    assert not w.queue_watch.isActive() and w.queue_runner.other_runner() is None
    qtbot.waitUntil(lambda: w.queue_runner.store.get(item.id).status not in ("queued", "running"), timeout=10000)
    w.queue_runner.shutdown(5)


def test_run_on_an_episode_waiting_in_a_queue_nobody_runs_starts_the_queue(tmp_path, qtbot):
    from fstk.workflow.queue import QueueStore

    svc, plan, MainWindow, ep = _window(tmp_path, qtbot)
    w = MainWindow(svc, actor="op")
    qtbot.addWidget(w)
    store = QueueStore(svc.profile.data_root / "queue.json")
    item, _ = store.add_plan(ep.canonical, plan, "rv")             # left waiting by a window that closed
    store.save()
    w.select_episode(ep.canonical)
    w.run_intake()
    assert "running again" in w.banner.label.text()
    qtbot.waitUntil(lambda: w.queue_runner.store.get(item.id).status not in ("queued", "running"), timeout=10000)
    w.queue_runner.shutdown(5)


def test_restart_starts_the_new_copy_only_after_this_one_let_go(tmp_path, qtbot, monkeypatch):
    from fstk.ui import app as app_mod

    svc, _plan, MainWindow, _ep = _window(tmp_path, qtbot)
    w = MainWindow(svc, actor="op")
    qtbot.addWidget(w)
    w.queue_runner.start()                                  # this window runs the (empty) queue
    seen = []
    monkeypatch.setattr(app_mod.QProcess, "startDetached",
                        lambda *a, **k: seen.append(w.queue_runner._runner_lock is None) or True)
    monkeypatch.setattr(app_mod, "launch_new_copy", lambda: seen.append(w.queue_runner._runner_lock is None) or 4242)
    monkeypatch.setattr(app_mod, "preflight_new_copy", lambda: "")
    w.restart_app()
    assert seen == [True]                                   # started after the queue-runner lock was released


def test_closing_during_a_file_transfer_warns_and_can_stay_open(tmp_path, qtbot, monkeypatch):
    """Owner 2026-12-01: closing while files are being transferred warns, with the choice not to close."""
    import threading

    from fstk.ui import app as app_mod

    svc, _plan, MainWindow, _ep = _window(tmp_path, qtbot)
    w = MainWindow(svc, actor="op")
    qtbot.addWidget(w)
    cancel = threading.Event()
    w._media_jobs = {"DS9:S02E12": cancel}
    w._media_progress = {"DS9:S02E12": {"how": "bring", "done": 19 * 2**30, "total": 382 * 2**30}}
    monkeypatch.setattr(svc, "media_server_sending",
                        lambda: [{"name": "x-L1.tbc", "peer": "10.0.0.5", "done": 0, "total": 2**30, "what": "sending"}])
    assert w.transfers_here() == ["bringing over DS9:S02E12's media (19.0 of 382.0 GiB)",
                                  "sending x-L1.tbc for another machine (10.0.0.5) (0.0 of 1.0 GiB)"]
    texts, choice = [], {"button": "Keep the app open"}

    def exec_(box):
        texts.append(box.text())
        box.clickedButton = lambda: next(b for b in box.buttons() if b.text() == choice["button"])
        return 0

    monkeypatch.setattr(app_mod.QMessageBox, "exec", exec_)
    assert w.close() is False and not cancel.is_set()               # kept open
    assert "bringing over DS9:S02E12's media" in texts[0]
    choice["button"] = "Close anyway"
    assert w.close() is True and cancel.is_set()                   # the copy stops; its part is kept for next time


def test_restart_when_idle_waits_for_file_transfers(tmp_path, qtbot, monkeypatch):
    svc, _plan, MainWindow, _ep = _window(tmp_path, qtbot)
    w = MainWindow(svc, actor="op")
    qtbot.addWidget(w)
    restarted = []
    monkeypatch.setattr(w, "restart_app", lambda: restarted.append(True))
    w._media_progress = {"DS9:S02E12": {"how": "bring", "done": 1, "total": 2}}
    w.restart_when_idle()
    assert restarted == [] and w._idle_watch.isActive()
    w._restart_if_idle()
    assert restarted == []                                         # still copying
    w._media_progress = {}
    w._restart_if_idle()
    assert restarted == [True] and not w._idle_watch.isActive()


def test_a_new_copy_that_dies_at_once_leaves_its_words_in_the_restart_log(tmp_path, monkeypatch):
    """Mac 2026-12-02/03: restarted copies vanished without a line in any log."""
    import os
    import time

    import pytest

    from fstk.core import applog
    from fstk.ui import app as app_mod

    if os.name == "nt":
        pytest.skip("Windows keeps the QProcess restart")
    monkeypatch.setattr(applog, "log_dir", lambda: tmp_path)
    monkeypatch.setattr(app_mod.sys, "executable", "/bin/sh")
    monkeypatch.setattr(app_mod.sys, "argv", ["-c", "echo 'SyntaxError: unexpected EOF' >&2; exit 1"])
    assert app_mod.launch_new_copy() > 0
    log = tmp_path / "fstk-restart.log"
    deadline = time.monotonic() + 10
    while "SyntaxError" not in log.read_text() and time.monotonic() < deadline:
        time.sleep(0.1)
    text = log.read_text()
    assert "--- restart " in text and "SyntaxError: unexpected EOF" in text
