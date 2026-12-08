# ruff: noqa: F811  (``env`` is test_engine's fixture, taken as a parameter)
"""Finished steps are kept across restarts, resumed jobs and new jobs (owner request 2026-11-24: "make sure stages
completed are being saved / aren't being rerun when the app is restarted / a session resumes").

Each test counts how often every step really ran (``CALLS``) through a chain  measure → copy → copy2  where each
step reads the previous step's file, like the real stack → cadence → trim chain.
"""
from __future__ import annotations

import json
from pathlib import Path

from fstk.stages.base import Stage, StepOutput, StepPlan, register
from tests.unit.test_engine import CALLS, _bump, env, plan, run, step  # noqa: F401

FAIL_ONCE: set[str] = set()


@register
class TCopy(Stage):
    id = "t-copy"

    def plan(self, ctx, params):
        src = ctx.root("reports") / params["src"]
        out = ctx.root("reports") / params["out"]
        return StepPlan(self.id, params, inputs=[src], outputs=[out], data={"src": str(src), "out": str(out)})

    def run(self, ctx, plan):
        name = plan.params["out"]
        _bump(name)
        if name in FAIL_ONCE:
            FAIL_ONCE.discard(name)
            from fstk.core.errors import ToolError
            raise ToolError(f"{name}: simulated tool failure")
        Path(plan.data["out"]).write_text(Path(plan.data["src"]).read_text().upper())
        return StepOutput()


def chain(job, **extra):
    _, _, src, _ = ENV[0]
    return plan(job, step("m", "t-measure", source=str(src), **extra),
                step("a", "t-copy", after=["m"], src="measure.txt", out="a.txt"),
                step("b", "t-copy", after=["a"], src="a.txt", out="b.txt"))


ENV: list = []


def runs(name):
    return CALLS.get(name, 0)


def setup(env):
    ENV[:] = [env]
    FAIL_ONCE.clear()


def state_file(env, job):
    _, ws, _, _ = env
    return ws.job_dir(job) / "state.json"


# ------------------------------------------------------------------ the same job again (app restarted)
def test_after_a_failure_only_the_failed_step_runs_again(env):
    setup(env)
    FAIL_ONCE.add("b.txt")
    first = run(env, chain("j"))
    assert first["steps"]["b"]["status"] == "failed"
    again = run(env, chain("j"))                                       # restart, Run again: same job resumes
    assert again["steps"]["b"]["status"] == "passed"
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 2)


def test_a_step_cut_off_by_closing_the_app_runs_again_and_nothing_before_it(env):
    setup(env)
    run(env, chain("j"))
    path = state_file(env, "j")
    st = json.loads(path.read_text())
    st["steps"]["b"]["status"] = "running"                            # the app died while b was running
    path.write_text(json.dumps(st))
    again = run(env, chain("j"))
    assert again["steps"]["b"]["status"] == "passed"
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 2)


def test_a_finished_job_run_again_does_nothing(env):
    setup(env)
    run(env, chain("j"))
    run(env, chain("j"))
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 1)


# ------------------------------------------------------------------ a new job (plan changed, app updated)
def test_a_new_job_keeps_every_finished_step_of_an_earlier_one(env):
    """Before CP60 a plan that differed at all (an update adding a step, a moved estimate) redid everything."""
    setup(env)
    run(env, chain("delivery-old"))
    p = chain("delivery-new", planned_gib=3.2)                                  # estimates move between runs
    p["steps"].append(step("c", "t-copy", after=["b"], src="b.txt", out="c.txt"))   # an update added a step
    new = run(env, p)
    assert {s: new["steps"][s]["status"] for s in "mabc"} == dict.fromkeys("mabc", "passed")
    assert new["steps"]["m"]["carried_from"] == "delivery-old" and "carried_from" not in new["steps"]["c"]
    assert (runs("measure"), runs("a.txt"), runs("b.txt"), runs("c.txt")) == (1, 1, 1, 1)


def test_a_new_job_redoes_what_changed_since_and_everything_after_it(env):
    setup(env)
    run(env, chain("delivery-old"))
    _, _, src, _ = env
    src.write_text("a b c")                                             # the source changed: 3 words, not 4
    run(env, chain("delivery-new"))
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (2, 2, 2)


def test_a_new_job_does_not_keep_a_step_whose_value_another_job_replaced(env):
    setup(env)
    run(env, chain("delivery-old"))
    _, ws, _, _ = env
    with ws.store.transaction(by="t", reason="another job measured again") as m:
        m.set("video.frames", 99, by="stage:t-measure", note="elsewhere")
    run(env, chain("delivery-new"))
    assert runs("measure") == 2                                          # not kept: its value is not its own any more


