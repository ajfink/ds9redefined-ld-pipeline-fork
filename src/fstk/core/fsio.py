"""Atomic file writes, exclusive lock files, and canonical JSON.

Ported from v38 ``manifest_io.py`` (validated on Windows, where ``os.replace`` fails with a
sharing violation while any reader holds the destination open: the GUI polls state files
while the runner replaces them). Extended with:

* lock files that record pid/host/time and can be inspected for staleness (never broken
  automatically: the operator decides, because a live job on another machine sharing the
  folder looks identical to a dead one);
* canonical JSON (stable key order, LF, trailing newline) so content hashes are reproducible.
"""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import secrets
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import FstkError
from .timeutil import utc_now_iso


class JsonFileError(FstkError, ValueError):
    """A file that is not valid JSON. Also a ``ValueError``, so ``except (OSError, ValueError)`` guards work."""


class MissingFileError(FstkError, FileNotFoundError):
    """A file that is not there. Also a ``FileNotFoundError`` (an ``OSError``) for the same reason."""


REPLACE_ATTEMPTS = 60
REPLACE_RETRY_SECONDS = 0.25


def replace_with_retry(temp: Path, path: Path, *, attempts: int = REPLACE_ATTEMPTS,
                       delay: float = REPLACE_RETRY_SECONDS) -> None:
    """``os.replace`` that tolerates transient Windows sharing violations."""
    last: OSError | None = None
    for _ in range(attempts):
        try:
            os.replace(temp, path)
            return
        except PermissionError as exc:
            if exc.errno not in (errno.EACCES, errno.EPERM):
                raise
            last = exc
            time.sleep(delay)
    raise last if last is not None else OSError(f"replace failed: {path}")


def _temp_beside(path: Path) -> Path:
    return path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")


