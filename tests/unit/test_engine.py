from __future__ import annotations

import json
import threading
import time
from collections import namedtuple
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA as PROFILE_SCHEMA
from fstk.config.profile import Profile
from fstk.core.errors import ManifestError, WorkflowError
from fstk.core.identity import EpisodeId
from fstk.evidence.approvals import ApprovalBook
from fstk.manifest.model import Manifest
from fstk.stages.base import SpaceNeed, Stage, StepOutput, StepPlan, ValueSet, register
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace, validate_plan
from fstk.workspace.space import GIB, SpaceLedger

EP = EpisodeId.parse("DS9:S01E20")
CALLS: dict[str, int] = {}
ACTIVE = {"compute": 0, "max_compute": 0}
_lock = threading.Lock()


def _bump(name):
    CALLS[name] = CALLS.get(name, 0) + 1


@register
class TMeasure(Stage):
    id = "t-measure"
    writes = ("video.frames",)
    writes_artifacts = ("t_report",)

    def plan(self, ctx, params):
        src = Path(params["source"])
        out = ctx.root("reports") / f"{params.get('name', 'measure')}.txt"
        return StepPlan(self.id, params, inputs=[src], outputs=[out], data={"src": str(src), "out": str(out)})

    def run(self, ctx, plan):
        _bump(plan.params.get("name", "measure"))
        frames = len(Path(plan.data["src"]).read_text().split())
        Path(plan.data["out"]).parent.mkdir(parents=True, exist_ok=True)
        Path(plan.data["out"]).write_text(f"frames={frames}\n")
        out = StepOutput()
        out.measure("video.frames", frames, note="counted words")
        out.artifacts["t_report"] = {"root": "reports", "name": Path(plan.data["out"]).name}
        return out

    def verify(self, ctx, plan, output):
        return [] if Path(plan.data["out"]).read_text().startswith("frames=") else ["bad report"]


@register
class TNeedsFrames(Stage):
    id = "t-needs-frames"
    requires = (ValueSet("video.frames"),)
    writes = ("video.head_trim",)

    def run(self, ctx, plan):
        _bump("needs")
        out = StepOutput()
        out.measure("video.head_trim", 0)
        return out


@register
class TBadVerify(Stage):
    id = "t-bad-verify"
    writes = ("video.tail_trim",)

    def run(self, ctx, plan):
        _bump("bad")
        out = StepOutput()
        out.measure("video.tail_trim", 7)
        return out

    def verify(self, ctx, plan, output):
        return ["artifact truncated"]


@register
class TIllegalWrite(Stage):
    id = "t-illegal"
    writes = ()

    def run(self, ctx, plan):
        out = StepOutput()
        out.measure("video.tail_trim", 1)
        return out


@register
class TReview(Stage):
    id = "t-review"
    review = "t-evidence"
    writes = ("video.inserts",)

    def plan(self, ctx, params):
        out = ctx.root("evidence") / "sheet.txt"
        return StepPlan(self.id, params, outputs=[out], data={"out": str(out)})

    def run(self, ctx, plan):
        _bump("review")
        Path(plan.data["out"]).parent.mkdir(parents=True, exist_ok=True)
        Path(plan.data["out"]).write_text("contact sheet")
        out = StepOutput()
        out.measure("video.inserts", 3)
        return out


@register
class TCompute(Stage):
    id = "t-compute"
    resource = "compute"

    def run(self, ctx, plan):
        with _lock:
            ACTIVE["compute"] += 1
            ACTIVE["max_compute"] = max(ACTIVE["max_compute"], ACTIVE["compute"])
        time.sleep(0.2)
        with _lock:
            ACTIVE["compute"] -= 1
        return StepOutput()


@register
class TSpace(Stage):
    id = "t-space"

    def plan(self, ctx, params):
        return StepPlan(self.id, params, space=SpaceNeed("work", params["gib"], "test estimate"))

    def run(self, ctx, plan):
        _bump("space")
        return StepOutput()


Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def env(tmp_path):
    CALLS.clear()
    prof = Profile.from_dict({"schema": PROFILE_SCHEMA, "machine": "T", "os": "linux",
                              "data_root": str(tmp_path / "data"), "media_root": str(tmp_path / "media"),
                              "limits": {"min_free_gb": 10}})
    ws = EpisodeWorkspace(prof, EP)
    ws.store.create(Manifest.new(EP, title="t"), by="test", reason="setup")
    src = tmp_path / "src.txt"
    src.write_text("a b c d")
    (tmp_path / "media").mkdir()
    ledger = SpaceLedger(tmp_path / "ledger.json", reserve_gib=10,
                         disk_usage=lambda p: Usage(0, 0, 50 * GIB))
    return prof, ws, src, ledger