def test_different_settings_are_not_carried_over(env):
    setup(env)
    run(env, chain("delivery-old"))
    run(env, chain("delivery-new", name="measure-2"))                             # a real parameter changed
    assert runs("measure") == 1 and runs("measure-2") == 1


def test_plans_made_to_redo_something_always_run(env):
    """A re-encode, an A/V round or a redo is a new job on purpose: nothing is carried into it."""
    setup(env)
    run(env, chain("delivery-old"))
    redo = run(env, chain("reencode-x"))
    assert "carried_from" not in redo["steps"]["m"] and runs("measure") == 2


def test_a_stage_that_fills_its_own_gaps_is_planned_again(env, monkeypatch):
    import tests.unit.test_engine as te

    setup(env)
    run(env, chain("delivery-old"))
    monkeypatch.setattr(te.TMeasure, "carry_over", False)               # like efm-decode / archive-download
    new = run(env, chain("delivery-new"))
    assert runs("measure") == 2 and "carried_from" not in new["steps"]["m"]


def test_the_progress_panel_shows_kept_and_carried_steps_as_done():
    from fstk.workflow.progress import ProgressTracker

    t = ProgressTracker({"steps": [{"id": "m", "stage": "t-measure"}, {"id": "a", "stage": "t-copy"}]})
    t.on_event({"kind": "steps-carried-over", "donor": "delivery-old", "steps": ["m"]})
    t.on_event({"kind": "step-kept", "step": "a", "detail": "kept"})
    assert {s.id: s.status for s in t.snapshot().steps} == {"m": "passed", "a": "passed"}


# ------------------------------------------------------------------ an upstream re-run with the same result
def test_when_an_upstream_rerun_gives_the_same_result_later_steps_are_kept(env):
    """PC-B 2026-11-24 14:20: stack-render ran again, gave the identical master, and 32 min of cadence re-ran."""
    setup(env)
    events = []
    run(env, chain("j"))
    _, ws, src, _ = env
    src.write_text("w x y z")                                            # input changed, but still 4 words
    again = run(env, chain("j"), events=events.append)
    assert runs("measure") == 2 and (runs("a.txt"), runs("b.txt")) == (1, 1)
    assert again["steps"]["a"]["status"] == again["steps"]["b"]["status"] == "passed"
    assert [e["step"] for e in events if e["kind"] == "step-kept"] == ["a", "b"]
    run(env, chain("j"))                                                 # and they stay kept afterwards
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (2, 1, 1)


def test_when_an_upstream_rerun_gives_a_different_result_later_steps_run(env):
    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    src.write_text("one two")
    again = run(env, chain("j"))
    assert again["steps"]["b"]["status"] == "passed"
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (2, 2, 2)
    assert Path(again["steps"]["b"]["outputs"][0]["path"]).read_text() == "FRAMES=2\n"


def test_an_upstream_rerun_that_fails_keeps_later_steps_waiting_then_compares_when_it_passes(env):
    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    src.write_text("w x y z")
    import tests.unit.test_engine as te
    real = te.TMeasure.run

    def broken(self, ctx, plan):
        from fstk.core.errors import ToolError
        raise ToolError("tool missing")

    te.TMeasure.run = broken
    try:
        failed = run(env, chain("j"))
    finally:
        te.TMeasure.run = real
    assert failed["steps"]["m"]["status"] == "failed" and failed["steps"]["a"]["status"] in ("pending", "blocked")
    fixed = run(env, chain("j"))                                         # next session: m runs, same result
    assert fixed["steps"]["a"]["status"] == fixed["steps"]["b"]["status"] == "passed"
    assert (runs("a.txt"), runs("b.txt")) == (1, 1)


def test_a_large_input_is_checked_by_size_and_ends_not_read_in_full(tmp_path):
    """PC-B 2026-11-24 16:36: cadence's 35 GB master input was fully hashed on every resume (1 min 49 s silent)."""
    from fstk.core.hashing import SCOPE_FULL, SCOPE_HEAD_TAIL, SCOPE_JSON
    from fstk.stages.base import LARGE_OUTPUT_BYTES, input_scope_for

    big = tmp_path / "master.mkv"
    with big.open("wb") as f:                                            # sparse: no real 1 GiB written
        f.truncate(LARGE_OUTPUT_BYTES)
    small = tmp_path / "small.flac"
    small.write_bytes(b"x")
    (tmp_path / "r.json").write_text("{}")
    assert input_scope_for(big, {}) == SCOPE_HEAD_TAIL
    assert input_scope_for(small, {}) == SCOPE_FULL
    assert input_scope_for(tmp_path / "r.json", {}) == SCOPE_JSON
    assert input_scope_for(big, {str(big): SCOPE_FULL}) == SCOPE_FULL   # a stage can still ask for a full hash


