"""An episode's DVD reference: find candidate files, record the choice (or "no DVD") in the manifest.

Shared by the ``fstk episode dvd`` command and the DVD dialog in the app, so both record exactly the same thing.
"""
from __future__ import annotations

import re
from pathlib import Path

from fstk.core.errors import FstkError

VIDEO_EXTENSIONS = frozenset({".mkv", ".mp4", ".m4v", ".mov", ".ts", ".m2ts", ".vob", ".iso"})
_SKIP = 5000                  # a runaway search of a huge share stops listing here


_CODES = re.compile(r"s(\d{1,2})\s*e(\d{1,3})(?:\s*-\s*e?(\d{1,3}))?", re.IGNORECASE)


def names_episode(name: str, code: str) -> bool:
    """The file name carries this episode's code, alone ("S01E03") or in a range of a file holding several
    ("Deep Space 9 - S01E01-2 - Emissary.mkv" holds S01E01 and S01E02; also "S01E01-E02")."""
    want = _CODES.fullmatch(code.replace(" ", ""))
    if want is None:
        return code.casefold() in name.casefold()
    season, ep = int(want.group(1)), int(want.group(2))
    for m in _CODES.finditer(name):
        first = int(m.group(2))
        last = int(m.group(3)) if m.group(3) else first
        if int(m.group(1)) == season and first <= ep <= max(first, last):
            return True
    return False


def find_dvd(dvd_root: Path, code: str, *, any_video: bool = False) -> list[Path]:
    """Video files under ``dvd_root`` whose name carries the episode code (S01E20), case-insensitive.

    ``any_video`` lists every video file instead (to pick one whose name does not carry the code).
    """
    try:
        if not dvd_root.is_dir():
            return []
        hits: list[Path] = []
        for p in dvd_root.rglob("*"):
            if p.suffix.lower() in VIDEO_EXTENSIONS and p.is_file() \
                    and (any_video or names_episode(p.name, code)):
                hits.append(p)
                if len(hits) >= _SKIP:
                    break
    except OSError:
        return []
    return sorted(hits)


def dvd_status(manifest) -> dict:
    """What is recorded: ``state`` is "set" (a file), "unfiled" (marked available, e.g. by a v38 import, but no
    file recorded), "none" (the owner said there is no DVD) or "unset"."""
    available = manifest.get("mode.dvd_reference_available")
    art = manifest.artifact("dvd") if available else None
    path = (art or {}).get("path") if isinstance(art, dict) else None
    if available is True:
        return {"state": "set", "path": path} if path else {"state": "unfiled", "path": ""}
    return {"state": "none" if available is False else "unset", "path": ""}


NO_DVD_APPROVAL = "the person's recorded no-DVD choice is the approval of the LaserDisc-only route"


def approve_no_dvd(store, actor: str, *, chosen: bool = False) -> bool:
    """The no-DVD route needs ``mode.no_dvd_proceed_approved`` (v38's explicit approval). The person's choice of "no
    DVD" (Episode › Choose DVD…, Run without a DVD, Run to delivery's question, the picker's box, ``episode dvd
    --none``) *is* that approval; until CP185 only the DVD flag was recorded, so the route stopped at video-trim
    (Legion 2026-12-10, S04E15). Records it when the episode has no DVD and it was never recorded (``chosen``: the
    person has just chosen "no DVD", so also over an explicit false); True if it wrote."""
    m = store.load()
    if m.get("mode.dvd_reference_available") is not False or m.get("mode.no_dvd_proceed_approved") is True:
        return False
    if not chosen and m.is_set("mode.no_dvd_proceed_approved"):
        return False                                     # explicitly not approved: left to the person
    with store.transaction(by=actor, reason="no-DVD route approved (the recorded no-DVD choice)") as m:
        m.set("mode.no_dvd_proceed_approved", True, by=actor, note=NO_DVD_APPROVAL)
    return True


def record_dvd(store, actor: str, file: str | Path | None) -> str | None:
    """Record the DVD file, or ``None`` for "this episode has no DVD (LD-only route)", which also approves that route.
    Returns the path or None."""
    current = dvd_status(store.load())
    if file is None:
        if current["state"] != "none":
            with store.transaction(by=actor, reason="operator: no DVD reference for this episode") as m:
                m.set("mode.dvd_reference_available", False, by=actor, note="operator: no DVD")
        approve_no_dvd(store, actor, chosen=True)        # already recorded: only the missing approval, if any
        return None
    dvd = Path(file).absolute()
    if not dvd.is_file():
        raise FstkError(f"DVD file not found: {dvd}")
    if current == {"state": "set", "path": str(dvd)}:
        return str(dvd)
    with store.transaction(by=actor, reason=f"operator: DVD reference {dvd.name}") as m:
        m.set_artifact("dvd", path=str(dvd))
        m.set("mode.dvd_reference_available", True, by=actor, note=f"operator: {dvd}")
        if m.get("mode.no_dvd_proceed_approved") is True:     # the LD-only approval no longer applies
            m.set("mode.no_dvd_proceed_approved", False, by=actor, note=f"a DVD was chosen: {dvd.name}")
    return str(dvd)