def plan(job, *steps):
    return {"schema": PLAN_SCHEMA, "episode": "DS9:S01E20", "job": job, "steps": list(steps)}


def step(sid, stage, after=(), **params):
    return {"id": sid, "stage": stage, "after": list(after), "params": params}


def run(env, p, **kw):
    prof, ws, src, ledger = env
    return Engine(prof, p, actor="tester", ledger=ledger, **kw).run()


def test_commit_after_verify_with_provenance(env):
    prof, ws, src, _ = env
    state = run(env, plan("j1", step("m", "t-measure", source=str(src)),
                         step("n", "t-needs-frames", after=["m"])))
    assert state["steps"]["m"]["status"] == "passed" and state["steps"]["n"]["status"] == "passed"
    m = ws.store.load()
    assert m.get("video.frames") == 4 and m.get("video.head_trim") == 0
    entry = m.entry("video.frames")
    assert entry["stage"] == "t-measure" and entry["by"] == "stage:t-measure"
    assert any(e.get("path") == str(src) for e in entry["evidence"])
    assert m.artifact("t_report") == {"root": "reports", "name": "measure.txt"}
    assert ws.store.verify() == []


def test_failed_verify_writes_nothing_and_blocks_dependents(env):
    prof, ws, src, _ = env
    before = ws.store.read().raw
    state = run(env, plan("j2", step("b", "t-bad-verify"), step("n", "t-needs-frames", after=["b"])))
    assert state["steps"]["b"]["status"] == "failed" and state["steps"]["b"]["issues"] == ["artifact truncated"]
    assert state["steps"]["n"]["status"] == "blocked" and state["steps"]["n"]["blocked_by"] == ["b"]
    assert ws.store.read().raw == before


def test_gate_failure_blocks_without_running(env):
    state = run(env, plan("j3", step("n", "t-needs-frames")))
    assert state["steps"]["n"]["status"] == "blocked" and "video.frames" in state["steps"]["n"]["issues"][0]
    assert "needs" not in CALLS


def test_undeclared_write_is_refused(env):
    prof, ws, *_ = env
    state = run(env, plan("j4", step("x", "t-illegal")))
    assert state["steps"]["x"]["status"] == "failed" and "undeclared" in state["steps"]["x"]["issues"][0]
    assert not ws.store.load().is_set("video.tail_trim")


def test_resume_skips_verified_steps_and_reruns_changed_ones(env):
    prof, ws, src, _ = env
    p = plan("j5", step("m", "t-measure", source=str(src)), step("n", "t-needs-frames", after=["m"]))
    run(env, p)
    run(env, p)
    assert CALLS == {"measure": 1, "needs": 1}
    src.write_text("a b c d e f")
    state = run(env, p)
    assert CALLS == {"measure": 2, "needs": 2}
    assert state["steps"]["m"]["previous_status"] == "stale"
    assert ws.store.load().get("video.frames") == 6
    journal_ops = [r["changes"][0]["key"] for r in ws.store.journal()[1:]]
    assert journal_ops.count("video.frames") == 2


def test_same_job_different_plan_is_refused(env):
    prof, ws, src, _ = env
    run(env, plan("j6", step("m", "t-measure", source=str(src))))
    with pytest.raises(WorkflowError, match="different plan"):
        run(env, plan("j6", step("m", "t-measure", source=str(src), name="other")))


