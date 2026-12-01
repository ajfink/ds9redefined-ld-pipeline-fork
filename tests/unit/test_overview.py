from __future__ import annotations

from fstk.workspace.overview import DONE, FAILED, NEEDS, NOT_STARTED, PARTLY, RUNNING, cells, newest_steps


def test_newest_job_wins_per_step_but_a_never_run_step_does_not_hide_an_older_result():
    jobs = [{"job": "delivery-ds9-s01e20-20261124t100000", "steps": {"encode": "failed", "qc": "pending"}},
            {"job": "delivery-ds9-s01e20-20261125t100000", "steps": {"encode": "passed", "qc": "pending"}},
            {"job": "reencode-ds9-s01e20-20261126t100000", "steps": {"stack-render": "cancelled"}}]
    steps = newest_steps(jobs)
    assert steps["encode"] == "passed" and steps["qc"] == "pending"


def test_group_cells():
    c = cells({"download": "passed", "inventory": "passed", "stack-reference": "running", "efm-decode": "passed",
               "efm-select": "awaiting-review", "frame-fixes": "failed", "video-quality": "pending",
               "remux": "passed"})
    assert c["Download"] == DONE and c["Stack"] == RUNNING and c["Audio"] == NEEDS and c["Video"] == FAILED
    assert c["QC"] == DONE and c["Encode"] == NOT_STARTED and c["Delivered"] == NOT_STARTED
    assert cells({"remux": "passed", "qc": "pending"})["QC"] == PARTLY
    assert cells({"qc": "passed"})["Delivered"] == DONE


def test_services_rows_and_the_tab(tmp_path, qtbot):
    from fstk.ui.overview import OverviewView
    from tests.unit.test_ui import services as make_services

    services_ui = make_services.__wrapped__(tmp_path)

    rows = services_ui.overview_rows()
    assert [r.episode for r in rows] == ["DS9:S01E20"] and rows[0].mine
    view = OverviewView(services_ui.overview_rows)
    qtbot.addWidget(view)
    view.show_rows(rows)
    assert view.tree.topLevelItemCount() == 1 and "this one" in view.tree.topLevelItem(0).text(2)


def test_peer_rows_come_from_their_published_status(tmp_path, monkeypatch):
    from fstk.workspace.shared import Presence
    from tests.unit.test_ui import services as make_services

    s = make_services.__wrapped__(tmp_path)
    peer = Presence("FLEX-1", "active", "", "Rules of Acquisition", None,
                    {"machine": "LenovoFlex", "awaiting_reviews": ["delivery-x-20261130t1000/qc"],
                     "jobs": [{"job": "delivery-x-20261130t1000", "steps": {"qc": "awaiting-review"}}]}, False)
    monkeypatch.setattr(s, "all_presence", lambda: {"DS9:S02E07": [peer]})
    rows = [r for r in s.overview_rows() if not r.mine]
    assert len(rows) == 1 and rows[0].machine == "LenovoFlex" and rows[0].cells["QC"] == NEEDS
    assert rows[0].waiting == ["qc"]
