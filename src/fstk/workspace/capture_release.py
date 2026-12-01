"""Deleting an episode's captures once the stack is done (owner, 2026-12-01).

The captures (the downloaded TBC/JSON/EFM files, 300–600 GiB) are read only by intake (inventory, stack reference,
EFM decode) and by the stack render. Once the lossless stack master is rendered and the EFM audio is chosen, nothing
in the delivery reads them again, and they can be downloaded again from the Archive. Deleting them then makes room
for the next episode's download while this one is still in video and encode.

The person decides (a one-click "Delete / Don't delete yet" prompt when the stack render passes, or Episode › Delete
the captures…). Only episodes whose captures came from the Archive are offered: a folder of captures the person
brought themselves could not be fetched again. Only the files the inventory names are deleted (plus their
``.partial`` leftovers), never anything else in the folder; the folder goes only when that leaves it empty.

The deletion is recorded in the manifest (``sources.captures_released``) so a hand-off and the episode view know
the captures were let go on purpose, not lost. Everything that asks "are the captures still needed?" uses
:func:`captures_needed`, so the prompt and the hand-off agree.
"""
from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_now_iso

#: The stages that read the capture files. A run of one of them must not lose its captures under it.
CAPTURE_STAGES = frozenset({"archive-download", "capture-inventory", "stack-reference", "efm-decode", "stack-render"})
DECISION_FILE = "captures-release.json"         # in the episode's state folder: "don't delete yet", machine-local


def captures_needed(manifest, *, master_present: bool) -> str | None:
    """Why the episode still needs its captures (None: the work left does not read them).

    ``master_present``: the stack master the manifest names is on this machine's disk."""
    if not manifest.artifact("stack_master") or not manifest.is_set("stack.frames"):
        return "the stack master is not rendered yet"
    if not master_present:
        return "the stack master is not on this machine"
    from fstk.workflow.plans import expects_efm

    if expects_efm(manifest) and not manifest.is_set("audio.capture"):
        return "the EFM audio is not decoded and chosen yet"
    return None


@dataclass
class ReleasePlan:
    episode: EpisodeId
    folder: Path | None = None
    files: list[Path] = field(default_factory=list)
    bytes: int = 0
    why_not: str = ""                          # "" when it can be offered
    notes: list[str] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.why_not and bool(self.files)

    @property
    def gib(self) -> float:
        return self.bytes / 2**30


def master_present(profile, episode: EpisodeId, manifest) -> bool:
    spec = manifest.artifact("stack_master")
    if not spec:
        return False
    try:
        path = Path(spec["path"]) if "path" in spec else profile.root(spec["root"], episode) / spec["name"]
    except Exception:
        return False
    return path.is_file()


def capture_names(manifest) -> list[str]:
    """The file names of the episode's inventoried captures (TBC, JSON, EFM…)."""
    names = []
    for cap in manifest.doc.get("sources", {}).get("captures") or []:
        for rec in (cap.get("files") or {}).values():
            name = str((rec or {}).get("name") or "")
            if name and Path(name).name == name and name not in names:
                names.append(name)
    return names


def plan_release(profile, episode: EpisodeId, manifest, *, busy_stages: set[str] | None = None,
                 intake_queued: bool = False) -> ReleasePlan:
    """What deleting the captures now would remove, or why it is not offered.

    ``busy_stages``: stages of this episode running right now; ``intake_queued``: an intake of this episode is
    waiting in the queue (it would download them all again)."""
    plan = ReleasePlan(episode)
    sources = manifest.doc.get("sources") or {}
    if not sources.get("archive_item"):
        plan.why_not = ("these captures did not come from the Archive, so they could not be downloaded again; "
                        "remove them yourself if you are sure")
        return plan
    why = captures_needed(manifest, master_present=master_present(profile, episode, manifest))
    if why:
        plan.why_not = f"they are still needed: {why}"
        return plan
    running = sorted((busy_stages or set()) & CAPTURE_STAGES)
    if running:
        plan.why_not = f"{', '.join(running)} is reading them right now"
        return plan
    if intake_queued:
        plan.why_not = "an intake of this episode is waiting in the queue, and it reads them"
        return plan
    try:
        folder = profile.episode_downloads(episode, sources)
    except Exception as exc:
        plan.why_not = f"this machine has no folder for them ({exc})"
        return plan
    plan.folder = Path(folder)
    for name in capture_names(manifest):
        for p in (plan.folder / name, plan.folder / (name + ".partial")):
            if p.is_file() and not p.is_symlink():
                plan.files.append(p)
                plan.bytes += p.stat().st_size
    if not plan.files:
        plan.why_not = "there are no captures of this episode on this machine"
        return plan
    failures = manifest.get("audio.efm_decode_failures") or []
    if failures:
        plan.notes.append(f"{len(failures)} capture(s) failed EFM decoding; once the captures are deleted, decoding "
                          "them again means downloading them again")
    return plan


@dataclass
class Released:
    files: list[Path]
    bytes: int
    left: list[tuple[Path, str]]               # (file, why it could not go)
    folder_removed: bool


def release(plan: ReleasePlan) -> Released:
    """Delete the plan's files. Carries on past a file that cannot go (held open elsewhere) and lists it."""
    gone, size, left = [], 0, []
    for p in plan.files:
        try:
            n = p.stat().st_size
            try:
                p.unlink()
            except PermissionError:                    # a read-only file: clear the flag and try once more
                import stat

                os.chmod(p, stat.S_IWRITE)
                p.unlink()
            gone.append(p)
            size += n
        except FileNotFoundError:
            continue
        except OSError as exc:
            left.append((p, f"{exc.__class__.__name__}: {exc}"))
    removed = False
    if plan.folder is not None and plan.folder.is_dir():
        with contextlib.suppress(OSError):
            if not any(plan.folder.iterdir()):
                plan.folder.rmdir()
                removed = True
    return Released(gone, size, left, removed)


def record(store, episode: EpisodeId, done: Released, *, actor: str) -> None:
    """``sources.captures_released`` in the manifest: when, by whom, which files and how much."""
    with store.transaction(by=actor, reason=f"captures deleted after the stack ({done.bytes / 2**30:,.1f} GiB); "
                                            "they can be downloaded again from the Archive") as w:
        src = dict(w.doc.get("sources") or {})
        src["captures_released"] = {"utc": utc_now_iso(), "by": actor, "bytes": done.bytes,
                                    "files": sorted(p.name for p in done.files),
                                    "left": sorted(p.name for p, _ in done.left),
                                    "complete": not done.left}
        w.set_sources(src)


def released_info(manifest) -> dict | None:
    """The record of a deletion, if the captures were let go on purpose."""
    rec = (manifest.doc.get("sources") or {}).get("captures_released")
    return dict(rec) if isinstance(rec, dict) else None


# --------------------------------------------------------------- "Don't delete yet" (asked once per episode)
def decision(state_dir: Path) -> dict | None:
    path = Path(state_dir) / DECISION_FILE
    with contextlib.suppress(Exception):
        return read_json(path) if path.is_file() else None
    return None


def defer(state_dir: Path, *, actor: str) -> None:
    atomic_write_json(Path(state_dir) / DECISION_FILE, {"schema": "fstk-captures-release-v1", "decision": "later",
                                                        "by": actor, "utc": utc_now_iso()})