def test_review_gates_dependents_and_goes_stale_when_evidence_changes(env):
    prof, ws, src, _ = env
    p = plan("j7", step("r", "t-review"), step("m", "t-measure", after=["r"], source=str(src)))
    state = run(env, p)
    assert state["steps"]["r"]["status"] == "awaiting-review" and state["steps"]["m"]["status"] == "blocked"
    assert not ws.store.load().is_set("video.inserts")          # nothing committed before approval
    sheet = prof.root("evidence", EP) / "sheet.txt"
    book = ApprovalBook(ws.state_dir / "approvals")
    with pytest.raises(Exception, match="human note"):
        book.record(review="t-evidence", decision="APPROVED", note=" ", actor="op", evidence=[sheet])
    book.record(review="t-evidence", decision="APPROVED", note="looks right", actor="op", evidence=[sheet])
    state = run(env, p)
    assert state["steps"]["r"]["status"] == "passed" and state["steps"]["m"]["status"] == "passed"
    assert CALLS["review"] == 1
    entry = ws.store.load().entry("video.inserts")
    assert entry["value"] == 3 and any(e.get("kind") == "approval" for e in entry["evidence"])
    sheet.write_text("tampered")
    assert book.status("t-evidence").state == "stale"


def test_rejection_blocks(env):
    prof, ws, src, _ = env
    p = plan("j8", step("r", "t-review"), step("m", "t-measure", after=["r"], source=str(src)))
    run(env, p)
    sheet = prof.root("evidence", EP) / "sheet.txt"
    ApprovalBook(ws.state_dir / "approvals").record(review="t-evidence", decision="REJECTED",
                                                    note="wrong boundary", actor="op", evidence=[sheet])
    state = run(env, p)
    assert state["steps"]["m"]["status"] == "blocked"
    assert not ws.store.load().is_set("video.inserts")


def test_resource_limits_serialize_compute(env):
    ACTIVE.update(compute=0, max_compute=0)
    state = run(env, plan("j9", step("a", "t-compute"), step("b", "t-compute"), step("c", "t-compute")))
    assert all(s["status"] == "passed" for s in state["steps"].values())
    assert ACTIVE["max_compute"] == 1


def test_space_gate(env):
    state = run(env, plan("j10", step("ok", "t-space", gib=30.0)))
    assert state["steps"]["ok"]["status"] == "passed"
    state = run(env, plan("j11", step("big", "t-space", gib=45.0)))
    assert state["steps"]["big"]["status"] == "blocked" and "SPACE FAIL" in state["steps"]["big"]["issues"][0]


@pytest.mark.parametrize("bad, msg", [
    ({"steps": []}, "non-empty"),
    ({"steps": [step("a", "t-compute", after=["b"]), step("b", "t-compute", after=["a"])]}, "cycle"),
    ({"steps": [step("a", "t-compute", after=["zz"])]}, "unknown step"),
    ({"steps": [step("a", "no-such-stage")]}, "unknown stage"),
    ({"job": "bad job"}, "identifier"),
])
def test_plan_validation(bad, msg):
    p = plan("j", step("a", "t-compute"))
    p.update(bad)
    with pytest.raises(WorkflowError, match=msg):
        validate_plan(p)


def test_a_plan_from_an_older_version_names_the_steps_it_cannot_run():
    """A job saved before a stage was retired must say what is wrong and what to do, not fail mid-run."""
    p = plan("old-1", step("pad-audit", "pad-audit"), step("frame-fixes", "t-compute", after=["pad-audit"]))
    with pytest.raises(WorkflowError) as exc:
        validate_plan(p)
    text = str(exc.value)
    assert "unknown stage" in text and "pad-audit" in text and "new run" in text


def test_value_set_requires_declared_key():
    with pytest.raises(ManifestError):
        ValueSet("video.nonsense")



def test_large_outputs_are_fingerprinted_head_tail(tmp_path):
    from fstk.core.hashing import SCOPE_FULL, SCOPE_HEAD_TAIL, SCOPE_JSON, Fingerprint
    from fstk.stages.base import LARGE_OUTPUT_BYTES, output_scope_for
    big = tmp_path / "master.mkv"
    with open(big, "wb") as f:  # sparse: costs no disk, reads only head + tail
        f.write(b"head")
        f.truncate(LARGE_OUTPUT_BYTES)
        f.seek(LARGE_OUTPUT_BYTES - 4)
        f.write(b"tail")
    small = tmp_path / "report.json"
    small.write_text("{}")
    assert output_scope_for(big, {}) == SCOPE_HEAD_TAIL
    assert output_scope_for(small, {}) == SCOPE_JSON                  # reports: content without time stamps
    sheet = tmp_path / "sheet.png"
    sheet.write_bytes(b"png")
    assert output_scope_for(sheet, {}) == SCOPE_FULL
    assert output_scope_for(big, {str(big): SCOPE_FULL}) == SCOPE_FULL
    fp = Fingerprint.of(big, scope=output_scope_for(big, {}))
    assert fp.scope == SCOPE_HEAD_TAIL and fp.matches()


