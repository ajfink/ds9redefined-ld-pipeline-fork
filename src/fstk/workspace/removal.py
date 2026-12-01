"""Removing an episode from this machine: the project record, its working files, and (optionally) the download.

Parts, chosen independently (owner, 2026-11-25):

* ``entry``     remove the episode from the app's list only; the project and every file are kept, and adding the
                episode again brings it back;
* ``project``   delete the project (manifest, jobs, approvals, logs); the entry goes with it;
* ``files``     delete the episode's working media (master, audio, scripts, encodes, finished video);
* ``captures``  delete the episode's capture folder: the one fstk downloaded into the profile's downloads folder,
                or (owner, 2026-11-25) a folder you chose for this episode ("From local folder…"). A chosen folder
                is not inside any folder fstk manages, so it gets its own safety checks (``unsafe_chosen_folder``)
                and the dialog asks for an extra confirmation. The DVD is never deleted.

The older scopes still work: ``project`` → {project}, ``files`` → {project, files}, ``all`` → every part.

Every path is checked to sit inside the folder it is supposed to belong to before anything is removed.
"""
from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass, field
from pathlib import Path

from fstk.core.errors import FstkError
from fstk.core.identity import EpisodeId

SCOPES = ("project", "files", "all")
PARTS = ("entry", "project", "files", "captures")
_SCOPE_PARTS = {"project": {"project"}, "files": {"project", "files"}, "all": set(PARTS)}


def parts_of(scope: str | set[str] | frozenset[str]) -> frozenset[str]:
    """A scope name (older callers) or a set of parts → the parts. The project's deletion takes its entry along."""
    if isinstance(scope, str):
        if scope not in _SCOPE_PARTS:
            raise FstkError(f"unknown removal scope {scope!r}")
        parts = set(_SCOPE_PARTS[scope])
    else:
        parts = set(scope)
        unknown = parts - set(PARTS)
        if unknown:
            raise FstkError(f"unknown removal part(s) {sorted(unknown)}")
    if "project" in parts:
        parts.add("entry")
    return frozenset(parts)


@dataclass
class Item:
    label: str
    path: Path
    bytes: int = 0
    exists: bool = True
    chosen: bool = False                         # a capture folder the person chose, not one fstk downloaded


@dataclass
class RemovalPlan:
    episode: EpisodeId
    project: list[Item] = field(default_factory=list)
    files: list[Item] = field(default_factory=list)
    captures: list[Item] = field(default_factory=list)
    captures_note: str = ""                      # why the captures are not offered, or what to know about them
    download_parents: list[Path] = field(default_factory=list)   # where fstk may have downloaded captures to

    def items(self, scope: str | set[str] | frozenset[str]) -> list[Item]:
        parts = parts_of(scope)
        return ([*self.project] if "project" in parts else []) + ([*self.files] if "files" in parts else []) \
            + ([*self.captures] if "captures" in parts else [])

    def total_bytes(self, scope: str | set[str] | frozenset[str]) -> int:
        return sum(i.bytes for i in self.items(scope))


def dir_bytes(path: Path) -> int:
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append(Path(e.path))
                        else:
                            total += e.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _inside(path: Path, base: Path) -> bool:
    try:
        p, b = path.resolve(strict=False), base.resolve(strict=False)
    except OSError:
        return False
    return p != b and b in p.parents


def _item(label: str, path: Path, *, chosen: bool = False) -> Item:
    ok = path.exists()
    return Item(label, path, dir_bytes(path) if ok and path.is_dir() else (path.stat().st_size if ok else 0), ok,
                chosen)


def unsafe_chosen_folder(profile, path: Path) -> str:
    """Why a folder the person chose may not be deleted ('' if it may). It must be a real folder (not a link or a
    file), must not be a drive root or the home folder, and must not be, or contain, any folder fstk keeps its
    own data in (the data, media, artifact, downloads, DVD and shared roots)."""
    if path.is_symlink():
        return "it is a link, not a folder"
    if path.exists() and not path.is_dir():
        return "it is a file, not a folder"
    try:
        p = path.resolve(strict=False)
    except OSError:
        return "its location cannot be resolved"
    if len(p.parts) < 2 or p == Path(p.anchor):
        return "it is the top of a drive or share"
    try:
        if p == Path.home().resolve() or p in Path.home().resolve().parents:
            return "it is your home folder or contains it"
    except (OSError, RuntimeError):
        pass
    keep = [profile.data_root, profile.media_root, *[Path(v) for v in profile.roots.values() if v],
            *[Path(v) for v in profile.sources.values() if isinstance(v, str) and v]]
    shared = getattr(profile, "shared_root", None)
    if shared:
        keep.append(Path(shared))
    for k in keep:
        try:
            kr = k.resolve(strict=False)
        except OSError:
            continue
        if p == kr or p in kr.parents:
            return f"it is, or contains, a folder fstk uses ({k})"
    return ""


