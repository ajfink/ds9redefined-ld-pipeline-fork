"""Deleting the captures once the stack is done (owner, 2026-12-01): when it is offered, what goes, what is kept."""
from __future__ import annotations

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.ui.services import Services
from fstk.workflow.engine import Engine, EpisodeWorkspace
from fstk.workflow.plans import intake_plan
from fstk.workspace.capture_release import captures_needed, plan_release, release
from fstk.workspace.episodes import create_from_local
from tests.integration.test_intake_flow import _local_folder

EP = EpisodeId.parse("VOY:S01E01")


def _episode(tmp_path, *, stacked=True, archive=True):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "data"),
                              "media_root": str(tmp_path / "media"), "limits": {"min_free_gb": 0.001}},
                             path=tmp_path / "machine.json")
    folder = _local_folder(tmp_path / "caps")
    create_from_local(prof, folder, actor="a")
    Engine(prof, intake_plan(EP, download=False, job="inv", include_stack_reference=False, include_efm=False),
           actor="a").run()
    ws = EpisodeWorkspace(prof, EP)
    with ws.store.transaction(by="t", reason="fixture") as m:
        if archive:
            src = dict(m.doc["sources"])
            src["archive_item"] = "voy-s01e01-item"
            m.set_sources(src)
        if stacked:
            master = prof.root("prores", EP) / "VOY-S01E01-stack-master.mkv"
            master.parent.mkdir(parents=True, exist_ok=True)
            master.write_bytes(b"m" * 5000)
            m.set_artifact("stack_master", root="prores", name=master.name)
            m.set("stack.frames", 100, by="t")
    return prof, ws, folder


def test_offered_only_once_stacked_and_only_for_archive_captures(tmp_path):
    prof, ws, _folder = _episode(tmp_path / "a", stacked=False)
    plan = plan_release(prof, EP, ws.store.load())
    assert not plan.ready and "stack master is not rendered" in plan.why_not
    prof, ws, _folder = _episode(tmp_path / "b", archive=False)
    plan = plan_release(prof, EP, ws.store.load())
    assert not plan.ready and "did not come from the Archive" in plan.why_not
    prof, ws, _folder = _episode(tmp_path / "c")
    master = prof.root("prores", EP) / "VOY-S01E01-stack-master.mkv"
    master.unlink()                                            # named, but not on this disk
    assert "not on this machine" in plan_release(prof, EP, ws.store.load()).why_not


def test_the_efm_audio_must_be_chosen_first(tmp_path):
    prof, ws, _folder = _episode(tmp_path)
    with ws.store.transaction(by="t", reason="efm") as m:
        src = dict(m.doc["sources"])
        caps = [dict(c) for c in src["captures"]]
        caps[0]["files"] = {**caps[0]["files"], "efm": {"name": "VOY-S01E01-Caretaker-L1.efm", "bytes": 10}}
        src["captures"] = caps
        m.set_sources(src)
    m = ws.store.load()
    assert "EFM audio" in captures_needed(m, master_present=True)
    with ws.store.transaction(by="t", reason="efm chosen") as w:
        w.set("audio.capture", "L1", by="t", note="test")
    assert captures_needed(ws.store.load(), master_present=True) is None


def test_not_while_a_step_reads_them_or_an_intake_waits(tmp_path):
    prof, ws, _folder = _episode(tmp_path)
    m = ws.store.load()
    assert "stack-render is reading them" in plan_release(prof, EP, m, busy_stages={"stack-render"}).why_not
    assert plan_release(prof, EP, m, busy_stages={"video-quality"}).ready      # a step that does not read them
    assert "intake" in plan_release(prof, EP, m, intake_queued=True).why_not


def test_only_the_inventoried_captures_go(tmp_path):
    prof, ws, folder = _episode(tmp_path)
    (folder / "my-notes.txt").write_text("mine")
    partial = folder / "VOY-S01E01-Caretaker-L1.tbc.partial"
    partial.write_bytes(b"p" * 10)
    plan = plan_release(prof, EP, ws.store.load())
    assert plan.ready and len(plan.files) == 5 and plan.bytes == 2 * 100 + 2 * 2 + 10
    done = release(plan)
    assert not done.left and done.bytes == plan.bytes and not done.folder_removed
    assert sorted(p.name for p in folder.iterdir()) == ["my-notes.txt"]
    after = plan_release(prof, EP, ws.store.load())
    assert not after.ready and "no captures" in after.why_not