def test_every_stage_module_is_registered_by_the_package_import():
    """Guards against a stage module that only registers when a test imports it directly."""
    import pkgutil

    import fstk.stages as pkg
    from fstk.stages.base import REGISTRY

    modules = {m.name for m in pkgutil.iter_modules(pkg.__path__)} - {"base", "ldaudio_build", "dvdborrow", "frame_probe"}   # helpers
    owners = {cls.__module__.rsplit(".", 1)[-1] for cls in REGISTRY.values()}
    assert modules <= owners, modules - owners


def test_recheck_space_unblocks_every_space_blocked_step_when_room_appears(env, tmp_path):
    prof, ws, src, _ = env
    free = {"gib": 50}
    ledger = SpaceLedger(tmp_path / "ledger2.json", reserve_gib=10,
                         disk_usage=lambda p: Usage(0, 0, int(free["gib"] * GIB)))
    p = plan("jr", step("a", "t-space", gib=45.0), step("b", "t-space", gib=45.0),
             step("g", "t-needs-frames"))
    events = []
    eng = Engine(prof, p, actor="t", ledger=ledger, events=events.append)
    state = eng.run()
    assert state["steps"]["a"]["status"] == "blocked" and state["steps"]["b"]["status"] == "blocked"
    assert state["steps"]["g"]["status"] == "blocked" and "SPACE" not in state["steps"]["g"]["issues"][0]
    # still short: stays blocked, the message is refreshed with the new numbers
    free["gib"] = 52
    res = eng.recheck_space_offline()
    assert set(res) == {"a", "b"} and not any(c.ok for c in res.values())
    assert eng.state["steps"]["a"]["status"] == "blocked"
    assert "went from 50.0 to 52.0 GiB" in eng.state["steps"]["a"]["issues"][0]        # shows it measured again
    res = eng.recheck_space_offline()                                                  # nothing freed meanwhile
    assert "free space is unchanged (52.0 GiB, same as last time)" in res["a"].describe()
    # room appears: both space-blocked steps clear; the gate-blocked one is untouched
    free["gib"] = 120        # room for both at once (45 + 45 + reserve 10), whatever order the engine launches them in
    events.clear()
    eng2 = Engine(prof, p, actor="t", ledger=ledger, events=events.append)
    res = eng2.recheck_space_offline()
    assert all(c.ok for c in res.values())
    assert eng2.state["steps"]["a"]["status"] == "pending" and eng2.state["steps"]["b"]["status"] == "pending"
    assert eng2.state["steps"]["g"]["status"] == "blocked"
    assert [e["step"] for e in events if e["kind"] == "step-unblocked"] == ["a", "b"]
    # the saved state agrees, and the next run now executes them
    state = Engine(prof, p, actor="t", ledger=ledger).run()
    assert state["steps"]["a"]["status"] == "passed" and state["steps"]["b"]["status"] == "passed"


