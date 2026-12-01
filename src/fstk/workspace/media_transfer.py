"""Media travels with a hand-off (ADR 0010).

A hand-off moves only the small state (ADR 0002); the adopting machine used to report media as missing and copy
nothing, so handing an episode over after intake meant downloading 300–600 GiB again. Now each media file the
receiver needs can come one of two ways, checked against the sender's inventory (size + head/tail SHA-256) before
it is put in place:

* **directly**, when the sender's file sits on a volume both machines reach (``profile.volumes``; the inventory
  carries the ``{volume:<name>}`` path and the receiver expands it with its own mapping);
* **through the shared folder**: the sender copies the files into ``<shared>/transfer/<episode>-<handoff time>/``
  (when the person ticks it in the hand-off window), writes ``complete.json`` last, and the receiver copies them
  out and removes the folder once everything verified.

Captures (the downloaded TBC/JSON/EFM files) travel too, so the receiver can stack without downloading. A file
that cannot be brought is listed with the reason; nothing is guessed, and nothing in place is overwritten.
"""
from __future__ import annotations

import contextlib
import os
import shutil
from collections.abc import Callable
from pathlib import Path

from fstk.core.errors import FstkError
from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.hashing import SCOPE_HEAD_TAIL, Fingerprint
from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_now_iso

CHUNK = 8 * 1024 * 1024
TRANSFER_DIR = "transfer"
COMPLETE = "complete.json"
Progress = Callable[[int, int, str], None]          # (bytes done, bytes total, file name)


class TransferError(FstkError):
    """A media file could not be brought over."""


def capture_files(profile, episode: EpisodeId, sources: dict) -> list[tuple[str, str, Path]]:
    """(key "capture:<label>:<kind>", file name, this machine's path) of the episode's capture files."""
    folder = None
    prov = (sources or {}).get("source_provenance") or {}
    if prov.get("source_dir"):
        folder = Path(str(prov["source_dir"]))
    if folder is None or not folder.is_dir():
        try:
            folder = profile.episode_downloads(episode, sources)
        except Exception:
            return []
    out = []
    for cap in (sources or {}).get("captures") or []:
        for kind, rec in sorted((cap.get("files") or {}).items()):
            name = str(rec.get("name") or "")
            if name:
                out.append((f"capture:{cap.get('label')}:{kind}", name, folder / name))
    return out


def capture_rows(profile, episode: EpisodeId, sources: dict, pmap) -> list[dict]:
    """Inventory rows for the episode's capture files (sources.captures), on this machine."""
    return [file_row(key, path, pmap, capture=True, name=name)
            for key, name, path in capture_files(profile, episode, sources)]


def file_row(key: str, path: Path, pmap, **extra) -> dict:
    """One inventory row: present here?, size and head/tail hash, and the path as another machine can reach it
    (only a ``{volume:…}`` path is reachable from elsewhere; data and media roots are this machine's own)."""
    row = {"artifact": key, **extra, "present": path.is_file()}
    if path.is_file():
        fp = Fingerprint.of(path, scope=SCOPE_HEAD_TAIL)
        row.update(bytes=fp.size_bytes, sha256=fp.sha256, scope=fp.scope)
        reach = pmap.encode_path(str(path)) if pmap is not None else None
        if reach and reach.startswith("{volume:"):
            row["reachable"] = reach
    return row


def transfer_folder(shared_root: Path, episode: EpisodeId, handoff_utc: str) -> Path:
    stamp = "".join(ch for ch in handoff_utc if ch.isdigit())[:14]
    return Path(shared_root) / TRANSFER_DIR / f"{episode.slug}-{stamp}"


