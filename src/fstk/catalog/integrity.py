"""Archive items that do not hold what their names say (found 2026-12-09, Flex CP172 bundle).

Three mix-ups in the Section 31 snapshot, all found by comparing the MD5s the Archive publishes:

* ``DS9-S03E04-LaserDisc-Copies`` holds S02E04's captures, byte for byte, named ``DS9-S02E04-Invasive Procedures-*``:
  there is nothing of S03E04 in it. The Flex downloaded all 657 GB before the capture check refused the folder.
* ``DS9-S02E23-LaserDisc-Copies`` P2-P4 are S02E03's P1-P3 (renamed "Crossover"); their length (83,230-83,247
  frames) is S02E03's, not S02E23's (83,062-83,070).
* ``DS9-S02E24-LaserDisc-Copies`` P2-P4 are S02E04's P1-P3; both episodes run ~83,275 frames, so length cannot say
  whose they are.

Rules (measured, not assumed):

1. An item whose capture files all name another episode is not that episode: not startable, and its download is
   refused before the first byte.
2. A capture whose files are byte-identical to a capture of another episode's item belongs to the episode whose own
   captures it matches in length (``LENGTH_FITS`` frames of their median, while the other's median is at least
   ``LENGTH_MISFITS`` away). When length cannot tell, it is left out of both: a capture filed under two episodes is
   not trusted for either.
"""
from __future__ import annotations

import re
import statistics
from dataclasses import dataclass, field
from pathlib import PurePosixPath

EPISODE_RE = re.compile(r"S\d{2}E\d{2,3}(?!\d)", re.IGNORECASE)
MEDIA_SUFFIXES = (".tbc.json", ".tbc", ".efm", ".pcm", ".log")
#: One NTSC TBC frame: 910 × 525 samples of 16 bits.
TBC_FRAME_BYTES = 910 * 525 * 2
LENGTH_FITS = 40        # frames: a capture of the same disc side differs from its siblings by tens of frames
LENGTH_MISFITS = 100    # frames: another episode is usually hundreds away


def capture_label(name: str) -> str | None:
    """``DS9-S02E23-Crossover-P2.tbc.json`` → ``P2``; None for a file that is not a capture's."""
    base = PurePosixPath(str(name)).name
    for suffix in MEDIA_SUFFIXES:
        if base.casefold().endswith(suffix):
            stem = base[: -len(suffix)]
            label = stem.rsplit("-", 1)[-1] if "-" in stem else ""
            return label.upper() if re.fullmatch(r"[A-Za-z][A-Za-z0-9]*", label) else None
    return None


@dataclass
class ItemProblems:
    identifier: str
    code: str
    foreign: str = ""                                   # the episode its files name instead ("S02E04")
    identical_to: str = ""                              # an item with the very same captures
    excluded: dict[str, str] = field(default_factory=dict)   # label → why it is left out
    kept: dict[str, str] = field(default_factory=dict)       # duplicated, but shown to be this episode's

    @property
    def startable(self) -> bool:
        return not self.foreign

    def reason(self, series: str) -> str:
        same = f", byte for byte the same files as {self.identical_to}" if self.identical_to else ""
        return (f"This Archive item holds {series} {self.foreign}'s captures, not {self.code}'s: every capture file "
                f"is named {self.foreign}{same}. There is nothing of {self.code} to download.")

    def warnings(self) -> list[str]:
        out = [f"Capture {label} left out: {why}" for label, why in sorted(self.excluded.items())]
        out += [f"Capture {label} kept: {why}" for label, why in sorted(self.kept.items())]
        return out


def _episode_items(catalog: dict) -> list[dict]:
    return [item for section in catalog.get("children", []) for item in section.get("items", [])
            if item.get("category") == "episode-copy" and isinstance(item.get("season"), int)
            and isinstance(item.get("episode"), int)]


def _code(item: dict) -> str:
    return f"S{int(item['season']):02d}E{int(item['episode']):02d}"


def _captures(item: dict) -> dict[str, dict]:
    """label → {"md5s": set of its .tbc/.efm MD5s, "frames": TBC length in frames, "names": its file names}."""
    caps: dict[str, dict] = {}
    for row in item.get("files", []):
        label = capture_label(row.get("name", ""))
        if label is None:
            continue
        cap = caps.setdefault(label, {"md5s": set(), "frames": None, "names": []})
        cap["names"].append(row["name"])
        name = str(row["name"]).casefold()
        if name.endswith((".tbc", ".efm")) and row.get("md5"):
            cap["md5s"].add(str(row["md5"]).lower())
        if name.endswith(".tbc") and row.get("size"):
            cap["frames"] = int(row["size"]) / TBC_FRAME_BYTES
    return caps


