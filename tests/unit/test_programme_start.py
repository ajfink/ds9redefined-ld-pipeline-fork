"""programme-start: a disc that is not Star Trek and has no DVD starts where the person chooses, from one thumbnail per
second of the first two minutes, or includes everything (owner, 2026-12-10)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import GateError
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.stages.programme_start import CHOICE_FILE, INDEX, THUMB_DIR, parse_start, second_frame
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan
from tests.unit.test_trim import PAD, STACK, FakeFF, FakeVS, master_of

FILM = EpisodeId.film("Aliens", 1986)


class ThumbFF(FakeFF):
    def __init__(self):
        self.asked = []

    def frames_by_index(self, path, indices, w, h, *, cancel=None, frame_count=None, grid="descriptor"):
        self.asked = list(indices)
        return {i: np.full((h, w, 3), i % 256, np.uint8) for i in indices}


def _setup(tmp_path, episode=FILM):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m")})
    probe_dir, master_dir = prof.root("probe", episode), prof.root("prores", episode)
    probe_dir.mkdir(parents=True)
    master_dir.mkdir(parents=True)
    (master_dir / "master.mov").write_bytes(b"x")
    (probe_dir / "di.txt").write_text("[400 401]")
    m = Manifest.new(episode, title="Aliens")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("mode.no_dvd_proceed_approved", True, by="op")
    for k, v in (("audio.pad_frames", PAD), ("stack.frames", STACK), ("video.repair_frames", 2)):
        m.set(k, v, by="t")
    m.set_artifact("stack_master", root="prores", name="master.mov")
    m.set_artifact("di_map", root="probe", name="di.txt")
    # how the picture is delivered (picture step, ADR 0016): film, as cadence would record it without asking
    m.set("mode.picture", "film", by="t")
    prof.root("reports", episode).mkdir(parents=True, exist_ok=True)
    (prof.root("reports", episode) / "picture-choice.json").write_text(json.dumps({"choice": "film", "by": "measured"}))
    ws = EpisodeWorkspace(prof, episode)
    ws.store.create(m, by="t", reason="setup")
    return prof, ws


def _run(prof, steps, ff, job, episode=FILM):
    plan = {"schema": PLAN_SCHEMA, "episode": str(episode), "job": job, "steps": steps}
    return Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": FakeVS(), "ffmpeg": ff}).run()["steps"]


START = {"id": "start", "stage": "programme-start", "after": []}
TRIM = {"id": "trim", "stage": "video-trim", "params": {}, "after": ["start"]}


def test_only_a_disc_that_is_not_star_trek_and_has_no_dvd_chooses_its_start():
    m = Manifest.new(FILM, title="Aliens")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", 83335, by="t")
    stages = [s["stage"] for s in delivery_plan(m)["steps"]]
    assert stages[:6] == ["stack-render", "sound-tracks", "cadence-evidence", "picture", "programme-start",
                          "video-trim"]
    trim = next(s for s in delivery_plan(m)["steps"] if s["stage"] == "video-trim")
    assert trim["after"] == ["picture", "programme-start"]
    m.set("mode.dvd_reference_available", True, by="op")
    assert "programme-start" not in [s["stage"] for s in delivery_plan(m)["steps"]]
    ds9 = Manifest.new(EpisodeId.parse("DS9:S02E08"), title="t")
    ds9.set("mode.dvd_reference_available", False, by="op")
    ds9.set("stack.frames", 83335, by="t")
    # Star Trek without a DVD has the step too: it asks only when the opening pack and the fade-up rule find no
    # start (DS9 S04E15, 2026-12-10)
    assert "programme-start" in [s["stage"] for s in delivery_plan(ds9)["steps"]]
    ds9.set("mode.dvd_reference_available", True, by="op")
    assert "programme-start" not in [s["stage"] for s in delivery_plan(ds9)["steps"]]


def test_thumbnails_one_per_second_then_it_waits_for_the_choice(tmp_path):
    prof, ws = _setup(tmp_path)
    ff = ThumbFF()
    st = _run(prof, [{**START, "params": {}}, TRIM], ff, "d1")
    assert st["start"]["status"] == "blocked" and "choose where the programme starts" in st["start"]["issues"][0]
    assert st["trim"]["status"] != "passed"
    assert ff.asked == [second_frame(s) for s in range(120)] and ff.asked[:3] == [0, 30, 60]
    folder = prof.root("evidence", FILM) / THUMB_DIR
    index = json.loads((folder / INDEX).read_text())
    assert len(index["thumbs"]) == 120 and index["thumbs"][50] == {"second": 50, "master_frame": 1499,
                                                                   "file": "s050.jpg"}
    assert (folder / "s119.jpg").stat().st_size > 0


def test_a_chosen_second_starts_the_output_exactly_there(tmp_path):
    prof, ws = _setup(tmp_path)
    st = _run(prof, [{**START, "params": {"start": 50}}, TRIM], ThumbFF(), "d2")
    assert st["start"]["status"] == "passed" and st["trim"]["status"] == "passed", st["trim"].get("issues")
    m = ws.store.load()
    assert m.get("video.programme_start")["master_frame"] == 1499 and m.get("video.programme_start")["by"] == "op"
    head = m.get("video.head_trim")
    assert master_of(head) >= 1499 > master_of(head - 1)            # no fade-up search, no black lead
    st = _run(prof, [{**START, "params": {}}, TRIM], ThumbFF(), "d3")     # a plain Run keeps the choice
    assert st["start"]["status"] == "passed" and ws.store.load().get("video.head_trim") == head


def test_include_everything_keeps_the_first_frame(tmp_path):
    prof, ws = _setup(tmp_path)
    st = _run(prof, [{**START, "params": {"start": "all"}}, TRIM], ThumbFF(), "d4")
    assert st["trim"]["status"] == "passed", st["trim"].get("issues")
    m = ws.store.load()
    assert m.get("video.head_trim") == 0 and m.get("video.delta_s") == pytest.approx(master_of(0) * 1001 / 30000)
    assert json.loads((prof.root("reports", FILM) / CHOICE_FILE).read_text())["start"] == "all"


def test_a_new_choice_makes_the_trim_out_of_date_and_an_older_job_never_puts_its_choice_back(tmp_path):
    prof, ws = _setup(tmp_path)
    old = [{**START, "params": {"start": "all", "chosen_utc": "2026-12-10T10:00:00+00:00"}}, TRIM]
    _run(prof, old, ThumbFF(), "d5")
    assert ws.store.load().get("video.head_trim") == 0
    _run(prof, [{**START, "params": {"start": 30, "chosen_utc": "2026-12-10T11:00:00+00:00"}}], ThumbFF(), "d6")
    st = _run(prof, old, ThumbFF(), "d5")                                  # the earlier job, resumed
    assert st["trim"]["status"] == "passed"
    m = ws.store.load()
    assert m.get("video.programme_start")["start"] == 30
    assert master_of(m.get("video.head_trim")) >= second_frame(30) > master_of(m.get("video.head_trim") - 1)


def test_the_start_must_be_everything_or_a_whole_second_of_the_first_two_minutes():
    assert parse_start("all") == "all" and parse_start(0) == 0 and parse_start("119") == 119
    for bad in (-1, 120, "1.5", "soon", None):
        with pytest.raises(GateError):
            parse_start(bad)


def test_the_window_lists_the_thumbnails_and_records_the_choice(tmp_path):
    from PySide6.QtWidgets import QApplication

    QApplication.instance() or QApplication([])
    from fstk.ui.programme_start_view import ProgrammeStartDialog, clock
    from fstk.ui.services import Services

    prof, ws = _setup(tmp_path)
    m = ws.store.load()
    _run(prof, [{**START, "params": {}}], ThumbFF(), "d7")
    services = Services(prof)
    view = services.programme_start_view(FILM)
    assert len(view["thumbs"]) == 120 and view["chosen"] is None
    assert clock(0) == "0:00" and clock(95) == "1:35"
    m.set("stack.frames", STACK, by="t")
    dlg = ProgrammeStartDialog(services, str(FILM))
    assert dlg.grid.count() == 120 and not dlg.start_here.isEnabled()
    dlg.grid.item(42).setSelected(True)
    assert dlg.start_here.text() == "Start at 0:42"
    got = []
    dlg.plan_ready.connect(got.append)
    dlg._choose_selected()
    plan = json.loads(Path(got[0]).read_text())
    step = next(s for s in plan["steps"] if s["stage"] == "programme-start")
    assert step["params"]["start"] == 42 and step["params"]["chosen_utc"] and plan["job"].startswith("delivery-")


TREK = EpisodeId.parse("DS9:S04E15")


class NoFadeFF(ThumbFF):
    """A master with no fade-up from black in its first two minutes (DS9 S04E15 without a DVD): picture throughout."""

    def gray_thumbnails(self, path, w, h, *, cancel=None, max_frames=None):
        return np.random.default_rng(3).integers(0, 255, (max_frames, w * h)).astype(np.uint8)


def test_star_trek_without_a_dvd_passes_on_its_own_rule_and_asks_nothing(tmp_path, monkeypatch):
    from fstk.media import opening_pack

    monkeypatch.setattr(opening_pack, "PACK_ROOT", tmp_path / "no-packs")
    prof, ws = _setup(tmp_path, TREK)
    ff = ThumbFF()
    st = _run(prof, [{**START, "params": {}}, TRIM], ff, "t1", TREK)
    assert st["start"]["status"] == "passed" and st["trim"]["status"] == "passed", st["trim"].get("issues")
    assert ff.asked == []                                   # no thumbnails made
    assert not (prof.root("reports", TREK) / CHOICE_FILE).is_file()
    head = ws.store.load().get("video.head_trim")
    assert master_of(head) >= 1511 > master_of(head - 1)    # the fade-up rule's start, as before


def test_star_trek_without_a_dvd_or_a_fade_up_asks_where_the_programme_starts(tmp_path, monkeypatch):
    from fstk.media import opening_pack

    monkeypatch.setattr(opening_pack, "PACK_ROOT", tmp_path / "no-packs")
    prof, ws = _setup(tmp_path, TREK)
    ff = NoFadeFF()
    st = _run(prof, [{**START, "params": {}}, TRIM], ff, "t2", TREK)
    issue = st["start"]["issues"][0]
    assert st["start"]["status"] == "blocked" and "no fade-up from black" in issue
    assert "choose where the programme starts" in issue and len(ff.asked) == 120
    assert st["trim"]["status"] != "passed"
    # video-trim alone (an older plan without the step) says where to choose, rather than only that it failed
    st = _run(prof, [TRIM | {"after": []}], NoFadeFF(), "t3", TREK)
    assert st["trim"]["status"] == "blocked" and "Programme start" in st["trim"]["issues"][0]
    st = _run(prof, [{**START, "params": {"start": 50}}, TRIM], NoFadeFF(), "t4", TREK)
    assert st["trim"]["status"] == "passed", st["trim"].get("issues")
    head = ws.store.load().get("video.head_trim")
    assert master_of(head) >= 1499 > master_of(head - 1)


def test_nobody_is_shown_an_empty_window_the_step_runs_instead(tmp_path, monkeypatch):
    """Episode › Programme start… before the pictures exist (an older job resumed at the trim): the step is run so it
    makes them, or finds the start on its own; the window opens only once there is something to choose (owner
    2026-12-10)."""
    from types import SimpleNamespace

    from fstk.media import opening_pack
    from fstk.ui.app import MainWindow
    from fstk.ui.services import Services

    monkeypatch.setattr(opening_pack, "PACK_ROOT", tmp_path / "no-packs")
    prof, ws = _setup(tmp_path, TREK)
    services = Services(prof)
    ran = []
    fake = SimpleNamespace(episode=str(TREK), run_from_window=lambda path, what, dlg=None: ran.append((path, what)))
    assert MainWindow._nothing_to_choose(fake, services.programme_start_view, services.write_programme_start_plan,
                                         "Finding where the programme starts", "programme-start")
    plan = json.loads(Path(ran[0][0]).read_text())
    step = next(s for s in plan["steps"] if s["stage"] == "programme-start")
    assert step["params"] == {}                            # no choice: the step makes the pictures or finds the start
    assert (str(TREK), "programme-start") in fake._open_when_ready
    _run(prof, [{**START, "params": {}}], NoFadeFF(), "t5", TREK)
    assert len(services.programme_start_view(TREK)["thumbs"]) == 120
    ran.clear()
    assert not MainWindow._nothing_to_choose(fake, services.programme_start_view, services.write_programme_start_plan,
                                             "x", "programme-start") and ran == []      # pictures exist: the window


def test_a_choice_made_without_the_pictures_gets_them_on_the_next_run(tmp_path):
    """Include everything from the banner before any thumbnails existed: a plain run keeps the choice and makes the
    pictures, so Episode › Programme start… can change it."""
    from fstk.ui.services import Services

    prof, ws = _setup(tmp_path)
    _run(prof, [{**START, "params": {"start": "all"}}], ThumbFF(), "c1")
    services = Services(prof)
    assert services.programme_start_view(FILM)["thumbs"] == []
    ff = ThumbFF()
    st = _run(prof, [{**START, "params": {}}], ff, "c2")
    assert st["start"]["status"] == "passed" and len(ff.asked) == 120
    view = services.programme_start_view(FILM)
    assert len(view["thumbs"]) == 120 and view["chosen"]["start"] == "all"


def test_a_choice_made_while_the_episode_waits_or_runs_is_not_dropped(tmp_path, monkeypatch):
    """Legion 2026-12-10: Programme start… while S04E15's delivery was running did nothing; the queue kept the
    running job and dropped the new plan. A waiting item now takes the new plan; a running one is stopped (with the
    person's yes) and the new plan starts once it has stopped."""
    from types import SimpleNamespace

    from fstk.ui import app as app_mod
    from fstk.ui.app import MainWindow
    from fstk.ui.services import Services
    from fstk.workflow.queue import RUNNING

    prof, ws = _setup(tmp_path, TREK)
    services = Services(prof)
    store = services.queue_store()
    doc = json.loads(Path(services.write_delivery_plan(TREK)).read_text())
    doc["job"] = "delivery-ds9-s04e15-older"
    old = ws.state_dir / "plans" / "delivery-ds9-s04e15-older.plan.json"
    old.write_text(json.dumps(doc))
    item, _ = store.add_plan(str(TREK), old, doc["job"])
    new = services.write_programme_start_plan(TREK, None)
    banners, started, cancelled = [], [], []
    fake = SimpleNamespace(services=services, set_banner=lambda t, k: banners.append(t),
                           queue_panel=SimpleNamespace(refresh=lambda: None),
                           queue_runner=SimpleNamespace(store=store, cancel=cancelled.append),
                           start_plan=lambda p: started.append(p) or True)
    fake._after_stop = lambda *a, **k: MainWindow._after_stop(fake, *a, **k)
    # a second, older delivery waiting behind it (Legion 2026-12-10: it ran instead of the choice)
    held = ws.state_dir / "plans" / "delivery-ds9-s04e15-held.plan.json"
    held.write_text(json.dumps({**doc, "job": "delivery-ds9-s04e15-held"}))
    store.items.append(type(item)("h1", str(TREK), "delivery", plan=str(held), job="delivery-ds9-s04e15-held",
                                  added_utc="x", status="held"))
    assert MainWindow._supersede(fake, str(new), "Finding where the programme starts")
    open_items = [i for i in store.items if i.episode == str(TREK) and i.kind == "delivery"]
    assert [i.plan for i in open_items] == [str(new)] and started == []     # the choice alone waits to run
    assert not MainWindow._supersede(fake, str(new), "again")               # same plan: nothing to do
    item = open_items[0]
    store.items.append(type(item)("h2", str(TREK), "delivery", plan=str(held), job="delivery-ds9-s04e15-held",
                                  added_utc="x", status="stopped"))
    store.get(item.id).status = RUNNING
    newer = Path(str(new).replace(".plan.json", "-newer.plan.json"))
    newer.write_text(Path(new).read_text())
    monkeypatch.setattr(app_mod.QMessageBox, "question", lambda *a, **k: app_mod.QMessageBox.StandardButton.Yes)
    calls = []
    monkeypatch.setattr(app_mod.QTimer, "singleShot", lambda ms, fn: calls.append(fn))
    assert MainWindow._supersede(fake, str(newer), "Including everything")
    assert cancelled == [item.id] and started == [] and calls               # waits for the step to stop
    store.get(item.id).status = "stopped"
    calls.pop()()
    assert started == [str(newer)]
    assert [i.plan for i in store.items if i.episode == str(TREK) and i.kind == "delivery"] == [str(newer)]


def test_restarting_a_stopped_delivery_drops_the_other_stopped_one(tmp_path):
    """Legion 2026-12-10: restart-from on the older delivery left the newer stopped delivery in the queue; it came
    back and ran after the restarted one. Restarting a stopped job now drops the episode's other stopped deliveries
    (their jobs stay on disk)."""
    from fstk.workflow.queue import STOPPED, QueueStore

    store = QueueStore(tmp_path / "queue.json")
    old, _ = store.add_plan(str(TREK), tmp_path / "old.json", "delivery-ds9-s04e15-old")
    new, _ = store.add_plan(str(TREK), tmp_path / "new.json", "delivery-ds9-s04e15-new")
    assert new is old                                   # one waiting delivery per episode
    old.status = STOPPED
    newer, made = store.add_plan(str(TREK), tmp_path / "new.json", "delivery-ds9-s04e15-new")
    assert made and newer is not old
    newer.status = STOPPED
    again, made = store.add_plan(str(TREK), tmp_path / "old.json", "delivery-ds9-s04e15-old")
    assert made and again is old
    assert [i.job for i in store.items if i.kind == "delivery"] == ["delivery-ds9-s04e15-old"]
