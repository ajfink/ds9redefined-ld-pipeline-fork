"""Active picture area, crop lock and SAR/DAR (pure).

Owner rules (2026-11-22): the DVD is a *geometry reference*. The LaserDisc picture keeps its own pixels;
the only DVD-derived decisions are (a) which borders to trim and (b) which display aspect ratio to
signal. Both are measured per episode and recorded; nothing is guessed.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

import numpy as np

#: Aspect ratios a broadcast/DVD picture is expected to have; a measurement within 0.6 % snaps to one.
STANDARD_DAR = {"4:3": Fraction(4, 3), "16:9": Fraction(16, 9), "1.85:1": Fraction(185, 100),
                "2.00:1": Fraction(2, 1), "2.35:1": Fraction(235, 100)}
SNAP_TOLERANCE = 0.006
EXPECTED_TAGS = {"color_primaries": "smpte170m", "color_transfer": "smpte170m", "color_space": "smpte170m",
                 "color_range": "tv"}


@dataclass(frozen=True)
class Crop:
    left: int = 0
    top: int = 0
    right: int = 0
    bottom: int = 0

    def is_zero(self) -> bool:
        return not (self.left or self.top or self.right or self.bottom)

    def size(self, width: int, height: int) -> tuple[int, int]:
        return width - self.left - self.right, height - self.top - self.bottom

    def as_dict(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "right": self.right, "bottom": self.bottom}


def active_crop(ys: list[np.ndarray], *, margin: float = 6.0, even: int = 2, max_trim_frac: float = 0.12) -> Crop:
    """Black borders of a set of luma frames (8-bit codes), the same on every frame of the episode.

    A column/row is picture if its brightest content across *all* frames exceeds the border level by
    ``margin`` codes; pooling over many frames keeps one dark scene from looking like a border. Trims are
    rounded *down* to ``even`` (4:2:2/4:2:0 chroma siting) and capped at ``max_trim_frac`` of the raster.
    """
    h, w = ys[0].shape
    col_max = np.max([np.percentile(y, 99.5, axis=0) for y in ys], axis=0)
    row_max = np.max([np.percentile(y, 99.5, axis=1) for y in ys], axis=0)
    floor = float(min(np.percentile(col_max, 2), np.percentile(row_max, 2)))
    cols = np.flatnonzero(col_max > floor + margin)
    rows = np.flatnonzero(row_max > floor + margin)
    if len(cols) == 0 or len(rows) == 0:
        return Crop()
    left, right = int(cols[0]), int(w - 1 - cols[-1])
    top, bottom = int(rows[0]), int(h - 1 - rows[-1])

    def snap(v: int, limit: int) -> int:
        return min(v - v % even, int(limit * max_trim_frac) // even * even)
    return Crop(snap(left, w), snap(top, h), snap(right, w), snap(bottom, h))


# --------------------------------------------------------------------------- top/bottom band (owner 2026-11-30)
BAND_ROWS = 12            # rows looked at from the top and from the bottom
FLAT_STD = 2.0            # a row half this flat carries no picture detail in that frame
PICTURE_CORR = 0.5        # a picture row matches the row two below (same field) at least this well
PICTURE_VOTES = 0.6       # ... in at least this share of the frames that can tell


def _row_votes(ys: list[np.ndarray], r: int, nb: int) -> dict[str, float | int]:
    """How row ``r`` behaves against row ``nb`` (two away, same field) over the sample frames, per half."""
    w = ys[0].shape[1]
    halves = {"left": slice(int(w * 0.03), w // 2), "right": slice(w // 2, int(w * 0.97))}
    out: dict[str, float | int] = {}
    for name, cols in halves.items():
        yes = no = 0
        for y in ys:
            a, b = y[r, cols].astype(np.float64), y[nb, cols].astype(np.float64)
            sa, sb = a.std(), b.std()
            if sa < FLAT_STD and sb < FLAT_STD:
                continue                                  # a dark/flat stretch: says nothing
            if sa < FLAT_STD <= sb:
                no += 1                                   # flat here, picture next to it: a blanked half-line
                continue
            c = float(np.corrcoef(a, b)[0, 1]) if sa and sb else 0.0
            yes, no = (yes + 1, no) if c >= PICTURE_CORR else (yes, no + 1)
        out[name] = yes / (yes + no) if yes + no >= 3 else -1.0    # -1: cannot tell
        out[f"{name}_frames"] = yes + no
    return out


def edge_band(ys: list[np.ndarray], *, side: str = "top", margin: float = 6.0) -> tuple[int, list[dict]]:
    """Rows at the top (or bottom) that are not picture, and why: black, or data the decoder kept as picture lines
    (the line-21 closed captions, and the NTSC half-line whose first half is blanked). Each row is tested against
    the row two away (the same field): picture rows follow it, data rows do not, a half-line follows it on one
    half only. Measured on S02E08: rows 0 black, 1 captions, 2 the half-line, 3 on picture (FINDING-LD-TOP-BAND)."""
    h = ys[0].shape[0]
    floor = float(np.median([np.percentile(y, 2) for y in ys]))
    rows: list[dict] = []
    for k in range(min(BAND_ROWS, h // 4)):
        r = k if side == "top" else h - 1 - k
        nb = r + 2 if side == "top" else r - 2
        top_level = max(float(np.percentile(y[r], 99.5)) for y in ys)
        if top_level <= floor + margin:
            rows.append({"row": r, "kind": "black"})
            continue
        v = _row_votes(ys, r, nb)
        left, right = v["left"], v["right"]
        if (left < 0 or left >= PICTURE_VOTES) and (right < 0 or right >= PICTURE_VOTES):
            return k, rows                                 # the first picture row: everything before it goes
        kind = "half-line" if (left < 0.2 <= right or right < 0.2 <= left) and min(left, right) >= 0 and \
            max(left, right) >= PICTURE_VOTES else "data"
        rows.append({"row": r, "kind": kind, "left": round(float(left), 2), "right": round(float(right), 2)})
    return 0, [*rows, {"note": f"no picture row in the first {BAND_ROWS}: nothing trimmed"}]


# --------------------------------------------------------------------------- side edges (owner 2026-11-30)
EDGE_LOOK = 40            # columns from each side where the edge is looked for
EDGE_STEP = 4             # each column is compared with the one this many columns further in
EDGE_INTERIOR = (48, 96)  # columns (from that side) that stand for the picture beside the edge
EDGE_LEVEL = 0.9          # picture columns reach this share of the plateau (the profile a little further in)
EDGE_PLATEAU = (8, 24)    # the columns whose median profile is that plateau (shading near the edge included)
EDGE_CONTENT = 30.0       # a frame counts for a side when the picture beside it is this far above black
EDGE_MIN_FRAMES = 5
EDGE_STRETCHES = 4        # the episode is also looked at in this many stretches (a disc side placed differently)
EDGE_SHIFT = 3            # a stretch whose edge is this many columns further in than the whole episode's wins


def _side_profile(ys: list[np.ndarray], side: str, rows: slice, floor: float) -> np.ndarray | None:
    """For each edge column, the median over frames of its level against the column ``EDGE_STEP`` further in (both
    above black). Picture texture goes both ways and averages out near 1; the bar stays near 0 and the analogue
    roll-off below it, the same in every frame (S02E08: 0.0, 0.3, 0.8, then 0.93+)."""
    ratios = []
    for y in ys:
        part = y[rows].astype(np.float64)
        if side == "right":
            part = part[:, ::-1]
        if float(np.percentile(part[:, EDGE_INTERIOR[0]:EDGE_INTERIOR[1]], 90)) - floor < EDGE_CONTENT:
            continue                                          # dark beside this edge: says nothing about it
        level = np.percentile(part[:, :EDGE_LOOK + EDGE_STEP], 90, axis=0) - floor
        ratios.append(level[:EDGE_LOOK] / np.maximum(level[EDGE_STEP:EDGE_LOOK + EDGE_STEP], 1.0))
    return np.median(ratios, axis=0) if len(ratios) >= EDGE_MIN_FRAMES else None


def _edge_from(profile: np.ndarray) -> int:
    """The first column from the outside that reaches ``EDGE_LEVEL`` of the plateau, with the two after it (S02E08:
    left 0.0, 0.33, 0.79, then 0.93 on a 0.96 plateau → 3; right 0.0, 0.06, 0.58, then 0.92 on 1.0 → 3)."""
    plateau = float(np.median(profile[EDGE_PLATEAU[0]:EDGE_PLATEAU[1]]))
    level = EDGE_LEVEL * max(plateau, 0.5)
    for c in range(len(profile) - 2):
        if all(profile[c:c + 3] >= level):
            return c
    return 0


def side_edges(ys: list[np.ndarray], *, rows: slice, even: int = 2) -> dict:
    """Left and right trims that take the black bars and the faded edge columns, nothing more: per side, from the
    frames that have picture right beside that edge (a dark scene cannot pass for a bar). The whole episode's edge
    is the trim; a stretch of the episode whose edge lies ``EDGE_SHIFT`` or more columns further in (the picture
    placed differently there) widens it, so no bar shows anywhere. Rounded to ``even`` towards the bar."""
    floor = float(np.median([np.percentile(y, 2) for y in ys]))
    out: dict = {"stretches": []}
    n = max(1, min(EDGE_STRETCHES, len(ys) // EDGE_MIN_FRAMES))
    bounds = np.linspace(0, len(ys), n + 1).astype(int)
    for side in ("left", "right"):
        whole = _side_profile(ys, side, rows, floor)
        if whole is None:
            out[side], out[f"{side}_basis"] = None, "too few frames with picture beside this edge"
            continue
        edge = _edge_from(whole)
        found = []
        for i in range(n):
            prof = _side_profile(ys[bounds[i]:bounds[i + 1]], side, rows, floor)
            found.append(None if prof is None else _edge_from(prof))
        shifted = [e for e in found if e is not None and e >= edge + EDGE_SHIFT]
        basis = f"{edge} column(s) over the episode"
        if shifted:
            basis += f"; a stretch places the picture {max(shifted) - edge} further in, so {max(shifted)}"
            edge = max(shifted)
        out[side] = edge + (-edge) % even
        out[f"{side}_by_stretch"] = found
        out[f"{side}_profile"] = [round(float(v), 2) for v in whole[:12]]
        out[f"{side}_basis"] = basis
    return out


def ld_crop(ys: list[np.ndarray], *, even: int = 2, max_trim_frac: float = 0.12) -> tuple[Crop, dict]:
    """The LD trim: the top and bottom rows that are not picture (rounded up to ``even``), and the side edges
    (``side_edges``); a side that cannot be measured falls back to ``active_crop``. Returns the crop and how each
    side was found."""
    h, w = ys[0].shape
    top, top_rows = edge_band(ys, side="top")
    bottom, bottom_rows = edge_band(ys, side="bottom")
    top, bottom = top + (-top) % even, bottom + (-bottom) % even
    sides = side_edges(ys, rows=slice(top + 2, h - bottom - 2), even=even)
    fallback = active_crop(ys, even=even, max_trim_frac=max_trim_frac)
    left = sides["left"] if sides["left"] is not None else fallback.left
    right = sides["right"] if sides["right"] is not None else fallback.right
    cap_w, cap_h = int(w * max_trim_frac) // even * even, int(h * max_trim_frac) // even * even
    crop = Crop(min(left, cap_w), min(top, cap_h), min(right, cap_w), min(bottom, cap_h))
    detail = {"top_rows": top_rows, "bottom_rows": bottom_rows, "sides": sides,
              "fallback": fallback.as_dict() if (sides["left"] is None or sides["right"] is None) else None}
    return crop, detail


# --------------------------------------------------------------------------- letterbox (ADR 0016 phase 2, B4)
LETTERBOX_MAX = 0.30          # a letterbox bar is at most this share of the height (2.40:1 in 4:3 is 22 %)
LETTERBOX_MIN = 0.04          # thinner than this is the LD's own border, not a letterbox
LETTERBOX_SNAP = 0.03         # a letterboxed picture within 3 % of a standard ratio is that ratio
LETTERBOX_DAR = {"16:9": Fraction(16, 9), "1.85:1": Fraction(185, 100), "2.00:1": Fraction(2, 1),
                 "2.20:1": Fraction(220, 100), "2.35:1": Fraction(235, 100), "2.40:1": Fraction(240, 100)}


def letterbox(ys: list[np.ndarray], crop: Crop, *, margin: float = 6.0, even: int = 2) -> tuple[Crop, dict]:
    """``crop`` with the letterbox bars at the top and bottom cut too, when every sampled frame is black there.

    A row is picture when its brightest content over *all* frames rises ``margin`` codes above black (pooling over
    many frames keeps a dark scene from looking like a bar; subtitles burnt into a bar make it picture, so nothing is
    cut there). The bars must be between ``LETTERBOX_MIN`` and ``LETTERBOX_MAX`` of the height, else nothing is cut.
    Rounded *down* to ``even``, so no picture row is lost."""
    h = ys[0].shape[0]
    row_max = np.max([np.percentile(y, 99.5, axis=1) for y in ys], axis=0)
    floor = float(np.median([np.percentile(y, 2) for y in ys]))
    rows = np.flatnonzero(row_max > floor + margin)
    if len(rows) == 0:
        return crop, {"found": False, "why": "no picture rows"}
    top, bottom = int(rows[0]), int(h - 1 - rows[-1])
    top, bottom = top - top % even, bottom - bottom % even
    detail = {"top": top, "bottom": bottom}
    for name, bar in (("top", top), ("bottom", bottom)):
        if not LETTERBOX_MIN * h <= bar <= LETTERBOX_MAX * h:
            return crop, {**detail, "found": False,
                          "why": f"the {name} band is {bar} rows ({bar / h:.0%}); a letterbox bar is "
                                 f"{LETTERBOX_MIN:.0%}–{LETTERBOX_MAX:.0%} of the height"}
    return Crop(crop.left, max(crop.top, top), crop.right, max(crop.bottom, bottom)), {**detail, "found": True}


def snap_letterbox_dar(dar: Fraction) -> tuple[Fraction, str]:
    """The nearest film ratio within ``LETTERBOX_SNAP``, else the measured one."""
    name, std = min(LETTERBOX_DAR.items(), key=lambda kv: abs(float(dar / kv[1]) - 1.0))
    return (std, name) if abs(float(dar / std) - 1.0) <= LETTERBOX_SNAP else (dar, "measured")


# --------------------------------------------------------------------------- registration against the DVD
NTSC_4FSC_PER_601 = 14318181.8 / 13.5e6   # LD (4fsc) pixels per DVD (BT.601) pixel, before measuring
REG_MIN_CC = 0.95


def register(ld: np.ndarray, dvd: np.ndarray) -> dict | None:
    """Where the DVD frame lies on the LD frame of the same picture: LD x = x0 + sx·u, y = y0 + sy·v for DVD (u, v).
    OpenCV ECC (affine), started from the 4fsc/BT.601 sampling ratio, centred. None when it does not converge or
    the pictures are not alike enough (``REG_MIN_CC``)."""
    import cv2

    lh, lw = ld.shape
    dh, dw = dvd.shape
    sx0 = NTSC_4FSC_PER_601
    warp = np.array([[sx0, 0, (lw - dw * sx0) / 2], [0, 1, (lh - dh) / 2]], np.float32)
    mask = np.zeros(ld.shape, np.uint8)
    mask[int(lh * 0.05):int(lh * 0.95), int(lw * 0.05):int(lw * 0.95)] = 1
    try:
        cc, warp = cv2.findTransformECC(dvd.astype(np.float32), ld.astype(np.float32), warp, cv2.MOTION_AFFINE,
                                        (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-6), mask, 5)
    except cv2.error:
        return None
    if cc < REG_MIN_CC:
        return None
    return {"x0": float(warp[0, 2]), "y0": float(warp[1, 2]), "sx": float(warp[0, 0]), "sy": float(warp[1, 1]),
            "cc": float(cc)}


def combine_registrations(regs: list[dict]) -> dict | None:
    """The median of the frames' registrations (each a dict from ``register``), with how much they spread."""
    regs = [r for r in regs if r]
    if len(regs) < 3:
        return None
    out = {k: float(np.median([r[k] for r in regs])) for k in ("x0", "y0", "sx", "sy", "cc")}
    out["frames"] = len(regs)
    out["spread_px"] = round(float(max(np.ptp([r["x0"] for r in regs]), np.ptp([r["y0"] for r in regs]))), 2)
    return out


