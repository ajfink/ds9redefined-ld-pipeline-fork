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

Captures (the downloaded TBC/JSON/EFM files) travel too, so the receiver can stack without downloading. Once the
episode is stacked (the lossless master rendered and the EFM audio chosen), nothing left to do reads them, so they
are listed as not needed and neither sent nor brought: moving a stacked episode costs the master and the working
files, not 300–600 GiB of captures.

The final encode must come from a lossless source, so the files it is made from (the stack master and the lossless
intermediate, :data:`FULL_CHECK`) are checked on every byte, not by size and head/tail hash only: the sender hashes
each one as it reads it into the shared folder, the receiver hashes what it reads and then its own copy, and all
must agree. A file brought directly from a shared disk has no sender hash; there the receiver's copy must match
every byte it read.

A file that cannot be brought is listed with the reason; nothing is guessed, and nothing in place is overwritten.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

from fstk.core.errors import FstkError
from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.hashing import SCOPE_HEAD_TAIL, Fingerprint
from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_now_iso, utc_stamp

CHUNK = 8 * 1024 * 1024
TRANSFER_DIR = "transfer"
COMPLETE = "complete.json"
Progress = Callable[[int, int, str], None]          # (bytes done, bytes total, file name)
#: The files the final encode is made from: checked on every byte when they move between machines.
FULL_CHECK = frozenset({"stack_master", "lossless_intermediate"})
VERIFY_FULL = "every-byte"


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
    if not out and folder.is_dir():
        # not inventoried yet: the download is under way or stopped part-way. What is on disk goes with the
        # hand-off, part-downloaded files included, so the receiving machine carries the download on from there
        # instead of fetching it all again (owner 2026-12-11). The Archive download resumes a shorter file with a
        # Range request and checks every file's MD5 at the end.
        for path in sorted(folder.iterdir()):
            if path.is_file() and not path.name.startswith(".") and is_capture_file(path.name):
                out.append((f"capture:download:{path.name}", path.name, path))
    return out


#: the files of a capture set as the Archive or ld-decode name them (TBC, its JSON, EFM, analogue sound, RF)
CAPTURE_SUFFIXES = (".tbc", ".json", ".efm", ".7z", ".pcm", ".wav", ".flac", ".lds", ".ldf", ".s16", ".raw")


def is_capture_file(name: str) -> bool:
    low = name.casefold()
    return low != "download-manifest.csv" and low.endswith(CAPTURE_SUFFIXES)


def capture_rows(profile, episode: EpisodeId, sources: dict, pmap, *, needed: bool = True) -> list[dict]:
    """Inventory rows for the episode's capture files (sources.captures), on this machine.

    ``needed=False`` (the episode is stacked): listed for the record, with their size, but not hashed, sent or
    brought."""
    if needed:
        return [file_row(key, path, pmap, capture=True, name=name)
                for key, name, path in capture_files(profile, episode, sources)]
    rows = []
    for key, name, path in capture_files(profile, episode, sources):
        row = {"artifact": key, "capture": True, "name": name, "present": path.is_file(), "needed": False}
        if row["present"]:
            row["bytes"] = path.stat().st_size
        rows.append(row)
    return rows


def file_row(key: str, path: Path, pmap, /, **extra) -> dict:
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


BROUGHT_DIR = "brought"


def own_name(recorded_path: str) -> str:
    """The file name of a path recorded on any machine (``C:\\Swap Folder\\x.mkv`` → ``x.mkv`` on the Mac too)."""
    return re.split(r"[\\/]", str(recorded_path).rstrip("\\/"))[-1]


def transfer_folder(shared_root: Path, episode: EpisodeId, handoff_utc: str) -> Path:
    stamp = "".join(ch for ch in handoff_utc if ch.isdigit())[:14]
    return Path(shared_root) / TRANSFER_DIR / f"{episode.slug}-{stamp}"


def every_byte(row: dict) -> bool:
    return row.get("verify") == VERIFY_FULL