def test_the_progress_panel_says_when_the_run_is_checking_finished_steps():
    from fstk.workflow.progress import ProgressTracker

    t = ProgressTracker({"steps": [{"id": "m", "stage": "t-measure"}]})
    t.on_event({"kind": "verifying", "detail": "checking the files of finished steps before carrying on"})
    assert "checking" in t.note
    t.on_event({"kind": "verified"})
    assert t.note == ""


# ------------------------------------------------------------------ "Restart from here" (owner request 2026-11-24)
def _restart(env, job, sid):
    from fstk.workflow.engine import restart_from

    _, ws, _, _ = env
    path = state_file(env, job)
    st = json.loads(path.read_text())
    affected = restart_from(chain(job), st, sid, ws.store.load(), actor="op")
    path.write_text(json.dumps(st))
    return affected, st


def test_restart_from_a_step_runs_it_again_and_keeps_later_steps_when_it_gives_the_same(env):
    setup(env)
    run(env, chain("j"))
    affected, st = _restart(env, "j", "a")
    assert affected == ["a", "b"] and st["restarts"][-1]["step"] == "a"
    assert st["steps"]["a"]["status"] == "stale" and st["steps"]["b"]["status"] == "stale"
    again = run(env, chain("j"))
    assert all(s["status"] == "passed" for s in again["steps"].values())
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 2, 1)     # b kept: a gave the same file back


def test_restart_from_runs_later_steps_when_the_result_changes(env):
    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    _restart(env, "j", "m")
    src.write_text("something else")                  # the re-run measures a different source
    again = run(env, chain("j"))
    assert again["steps"]["b"]["status"] == "passed"
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (2, 2, 2)


def test_restart_from_an_unknown_step_is_refused(env):
    import pytest

    from fstk.core.errors import WorkflowError

    setup(env)
    run(env, chain("j"))
    with pytest.raises(WorkflowError):
        _restart(env, "j", "zz")


def test_a_passed_step_shows_what_it_reported(env):
    from fstk.workflow.progress import ProgressTracker

    setup(env)
    first = run(env, chain("j"))
    t = ProgressTracker(chain("j"))
    t.load_state(first)
    t.on_event({"kind": "step-passed", "step": "a", "detail": "no frame fixes chosen"})
    assert t.steps["a"].detail == "no frame fixes chosen" and t.steps["b"].detail == ""


# ------------------------------------------------------------------ an input file that is not there (Legion 2026-12-04)
def test_an_input_that_goes_missing_does_not_throw_away_what_was_made_from_it(env):
    """S01E16's DVD file was deleted for a few minutes: every step that used it was marked out of date and the
    steps after them with it, 3 hours of work. A file that is not there has not changed."""
    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    text = src.read_text()
    src.unlink()
    gone = run(env, chain("j"))
    assert {k: v["status"] for k, v in gone["steps"].items()} == {"m": "passed", "a": "passed", "b": "passed"}
    assert gone["steps"]["m"]["inputs_not_here"] == [str(src)]
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 1)
    src.write_text(text)                                                   # it comes back as it was
    back = run(env, chain("j"))
    assert "inputs_not_here" not in back["steps"]["m"]
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 1)


def test_an_input_that_comes_back_different_is_still_caught(env):
    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    src.unlink()
    run(env, chain("j"))
    src.write_text("one two")                                              # a different file in its place
    again = run(env, chain("j"))
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (2, 2, 2)
    assert Path(again["steps"]["b"]["outputs"][0]["path"]).read_text() == "FRAMES=2\n"


def test_work_an_earlier_version_threw_away_over_a_missing_input_is_taken_back(env, monkeypatch):
    """The state Legion's S01E16 was left in: the step that used the file out of date and blocked, the steps after
    it set aside with what they were made from. The file is back, identical: nothing runs again."""
    import fstk.workflow.engine as eng

    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    text = src.read_text()
    src.unlink()
    monkeypatch.setattr(eng, "_absent", lambda fp: False)                  # how the older version saw a missing file
    hurt = run(env, chain("j"))
    assert hurt["steps"]["m"]["status"] in ("blocked", "failed")           # (a real stage is blocked by its prerequisites)
    assert hurt["steps"]["m"]["stale_reason"].startswith("input changed")
    assert hurt["steps"]["a"]["status"] == "blocked" and "held" in hurt["steps"]["a"]
    monkeypatch.undo()
    src.write_text(text)
    events = []
    back = run(env, chain("j"), events=events.append)
    assert {k: v["status"] for k, v in back["steps"].items()} == {"m": "passed", "a": "passed", "b": "passed"}
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 1)
    assert [e["step"] for e in events if e["kind"] == "step-revived"] == ["m"]
    assert [e["step"] for e in events if e["kind"] == "step-kept"] == ["a", "b"]