def dvd_cross_check(crop: Crop, w: int, h: int, reg: dict, dvd_crop: Crop, dvd_w: int, dvd_h: int,
                    *, allowance: float = 3.0) -> list[dict]:
    """The LD trim against the DVD's active picture placed on the LD: a trim more than ``allowance`` LD pixels
    inside the DVD's picture cuts picture the DVD shows (FLAG); one outside it keeps LD picture the DVD lacks
    (a note)."""
    edges = {"left": reg["x0"] + reg["sx"] * dvd_crop.left,
             "right": w - (reg["x0"] + reg["sx"] * (dvd_w - dvd_crop.right)),
             "top": reg["y0"] + reg["sy"] * dvd_crop.top,
             "bottom": h - (reg["y0"] + reg["sy"] * (dvd_h - dvd_crop.bottom))}
    rows = []
    for side, dvd_edge in edges.items():
        ld_edge = getattr(crop, side)
        diff = ld_edge - dvd_edge
        status = "FLAG" if diff > allowance else "PASS"
        note = ("trims picture the DVD shows" if diff > allowance else
                "keeps LD picture the DVD does not show" if diff < -allowance else "matches the DVD's picture edge")
        rows.append({"side": side, "ld_trim": ld_edge, "dvd_edge_on_ld": round(dvd_edge, 1), "difference": round(diff, 1),
                     "status": status, "note": note})
    return rows


