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