def test_the_folder_goes_when_nothing_else_is_in_it(tmp_path):
    prof, ws, folder = _episode(tmp_path)
    done = release(plan_release(prof, EP, ws.store.load()))
    assert done.folder_removed and not folder.exists()


def test_services_record_the_deletion_and_remember_dont_delete_yet(tmp_path):
    prof, ws, folder = _episode(tmp_path)
    svc = Services(prof)
    assert svc.capture_release_offer(EP) is not None
    svc.defer_capture_release(EP, actor="op")
    assert svc.capture_release_offer(EP) is None            # asked once: the menu still does it
    assert svc.capture_release(EP).ready
    done = svc.release_captures(EP, actor="op")
    assert done.files and not list(folder.glob("*.tbc"))
    rec = ws.store.load().doc["sources"]["captures_released"]
    assert rec["complete"] and rec["by"] == "op" and rec["bytes"] == done.bytes and len(rec["files"]) == 4
    with pytest.raises(Exception, match="not deleted"):
        svc.release_captures(EP, actor="op")
    assert svc.redownload_gib(EP) == pytest.approx(done.bytes / 2**30)   # a hand-run intake asks first


def test_a_step_just_announced_as_passed_is_not_busy(tmp_path, monkeypatch):
    """CP153: the engine announces "step passed" before it saves the state file, so the file still says "running";
    the prompt asked in that gap, was told "stack-render is reading them right now" and never appeared."""
    import json

    import fstk.workspace.removal as removal

    prof, ws, _folder = _episode(tmp_path)
    svc = Services(prof)
    job_dir = ws.job_dir("delivery-x")
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "plan.json").write_text(json.dumps({"steps": [{"id": "stack-render", "stage": "stack-render"},
                                                              {"id": "cadence", "stage": "cadence"}]}))
    monkeypatch.setattr(removal, "running_jobs", lambda *_: ["delivery-x (pid 1)"])
    monkeypatch.setattr(Services, "job_state", lambda self, ep, job: {"steps": {
        "stack-render": {"status": "running"}, "cadence": {"status": "pending"}}})
    assert svc.capture_release(EP).why_not.endswith("stack-render is reading them right now")
    assert svc.capture_release_offer(EP) is None
    assert svc.capture_release(EP, ("delivery-x", "stack-render")).ready          # the event named it
    assert svc.capture_release_offer(EP, ("delivery-x", "stack-render")) is not None
    assert svc.capture_release(EP, ("another-job", "stack-render")).why_not      # only that job's step


def test_a_declined_offer_says_why_in_the_log(tmp_path, caplog):
    prof, ws, _folder = _episode(tmp_path, stacked=False)
    with caplog.at_level("INFO", logger="fstk.ui"):
        assert Services(prof).capture_release_offer(EP) is None
    assert "capture release not offered" in caplog.text and "stack master is not rendered" in caplog.text


@pytest.mark.gui
def test_the_prompt_offers_delete_and_dont_delete_yet(tmp_path, qtbot):
    from PySide6.QtWidgets import QPushButton

    from fstk.ui.app import MainWindow

    prof, ws, folder = _episode(tmp_path)
    w = MainWindow(Services(prof), actor="op")
    qtbot.addWidget(w)
    w.banner.setVisible(False)
    w._release_offered = set()
    assert w.offer_release_captures(EP.canonical)
    assert "captures" in w.banner.label.text() and "Delete them to make room?" in w.banner.label.text()
    labels = [w.banner.buttons.itemAt(i).widget().text() for i in range(w.banner.buttons.count())]
    assert labels == ["Delete", "Don't delete yet"]
    assert not w.offer_release_captures(EP.canonical)       # not asked twice in one sitting
    delete = next(w.banner.buttons.itemAt(i).widget() for i in range(w.banner.buttons.count())
                  if isinstance(w.banner.buttons.itemAt(i).widget(), QPushButton)
                  and w.banner.buttons.itemAt(i).widget().text() == "Delete")
    delete.click()
    assert not list(folder.glob("*.tbc")) and "GiB freed" in w.banner.label.text()


