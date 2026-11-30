"""The retime verification is a picture a person can read, and a mismatch is a review, not a dead stop."""

from __future__ import annotations

from fstk.media.retime_chart import headline, render_chart

TH = {"chunk_s": 10.0, "every_s": 20.0, "max_median_ms": 10.0, "min_corr": 0.6, "min_within_fraction": 0.9,
      "within_ms": 20.0}


def report(*, bad_edit: bool, off: float = -300.0) -> dict:
    chunks = [{"t_s": 5.0 + 20 * i, "offset_ms": -5.0, "corr": 0.9} for i in range(60)]
    gap = {"label": "edit@260.6s", "expected_start_s": 260.6, "expected_end_s": 263.4,
           "status": "FAIL" if bad_edit else "PASS",
           "before": [{"t_s": 249.6, "offset_ms": off if bad_edit else -5.0, "corr": 0.91}],
           "after": [{"t_s": 261.6, "offset_ms": -4.6, "corr": 0.9}]}
    return {"episode": "DS9:S02E08", "status": "FAIL" if bad_edit else "PASS", "thresholds": TH, "chunks": chunks,
            "gaps": [gap], "median_offset_ms": -5.0, "within_fraction": 1.0, "skipped_chunks": [405.0]}


def test_a_failing_edit_is_named_and_said_to_be_local_when_everything_else_lines_up():
    tone, text = headline(report(bad_edit=True))
    assert tone == "bad" and "4:21" in text and "local to the edit" in text


def test_a_clean_report_says_it_follows_the_ld_audio():
    tone, text = headline(report(bad_edit=False))
    assert tone == "good" and "follows the LD audio" in text


def test_the_chart_is_a_png_for_a_pass_and_for_a_fail(tmp_path):
    for bad in (False, True):
        out = render_chart(report(bad_edit=bad), tmp_path / f"c{bad}.png")
        assert out.read_bytes()[:4] == b"\x89PNG"
    assert not list(tmp_path.glob("*.part"))