def full_hash(path: Path, *, cancel=None) -> str:
    """SHA-256 of the whole file (stoppable)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while block := fh.read(CHUNK):
            if cancel is not None and cancel.is_set():
                raise TransferError("stopped by the person")
            digest.update(block)
    return digest.hexdigest()


def _copy(src: Path, dst: Path, *, progress: Progress | None, done: int, total: int, cancel=None,
          digest=None) -> int:
    """Copy ``src`` to ``dst`` through ``dst.partial`` (never over an existing file). Returns bytes copied.
    ``digest`` (a hashlib object) is fed every byte read, so a whole-file hash costs no second read."""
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
                if digest is not None:
                    digest.update(block)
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


def _fetch(remote, key: str, dst: Path, *, progress: Progress | None, done: int, total: int, cancel=None,
           digest=None, expected: int | None = None) -> int:
    """Download ``key`` from the sending app to ``dst`` through ``dst.partial``, which is kept when the download
    stops so the next attempt resumes it. Returns the file's size."""
    if dst.exists():
        raise TransferError(f"{dst} already exists; it is never overwritten")
    part = dst.with_name(dst.name + ".partial")
    seen = {"n": 0}

    def on_block(block: bytes) -> None:
        if digest is not None:
            digest.update(block)
        seen["n"] += len(block)
        if progress:
            progress(done + seen["n"], total, dst.name)

    remote.fetch(key, part, on_block=on_block, cancel=cancel)
    if expected is not None and part.stat().st_size != expected:     # never a short file under the final name
        raise TransferError(f"{key}: {part.stat().st_size} of {expected} bytes arrived; the part is kept and "
                            "resumed next time")
    os.replace(part, dst)
    return seen["n"]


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

    wanted = [r for r in rows if r.get("present") and r.get("needed", True) and r["artifact"] in sources
              and not direct(r)]
    total = sum(int(r.get("bytes") or 0) for r in wanted)
    need = total - sum(int(r.get("bytes") or 0) for r in wanted if (folder / staged_name(r)).is_file())
    free = shutil.disk_usage(folder).free
    if need > free:
        raise TransferError(f"the shared folder has {free / 2**30:.1f} GiB free; the media need {need / 2**30:.1f} GiB")
    done = 0
    files, hashes = {}, {}
    for r in wanted:
        src, dst = sources[r["artifact"]], folder / staged_name(r)
        if dst.is_file() and not verify(dst, r):
            if every_byte(r):                              # its whole-file hash comes from the source itself
                if progress:
                    progress(done, total, f"{src.name} (checking every byte)")
                hashes[r["artifact"]] = full_hash(src, cancel=cancel)
            done += int(r.get("bytes") or 0)              # copied by an earlier, interrupted staging
        else:
            if dst.exists():
                dst.unlink()
            digest = hashlib.sha256() if every_byte(r) else None
            done += _copy(src, dst, progress=progress, done=done, total=total, cancel=cancel, digest=digest)
            why = verify(dst, r)
            if why:
                raise TransferError(f"{dst.name}: {why} after copying")
            if digest is not None:
                hashes[r["artifact"]] = digest.hexdigest()
        files[r["artifact"]] = staged_name(r)
    doc = {"schema": "fstk-media-transfer-v1", "utc": utc_now_iso(), "files": files, "bytes": total,
           "sha256_full": hashes}
    atomic_write_json(folder / COMPLETE, doc)
    return doc


def staged_name(row: dict) -> str:
    """The file's name in the transfer folder: the artifact key made safe, then its own name."""
    key = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in row["artifact"])
    own = row.get("name") or Path(str(row.get("local_path") or row["artifact"])).name
    return f"{key}__{own}"


# ------------------------------------------------------------------------ receiver
class _Feed:
    """One ``update`` for several hash objects (None ones skipped)."""

    def __init__(self, *digests):
        self.digests = [d for d in digests if d is not None]

    def update(self, block: bytes) -> None:
        for d in self.digests:
            d.update(block)