@pytest.mark.gui
def test_dont_delete_yet_keeps_them_and_is_not_asked_again(tmp_path, qtbot):
    from fstk.ui.app import MainWindow

    prof, ws, folder = _episode(tmp_path)
    w = MainWindow(Services(prof), actor="op")
    qtbot.addWidget(w)
    w._release_offered = set()
    assert w.offer_release_captures(EP.canonical)
    w.keep_captures(EP.canonical)
    assert list(folder.glob("*.tbc")) and "kept" in w.banner.label.text()
    w2 = MainWindow(Services(prof), actor="op")             # a new sitting: still not asked
    qtbot.addWidget(w2)
    w2._release_offered = set()
    assert not w2.offer_release_captures(EP.canonical)


@pytest.mark.gui
def test_an_unanswered_prompt_stands_until_answered(tmp_path, qtbot, monkeypatch):
    """CP158 (Legion S02E22, 2026-12-07): the prompt went up when the stack passed, a restart-when-idle took it 17 s
    later, and the new window never showed it again because a review or "interrupted" banner held the slot. It is now
    the episode's standing message whenever nothing else needs the person, until Delete or Don't delete yet."""
    from fstk.ui.app import MainWindow

    prof, ws, folder = _episode(tmp_path)
    w = MainWindow(Services(prof), actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(type(w), "episode", property(lambda self: EP.canonical))
    w.tracker = None
    w._pending = []
    w.banner.setVisible(False)
    w._needs_you(EP.canonical)                                 # a new sitting, nothing else to say: it is asked
    assert not w.banner.isHidden() and "Delete them to make room?" in w.banner.label.text()
    w.offer_release_captures(EP.canonical)
    w._needs_you(EP.canonical)                                 # the next step starts: the prompt is not taken down
    assert not w.banner.isHidden() and "Delete them to make room?" in w.banner.label.text()
    w._pending = [type("P", (), {"review": "cadence-review"})()]
    w._needs_you(EP.canonical)                                 # a review comes first...
    assert "waiting for your review" in w.banner.label.text()
    w._pending = []
    w._needs_you(EP.canonical)                                 # ...and the prompt is back once it is done
    assert "Delete them to make room?" in w.banner.label.text()
    w.keep_captures(EP.canonical)
    w.banner.setVisible(False)
    w._needs_you(EP.canonical)                                 # answered: not asked again
    assert w.banner.isHidden()


@pytest.mark.gui
def test_the_stack_render_row_has_a_delete_button_usable_only_when_deletion_is_due(tmp_path, qtbot, monkeypatch):
    """Owner 2026-12-09: a persistent Delete button on the Stack render row, greyed out except when deleting the
    captures is on offer after a stack render that passed."""
    from fstk.ui.app import MainWindow
    from fstk.workflow.progress import ProgressTracker

    prof, ws, folder = _episode(tmp_path)
    w = MainWindow(Services(prof), actor="op")
    qtbot.addWidget(w)
    monkeypatch.setattr(type(w), "episode", property(lambda self: EP.canonical))
    plan = {"job": "j", "episode": EP.canonical, "steps": [
        {"id": "stack-render", "stage": "stack-render", "after": []},
        {"id": "cadence", "stage": "cadence-evidence", "after": ["stack-render"]}]}
    t = ProgressTracker(plan)
    w.progress_panel.set_tracker(t)
    btn = w.progress_panel.delete_buttons["stack-render"]
    assert "cadence" not in w.progress_panel.delete_buttons                  # only on the stack-render row
    assert btn.text() == "Clean up" and not btn.isEnabled()                   # there, greyed out, before the render
    w._update_delete_button(EP.canonical)
    assert not btn.isEnabled() and "has not passed yet" in btn.toolTip()     # ready, but this run has not rendered
    t.on_event({"kind": "step-start", "step": "stack-render"})
    t.on_event({"kind": "step-passed", "step": "stack-render"})
    w.progress_panel.refresh()
    assert btn.isEnabled()                                                   # passed and on offer: usable
    asked = []
    monkeypatch.setattr(w, "ask_release_captures", lambda: asked.append(1))
    w.progress_panel.delete_captures.disconnect()
    w.progress_panel.delete_captures.connect(w.ask_release_captures)
    btn.click()
    assert asked == [1]                                                      # asks to confirm, as the menu does
    w._update_delete_button(EP.canonical, frozen=True)
    assert not btn.isEnabled() and "worked on elsewhere" in btn.toolTip()
    for p in folder.iterdir():
        p.unlink()
    w._update_delete_button(EP.canonical)
    assert not btn.isEnabled() and "no captures" in btn.toolTip()            # deleted: nothing left to delete