def plan_removal(profile, episode: EpisodeId, manifest=None) -> RemovalPlan:
    from fstk.config.profile import MEDIA_ROOTS

    plan = RemovalPlan(episode)
    plan.project.append(_item("Project (manifest, jobs, approvals, logs)", profile.episode_state_dir(episode)))
    seen: set[Path] = set()
    media_dir = profile.episode_media_dir(episode)
    candidates = [("Working files", media_dir)]
    for name in MEDIA_ROOTS:
        if profile.roots.get(name):
            candidates.append((f"Working files ({name})", profile.root(name, episode)))
    for label, path in candidates:
        key = path.resolve(strict=False)
        if key in seen:
            continue
        seen.add(key)
        plan.files.append(_item(label, path))
    # captures
    sources = (manifest.doc.get("sources") if manifest is not None else None) or {}
    if sources.get("downloads_override"):
        mine = Path(str(sources["downloads_override"]))
        why = unsafe_chosen_folder(profile, mine)
        if why:
            plan.captures_note = f"The captures come from a folder you chose ({mine}); fstk will not delete it: {why}."
        elif not mine.exists():
            plan.captures_note = f"The folder you chose for the captures ({mine}) was not found."
        else:
            plan.captures_note = (f"fstk did NOT download these: {mine} is a folder you chose. Ticking this deletes the "
                                  "whole folder and everything in it, including any other files you keep there, and "
                                  "it cannot be undone.")
            plan.captures.append(_item("LaserDisc captures (your folder)", mine, chosen=True))
    else:
        try:
            folder = profile.episode_downloads(episode, sources)
            plan.download_parents = [folder.parent]
        except FstkError:
            plan.captures_note = "No downloads folder is set in the profile, so there is nothing fstk downloaded."
        else:
            if folder.is_dir():
                plan.captures.append(_item("Downloaded episode (captures)", folder))
            else:
                plan.captures_note = "No downloaded copy of this episode was found."
    return plan


def running_jobs(profile, episode: EpisodeId) -> list[str]:
    """Jobs of this episode whose lock is held by a live process (or by one we cannot tell about)."""
    from fstk.core.fsio import describe_process, read_lock

    out: list[str] = []
    plans = profile.episode_state_dir(episode) / "plans"
    if not plans.is_dir():
        return out
    for lock in sorted(plans.glob("*/.job.lock")):
        info = read_lock(lock)
        if info is None or info.local_process_alive is False:      # no lock, or its owner is gone: not running
            continue
        who = f"pid {info.pid}" if info.pid else "an unknown process"
        if info.pid and info.local_process_alive:
            what = describe_process(info.pid)
            who += f": {what}" if what else ""
        where = "" if info.local_process_alive else f" on {info.host or 'another machine'}"
        out.append(f"{lock.parent.name} ({who}{where})")
    return out


def _delete(path: Path) -> list[tuple[Path, OSError]]:
    """Delete ``path`` (a folder tree, file or link), carrying on past anything that cannot go. Returns the
    (path, error) of each thing left behind, so one file held open elsewhere does not stop the rest."""
    import stat

    failed: list[tuple[Path, OSError]] = []

    def unlink(p: Path) -> None:
        try:
            p.unlink()
        except PermissionError:
            try:                                       # a read-only file: clear the flag and try once more
                os.chmod(p, stat.S_IWRITE)
                p.unlink()
            except OSError as exc:
                failed.append((p, exc))
        except FileNotFoundError:
            pass
        except OSError as exc:
            failed.append((p, exc))

    if path.is_symlink() or not path.is_dir():
        if path.exists() or path.is_symlink():
            unlink(path)
        return failed
    for cur, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            unlink(Path(cur) / name)
        for name in dirs:
            d = Path(cur) / name
            if d.is_symlink():
                unlink(d)
            else:
                with contextlib.suppress(OSError):      # not empty: its own leftovers are already listed
                    d.rmdir()
    with contextlib.suppress(OSError):
        path.rmdir()
    return failed


def holders(path: Path) -> list[str]:
    """Best effort: programs on THIS computer that have ``path`` open. A file on a network share can also be held by
    a program on the computer that owns the share, which this cannot see."""
    try:
        import psutil
    except ImportError:
        return []
    target = os.path.normcase(os.path.abspath(str(path)))
    found: list[str] = []
    for proc in psutil.process_iter(["pid", "name"]):
        try:
            if any(os.path.normcase(os.path.abspath(f.path)) == target for f in proc.open_files()):
                me = " — FromStunToKill itself" if proc.info["pid"] == os.getpid() else ""
                found.append(f"{proc.info['name']} (pid {proc.info['pid']}{me})")
        except (psutil.Error, OSError):
            continue
    return found


