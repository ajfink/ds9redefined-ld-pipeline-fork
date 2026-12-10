"""The picture step: film, every field a frame, or interlaced, for a disc that is not Star Trek (ADR 0016, CP179).

Owner 2026-12-10: video-native output defaults to every field a frame (59.94p), interlaced (29.97i) is the option.
Deliberate change: a non-Trek project whose film pattern falls outside the Star Trek ranges is no longer held for the
cadence review; the picture step asks instead (Star Trek is unchanged).
"""
from __future__ import annotations

import json

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.stages.picture import CHOICE_FILE, parse_choice, recommendation
from fstk.ui.services import Services
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan

CONCERT = EpisodeId.film("Concert", 1985)

FILM_REPORT = {"analysis": {"period5_agreement_pct": 92.0}, "auto_accept_issues": []}
VIDEO_REPORT = {"analysis": {"period5_agreement_pct": 12.0}, "auto_accept_issues": ["period-5 cadence 12.00% < 85.0%"]}
ODD_FILM = {"analysis": {"period5_agreement_pct": 80.0}, "auto_accept_issues": ["period-5 cadence 80.00% < 85.0%"]}


def test_recommendation():
    assert recommendation("NTSC", FILM_REPORT)[:2] == ("film", False)
    assert recommendation("NTSC", VIDEO_REPORT)[:2] == ("video", True)
    assert recommendation(None, ODD_FILM)[:2] == ("film", True)
    assert recommendation("PAL", {"skipped": "PAL"})[:2] == ("film", False)
    assert recommendation("NTSC", {})[:2] == ("film", True)
    assert parse_choice("Interlace") == "interlaced" and parse_choice("bob") == "video"


def _setup(tmp_path, report, *, system=None):
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    reports = prof.root("reports", CONCERT)
    reports.mkdir(parents=True)
    (reports / "cadence.json").write_text(json.dumps(report))
    m = Manifest.new(CONCERT, title="Concert")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", 9000, by="t")
    if system:
        m.set("video.system", system, by="t")
    m.set_artifact("cadence_summary", root="reports", name="cadence.json")
    ws = EpisodeWorkspace(prof, CONCERT)
    ws.store.create(m, by="t", reason="setup")
    return prof, ws


def _run(prof, job, params=None):
    plan = {"schema": PLAN_SCHEMA, "episode": str(CONCERT), "job": job,
            "steps": [{"id": "picture", "stage": "picture", "params": params or {}, "after": []}]}
    return Engine(prof, plan, actor="op").run()["steps"]["picture"]


def test_a_clear_film_pattern_is_recorded_without_asking(tmp_path):
    prof, ws = _setup(tmp_path, FILM_REPORT)
    st = _run(prof, "p1")
    assert st["status"] == "passed", st.get("issues")
    assert ws.store.load().get("mode.picture") == "film"
    rec = json.loads((prof.root("reports", CONCERT) / CHOICE_FILE).read_text())
    assert rec["by"] == "measured" and rec["choice"] == "film"


def test_pal_is_film_without_asking(tmp_path):
    prof, ws = _setup(tmp_path, {"skipped": "PAL"}, system="PAL")
    assert _run(prof, "p1")["status"] == "passed"
    assert ws.store.load().get("mode.picture") == "film"


def test_video_waits_for_the_choice_then_keeps_it(tmp_path):
    prof, ws = _setup(tmp_path, VIDEO_REPORT)
    st = _run(prof, "p1")
    assert st["status"] == "blocked" and "choose how the picture is delivered" in st["issues"][0]
    assert "every field a frame (59.94p)" in st["issues"][0]
    st = _run(prof, "p2", {"choice": "video", "chosen_utc": "2026-12-10T10:00:00Z"})
    assert st["status"] == "passed"
    path = prof.root("reports", CONCERT) / CHOICE_FILE
    first = path.read_bytes()
    rec = json.loads(first)
    assert ws.store.load().get("mode.picture") == "video" and rec["by"] == "op"
    # a later job without a choice keeps the recorded one, and leaves its file alone (the trim stays up to date)
    assert _run(prof, "p3")["status"] == "passed" and path.read_bytes() == first
    # an older job's choice never replaces a newer one
    assert _run(prof, "p4", {"choice": "film", "chosen_utc": "2026-12-09T10:00:00Z"})["status"] == "passed"
    assert ws.store.load().get("mode.picture") == "video"
    assert _run(prof, "p5", {"choice": "interlaced", "chosen_utc": "2026-12-11T10:00:00Z"})["status"] == "passed"
    assert ws.store.load().get("mode.picture") == "interlaced"