def snap_dar(dar: Fraction) -> tuple[Fraction, str]:
    for name, std in STANDARD_DAR.items():
        if abs(float(dar / std) - 1.0) <= SNAP_TOLERANCE:
            return std, name
    return dar, "measured"


def sar_for(dar: Fraction, width: int, height: int) -> Fraction:
    """Sample aspect ratio that makes ``width``x``height`` display at ``dar`` (reduced, bounded)."""
    return (dar * height / width).limit_denominator(2000)


def lock_geometry(*, master_w: int, master_h: int, master_sar: Fraction, ld_crop: Crop,
                  dvd_dar: Fraction | None, registration: dict | None = None,
                  dvd_sar: Fraction | None = None, letterboxed: bool = False) -> dict:
    """Crop plus the display aspect to signal.

    With a DVD: its measured active-picture DAR (snapped to a standard when within tolerance) is the
    target and the LD SAR is derived so the cropped LD picture displays at exactly that DAR. Without a
    DVD: the master's own SAR is kept on the cropped raster (``source: master``).
    """
    w, h = ld_crop.size(master_w, master_h)
    if registration is not None and dvd_sar is not None:
        # The LD pixel's shape from where the same picture lies on both: one DVD pixel spans sx LD columns and sy LD
        # rows. The cropped LD then displays exactly as the DVD does, whatever was trimmed (owner 2026-11-30: the
        # extra top rows had been squeezed into the DVD's shape).
        sar = (dvd_sar * Fraction(registration["sy"]).limit_denominator(10000)
               / Fraction(registration["sx"]).limit_denominator(10000)).limit_denominator(2000)
        dar, label = snap_dar(Fraction(w, h) * sar)
        if label != "measured":
            sar = sar_for(dar, w, h)
        return {"crop": ld_crop.as_dict(), "width": w, "height": h, "sar": f"{sar.numerator}:{sar.denominator}",
                "dar": f"{dar.numerator}:{dar.denominator}", "dar_label": label,
                "source": "dvd registration" + (f" ({label})" if label != "measured" else "")}
    if dvd_dar is not None:
        dar, label = snap_dar(dvd_dar)
        sar, source = sar_for(dar, w, h), f"dvd ({label})"
    elif letterboxed:
        # the letterbox bars cut (an option, off by default): the picture's ratio snapped to a film ratio, the SAR
        # made to show the cropped raster at exactly that ratio
        dar, label = snap_letterbox_dar(Fraction(w, h) * master_sar)
        sar, source = sar_for(dar, w, h), f"letterbox ({label})"
    else:
        sar = master_sar
        dar, label = snap_dar(Fraction(w, h) * sar)
        source = "master"
    return {"crop": ld_crop.as_dict(), "width": w, "height": h, "sar": f"{sar.numerator}:{sar.denominator}",
            "dar": f"{dar.numerator}:{dar.denominator}", "dar_label": label, "source": source}