def test_heavy_gate_runs_one_heavy_step_at_a_time_across_runs(env):
    """Owner decision: one heavy job at a time across every plan the app runs (queue + direct runs)."""
    import threading

    prof, ws, src, ledger = env
    ACTIVE.update(compute=0, max_compute=0)
    events: list[dict] = []
    first = Engine(prof, plan("h1", step("a", "t-compute"), step("b", "t-compute", after=["a"])), actor="t",
                   ledger=ledger, priority=1)
    second = Engine(prof, plan("h2", step("c", "t-compute")), actor="t", ledger=ledger, priority=2,
                    events=events.append)
    out = {}
    threads = [threading.Thread(target=lambda e=e, k=k: out.__setitem__(k, e.run())) for k, e in
               (("first", first), ("second", second))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert ACTIVE["max_compute"] == 1
    assert all(s["status"] == "passed" for st in out.values() for s in st["steps"].values())
    from fstk.workflow.engine import HEAVY

    assert HEAVY.holder_label == ""                               # released at the end


def test_heavy_gate_prefers_the_lower_queue_position():
    from fstk.workflow.engine import HeavyGate

    gate, a, b, c = HeavyGate(), object(), object(), object()
    assert gate.try_acquire(a, 5)
    assert not gate.try_acquire(c, 9) and not gate.try_acquire(b, 2)
    gate.release(a)
    assert not gate.try_acquire(c, 9)            # b (position 2) is waiting and goes first
    assert gate.try_acquire(b, 2)
    assert gate.try_acquire(b, 2)                # the holder may run its own second heavy step


class _Run:
    """A stand-in run for the gate (it only reads ``job``)."""

    def __init__(self, job: str):
        self.job = job


def test_a_higher_ranked_run_still_starting_keeps_its_claim_on_the_heavy_slot():
    """Flex 2026-12-01: after a restart, S02E11 (third in the queue) took the slot while S02E07 (first) was still
    checking its finished steps; S02E07 then waited four hours. A run the queue has started counts by its place
    until it has asked."""
    from fstk.workflow.engine import HeavyGate

    gate = HeavyGate()
    first, third = _Run("delivery-s02e07"), _Run("delivery-s02e11")
    gate.expect(first.job, 1)
    gate.expect(third.job, 3)
    assert not gate.try_acquire(third, 3)                 # the first is still checking its steps
    assert gate.try_acquire(first, 1)                     # it is not held back by its own claim
    gate.release(first)
    gate.arrive(first.job)
    assert gate.try_acquire(third, 3)


def test_a_started_run_with_no_heavy_step_ready_lets_lower_ranked_runs_go(env):
    """The claim ends after the run's first scheduling pass, so a run that is only downloading (no heavy step ready)
    does not hold back the heavy work below it."""
    prof, ws, src, ledger = env
    from fstk.workflow.engine import HEAVY

    light = Engine(prof, plan("light-job", step("a", "t-review")), actor="t", ledger=ledger, priority=1)
    HEAVY.expect(light.job, 1)
    light.run()                                           # ends awaiting review: never asked for the slot
    other = _Run("heavy-job")
    assert HEAVY.try_acquire(other, 5)
    HEAVY.release(other)


@register
class TJsonReport(Stage):
    id = "t-json-report"

    def plan(self, ctx, params):
        out = ctx.root("reports") / "probe.json"
        return StepPlan(self.id, params, outputs=[out], data={"out": str(out)})

    def run(self, ctx, plan):
        import json
        from datetime import UTC, datetime

        _bump("json")
        Path(plan.data["out"]).parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).isoformat()
        Path(plan.data["out"]).write_text(json.dumps({"created_utc": stamp, "frames": 4,
                                                      "nested": [{"probe_utc": stamp, "ok": True}]}))
        return StepOutput()


def test_a_rewrite_with_only_new_time_stamps_keeps_later_steps_and_their_approval(env):
    """Mac 2026-11-23: a second job rewrote the shared reports (same data, new created_utc); resuming the first job
    after Approve then threw away the approved alignment and asked for the review again, forever."""
    prof, ws, _src, _ = env
    first = plan("delivery-first", step("p", "t-json-report"), step("r", "t-review", after=["p"]))
    state = run(env, first)
    assert state["steps"]["r"]["status"] == "awaiting-review"
    assert state["steps"]["p"]["outputs"][0]["scope"] == "json-content"
    ws.approvals.record(review="t-evidence", decision="APPROVED", note="ok", actor="op",
                        evidence=[Path(fp["path"]) for fp in state["steps"]["r"]["outputs"]], manifest=ws.store.load())
    time.sleep(0.01)
    second = run(env, plan("delivery-second", step("p", "t-json-report")))   # CP60: kept, not redone
    assert second["steps"]["p"]["carried_from"] == "delivery-first" and CALLS["json"] == 1
    report = Path(state["steps"]["p"]["outputs"][0]["path"])            # another job's rewrite: new time stamps
    report.write_text(report.read_text().replace(json.loads(report.read_text())["created_utc"],
                                                 "2026-11-24T00:00:00+00:00"))
    state = run(env, first)
    assert state["steps"]["p"]["status"] == "passed" and state["steps"]["r"]["status"] == "passed"
    assert CALLS["json"] == 1 and CALLS["review"] == 1                   # nothing re-ran


def test_a_real_change_in_a_json_report_still_invalidates(env):
    import json

    state = run(env, plan("j-json", step("p", "t-json-report")))
    out = Path(state["steps"]["p"]["outputs"][0]["path"])
    doc = json.loads(out.read_text())
    out.write_text(json.dumps({**doc, "frames": 5}))
    state = run(env, plan("j-json", step("p", "t-json-report")))
    assert CALLS["json"] == 2 and state["steps"]["p"]["status"] == "passed"


