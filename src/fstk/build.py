"""Which build of the app is running: the checkpoint (``CP102``) and the commit, read from the app's own folder.

The identity is shown in the window title and Help › About, written into the debug bundle (and its file name), and
published in ``machine.json`` and each episode's ``status.json`` so every machine can see which code the others run.

Where it comes from, first found wins:

1. ``BUILD.json`` next to ``pyproject.toml`` (a copy made with ``tools/stamp_build.py``, e.g. a zip without git);
2. the git checkout itself: the newest ``## CPnnn`` heading of ``docs/DEVLOG.md`` and the commit ``HEAD`` points to,
   read from ``.git`` directly (no git program needed: the Mac and a shared folder may not have one).

Nothing here fails: an unknown part is "?". ``Build.key`` changes whenever the code in the folder changes (a sync
commits a new checkpoint), which is what the "update ready" banner watches.
"""
from __future__ import annotations

import contextlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]          # src/fstk/build.py → the app folder
CP_RE = re.compile(r"^##\s+CP(\d+)\b", re.MULTILINE)


@dataclass(frozen=True)
class Build:
    checkpoint: str = "?"          # "CP102"
    commit: str = ""               # full hash ("" when unknown)

    @property
    def short(self) -> str:
        return self.commit[:7]

    @property
    def key(self) -> str:
        return f"{self.checkpoint}@{self.commit}"

    def text(self) -> str:
        """"CP102 (6211677)", "CP102", or "unknown build"."""
        if self.checkpoint == "?" and not self.commit:
            return "unknown build"
        return self.checkpoint + (f" ({self.short})" if self.commit else "")

    def number(self) -> int | None:
        m = re.fullmatch(r"CP(\d+)", self.checkpoint)
        return int(m.group(1)) if m else None

    def to_dict(self) -> dict[str, str]:
        return {"checkpoint": self.checkpoint, "commit": self.commit}

    @classmethod
    def from_dict(cls, d: object) -> Build | None:
        if not isinstance(d, dict):
            return None
        return cls(str(d.get("checkpoint") or "?"), str(d.get("commit") or ""))


def _git_dir(root: Path) -> Path | None:
    g = root / ".git"
    if g.is_dir():
        return g
    if g.is_file():                                   # a worktree: "gitdir: <path>"
        with contextlib.suppress(OSError):
            text = g.read_text(encoding="utf-8").strip()
            if text.startswith("gitdir:"):
                p = Path(text[7:].strip())
                return p if p.is_absolute() else (root / p).resolve()
    return None


def head_commit(root: Path) -> str:
    """The commit HEAD points to, from the files in ``.git`` (loose ref, then packed-refs)."""
    g = _git_dir(root)
    if g is None:
        return ""
    try:
        head = (g / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not head.startswith("ref:"):
        return head if re.fullmatch(r"[0-9a-f]{40}", head) else ""
    ref = head[4:].strip()
    with contextlib.suppress(OSError):
        value = (g / ref).read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[0-9a-f]{40}", value):
            return value
    with contextlib.suppress(OSError):
        for line in (g / "packed-refs").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref and re.fullmatch(r"[0-9a-f]{40}", parts[0]):
                return parts[0]
    return ""


def devlog_checkpoint(root: Path) -> str:
    """The highest ``## CPnnn`` heading in ``docs/DEVLOG.md``."""
    try:
        text = (root / "docs" / "DEVLOG.md").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "?"
    numbers = [int(n) for n in CP_RE.findall(text)]
    return f"CP{max(numbers)}" if numbers else "?"


def read_build(root: Path | None = None) -> Build:
    root = Path(root) if root is not None else ROOT
    stamp = root / "BUILD.json"
    if stamp.is_file():
        with contextlib.suppress(OSError, ValueError):
            b = Build.from_dict(json.loads(stamp.read_text(encoding="utf-8")))
            if b is not None:
                return b
    return Build(devlog_checkpoint(root), head_commit(root))


def compare(mine: Build, other: Build) -> str:
    """"same" | "older" | "newer" | "different" | "unknown": how ``other`` stands against this machine's build."""
    if other.checkpoint == "?" and not other.commit:
        return "unknown"
    if mine.commit and other.commit and mine.commit == other.commit:
        return "same"
    a, b = mine.number(), other.number()
    if a is not None and b is not None and a != b:
        return "older" if b < a else "newer"
    if mine.key == other.key:
        return "same"
    return "different"


#: The build this process started with (the code it actually runs, whatever the folder holds later).
RUNNING = read_build()
