"""Frame rates of a project: the master's and the delivered file's (ADR 0016).

Until CP178 every stage assumed NTSC film: a 30000/1001 master, inverse-telecined to 24000/1001. A project now has

* ``video.system`` (measured at intake from the ld-decode JSON): ``NTSC`` or ``PAL`` (``PAL-M`` is NTSC-rate);
* ``mode.picture`` (the person's choice, unset = ``film``):

  ======== ========================== ========================== ================================
  picture  NTSC (master 30000/1001)   PAL (master 25)            how
  ======== ========================== ========================== ================================
  film     24000/1001 progressive     25 progressive             NTSC: IVTC (TFM + TDecimate);
                                                                 PAL: field match (TFM), no decimation
  video    60000/1001 progressive     50 progressive             every field a frame (QTGMC bob)
  interl.  30000/1001 interlaced      25 interlaced              fields kept as they are on the disc
  ======== ========================== ========================== ================================

PAL film keeps its original speed (owner 2026-12-10: "Keep the original framerates"); nothing is slowed to 23.976.
An unset system and an unset picture give exactly the NTSC film numbers every Star Trek episode has always used.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction

SYSTEMS = ("NTSC", "PAL", "PAL-M")
PICTURES = ("film", "video", "interlaced")
NTSC_MASTER = Fraction(30000, 1001)
PAL_MASTER = Fraction(25)


@dataclass(frozen=True)
class Rates:
    system: str
    picture: str
    master: Fraction
    output: Fraction

    @property
    def pal(self) -> bool:
        return self.system == "PAL"

    @property
    def ivtc(self) -> bool:
        """3:2 pulldown is removed (NTSC film): the only route with cadence measurement and video-origin stretches."""
        return self.picture == "film" and not self.pal

    @property
    def interlaced(self) -> bool:
        return self.picture == "interlaced"

    @property
    def per_master(self) -> Fraction:
        """Output frames per master frame (4/5 for IVTC, 2 for bob, 1 otherwise)."""
        return self.output / self.master

    @property
    def master_fps(self) -> float:
        return float(self.master)

    @property
    def output_fps(self) -> float:
        return float(self.output)

    @property
    def output_text(self) -> str:
        """FFmpeg/VapourSynth rate, e.g. ``24000/1001`` or ``25``."""
        o = self.output
        return str(o.numerator) if o.denominator == 1 else f"{o.numerator}/{o.denominator}"

    @property
    def master_text(self) -> str:
        m = self.master
        return str(m.numerator) if m.denominator == 1 else f"{m.numerator}/{m.denominator}"

    @property
    def label(self) -> str:
        """``23.976p``, ``25p``, ``59.94p``, ``29.97i`` … as it appears in titles and reports."""
        o = self.output
        num = (str(o.numerator) if o.denominator == 1
               else {24000: "23.976", 30000: "29.97", 60000: "59.94"}.get(o.numerator, f"{float(o):.3f}"))
        return f"{num}{'i' if self.interlaced else 'p'}"

    @property
    def treatment(self) -> str:
        """How the picture is made, in words (stream titles)."""
        if self.ivtc:
            return "3:2 pulldown removed"
        if self.picture == "film":
            return "fields matched, original speed"
        if self.picture == "video":
            return "every field a frame"
        return "interlaced as on the disc"

    def output_seconds(self, frames: int | float) -> float:
        return float(Fraction(frames) / self.output) if isinstance(frames, int) else frames / float(self.output)

    def master_seconds(self, frames: int | float) -> float:
        return float(Fraction(frames) / self.master) if isinstance(frames, int) else frames / float(self.master)


def rates_for(system: str | None = None, picture: str | None = None) -> Rates:
    system = (system or "NTSC").upper()
    if system not in SYSTEMS:
        raise ValueError(f"unknown video system {system!r}; expected one of {SYSTEMS}")
    picture = picture or "film"
    if picture not in PICTURES:
        raise ValueError(f"unknown picture mode {picture!r}; expected one of {PICTURES}")
    master = PAL_MASTER if system == "PAL" else NTSC_MASTER
    if picture == "film":
        output = master if system == "PAL" else Fraction(24000, 1001)
    elif picture == "video":
        output = master * 2
    else:
        output = master
    return Rates(system=system, picture=picture, master=master, output=output)


def project_rates(manifest) -> Rates:
    """The rates of a project from its manifest (both fields unset: NTSC film, the Star Trek route)."""
    return rates_for(manifest.get("video.system"), manifest.get("mode.picture"))


NTSC_FILM = rates_for("NTSC", "film")


# ------------------------------------------------------------------------------ the disc's own JSON
_SCAN = 4 * 1024 * 1024


def system_from_json(path) -> str | None:
    """``NTSC``/``PAL``/``PAL-M`` from an ld-decode ``.tbc.json`` without parsing it whole (it can be hundreds of MB,
    with ``videoParameters`` after the per-field entries). Reads the end, then the start. Older ld-decode wrote only
    ``isSourcePal``."""
    import re
    from pathlib import Path

    p = Path(path)
    sys_re = re.compile(rb'"system"\s*:\s*"(NTSC|PAL-M|PAL)"')
    pal_re = re.compile(rb'"isSourcePal"\s*:\s*(true|false)')
    with p.open("rb") as fh:
        size = fh.seek(0, 2)
        for start in (max(0, size - _SCAN), 0):
            fh.seek(start)
            block = fh.read(_SCAN)
            found = sys_re.findall(block)
            if found:
                return found[-1].decode()
            pal = pal_re.findall(block)
            if pal:
                return "PAL" if pal[-1] == b"true" else "NTSC"
    return None