def test_one_job_of_an_episode_runs_at_a_time(env):
    """Flex 2026-11-30: a window run and a queue run of S02E05 ran side by side; the window run's cadence rewrote
    the queue job's cadence log and that job had to start again from cadence. A second job of the same episode now
    stops before touching anything; a lock left by a process that is gone is taken over."""
    import os

    from fstk.core.errors import WorkflowError
    from fstk.core.fsio import exclusive_lock

    prof, ws, src, ledger = env
    eng = Engine(prof, plan("second", step("m", "t-measure", source=str(src))), actor="t", ledger=ledger)
    with exclusive_lock(eng.episode_lock_path, purpose="job:first-job"):
        with pytest.raises(WorkflowError, match="already being run by first-job"):
            eng.run()
    assert "measure" not in CALLS and not (ws.job_dir("second") / "state.json").exists()
    eng.episode_lock_path.write_text(f"pid=999999 host={os.uname().nodename} started_utc=2026-11-30T00:00:00+00:00 "
                                     "purpose=job_first-job\n")      # the app that held it was killed
    state = eng.run()
    assert state["steps"]["m"]["status"] == "passed" and not eng.episode_lock_path.exists()


def test_wind_down_finishes_the_running_step_then_resumes_at_the_next_one(env):
    """Owner 2026-12-01: "Restart when idle" restarts at the end of the current stage, not the whole intake or
    delivery, and the work resumes upon relaunch."""
    from fstk.workflow.queue import QUEUED, outcome

    prof, _ws, _src, ledger = env
    p = plan("wind", step("a", "t-space", gib=0.001), step("b", "t-space", ["a"], gib=0.001),
             step("c", "t-space", ["b"], gib=0.001))
    eng = Engine(prof, p, actor="tester", ledger=ledger,
                 events=lambda ev: eng.wind_down.set() if ev.get("kind") == "step-start" else None)
    state = eng.run()
    assert {s: st["status"] for s, st in state["steps"].items()} == {"a": "passed", "b": "interrupted",
                                                                    "c": "interrupted"}
    assert CALLS["space"] == 1
    status, detail = outcome(state, cancelled=False)
    assert status == QUEUED and "resumes at b" in detail
    again = Engine(prof, p, actor="tester", ledger=ledger).run()          # the relaunched app carries on
    assert all(st["status"] == "passed" for st in again["steps"].values()) and CALLS["space"] == 3


@register
class TDownload(Stage):
    id = "t-download"
    resource = "network"

    def run(self, ctx, plan):
        _bump("download")
        return StepOutput()


def test_a_waiting_restart_still_lets_a_download_start_but_nothing_else(env):
    """Owner 2026-12-02: an intake added while a restart waited sat "queued" behind an hour-long stack render.
    While winding down, a run may still start its download (it resumes after the restart); no other step."""
    prof, _ws, _src, ledger = env
    p = plan("dl", step("d", "t-download"), step("c", "t-compute", ["d"]))
    eng = Engine(prof, p, actor="tester", ledger=ledger)
    eng.wind_down.set()                                  # the queue starts it while a restart is waiting
    state = eng.run()
    assert state["steps"]["d"]["status"] == "passed" and CALLS["download"] == 1
    assert state["steps"]["c"]["status"] == "interrupted"


def test_the_engine_reports_its_start_phases_and_ends_ended(env, monkeypatch):
    """The queue's watchdog reads ``phase`` to tell a stuck start (Legion 2026-12-03)."""
    prof, ws, src, ledger = env
    seen = []
    orig = Engine._phase
    monkeypatch.setattr(Engine, "_phase", lambda self, name: (seen.append(name), orig(self, name))[1])
    engine = Engine(prof, plan("jp", step("m", "t-measure", source=str(src))), actor="tester", ledger=ledger)
    assert engine.phase == "created"
    engine.run()
    assert seen[:3] == ["checking shared status", "checking tools", "taking the episode lock"]
    assert seen[3:7] == ["taking the job lock", "reading its saved state", "recording tool versions", "verifying"]
    assert "running" in seen and seen[-1] == "ended" and engine.phase == "ended"
