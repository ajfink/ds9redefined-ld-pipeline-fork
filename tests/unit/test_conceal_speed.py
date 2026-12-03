"""The faster motion search (2026-12-03) gives exactly what the whole-frame version gave."""
from __future__ import annotations

import numpy as np
import pytest

from fstk.quality import measure
from fstk.quality.conceal import GRAIN_BAND, RING, SEARCH, Fix, even_rect, plan_fix
from fstk.quality.measure import Dropout, _residual
from fstk.stages.quality import _boxes


# ---- the version before 2026-12-03, kept verbatim as the reference
def _ring(shape, x, y, w, h, ring):
    m = np.zeros(shape, bool)
    m[max(0, y - ring):min(shape[0], y + h + ring), max(0, x - ring):min(shape[1], x + w + ring)] = True
    m[y:y + h, x:x + w] = False
    return m


def _plan_fix_reference(frame: int, cur: np.ndarray, sources: dict[int, tuple[np.ndarray, np.ndarray]], d: Dropout, *,
             max_cost: float, cur_mask: np.ndarray | None = None) -> tuple[Fix | None, str]:
    """Best fix for one defect, or (None, reason). ``sources``: {-1: (prev_luma, prev_mask), 1: (next_luma, next_mask)}."""
    h_img, w_img = cur.shape
    x, y, w, h = even_rect(d, w_img, h_img)
    ring = _ring(cur.shape, x, y, w, h, RING)
    if cur_mask is not None:
        ring &= ~cur_mask
    if ring.sum() < 40:
        return None, "no clean surround to compare"
    best, best_cost = None, 1e9
    for src, (img, msk) in sources.items():
        for dy in range(-SEARCH, SEARCH + 1, 2):
            for dx in range(-SEARCH, SEARCH + 1, 2):
                xs, ys = x + dx, y + dy
                if xs < 0 or ys < 0 or xs + w > w_img or ys + h > h_img:
                    continue
                if msk[ys:ys + h, xs:xs + w].any():
                    continue                                    # the source has its own defect there
                shifted = np.roll(np.roll(img, -dy, axis=0), -dx, axis=1)   # shifted[p] = img[p + (dy, dx)]
                cost = float(np.abs(shifted[ring] - cur[ring]).mean())
                if cost < best_cost:
                    best, best_cost = (src, dx, dy), cost
    if best is None:
        return None, "no defect-free source patch in range"
    if best_cost > max_cost:
        return None, f"best surround match {best_cost:.2f} exceeds {max_cost:.2f} (motion or scene change)"
    src, dx, dy = best
    img = sources[src][0]
    patch = img[y + dy:y + dy + h, x + dx:x + dx + w]
    pr, rr = _residual(patch)[2:-2, 2:-2], _residual(cur)[ring]
    if pr.size and rr.size and rr.std() > 1e-6:
        ratio = float(pr.std() / rr.std())
        if not GRAIN_BAND[0] <= ratio <= GRAIN_BAND[1]:
            return None, f"copied patch grain ratio {ratio:.2f} outside {GRAIN_BAND}"
    return Fix(frame, src, dx, dy, x, y, w, h, best_cost), "ok"



def _scene(seed: int, h: int = 120, w: int = 160):
    rng = np.random.default_rng(seed)
    base = rng.normal(500, 30, (h, w)).astype(np.float32)
    prev, nxt = (base + rng.normal(0, 3, (h, w)).astype(np.float32) for _ in range(2))
    cur = base + rng.normal(0, 3, (h, w)).astype(np.float32)
    if seed % 2:                                     # some motion
        nxt = np.roll(nxt, 2, axis=1)
    spots = [(int(rng.integers(0, h - 3)), int(rng.integers(0, w - 30))) for _ in range(6)]
    spots += [(0, 0), (h - 2, w - 30), (5, w - 25), (h - 3, 1)]          # at the picture's edges: wrap-around
    for y, x in spots:
        cur[y:y + 2, x:x + 25] += 200
    return prev, cur, nxt


@pytest.mark.parametrize("seed", range(12))
def test_plan_fix_matches_the_whole_frame_version_exactly(seed):
    prev, cur, nxt = _scene(seed)
    mask = measure.dropout_mask(prev, cur, nxt)
    pm = np.zeros_like(mask)
    pm[10:14, 40:70] = True                          # a defect in the source frame too
    sources = {-1: (prev, pm), 1: (nxt, np.zeros_like(mask))}
    resid = _residual(cur)
    boxes = [*_boxes(mask), Dropout(0, 0, 20, 2, 40, 0.0), Dropout(140, 118, 20, 2, 40, 0.0)]
    assert len(boxes) >= 6
    for b in boxes:
        for cm in (mask, None):
            for cost in (2.0, 8.0, 1e6):
                want = _plan_fix_reference(seed, cur, sources, b, max_cost=cost, cur_mask=cm)
                assert plan_fix(seed, cur, sources, b, max_cost=cost, cur_mask=cm) == want
                assert plan_fix(seed, cur, sources, b, max_cost=cost, cur_mask=cm, cur_residual=resid) == want


def test_dropout_mask_median_of_three_is_numpys():
    rng = np.random.default_rng(3)
    a, b, c = (rng.integers(0, 1024, (64, 64)).astype(np.float32) for _ in range(3))
    want = np.median(np.stack([a, b, c]), axis=0)
    got = np.maximum(np.minimum(a, b), np.minimum(np.maximum(a, b), c))
    assert np.array_equal(want, got)
