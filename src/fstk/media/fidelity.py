"""Does the encode show the picture it was given? Sampled luma PSNR and SSIM, encode against its source chain.

The encode is checked for profile, pixel format, rate, raster, frame count and a clean decode, but nothing compared
its pictures with what it was fed. A wrong filter, a frame offset or a broken encoder build passes all of those.
This compares a few dozen frames, spread over the episode, between the encoded file and the chain that produced it.

The gates are for gross failures only (CRF 14 x265 on this material is expected far above them, but that expectation
is not measured yet: the figures of each run are recorded in the encode report so real values build up). They
fail a frame offset or a broken picture, not a quality preference:

* median luma PSNR below ``MIN_MEDIAN_PSNR`` dB, or any sampled frame below ``MIN_FRAME_PSNR`` dB;
* any sampled frame with SSIM below ``MIN_FRAME_SSIM``.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

MIN_MEDIAN_PSNR = 30.0
MIN_FRAME_PSNR = 24.0
MIN_FRAME_SSIM = 0.85
SEGMENTS = 8              # places spread over the episode
PER_SEGMENT = 3           # consecutive frames at each place
PEAK = 255.0              # luma in 8-bit code units (10-bit sources are scaled by 1/4)


def sample_frames(frames: int, segments: int = SEGMENTS, per: int = PER_SEGMENT) -> list[list[int]]:
    """Runs of ``per`` consecutive frames at ``segments`` evenly spread places (not the first or last 2 %)."""
    if frames <= 0:
        return []
    lo, hi = int(frames * 0.02), max(int(frames * 0.98) - per, 0)
    if hi <= lo:
        return [list(range(0, min(per, frames)))]
    starts = sorted({lo + (hi - lo) * k // max(segments - 1, 1) for k in range(segments)})
    return [list(range(s, min(s + per, frames))) for s in starts]


def psnr(a: np.ndarray, b: np.ndarray) -> float:
    mse = float(np.mean((a.astype(np.float64) - b.astype(np.float64)) ** 2))
    return 99.0 if mse <= 1e-10 else 10.0 * np.log10(PEAK * PEAK / mse)


def _box(x: np.ndarray, r: int) -> np.ndarray:
    """Mean over a (2r+1)² window, valid region only (summed-area table)."""
    s = np.pad(x, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    k = 2 * r + 1
    return (s[k:, k:] - s[:-k, k:] - s[k:, :-k] + s[:-k, :-k]) / (k * k)


def ssim(a: np.ndarray, b: np.ndarray, r: int = 3) -> float:
    """Mean SSIM with a uniform 7×7 window (Wang et al. constants for 8-bit)."""
    a, b = a.astype(np.float64), b.astype(np.float64)
    if min(a.shape) <= 2 * r + 1:
        return 1.0 if np.allclose(a, b) else 0.0
    c1, c2 = (0.01 * PEAK) ** 2, (0.03 * PEAK) ** 2
    ma, mb = _box(a, r), _box(b, r)
    va = _box(a * a, r) - ma * ma
    vb = _box(b * b, r) - mb * mb
    cov = _box(a * b, r) - ma * mb
    s = ((2 * ma * mb + c1) * (2 * cov + c2)) / ((ma * ma + mb * mb + c1) * (va + vb + c2))
    return float(s.mean())


@dataclass
class Fidelity:
    frames: dict[int, tuple[float, float]] = field(default_factory=dict)     # index → (psnr dB, ssim)
    issues: list[str] = field(default_factory=list)
    #: Why the check could not be carried out at all (the source frames could not be read). Not a failure of
    #: the encode, which the stream checks have already verified: recorded, and surfaced as a note.
    not_run: str | None = None

    @property
    def median_psnr(self) -> float | None:
        return float(np.median([p for p, _ in self.frames.values()])) if self.frames else None

    def to_dict(self) -> dict:
        worst = min(self.frames.items(), key=lambda kv: kv[1][0]) if self.frames else None
        return {"sampled_frames": len(self.frames),
                "median_psnr_y_db": None if self.median_psnr is None else round(self.median_psnr, 2),
                "worst_frame": None if worst is None else {"frame": worst[0], "psnr_y_db": round(worst[1][0], 2),
                                                           "ssim_y": round(worst[1][1], 4)},
                "min_ssim_y": round(min(s for _, s in self.frames.values()), 4) if self.frames else None,
                "gates": {"min_median_psnr_db": MIN_MEDIAN_PSNR, "min_frame_psnr_db": MIN_FRAME_PSNR,
                          "min_frame_ssim": MIN_FRAME_SSIM},
                "per_frame": {str(k): [round(p, 2), round(s, 4)] for k, (p, s) in sorted(self.frames.items())},
                "issues": list(self.issues), "not_run": self.not_run}


def compare(source: dict[int, np.ndarray], encoded: dict[int, np.ndarray]) -> Fidelity:
    """Luma planes (8-bit code units, same raster) by frame index → per-frame PSNR/SSIM and the gate verdict."""
    out = Fidelity()
    missing = sorted(set(source) ^ set(encoded))
    if missing:
        out.issues.append(f"encode check: frames {missing[:10]} could not be read from both the source and the encode")
    for i in sorted(set(source) & set(encoded)):
        a, b = source[i], encoded[i]
        if a.shape != b.shape:
            out.issues.append(f"encode check: frame {i} is {b.shape[1]}x{b.shape[0]} in the encode but "
                              f"{a.shape[1]}x{a.shape[0]} in its source")
            continue
        out.frames[i] = (psnr(a, b), ssim(a, b))
    if not out.frames:
        if not out.issues:
            out.issues.append("encode check: no frame could be compared")
        return out
    med = out.median_psnr
    if med is not None and med < MIN_MEDIAN_PSNR:
        out.issues.append(f"encode check: median luma PSNR {med:.1f} dB against the source is below "
                          f"{MIN_MEDIAN_PSNR:.0f} dB (wrong frames or a broken picture)")
    bad = [(i, p, s) for i, (p, s) in out.frames.items() if p < MIN_FRAME_PSNR or s < MIN_FRAME_SSIM]
    if bad:
        i, p, s = min(bad, key=lambda t: t[1])
        out.issues.append(f"encode check: {len(bad)} sampled frame(s) differ grossly from the source "
                          f"(worst: frame {i}, PSNR {p:.1f} dB, SSIM {s:.3f})")
    return out