#: PAL's colour as ffprobe reports it (ADR 0016): BT.470BG primaries, transfer and matrix
EXPECTED_TAGS_PAL = {"color_primaries": "bt470bg", "color_transfer": "bt470bg", "color_space": "bt470bg",
                     "color_range": "tv"}


def check_colour_tags(stream: dict, *, expect_dar: str | None = None, expect_sar: str | None = None,
                      pal: bool = False) -> list[dict]:
    """ffprobe stream dict vs the SMPTE 170M (PAL: BT.470BG) / limited-range recipe and the locked aspect."""
    rows = []
    for key, want in (EXPECTED_TAGS_PAL if pal else EXPECTED_TAGS).items():
        got = stream.get(key)
        rows.append({"check": key, "value": got, "expected": want, "status": "PASS" if got == want else "FAIL"})
    for key, want in (("sample_aspect_ratio", expect_sar), ("display_aspect_ratio", expect_dar)):
        if want:
            got = stream.get(key)
            # both within tolerance: the muxer re-reduces the SAR, and ffmpeg's ``-aspect`` signals the DAR with
            # terms of at most 255 (Mac 2026-12-10, S03E03: 189857:145760 went out as 155:119, 8 ppm apart)
            same = got == want or _same_ratio(got, want, SAR_TOLERANCE)
            rows.append({"check": key, "value": got, "expected": want, "status": "PASS" if same else "FAIL"})
    return rows


SAR_TOLERANCE = 1e-4          # the muxer re-reduces a signalled SAR to bounded integers (1563:1847 → 8591:10152)


def _same_ratio(got, want, tolerance: float) -> bool:
    """Two ``n:d`` ratios that are equal within ``tolerance`` (relative)."""
    try:
        a, b = (Fraction(*[int(x) for x in str(v).split(":")]) for v in (got, want))
    except (ValueError, ZeroDivisionError, TypeError):
        return False
    return b != 0 and abs(float(a / b) - 1.0) <= tolerance