def test_a_step_that_really_changed_is_not_taken_back(env, monkeypatch):
    import fstk.workflow.engine as eng

    setup(env)
    run(env, chain("j"))
    _, _, src, _ = env
    src.unlink()
    monkeypatch.setattr(eng, "_absent", lambda fp: False)
    run(env, chain("j"))
    monkeypatch.undo()
    src.write_text("one two")                                              # not the file it was
    back = run(env, chain("j"))
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (2, 2, 2)
    assert back["steps"]["b"]["status"] == "passed"


# ------------------------------------------------------------------ outputs no longer needed (CP161)
@register
class TDeliver(TCopy):
    id = "t-deliver"
    deliverable = True


@register
class TAutoReviewed(TCopy):
    """A reviewed stage whose automatic checks passed: it needed no approval (like dvd-retime)."""
    id = "t-auto-reviewed"
    review = "t-auto-review"

    def run(self, ctx, plan):
        out = super().run(ctx, plan)
        out.needs_review = False
        return out


def chain4(job, *, middle="t-copy", last="t-copy"):
    _, _, src, _ = ENV[0]
    return plan(job, step("m", "t-measure", source=str(src)),
                step("a", middle, after=["m"], src="measure.txt", out="a.txt"),
                step("b", "t-copy", after=["a"], src="a.txt", out="b.txt"),
                step("c", last, after=["b"], src="b.txt", out="c.txt"))


def reports(env):
    prof, ws, _, _ = env
    return prof.root("reports", ws.episode)


def test_an_intermediate_deleted_after_what_reads_it_is_done_is_not_made_again(env):
    """Owner 2026-12-08: Part II's encoded video was deleted after its final file was made; Run re-encoded it."""
    setup(env)
    run(env, chain("j"))
    (reports(env) / "a.txt").unlink()                                  # b has read it and passed
    again = run(env, chain("j"))
    assert all(again["steps"][s]["status"] == "passed" for s in ("m", "a", "b"))
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 1)


def test_a_deleted_last_output_or_one_still_to_be_read_is_made_again(env):
    setup(env)
    run(env, chain("j"))
    (reports(env) / "b.txt").unlink()                                  # nothing after b: it is the result
    run(env, chain("j"))
    assert (runs("measure"), runs("a.txt"), runs("b.txt")) == (1, 1, 2)
    (reports(env) / "a.txt").unlink()
    (reports(env) / "b.txt").unlink()                                  # b must run, so it needs a.txt again
    run(env, chain("j"))
    assert (runs("a.txt"), runs("b.txt")) == (2, 3)


def test_a_deleted_delivered_file_is_always_made_again(env):
    setup(env)
    run(env, chain4("j", middle="t-deliver"))
    (reports(env) / "a.txt").unlink()                                  # its readers passed, but it is the delivery
    run(env, chain4("j", middle="t-deliver"))
    assert runs("a.txt") == 2


def test_a_new_job_takes_over_steps_whose_outputs_are_no_longer_needed(env):
    """The new plan (Part II's delivery with the join added) runs only the new step, not the encode again."""
    setup(env)
    run(env, chain("delivery-1"))
    (reports(env) / "a.txt").unlink()
    state = run(env, chain4("delivery-2"))
    assert {s for s, st in state["steps"].items() if st.get("carried_from")} == {"m", "a", "b"}
    assert (runs("measure"), runs("a.txt"), runs("b.txt"), runs("c.txt")) == (1, 1, 1, 1)


def test_a_new_job_takes_over_a_reviewed_step_that_needed_no_review(env):
    """CP161: dvd-retime passed with "review not needed" and no new delivery job ever took it over, so retime,
    audio, remux and QC ran again and the delivery review was asked again."""
    setup(env)
    first = run(env, chain("delivery-1") | {"steps": chain4("x", middle="t-auto-reviewed")["steps"][:3]})
    assert first["steps"]["a"]["review_needed"] is False
    state = run(env, chain4("delivery-2", middle="t-auto-reviewed"))
    assert {s for s, st in state["steps"].items() if st.get("carried_from")} == {"m", "a", "b"}
    assert (runs("a.txt"), runs("c.txt")) == (1, 1)
