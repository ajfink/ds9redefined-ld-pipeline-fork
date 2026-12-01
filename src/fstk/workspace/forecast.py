"""Does the whole queue fit? Space each waiting item will write, added up per drive in queue order.

Space is gated one step at a time (``SpaceLedger``), so a long queue used to find out it does not fit only when the
step that ran out started, hours in. This adds up what the items still waiting will write, drive by drive, against
the drive's free space now, minus live reservations (the running work) and the reserve, and names the first item
that would not fit.

Only measured figures are used (invariant: measured, not assumed): an intake's download is the catalog size of its
selected files minus the bytes already on disk; a delivery's master and encode are the plan's own ``planned_gib``,
which needs intake's measured frame count. An item without a measured figure is listed as unknown, never guessed.
"""
from __future__ import annotations

import contextlib
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from fstk.workspace.space import GIB, nearest_existing_dir, volume_key


@dataclass
class Need:
    item: str                      # "DS9:S02E11 intake"
    target: Path
    gib: float


@dataclass
class DriveForecast:
    drive: str                     # a folder on it, for the person ("D:\\", "/Volumes/media")
    free_gib: float
    reserved_gib: float            # live reservations of running work
    reserve_gib: float             # the profile's minimum free space
    need_gib: float = 0.0
    items: list[tuple[str, float]] = field(default_factory=list)
    first_short: str = ""          # the first item that would not fit ("" = everything fits)

    @property
    def left_gib(self) -> float:
        return self.free_gib - self.reserved_gib - self.reserve_gib - self.need_gib

    def text(self) -> str:
        head = f"{self.drive}: {self.need_gib:,.0f} GiB to write, {self.free_gib - self.reserved_gib:,.0f} GiB free"
        if self.first_short:
            return f"{head} — runs out at {self.first_short}"
        return f"{head} — fits ({self.left_gib:,.0f} GiB left above the {self.reserve_gib:,.0f} GiB reserve)"


@dataclass
class Forecast:
    drives: list[DriveForecast]
    unknown: list[str]             # items whose writes are not measured yet

    @property
    def short(self) -> list[DriveForecast]:
        return [d for d in self.drives if d.first_short]

    def line(self) -> str:
        if not self.drives and not self.unknown:
            return ""
        parts = [d.text() for d in self.drives]
        if self.unknown:
            parts.append("not counted yet (measured at intake): " + ", ".join(self.unknown))
        return "Space for the waiting work: " + " · ".join(parts)


def forecast(needs: list[Need], unknown: list[str], *, reserve_gib: float, reservations: list[dict] | None = None,
             disk_usage=shutil.disk_usage) -> Forecast:
    """Add ``needs`` up per drive in order; the first item that pushes a drive under the reserve is named."""
    drives: dict[str, DriveForecast] = {}
    for need in needs:
        if need.gib <= 0:
            continue
        try:
            folder = nearest_existing_dir(need.target)
            key = volume_key(folder)
        except OSError:
            unknown.append(f"{need.item} (its folder cannot be reached)")
            continue
        d = drives.get(key)
        if d is None:
            free = 0.0
            with contextlib.suppress(OSError):
                free = disk_usage(folder).free / GIB
            reserved = sum(int(r.get("bytes") or 0) for r in reservations or [] if r.get("volume") == key) / GIB
            d = drives[key] = DriveForecast(_drive_name(folder), free, reserved, reserve_gib)
        d.need_gib += need.gib
        d.items.append((need.item, need.gib))
        if not d.first_short and d.left_gib < 0:
            d.first_short = need.item
    return Forecast(list(drives.values()), unknown)


def _drive_name(folder: Path) -> str:
    anchor = folder.anchor
    if anchor and anchor not in ("/", "\\"):
        return anchor.rstrip("\\/") + "\\" if ":" in anchor else anchor
    parts = folder.parts
    return str(Path(*parts[:3])) if len(parts) > 2 and parts[1] in ("Volumes", "mnt", "media") else str(folder)


def download_need(selected_bytes: int, folder: Path) -> float:
    """GiB still to download: the catalog size of the selected files minus the capture files already in the
    episode's download folder (a partial file counts with the bytes it has)."""
    have = 0
    if folder.is_dir():
        for p in folder.iterdir():
            if p.is_file() and p.name.lower().endswith((".tbc", ".tbc.json", ".efm", ".efm.7z")):
                with contextlib.suppress(OSError):
                    have += p.stat().st_size
    return max(0, int(selected_bytes) - have) / GIB
