from __future__ import annotations

from fstk.workflow.progress import DEFAULT_SECONDS, ProgressTracker, Timings, format_duration


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def plan():
    return {"steps": [{"id": "a", "stage": "capture-inventory"}, {"id": "b", "stage": "stack-render"},
                      {"id": "c", "stage": "encode-final"}, {"id": "d", "stage": "efm-select"}]}


def test_format_duration():
    assert format_duration(5) == "5s" and format_duration(125) == "2m 05s" and format_duration(7500) == "2h 05m"
    assert format_duration(None) == "–"


def test_weighted_overall_and_counts():
    clk = Clock()
    t = ProgressTracker(plan(), clock=clk)
    snap = t.snapshot()
    assert snap.total == 4 and snap.done == 0 and snap.overall == 0 and snap.state == "idle"
    t.on_event({"kind": "step-start", "step": "a"})
    clk.t += 60
    t.on_event({"kind": "step-passed", "step": "a"})
    t.on_event({"kind": "step-start", "step": "b"})
    t.on_event({"kind": "progress", "step": "b", "fraction": 0.5, "message": "rendering"})
    snap = t.snapshot()
    total = sum(DEFAULT_SECONDS[s] for s in ("capture-inventory", "stack-render", "encode-final", "efm-select"))
    want = (DEFAULT_SECONDS["capture-inventory"] + 0.5 * DEFAULT_SECONDS["stack-render"]) / total
    assert abs(snap.overall - want) < 1e-9
    assert snap.done == 1 and snap.state == "running" and snap.headline() == "Running b"
    assert snap.current[0].message == "rendering"


def test_step_eta_needs_basis():
    clk = Clock()
    t = ProgressTracker(plan(), clock=clk)
    t.on_event({"kind": "step-start", "step": "b"})
    t.on_event({"kind": "progress", "step": "b", "fraction": 0.5})
    assert t.step_eta("b") is None                      # no time has passed yet: no estimate
    clk.t += 100
    assert abs(t.step_eta("b") - 100) < 1e-6
    t.on_event({"kind": "progress", "step": "b", "fraction": None, "message": "working"})
    assert t.step_eta("b") is None                      # indeterminate step: never an invented ETA


def test_overall_eta_needs_history_and_ignores_other_stages_speed(tmp_path):
    clk = Clock()
    tm = Timings(tmp_path / "t.json")
    for stage in ("capture-inventory", "stack-render", "encode-final", "efm-select"):
        tm.record(stage, 1000)
    t = ProgressTracker(plan(), timings=tm, clock=clk)
    assert t.snapshot().overall_eta == 4000             # history for every unfinished step
    # no history: unknown, and a fast finished step must not make the rest look quick
    t2 = ProgressTracker(plan(), clock=clk)
    assert t2.snapshot().overall_eta is None
    t2.on_event({"kind": "step-start", "step": "a"})
    clk.t += 24                                          # a 24 s inventory against a 600 s default
    t2.on_event({"kind": "step-passed", "step": "a"})
    t2.on_event({"kind": "step-start", "step": "b"})
    t2.on_event({"kind": "progress", "step": "b", "fraction": 0.0, "message": "pass 1"})
    clk.t += 400
    assert t2.snapshot().overall_eta is None
    # a failed/blocked step makes the run unable to finish: no ETA
    t.on_event({"kind": "step-blocked", "step": "b", "issues": ["space"]})
    assert t.snapshot().overall_eta is None


def test_running_step_slower_than_history_gives_no_figure(tmp_path):
    clk = Clock()
    tm = Timings(tmp_path / "t.json")
    tm.record("stack-render", 100)
    p = {"steps": [{"id": "b", "stage": "stack-render"}]}
    t = ProgressTracker(p, timings=tm, clock=clk)
    t.on_event({"kind": "step-start", "step": "b"})
    clk.t += 50
    assert t.snapshot().overall_eta == 50
    clk.t += 100
    assert t.snapshot().overall_eta is None


def test_timings_persist_median_and_ignore_instant_steps(tmp_path):
    p = tmp_path / "x" / "timings.json"
    tm = Timings(p)
    for v in (100, 300, 200):
        tm.record("encode-final", v)
    tm.record("encode-final", 0.2)
    again = Timings(p)
    assert again.median("encode-final") == 200 and len(again.data["encode-final"]) == 3
    (tmp_path / "bad.json").write_text("{nope")
    assert Timings(tmp_path / "bad.json").data == {}


def test_failure_waiting_and_resume_state():
    clk = Clock()
    t = ProgressTracker(plan(), clock=clk)
    t.load_state({"steps": {"a": {"status": "passed"}, "d": {"status": "awaiting-review"}}})
    snap = t.snapshot()
    assert snap.done == 1 and snap.state == "waiting" and snap.headline() == "Waiting for you: d"
    t.load_state({"steps": {"b": {"status": "running"}}})      # a dead run's "running" is shown as interrupted
    snap = t.snapshot()
    assert t.steps["b"].status == "interrupted" and not snap.current and snap.state == "failed"
    assert "interrupted" in snap.headline()
    t.on_event({"kind": "step-failed", "step": "b", "issues": ["boom"]})
    snap = t.snapshot()
    assert snap.state == "failed" and "boom" in snap.failed[0].detail
    t.on_event({"kind": "step-start", "step": "b"})
    assert t.snapshot().state == "running"
    for sid in "bcd":
        t.on_event({"kind": "step-passed", "step": sid})
    assert t.snapshot().state == "finished" and t.snapshot().overall == 1.0