RETRY_WAITS = (0.5, 1.0, 2.0, 3.0)                     # seconds: Windows lets go of a closed file a moment later


def _retry(failed: list[tuple[Path, OSError]], root: Path, waits=RETRY_WAITS) -> list[tuple[Path, OSError]]:
    """Try what was left behind again a few times. A file a player has just closed, or that Defender or the search
    indexer is still reading (a newly written video), stays locked for a moment; one refusal is not final. Folders
    under ``root`` (and ``root`` itself) that the retries leave empty go too; nothing above ``root`` is touched."""
    import time

    tried = [p for p, _exc in failed]
    for wait in waits:
        if not failed:
            break
        time.sleep(wait)
        again: list[tuple[Path, OSError]] = []
        for path, _exc in failed:
            again += _delete(path)
        failed = again
    for path in tried:
        for parent in path.parents:
            if parent.resolve(strict=False) != root.resolve(strict=False) and not _inside(parent, root):
                break
            try:
                parent.rmdir()
            except OSError:
                break
    return failed


def _left_behind(failed: list[tuple[Path, OSError]]) -> str:
    shown = []
    for path, exc in failed[:5]:
        who = holders(path)
        shown.append(f"{path} ({exc.strerror or exc}" + (f"; open in {', '.join(who)}" if who else "") + ")")
    more = f" and {len(failed) - 5} more" if len(failed) > 5 else ""
    return "; ".join(shown) + more


def remove_episode(profile, episode: EpisodeId, scope, manifest=None, *, actor: str = "ui",
                   handed_over: bool = False) -> list[str]:
    """Do the removal of ``scope`` (a set of ``PARTS``, or an older scope name). Returns what was removed. Raises
    FstkError (before deleting anything) if a path fails its safety check. The project record goes last so a
    half-finished removal can be retried. ``handed_over``: the sender's copy of a hand-off the target confirmed
    (``Services.finish_handoff``), the one removal allowed while the episode is handed off."""
    from fstk.workspace.shared import frozen_reason

    parts = parts_of(scope)
    if not parts:
        raise FstkError("nothing was chosen to remove")
    plan = plan_removal(profile, episode, manifest)
    reason = None if handed_over else frozen_reason(profile, episode)
    if reason:
        raise FstkError(reason)
    busy = running_jobs(profile, episode)
    if busy:
        raise FstkError(f"{episode} is being worked on: {'; '.join(busy)}. Wait for it to finish, or stop it, "
                        "before removing the episode. Nothing was deleted.")
    allowed: list[tuple[Item, Path]] = []
    for item in plan.items(parts):
        if item in plan.project:
            base = profile.data_root
        elif item in plan.files:
            base = Path(profile.roots.get(_root_name(profile, episode, item.path), "") or profile.media_root)
        elif item.chosen:
            why = unsafe_chosen_folder(profile, item.path)
            if why:
                raise FstkError(f"refusing to delete {item.path}: {why}")
            allowed.append((item, item.path))
            continue
        else:
            roots = [Path(profile.sources["downloads_root"])] if profile.sources.get("downloads_root") else []
            base = next((r for r in [*roots, *plan.download_parents] if _inside(item.path, r)), roots[0] if roots else item.path)
        if not _inside(item.path, base):
            raise FstkError(f"refusing to delete {item.path}: it is not inside {base}")
        allowed.append((item, base))
    removed: list[str] = []
    ordered = [a for a in allowed if a[0] not in plan.project] + [a for a in allowed if a[0] in plan.project]
    failed: list[tuple[Path, OSError]] = []
    for item, _base in ordered:
        if item.exists:
            if item in plan.project and failed:
                break                                  # keep the project so the removal can be retried
            left = _retry(_delete(item.path), item.path)
            failed += left
            removed.append(str(item.path) + (f" ({len(left)} file(s) left)" if left else ""))
    if failed:
        raise FstkError(
            f"Removed what could be removed from {episode}, but {len(failed)} file(s) could not be deleted, usually "
            f"because another program has them open: {_left_behind(failed)}.\n\nClose whatever is using them (if the files are "
            "on another computer's share, that computer too: a media player, a capture or decode tool, a preview "
            "pane, or a backup), then use Remove again. The project was kept so you can retry.")
    if "entry" in parts and "project" not in parts and profile.episode_state_dir(episode).is_dir():
        from fstk.workspace.episodes import hide

        hide(profile, episode, actor=actor)
        removed.append("the episode's entry in the app (its project is kept)")
    return removed


def _root_name(profile, episode: EpisodeId, path: Path) -> str:
    from fstk.config.profile import MEDIA_ROOTS

    for name in MEDIA_ROOTS:
        if profile.roots.get(name) and profile.root(name, episode).resolve(strict=False) == path.resolve(strict=False):
            return name
    return ""
