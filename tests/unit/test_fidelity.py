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


# ---- encode_fidelity: a source read that fails (Flex 2026-12-01, vspipe exit 0xFFFFFFFF) -----------------------
class _FakeVs:
    def __init__(self, *, planes_fail=0, frames_fail=False):
        self.planes_fail, self.frames_fail, self.plane_calls, self.frame_calls = planes_fail, frames_fail, 0, 0

    def iter_planes(self, script, first, last, cancel=None):
        from types import SimpleNamespace

        from fstk.core.errors import ToolError

        self.plane_calls += 1
        if self.plane_calls <= self.planes_fail:
            raise ToolError("vspipe exit 4294967295 (0xFFFFFFFF) with no message")
        for _ in range(first, last + 1):
            yield SimpleNamespace(y=np.full((8, 8), 100, dtype=np.uint8))

    def info(self, script):
        return {"width": 8, "height": 8}

    def frames(self, script, first, last, *, width, height, pix_fmt, name, cancel=None):
        from fstk.core.errors import ToolError

        self.frame_calls += 1
        if self.frames_fail:
            raise ToolError("ffmpeg could not read the frames")
        return np.full((last - first + 1, height, width), 100, dtype=np.uint8)


class _FakeFf:
    def luma_frames(self, path, indices, w, h, cancel=None):
        return {i: np.full((h, w), 100, dtype=np.uint8) for i in indices}


def test_a_failed_source_read_is_retried_once():
    from pathlib import Path

    from fstk.stages.encode import encode_fidelity

    vs = _FakeVs(planes_fail=1)
    out = encode_fidelity(vs, _FakeFf(), Path("s.vpy"), Path("e.mkv"), 600)
    assert out.not_run is None and out.frames and not out.issues
    assert vs.frame_calls == 0


def test_a_persistent_failure_falls_back_to_the_ffmpeg_read():
    from pathlib import Path

    from fstk.stages.encode import encode_fidelity

    vs = _FakeVs(planes_fail=999)
    out = encode_fidelity(vs, _FakeFf(), Path("s.vpy"), Path("e.mkv"), 600)
    assert vs.frame_calls > 0 and out.not_run is None and out.frames and not out.issues


def test_when_no_read_works_the_check_is_not_run_not_failed():
    from pathlib import Path

    from fstk.stages.encode import encode_fidelity

    out = encode_fidelity(_FakeVs(planes_fail=999, frames_fail=True), _FakeFf(), Path("s.vpy"), Path("e.mkv"), 600)
    assert out.not_run and "could not be read" in out.not_run
    assert not out.issues and out.to_dict()["not_run"] == out.not_run
