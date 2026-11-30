"""Where a small audio edit is (S02E02, 2026-11-24: a 33 ms step placed ~8 s early; retimed audio 30 ms late there)."""
from __future__ import annotations

import numpy as np
import pytest

from fstk.media.retime_map import Line, locate_switch

HOP = 0.005


def envelopes(step_s: float, at_s: float, seconds: float = 200.0, seed: int = 3):
    """LD envelope, and the DVD one with ``step_s`` of extra material inserted at LD time ``at_s``."""
    rng = np.random.default_rng(seed)
    n = round(seconds / HOP)
    raw = rng.random(n + 50)
    ld = np.convolve(raw, np.ones(8) / 8, mode="same")[:n].astype(np.float32)   # speech-like texture
    k, extra = round(at_s / HOP), round(step_s / HOP)
    dvd = np.concatenate((ld[:k], rng.random(extra).astype(np.float32), ld[k:]))
    return ld, dvd


@pytest.mark.parametrize("step_ms", [33.0, -33.0, 66.0])
def test_a_one_frame_step_is_placed_where_it_is(step_ms):
    step = step_ms / 1000
    at = 100.0
    ld, dvd = envelopes(max(step, 0.0), at) if step > 0 else envelopes(0.0, at)
    if step < 0:                                          # LD has the extra material: remove it from the DVD
        k = round(at / HOP)
        dvd = np.concatenate((ld[:k], ld[k + round(-step / HOP):]))
    a = Line(40.0, 94.0, 0.0, 1.0, 20, 1.0)
    b = Line(106.0, 160.0, step, 1.0, 20, 1.0)
    w, info = locate_switch(a, b, ld, dvd, HOP)
    assert info["method"] == "lag" and info["clear"], info
    assert abs(w - at) <= 0.5, w


def _edit(ld: np.ndarray, rng, changes: list[tuple[float, float]]) -> np.ndarray:
    """The DVD envelope: ``ld`` with each (LD time, seconds) change applied: > 0 DVD-only material inserted there,
    < 0 that much LD-only material missing from the DVD."""
    parts, k0 = [], 0
    for at, secs in sorted(changes):
        k = round(at / HOP)
        parts.append(ld[k0:k])
        if secs > 0:
            parts.append(rng.random(round(secs / HOP)).astype(np.float32))
            k0 = k
        else:
            k0 = k + round(-secs / HOP)
    parts.append(ld[k0:])
    return np.concatenate(parts)


@pytest.mark.parametrize(("small", "big"), [(0.06, 2.1), (-0.3, -2.8), (0.3, 1.0)])
def test_an_edit_made_of_two_steps_gets_a_segment_between_them(small, big):
    """S02E08 2026-11-30: a 60 ms step 5 s before a 2.1 s cut (19:57), and 300 ms before a 2.8 s fill (4:21), lay
    between the 12 s-apart windows; one switch sat the 5.1 60 / 300 ms off for those seconds."""
    from fstk.media.retime_map import refine_gaps

    rng = np.random.default_rng(5)
    ld, _ = envelopes(0.0, 0.0)
    dvd = _edit(ld, rng, [(101.0, small), (106.0, big)])
    a = Line(40.0, 97.0, 0.0, 1.0, 20, 1.0)
    late = (106.0 + abs(small) + abs(big) + 5) if big < 0 else 118.0
    b = Line(late, 180.0, small + big, 1.0, 20, 1.0)
    lines, found = refine_gaps([a, b], ld, dvd, HOP)
    assert len(lines) == 3 and len(found) == 1, found
    mid = lines[1]
    assert abs(mid.alpha - small) * 1000 <= 5, mid
    assert 101.0 <= mid.wav_start <= 103.5 and mid.wav_end <= 106.0, mid
    w1, _ = locate_switch(lines[0], mid, ld, dvd, HOP)
    w2, _ = locate_switch(mid, lines[2], ld, dvd, HOP)
    assert abs(w1 - 101.0) <= 0.5 and abs(w2 - 106.0) <= 0.5, (w1, w2)


def test_a_plain_edit_gets_no_extra_segment():
    from fstk.media.retime_map import refine_gaps

    rng = np.random.default_rng(6)
    ld, _ = envelopes(0.0, 0.0)
    dvd = _edit(ld, rng, [(106.0, 2.1)])
    a, b = Line(40.0, 97.0, 0.0, 1.0, 20, 1.0), Line(118.0, 180.0, 2.1, 1.0, 20, 1.0)
    lines, found = refine_gaps([a, b], ld, dvd, HOP)
    assert found == [] and lines == [a, b]


@pytest.mark.parametrize("seed", [5, 7, 9])
@pytest.mark.parametrize("missing", [0.3, 1.0, 2.8])
def test_an_ld_only_fill_starts_where_the_dvd_stops_matching(seed, missing):
    """S02E08 4:21: a 2.8 s LD-only fill was cut anywhere inside the stretch neither line matched (2.25 s late in
    this test before the fix), so DVD sound from after the gap played there."""
    rng = np.random.default_rng(seed)
    ld, _ = envelopes(0.0, 0.0, seed=seed)
    dvd = _edit(ld, rng, [(106.0, -missing)])
    a, b = Line(40.0, 97.0, 0.0, 1.0, 20, 1.0), Line(106.0 + missing + 8, 180.0, -missing, 1.0, 20, 1.0)
    w, info = locate_switch(a, b, ld, dvd, HOP)
    assert info["method"] == "score" and 105.4 <= w <= 106.1, w