def atomic_write_bytes(path: str | os.PathLike, payload: bytes, *,
                       expected_original: bytes | None = None, exclusive: bool = False) -> None:
    """Write ``payload`` to ``path`` so readers see either the old or the new file.

    ``expected_original`` guards against lost updates: the write is refused if the file on
    disk differs from what the caller read. ``exclusive`` refuses to replace an existing file.
    """
    path = Path(path)
    if path.is_symlink():
        raise FstkError(f"refusing to write through a symlink: {path}")
    if exclusive and path.exists():
        raise FileExistsError(path)
    if expected_original is not None and path.read_bytes() != expected_original:
        raise FstkError(f"{path} changed on disk since it was read")
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = _temp_beside(path)
    try:
        with temp.open("xb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if expected_original is not None and path.read_bytes() != expected_original:
            raise FstkError(f"{path} changed on disk while the new content was staged")
        if exclusive:
            # os.link is atomic create-if-absent on every supported filesystem.
            try:
                os.link(temp, path)
            except FileExistsError:
                raise
            except OSError:
                if path.exists():
                    raise FileExistsError(path) from None
                replace_with_retry(temp, path)
        else:
            replace_with_retry(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def keep_backup(path: str | os.PathLike) -> Path | None:
    """Copy the current file to ``<name>.bak`` (one rolling previous version) before it is replaced.

    A backup that cannot be made never blocks the write: the caller is saving the operator's work.
    """
    import shutil

    p = Path(path)
    if not p.is_file() or p.is_symlink():
        return None
    bak = p.with_name(p.name + ".bak")
    try:
        shutil.copy2(p, bak)
    except OSError:
        return None
    return bak


def move_aside(path: str | os.PathLike) -> Path | None:
    """Rename a damaged file to ``<name>.bad-<stamp>`` so the next save does not overwrite the evidence."""
    from .timeutil import utc_stamp

    p = Path(path)
    if not p.exists():
        return None
    target = p.with_name(f"{p.name}.bad-{utc_stamp()}")
    try:
        os.replace(p, target)
    except OSError:
        return None
    return target


def copy_aside(path: str | os.PathLike) -> Path | None:
    """Copy a damaged file to ``<name>.bad-<stamp>``.

    The original stays in place, so the caller can still replace it atomically: the copy is there to be read
    after the fact, not to make room.
    """
    import shutil

    from .timeutil import utc_stamp

    p = Path(path)
    if not p.is_file():
        return None
    target = p.with_name(f"{p.name}.bad-{utc_stamp()}")
    try:
        shutil.copy2(p, target)
    except OSError:
        return None
    return target


def keep_readable_backup(path: Path) -> Path | None:
    """Keep the previous version, but never copy a damaged file over the last backup that still parses.

    ``<name>.bak`` is what an operator falls back to when the live file will not load, so it has to stay the
    last version that parsed. A damaged live file is copied aside as ``<name>.bad-<stamp>`` instead and the
    backup is left alone (CP152: a machine.json truncated to ``{`` was copied over its own good backup by the
    next save, and the advice to restore from ``.bak`` then pointed at the same broken file).
    """
    if not path.is_file() or path.is_symlink():
        return None
    try:
        json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        kept = copy_aside(path)
        logging.getLogger("fstk.fsio").warning(
            "%s is damaged: kept it as %s and left %s untouched", path, kept or "(could not copy)",
            path.name + ".bak")
        return kept
    return keep_backup(path)


def canonical_json(data: Any) -> bytes:
    """Deterministic JSON bytes (sorted keys, 2-space indent, LF, trailing newline)."""
    return (json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False)
            + "\n").encode("utf-8")


def atomic_write_json(path: str | os.PathLike, data: Any, *, backup: bool = False, **kw) -> bytes:
    """Write canonical JSON atomically. ``backup=True`` first keeps the previous file as ``<name>.bak``.

    The backup is only replaced by a file that still parses (``keep_readable_backup``).
    """
    payload = canonical_json(data)
    if backup:
        keep_readable_backup(Path(path))
    atomic_write_bytes(path, payload, **kw)
    return payload


def read_json(path: str | os.PathLike, *, attempts: int = 1, delay: float = 0.05) -> Any:
    """Read JSON, optionally retrying a transient Windows sharing violation.

    The engine replaces ``state.json`` atomically (``replace_with_retry``); a reader that opens it in that instant
    gets ``ERROR_ACCESS_DENIED`` even though the file is intact. ``attempts`` > 1 retries only that error (never a
    missing file or damaged JSON): the GUI polls these files while a run writes them (CP150).
    """
    p = Path(path)
    raw: bytes | None = None
    for n in range(max(attempts, 1)):
        try:
            raw = p.read_bytes()
            break
        except FileNotFoundError:
            raise MissingFileError(f"file not found: {p}") from None
        except PermissionError:
            if n + 1 >= max(attempts, 1):
                raise
            time.sleep(delay)
    assert raw is not None
    try:
        return json.loads(decode_text(raw))
    except json.JSONDecodeError as exc:
        raise JsonFileError(f"{p} is not valid JSON: {exc}") from None


def decode_text(raw: bytes) -> str:
    """Decode tool/log output honouring a BOM.

    PowerShell ``Tee-Object`` writes UTF-16LE; an empty UTF-8 regex match over such a file
    is not proof that a program emitted nothing (PORTING §5).
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if len(raw) >= 4 and raw[1:2] == b"\x00" and raw[3:4] == b"\x00" and raw[0:1] != b"\x00":
        return raw.decode("utf-16-le")
    return raw.decode("utf-8", errors="strict")


# ---------------------------------------------------------------------------------------
# Lock files
# ---------------------------------------------------------------------------------------

def same_host(a: str | None, b: str | None) -> bool:
    """Whether two host names are the same computer.

    A host name is case-insensitive on Windows and macOS, and the same PC can report either spelling
    (``LENOVO-LEGION-5`` from an imported v38 profile, ``Lenovo-Legion-5`` from ``socket.gethostname()``).
    Comparing exactly made a file written by this machine look like another machine's.
    """
    return str(a or "").strip().casefold() == str(b or "").strip().casefold()


@dataclass(frozen=True)
class LockInfo:
    path: Path
    pid: int | None
    host: str | None
    started_utc: str | None
    purpose: str | None
    ptime: float | None = None          # the owner's process start time (epoch seconds), when it recorded one

    @property
    def local_process_alive(self) -> bool | None:
        """``True``/``False`` for a lock owned by this host; ``None`` when unknowable."""
        if self.pid is None or not same_host(self.host, socket.gethostname()):
            return None
        name = process_name(self.pid)
        if name is not None and not could_be_fstk(name):
            # fstk runs as python/pythonw: a lock whose pid now belongs to another program is stale (PC-A,
            # 2026-11-25: an old intake lock's pid had been reused)
            return False
        if self.ptime is None and self.started_utc:
            # a lock from before ptime was recorded: its owner had started by the time it took the lock, so a
            # process with that pid that started later is another one that reused the pid (PC-A, 2026-11-25)
            try:
                from datetime import datetime

                taken = datetime.fromisoformat(self.started_utc.replace("Z", "+00:00")).timestamp()
            except ValueError:
                taken = None
            if taken is not None:
                return pid_alive(self.pid, started_by=taken)
        return pid_alive(self.pid, self.ptime)


#: a process whose start time differs from the one a lock recorded by more than this is a different process
#: that was given the same pid later (Windows reuses pids quickly)
PID_START_TOLERANCE_S = 2.0


def process_start_time(pid: int | None = None) -> float | None:
    """When process ``pid`` (default: this one) started, in epoch seconds; None if it cannot be told."""
    try:
        import psutil

        return float(psutil.Process(pid or os.getpid()).create_time())
    except Exception:
        return None


def process_name(pid: int) -> str | None:
    """The program name of running process ``pid`` (``pythonw.exe``), or None if gone or not visible."""
    try:
        import psutil

        return psutil.Process(pid).name() or None
    except Exception:
        return None


def could_be_fstk(name: str) -> bool:
    """Could a process of this name be FromStunToKill (or its CLI)? It runs under Python."""
    n = name.lower()
    return n.startswith(("python", "fstk")) or n in ("py", "py.exe")


def describe_process(pid: int) -> str:
    """``pythonw.exe, started 2026-11-23 17:55`` for messages; empty when it cannot be told."""
    try:
        from datetime import datetime

        import psutil

        proc = psutil.Process(pid)
        parts = [proc.name()]
        with contextlib.suppress(Exception):
            parts.append("started " + datetime.fromtimestamp(proc.create_time()).strftime("%Y-%m-%d %H:%M"))
        return ", ".join(p for p in parts if p)
    except Exception:
        return ""


def pid_alive(pid: int, started: float | None = None, *, started_by: float | None = None) -> bool:
    """Is ``pid`` a running process, and (when ``started`` is given) the same one that started then?

    ``started_by``: the process must have started no later than this (epoch seconds, plus
    ``PID_START_TOLERANCE_S``); used for old locks that recorded when they were taken but not the owner's start.
    A process we cannot inspect (an elevated one, seen from a normal window) counts as alive: it exists.
    """
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a declared dependency
        psutil = None
    if psutil is not None:
        try:
            proc = psutil.Process(pid)
            try:                                   # readable even where other details are refused (Windows)
                created = proc.create_time()
            except psutil.AccessDenied:
                created = None
            if created is not None:
                if started_by is not None and created > started_by + PID_START_TOLERANCE_S:
                    return False
                if started is not None and abs(created - started) > PID_START_TOLERANCE_S:
                    return False
            return proc.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False
        except psutil.AccessDenied:
            return True
        except Exception:
            pass
    if os.name == "nt":  # pragma: no cover - windows only
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.windll.kernel32.GetLastError() == 5      # access denied: it exists
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LockHeldError(FstkError):
    def __init__(self, info: LockInfo):
        alive = info.local_process_alive
        state = {True: "owner is running", False: "owner process is gone (stale)",
                 None: "owner state unknown (other host or unreadable)"}[alive]
        super().__init__(f"lock held: {info.path} (pid={info.pid} host={info.host} "
                         f"since={info.started_utc} purpose={info.purpose}; {state})")
        self.info = info


def read_lock(path: str | os.PathLike) -> LockInfo | None:
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return None
    fields: dict[str, str] = {}
    for token in text.split():
        if "=" in token:
            key, _, value = token.partition("=")
            fields[key] = value
    pid = int(fields["pid"]) if fields.get("pid", "").isdigit() else None
    try:
        ptime = float(fields["ptime"]) if "ptime" in fields else None
    except ValueError:
        ptime = None
    return LockInfo(p, pid, fields.get("host"), fields.get("started_utc"), fields.get("purpose"), ptime)


@contextmanager
def exclusive_lock(path: str | os.PathLike, *, purpose: str = "", break_stale: bool = False):
    """Hold an exclusive lock file for the duration of the block.

    Creation uses ``O_EXCL``. An existing lock raises ``LockHeldError`` carrying the owner
    details; it is never broken silently. With ``break_stale`` a lock whose owner is provably gone (this host, the
    process no longer exists or is another program) is removed with a warning in the log and taken over: the app
    was killed or crashed while it held the lock (PC-A, 2026-11-25: a frozen window was force-closed and the
    next Run intake refused for a lock nothing held).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    purpose_token = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in purpose)
    try:
        stream = p.open("x", encoding="utf-8", newline="\n")
    except FileExistsError:
        info = read_lock(p) or LockInfo(p, None, None, None, None)
        if not (break_stale and info.local_process_alive is False):
            raise LockHeldError(info) from None
        logging.getLogger("fstk.fsio").warning(
            "taking over a lock whose owner is gone: %s (pid=%s since=%s purpose=%s)", p, info.pid, info.started_utc,
            info.purpose)
        p.unlink(missing_ok=True)
        try:
            stream = p.open("x", encoding="utf-8", newline="\n")
        except FileExistsError:                       # someone else took it in the meantime
            raise LockHeldError(read_lock(p) or info) from None
    try:
        ptime = process_start_time()
        stream.write(f"pid={os.getpid()} host={socket.gethostname()} started_utc={utc_now_iso()} "
                     f"purpose={purpose_token}" + (f" ptime={ptime:.3f}" if ptime is not None else "") + "\n")
        stream.flush()
        os.fsync(stream.fileno())
        stream.close()
        yield p
    finally:
        if not stream.closed:
            stream.close()
        p.unlink(missing_ok=True)