def _copy(src: Path, dst: Path, *, progress: Progress | None, done: int, total: int, cancel=None) -> int:
    """Copy ``src`` to ``dst`` through ``dst.partial`` (never over an existing file). Returns bytes copied."""
    if dst.exists():
        raise TransferError(f"{dst} already exists; it is never overwritten")
    dst.parent.mkdir(parents=True, exist_ok=True)
    part = dst.with_name(dst.name + ".partial")
    n = 0
    try:
        with src.open("rb") as a, part.open("wb") as b:
            while block := a.read(CHUNK):
                if cancel is not None and cancel.is_set():
                    raise TransferError("stopped by the person; the unfinished copy was removed")
                b.write(block)
                n += len(block)
                if progress:
                    progress(done + n, total, src.name)
        os.replace(part, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink()
        raise
    return n


def verify(path: Path, row: dict) -> str:
    """"" when ``path`` matches the inventory row (size and head/tail hash), else why not."""
    if not path.is_file():
        return "missing"
    fp = Fingerprint.of(path, scope=row.get("scope", SCOPE_HEAD_TAIL))
    if fp.size_bytes != row.get("bytes"):
        return f"size {fp.size_bytes} differs from the sender's {row.get('bytes')}"
    if fp.sha256 != row.get("sha256"):
        return "content differs from the sender's (head/tail hash)"
    return ""


# ------------------------------------------------------------------------ sender
def stage(rows: list[dict], sources: dict[str, Path], folder: Path, *, progress: Progress | None = None,
          cancel=None, receiver_volumes: set[str] | None = None) -> dict:
    """Copy every present file (``sources``: artifact key → this machine's path) into the transfer ``folder``,
    then write ``complete.json`` listing them. Returns the completion record.

    ``receiver_volumes``: the shared volumes the receiving machine declares; a file on one of them is brought
    directly, so copying it into the share would only cost room (None: not known, everything is copied)."""
    folder.mkdir(parents=True, exist_ok=True)

    def direct(r: dict) -> bool:
        reach = str(r.get("reachable") or "")
        return bool(receiver_volumes) and reach.startswith("{volume:") and \
            reach[len("{volume:"):].split("}", 1)[0] in receiver_volumes

    wanted = [r for r in rows if r.get("present") and r["artifact"] in sources and not direct(r)]
    total = sum(int(r.get("bytes") or 0) for r in wanted)
    need = total - sum(int(r.get("bytes") or 0) for r in wanted if (folder / staged_name(r)).is_file())
    free = shutil.disk_usage(folder).free
    if need > free:
        raise TransferError(f"the shared folder has {free / 2**30:.1f} GiB free; the media need {need / 2**30:.1f} GiB")
    done = 0
    files = {}
    for r in wanted:
        dst = folder / staged_name(r)
        if dst.is_file() and not verify(dst, r):
            done += int(r.get("bytes") or 0)              # copied by an earlier, interrupted staging
        else:
            if dst.exists():
                dst.unlink()
            done += _copy(sources[r["artifact"]], dst, progress=progress, done=done, total=total, cancel=cancel)
            why = verify(dst, r)
            if why:
                raise TransferError(f"{dst.name}: {why} after copying")
        files[r["artifact"]] = staged_name(r)
    doc = {"schema": "fstk-media-transfer-v1", "utc": utc_now_iso(), "files": files, "bytes": total}
    atomic_write_json(folder / COMPLETE, doc)
    return doc


def staged_name(row: dict) -> str:
    """The file's name in the transfer folder: the artifact key made safe, then its own name."""
    key = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in row["artifact"])
    own = row.get("name") or Path(str(row.get("local_path") or row["artifact"])).name
    return f"{key}__{own}"


# ------------------------------------------------------------------------ receiver
def bring(rows: list[dict], *, transfer: Path | None, decode: Callable[[str], str | None],
          progress: Progress | None = None, cancel=None) -> list[dict]:
    """Bring each row whose ``status`` is missing to its ``local_path``: from the transfer folder when it is
    complete, else directly from a reachable volume path. Every copy is verified against the row; a file that
    does not verify is removed again. Returns the rows with ``status`` and ``how`` updated."""
    staged = {}
    if transfer is not None and (transfer / COMPLETE).is_file():
        with contextlib.suppress(Exception):
            staged = dict(read_json(transfer / COMPLETE).get("files") or {})
    def wanted(r: dict) -> bool:
        return r.get("status") == "missing" and bool(r.get("sender_had_it"))

    total = sum(int(r.get("bytes") or 0) for r in rows if wanted(r))
    done = 0
    out = []
    for r in rows:
        r = dict(r)
        out.append(r)
        if not wanted(r):
            continue
        if not r.get("local_path"):
            r["how"] = r.get("how") or "this machine has no folder for it (set the downloads folder in Settings)"
            continue
        dst = Path(r["local_path"])
        src, how = None, ""
        if r["artifact"] in staged and (transfer / staged[r["artifact"]]).is_file():
            src, how = transfer / staged[r["artifact"]], "through the shared folder"
        elif r.get("reachable"):
            p = decode(r["reachable"])
            if p and Path(p).is_file():
                src, how = Path(p), f"directly from {p}"
        if src is None:
            r["how"] = ("not in the shared folder yet (the sender is still copying it, or did not send it)"
                        if transfer is not None and not staged else "no copy this machine can reach")
            continue
        try:
            done += _copy(src, dst, progress=progress, done=done, total=total, cancel=cancel)
        except TransferError as exc:
            r["how"] = str(exc)
            if cancel is not None and cancel.is_set():
                break
            continue
        why = verify(dst, r)
        if why:
            with contextlib.suppress(OSError):
                dst.unlink()
            r["how"] = f"copied but {why}; removed again"
        else:
            r["status"], r["how"] = "present", how
    out += [dict(x) for x in rows[len(out):]]
    return out


def finish_transfer(transfer: Path | None, rows: list[dict]) -> bool:
    """Remove the transfer folder once every file it carried is in place here. True when removed."""
    if transfer is None or not (transfer / COMPLETE).is_file():
        return False
    try:
        staged = dict(read_json(transfer / COMPLETE).get("files") or {})
    except Exception:
        return False
    by_key = {r["artifact"]: r for r in rows}
    if all(by_key.get(k, {}).get("status") == "present" for k in staged):
        shutil.rmtree(transfer, ignore_errors=True)
        return True
    return False