def problems(catalog: dict) -> dict[str, ItemProblems]:
    """Every episode item with a problem, by identifier (items without one are absent)."""
    items = _episode_items(catalog)
    found: dict[str, ItemProblems] = {}

    def get(item) -> ItemProblems:
        return found.setdefault(item["identifier"], ItemProblems(item["identifier"], _code(item)))

    caps = {item["identifier"]: _captures(item) for item in items}
    by_id = {item["identifier"]: item for item in items}
    for item in items:                                                       # rule 1: files name another episode
        names = [n for c in caps[item["identifier"]].values() for n in c["names"] if n.casefold().endswith(".tbc")]
        codes = {m.upper() for n in names for m in EPISODE_RE.findall(PurePosixPath(n).name)}
        if codes and _code(item) not in codes:
            get(item).foreign = ", ".join(sorted(codes))
    owner: dict[str, list[tuple[str, str]]] = {}                             # md5 → [(identifier, label)]
    for ident, cs in caps.items():
        if ident in found and found[ident].foreign:
            continue                                                         # a mislabelled item is not evidence
        for label, cap in cs.items():
            for md5 in cap["md5s"]:
                owner.setdefault(md5, []).append((ident, label))
    for ident, p in found.items():                                           # rule 1: a whole copy of another item
        if p.foreign:
            mine = {md5 for c in caps[ident].values() for md5 in c["md5s"]}
            others = {o for md5 in mine for o, _ in owner.get(md5, ())}
            whole = [o for o in others if mine and mine <= {m for c in caps[o].values() for m in c["md5s"]}]
            p.identical_to = sorted(whole)[0] if whole else ""

    pairs: dict[tuple[str, str], list[tuple[str, str]]] = {}                 # (item A, item B) → [(label A, label B)]
    for holders in owner.values():
        idents = sorted({i for i, _ in holders})
        if len(idents) < 2:
            continue
        for a in idents:
            for b in idents:
                if a < b:
                    la = next(lbl for i, lbl in holders if i == a)
                    lb = next(lbl for i, lbl in holders if i == b)
                    if (la, lb) not in pairs.setdefault((a, b), []):
                        pairs[(a, b)].append((la, lb))
    for (a, b), labels in sorted(pairs.items()):                             # rule 2: shared captures
        dup_a, dup_b = {la for la, _ in labels}, {lb for _, lb in labels}

        def median_own(ident: str, dups: set[str]) -> float | None:
            own = [c["frames"] for lbl, c in caps[ident].items() if lbl not in dups and c["frames"]]
            return statistics.median(own) if own else None

        dup_frames = [caps[a][la]["frames"] for la, _ in labels if caps[a][la]["frames"]]
        mid = statistics.median(dup_frames) if dup_frames else None
        own_a, own_b = median_own(a, dup_a), median_own(b, dup_b)
        da = abs(mid - own_a) if mid is not None and own_a is not None else None
        db = abs(mid - own_b) if mid is not None and own_b is not None else None
        ca, cb = _code(by_id[a]), _code(by_id[b])
        lengths = (f"they run {mid:,.0f} frames; {ca}'s own captures {own_a:,.0f}, {cb}'s {own_b:,.0f}"
                   if None not in (mid, own_a, own_b) else "their lengths are not in the catalog")
        winner = None
        if da is not None and db is not None:
            if da <= LENGTH_FITS and db >= LENGTH_MISFITS:
                winner = a
            elif db <= LENGTH_FITS and da >= LENGTH_MISFITS:
                winner = b
        for la, lb in labels:
            same = f"byte-identical to {cb} {lb}"
            back = f"byte-identical to {ca} {la}"
            if winner == a:
                get(by_id[a]).kept[la] = f"{same} ({b}), and it is {ca}'s by its length ({lengths})"
                get(by_id[b]).excluded[lb] = f"{back} ({a}), and it is {ca}'s by its length ({lengths})"
            elif winner == b:
                get(by_id[b]).kept[lb] = f"{back} ({a}), and it is {cb}'s by its length ({lengths})"
                get(by_id[a]).excluded[la] = f"{same} ({b}), and it is {cb}'s by its length ({lengths})"
            else:
                undecided = f"length cannot say whose it is ({lengths}); left out of both"
                get(by_id[a]).excluded[la] = f"{same} ({b}); {undecided}"
                get(by_id[b]).excluded[lb] = f"{back} ({a}); {undecided}"
    return found



def without_excluded(names: list[str], excluded: set[str] | dict[str, str]) -> tuple[list[str], list[str]]:
    """``names`` split into (kept, left out) by capture label."""
    out = {lbl.upper() for lbl in excluded}
    kept, dropped = [], []
    for n in names:
        (dropped if (capture_label(n) or "") in out else kept).append(n)
    return kept, dropped


def foreign_codes(names: list[str], code: str) -> list[str]:
    """The episode codes the TBC file names carry when none is ``code`` (else [])."""
    codes = {m.upper() for n in names if str(n).casefold().endswith(".tbc")
             for m in EPISODE_RE.findall(PurePosixPath(str(n)).name)}
    return sorted(codes) if codes and code.upper() not in codes else []