def bring(rows: list[dict], *, transfer: Path | None, decode: Callable[[str], str | None],
          progress: Progress | None = None, cancel=None, remote=None,
          archive_md5: dict[str, str] | None = None) -> list[dict]:
    """Bring each row whose ``status`` is missing to its ``local_path``: from the transfer folder when it is
    complete, else directly from a reachable volume path, else from the sending app over the network (``remote``,
    a ``direct.Remote``). Every copy is verified against the row; a file that does not verify is removed again.
    ``archive_md5`` (artifact key → the Archive's MD5, for capture files): every byte is also hashed with MD5 as it
    arrives, a copy that differs is removed, and one that matches is remembered as checked
    (``workspace.verified``), so later steps need not read 75 GB again (2026-12-03).
    Returns the rows with ``status`` and ``how`` updated."""
    archive_md5 = {k: v.lower() for k, v in (archive_md5 or {}).items() if v}
    staged, sender_full = {}, {}
    if transfer is not None and (transfer / COMPLETE).is_file():
        with contextlib.suppress(Exception):
            doc = read_json(transfer / COMPLETE)
            staged = dict(doc.get("files") or {})
            sender_full = dict(doc.get("sha256_full") or {})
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
        aside = ""
        if dst.exists():                                   # an earlier bring finished it but was not recorded
            try:
                aside = _already_here(dst, r, sender_full.get(r["artifact"]), remote, cancel=cancel)
            except (TransferError, FstkError) as exc:
                r["how"] = str(exc)
                if cancel is not None and cancel.is_set():
                    break
                continue
            if not aside:
                r["status"], r["how"] = "present", "already here (checked against the sender's)"
                continue
        src, how = None, ""
        if r["artifact"] in staged and (transfer / staged[r["artifact"]]).is_file():
            src, how = transfer / staged[r["artifact"]], "through the shared folder"
        elif r.get("reachable"):
            p = decode(r["reachable"])
            if p and Path(p).is_file():
                src, how = Path(p), f"directly from {p}"
        if src is None and remote is None:
            r["how"] = ("not in the shared folder yet (the sender is still copying it, or did not send it)"
                        if transfer is not None and not staged else "no copy this machine can reach")
            continue
        digest = hashlib.sha256() if every_byte(r) else None
        want_md5 = archive_md5.get(r["artifact"])
        md5 = hashlib.md5() if want_md5 else None
        feed = _Feed(digest, md5) if (digest is not None or md5 is not None) else None
        copied = False
        try:
            if src is not None:
                done += _copy(src, dst, progress=progress, done=done, total=total, cancel=cancel, digest=feed)
            else:
                how = f"directly from {remote.device} over the network"
                done += _fetch(remote, r["artifact"], dst, progress=progress, done=done, total=total, cancel=cancel,
                               digest=feed, expected=int(r["bytes"]) if r.get("bytes") else None)
            copied = True
            why = verify(dst, r)
            if not why and md5 is not None and md5.hexdigest() != want_md5:
                why = "what arrived differs from the Archive's MD5"
            if not why and digest is not None:
                if progress:
                    progress(done, total, f"{dst.name} (checking every byte)")
                sender_sha = sender_full.get(r["artifact"]) if src is not None else remote.sha256(r["artifact"])
                why = _every_byte_why(dst, digest.hexdigest(), sender_sha, cancel=cancel)
        except (TransferError, FstkError) as exc:
            if copied:                                     # stopped while checking: never left half-trusted
                with contextlib.suppress(OSError):
                    dst.unlink()
            r["how"] = str(exc)
            if cancel is not None and cancel.is_set():
                break
            continue
        if why:
            with contextlib.suppress(OSError):
                dst.unlink()
            r["how"] = f"copied but {why}; removed again"
        else:
            checked = " (every byte checked)" if digest is not None else ""
            if md5 is not None:
                from .verified import record_verified

                with contextlib.suppress(OSError):
                    record_verified(dst, want_md5, "while it was brought over")
                checked = " (every byte checked against the Archive's MD5)"
            r["status"], r["how"] = "present", how + checked + aside
    out += [dict(x) for x in rows[len(out):]]
    return out


def _already_here(dst: Path, row: dict, sender_sha: str | None, remote, *, cancel=None) -> str:
    """A file is already where a missing row goes (Legion 2026-12-03: a bring interrupted after a file was complete
    left it unrecorded, and every retry refused to write over it). "" when it is the sender's file (size and head/tail
    hash, and the whole-file hash where the row asks for every byte). Otherwise it is set aside under a new name,
    never deleted or overwritten, and the note saying so is returned."""
    why = verify(dst, row)
    if not why and every_byte(row):
        if sender_sha is None and remote is not None:
            sender_sha = remote.sha256(row["artifact"])
        if not sender_sha:
            why = "the sender's whole-file hash is not available to check it"
        elif full_hash(dst, cancel=cancel) != sender_sha:
            why = "content differs from the sender's (whole-file hash)"
    if not why:
        return ""
    kept = dst.with_name(f"{dst.name}.set-aside-{utc_stamp()}")
    os.replace(dst, kept)
    return f"; the file already there ({why}) was kept as {kept.name}"


def _every_byte_why(dst: Path, read_sha: str, sender_sha: str | None, *, cancel=None) -> str:
    """"" when the copy here matches every byte read for it (and the sender's own whole-file hash, when it sent
    one), else why not."""
    if sender_sha and read_sha != sender_sha:
        return "what arrived differs from the sender's file (whole-file hash)"
    if full_hash(dst, cancel=cancel) != read_sha:
        return "the copy written here differs from what was read (whole-file hash)"
    return ""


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