def test_the_plan_has_the_step_only_for_a_disc_that_is_not_star_trek_without_a_dvd():
    m = Manifest.new(CONCERT, title="Concert")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", 9000, by="t")
    steps = {s["id"]: s for s in delivery_plan(m)["steps"]}
    assert steps["picture"]["after"] == ["cadence"] and "picture" in steps["video-trim"]["after"]
    m.set("mode.dvd_reference_available", True, by="op")
    assert "picture" not in {s["id"] for s in delivery_plan(m)["steps"]}
    ds9 = Manifest.new(EpisodeId.parse("DS9:S02E08"), title="t")
    ds9.set("mode.dvd_reference_available", False, by="op")
    ds9.set("stack.frames", 9000, by="t")
    assert "picture" not in {s["id"] for s in delivery_plan(ds9)["steps"]}


def test_the_trim_waits_for_the_picture(tmp_path):
    from fstk.stages.trim import _picture_chosen

    prof, ws = _setup(tmp_path, VIDEO_REPORT)

    class Ctx:
        episode = CONCERT

        @staticmethod
        def root(kind):
            return prof.root(kind, CONCERT)

    m = ws.store.load()
    assert _picture_chosen(Ctx, m)[0] is False
    _run(prof, "p1", {"choice": "video", "chosen_utc": "2026-12-10T10:00:00Z"})
    assert _picture_chosen(Ctx, ws.store.load())[0] is True


def test_services_offer_the_choice_with_rates(tmp_path):
    prof, ws = _setup(tmp_path, VIDEO_REPORT)
    svc = Services(prof)
    view = svc.picture_choice_view(CONCERT)
    assert view["offered"] and view["recommended"] == "video" and view["ask"]
    assert view["labels"] == {"film": "23.976p", "video": "59.94p", "interlaced": "29.97i"}
    path = svc.write_picture_plan(CONCERT, "interlaced")
    plan = json.loads(path.read_text())
    step = next(s for s in plan["steps"] if s["id"] == "picture")
    assert step["params"]["choice"] == "interlaced" and step["params"]["chosen_utc"]


@pytest.mark.parametrize("series_held", [("DS9:S01E20", True), ("FILM:CONCERT-1985", False)])
def test_the_cadence_review_is_held_for_star_trek_only(tmp_path, monkeypatch, series_held):
    """Outside the Star Trek ranges: Star Trek waits for the cadence review; another disc goes on to the picture step."""
    from fstk.stages import cadence
    from tests.unit.test_cadence_stage import FakeVS

    code, held = series_held
    ep = EpisodeId.parse(code)
    monkeypatch.setitem(cadence.AUTO_ACCEPT, "min_period5_pct", 101.0)
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})
    master = prof.root("prores", ep) / "master.mov"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"m")
    m = Manifest.new(ep, title="t")
    m.set("stack.frames", 3118, by="t")
    m.set("audio.pad_frames", 118, by="t")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set_artifact("stack_master", root="prores", name=master.name)
    EpisodeWorkspace(prof, ep).store.create(m, by="t", reason="setup")
    plan = {"schema": PLAN_SCHEMA, "episode": str(ep), "job": "c",
            "steps": [{"id": "cad", "stage": "cadence-evidence", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": FakeVS()}).run()["steps"]["cad"]
    assert st["status"] == ("awaiting-review" if held else "passed"), st