def test_pause_does_not_count_as_working_time():
    clk = Clock()
    t = ProgressTracker(plan(), clock=clk)
    t.on_event({"kind": "step-start", "step": "b"})
    t.on_event({"kind": "progress", "step": "b", "fraction": 0.5})
    clk.t += 100
    t.on_event({"kind": "paused"})
    clk.t += 5000                                       # a long pause
    assert t.snapshot().paused and t.snapshot().headline() == "Paused"
    assert t.snapshot().steps[1].elapsed(t.paused_at) == 100
    t.on_event({"kind": "resumed"})
    assert not t.snapshot().paused
    assert abs(t.step_eta("b") - 100) < 1e-6            # still 100 s elapsed at 50%: ETA unaffected by the pause


def test_resumed_step_time_left_ignores_what_was_already_done():
    clk = Clock()
    t = ProgressTracker(plan(), clock=clk)
    t.on_event({"kind": "step-start", "step": "b"})
    t.on_event({"kind": "progress", "step": "b", "fraction": 0.5, "start_fraction": 0.5})
    clk.t += 100
    t.on_event({"kind": "progress", "step": "b", "fraction": 0.6, "start_fraction": 0.5})
    # 10 % in 100 s from a start of 50 %: 40 % left is 400 s (not 67 s as if all 60 % had been done in 100 s)
    assert abs(t.step_eta("b") - 400) < 1e-6


def test_a_step_waiting_for_the_heavy_slot_is_waiting_not_interrupted():
    """S02E11 2026-12-02: the saved "interrupted" from before a crash stayed while the new run only waited for the
    heavy slot, and the banner said the step "was interrupted"."""
    from fstk.workflow.progress import STATUS_WORDS

    t = ProgressTracker(plan(), clock=Clock())
    t.load_state({"steps": {"a": {"status": "passed"}, "b": {"status": "running"}}})     # dead run: interrupted
    assert t.snapshot().failed
    t.on_event({"kind": "step-waiting", "step": "b",
                "detail": "waiting for DS9:S02E12 encode (one heavy job at a time)"})
    snap = t.snapshot()
    assert t.steps["b"].status == "queued" and STATUS_WORDS["queued"] == "waiting"
    assert not snap.failed and not snap.current and snap.state != "failed"
    assert snap.headline() == "Waiting to start b (one heavy job at a time)"
    t.on_event({"kind": "step-start", "step": "b"})
    assert t.snapshot().current and t.snapshot().headline() == "Running b"


def test_steps_left_interrupted_by_a_restart_read_pending_once_the_run_is_going():
    """S02E11 2026-12-02: after a restart, the queue's tracker read the state just before the engine reset the
    left-over "interrupted" steps to pending: they showed "interrupted" and the banner said "Video trim was
    interrupted" while the run was going. They are pending (not reached yet), and not a problem."""
    t = ProgressTracker(plan(), clock=Clock())
    t.load_state({"steps": {"a": {"status": "passed"}, "b": {"status": "interrupted"},
                            "c": {"status": "interrupted"}, "d": {"status": "interrupted"}}})
    assert t.snapshot().failed                                  # a stopped run: interrupted is worth a look
    t.on_event({"kind": "verified", "step": ""})               # the first word from the run going now
    snap = t.snapshot()
    assert [t.steps[s].status for s in "bcd"] == ["pending"] * 3 and not snap.failed
    t.on_event({"kind": "step-start", "step": "b"})
    assert t.steps["b"].status == "running" and t.steps["c"].status == "pending"


def test_upcoming_steps_read_pending_and_only_a_real_block_reads_blocked():
    """Owner 2026-12-02: "Pending" for every step not reached yet: never started, or held only because a step before
    it has not passed (still to run, or waiting for a review). A step blocked for a reason of its own stays blocked."""
    from fstk.workflow.progress import STATUS_WORDS

    t = ProgressTracker(plan(), clock=Clock())
    t.load_state({"steps": {"a": {"status": "awaiting-review"},
                            "b": {"status": "blocked", "blocked_by": ["a"]},
                            "c": {"status": "blocked", "issues": ["SPACE FAIL | target=D:\\\\ | free=0.0 GiB"]},
                            "d": {"status": "cancelled"}}})
    shown = {sid: STATUS_WORDS[st.shown_status] for sid, st in t.steps.items()}
    assert shown == {"a": "needs you", "b": "pending", "c": "blocked", "d": "pending"}
    assert STATUS_WORDS["pending"] == "pending" and STATUS_WORDS["queued"] == "waiting"
