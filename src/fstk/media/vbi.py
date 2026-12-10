"""LaserDisc chapter numbers from ld-decode's VBI (IEC 60857 / the Philips code; ADR 0016 phase 2, B6).

``ld-process-vbi`` stores each field's three Philips-code lines (16, 17, 18) as 24-bit numbers in the capture's
``.tbc.json``: ``"vbi": {"vbiData": [l16, l17, l18]}``. A chapter number is ``0x8``, then the chapter as two BCD
digits in seven bits (0–79), then ``0xDDD``: ``value & 0xF00FFF == 0x800DDD``. The JSON can be hundreds of MB, so it
is read by pattern (memory-mapped), not parsed whole. Pure apart from reading that file.
"""
from __future__ import annotations

import mmap
import re
from pathlib import Path

_SEQ = re.compile(rb'"seqNo"\s*:\s*(\d+)')
_VBI = re.compile(rb'"vbiData"\s*:\s*\[\s*(-?\d+)\s*,\s*(-?\d+)\s*,\s*(-?\d+)\s*\]')
MIN_RUN_FRAMES = 3          # a chapter number counts once it is read on this many frames in a row


def chapter_of(code: int) -> int | None:
    if code is None or code < 0 or (code & 0xF00FFF) != 0x800DDD:
        return None
    v = (code >> 12) & 0x7F
    tens, units = v >> 4, v & 0xF
    return tens * 10 + units if units <= 9 else None


def frame_chapters(path: str | Path) -> dict[int, int]:
    """Capture frame (0-based: field ``seqNo`` 1 and 2 are frame 0) → the chapter number read on one of its fields."""
    out: dict[int, int] = {}
    with open(path, "rb") as fh:
        try:
            buf = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        except ValueError:                     # an empty file
            return out
        with buf:
            tokens = sorted([(m.start(), "seq", int(m.group(1))) for m in _SEQ.finditer(buf)]
                            + [(m.start(), "vbi", tuple(int(x) for x in m.groups())) for m in _VBI.finditer(buf)])
    seq = None
    for _pos, kind, value in tokens:
        if kind == "seq":
            seq = value
            continue
        if seq is None:
            continue
        for line in value[1:]:                 # lines 17 and 18 carry the codes
            ch = chapter_of(line)
            if ch is not None:
                out.setdefault((seq - 1) // 2, ch)
                break
    return out


def chapter_starts(chapters: dict[int, int], *, min_run: int = MIN_RUN_FRAMES) -> list[tuple[int, int]]:
    """(first capture frame, chapter) for each chapter, in frame order; a number must hold ``min_run`` frames in a
    row (a misread is not a chapter)."""
    out: list[tuple[int, int]] = []
    frames = sorted(chapters)
    i = 0
    while i < len(frames):
        ch, start, j = chapters[frames[i]], frames[i], i
        while j + 1 < len(frames) and chapters[frames[j + 1]] == ch and frames[j + 1] - frames[j] <= 2:
            j += 1
        if j - i + 1 >= min_run and (not out or out[-1][1] != ch):
            out.append((start, ch))
        i = j + 1
    return out


def expand_map(ranges: str) -> list[int | None]:
    """A frame map's ``ranges`` (``0-899,PAD_1,900-…``) as one entry per output position: the capture frame, or
    None for a PAD."""
    out: list[int | None] = []
    for tok in (t.strip() for t in ranges.split(",")):
        if not tok:
            continue
        if tok.startswith("PAD_"):
            out += [None] * int(tok[4:])
        elif "-" in tok:
            a, b = (int(x) for x in tok.split("-"))
            out += list(range(a, b + 1))
        else:
            out.append(int(tok))
    return out
