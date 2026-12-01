from __future__ import annotations

import numpy as np

from fstk.media import fidelity as f


def test_sample_frames_are_spread_and_inside():
    runs = f.sample_frames(65_000)
    assert len(runs) == f.SEGMENTS and all(len(r) == f.PER_SEGMENT for r in runs)
    assert runs[0][0] >= 1300 and runs[-1][-1] < 65_000
    assert f.sample_frames(2) == [[0, 1]]


def test_identical_noisy_and_wrong_pictures():
    rng = np.random.default_rng(1)
    a = rng.uniform(16, 235, (120, 160))
    assert f.psnr(a, a) == 99.0 and abs(f.ssim(a, a) - 1) < 1e-9
    noisy = a + rng.normal(0, 1.0, a.shape)
    ok = f.compare({1: a}, {1: noisy})
    assert not ok.issues and ok.median_psnr > 45
    wrong = f.compare({1: a, 2: a}, {1: rng.uniform(16, 235, a.shape), 2: a})
    assert any("differ grossly" in i for i in wrong.issues)
    assert f.compare({1: a}, {}).issues and f.compare({1: a}, {1: a[:-2]}).issues
