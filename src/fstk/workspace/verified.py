"""Which capture files this machine has already checked in full against the Archive's MD5.

A full check reads the whole file (a TBC is about 75 GB). Once a file has been checked and has not changed since,
reading it again proves nothing new, so later steps may rely on the earlier check (owner 2026-12-03). Two records
count, both kept in the file's own folder:

* ``download-manifest.csv``, written by the download step after it MD5-verified every file of the item. A file
  listed there as verified, with the same name, size and MD5, and not modified since the manifest was written, is
  accepted. The download step itself already applies this rule when it resumes (``archive_http.fetch``).
* ``fstk-verified.json``, written here when a file's MD5 was checked some other way (a hand-off: the bytes were
  hashed as they arrived). It holds the exact size and modification time; any difference means not verified.

A file that matches neither is checked in full by whoever needs it.
"""
from __future__ import annotations

import contextlib
import threading
from pathlib import Path

from fstk.core.errors import FstkError
from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso

RECORD = "fstk-verified.json"
SCHEMA = "fstk-verified-v1"
_LOCK = threading.Lock()


def verified_before(path: Path, md5: str) -> str:
    """How ``path`` was already verified against ``md5`` and has not changed since, or "" when it was not."""
    md5 = (md5 or "").lower()
    if not md5:
        return ""
    try:
        st = path.stat()
    except OSError:
        return ""
    own = path.parent / RECORD
    with contextlib.suppress(OSError, ValueError, FstkError):
        rec = (read_json(own).get("files") or {}).get(path.name) if own.is_file() else None
        if (rec and str(rec.get("md5", "")).lower() == md5 and rec.get("bytes") == st.st_size
                and rec.get("mtime_ns") == st.st_mtime_ns):
            return f"MD5 checked {rec.get('how') or 'earlier'} on {rec.get('verified_utc')}, unchanged since"
    manifest = path.parent / "download-manifest.csv"
    with contextlib.suppress(OSError, ValueError, ArithmeticError, FstkError):
        if manifest.is_file():
            from fstk.tools.archive_http import read_download_manifest

            when = manifest.stat().st_mtime
            for r in read_download_manifest(manifest):
                if (r["Name"] == path.name and (r.get("Status") or "").lower() == "verified"
                        and int(r["Bytes"]) == st.st_size and r["MD5"].lower() == md5 and st.st_mtime <= when):
                    return "MD5 checked by the download, unchanged since"
    return ""


def record_verified(path: Path, md5: str, how: str) -> None:
    """``path`` was just checked in full and matches ``md5``: remember it with its exact size and modified time."""
    st = path.stat()
    own = path.parent / RECORD
    with _LOCK:
        doc: dict = {"schema": SCHEMA, "files": {}}
        with contextlib.suppress(OSError, ValueError, FstkError):
            if own.is_file():
                doc = read_json(own)
                doc.setdefault("files", {})
        doc["files"][path.name] = {"md5": md5.lower(), "bytes": st.st_size, "mtime_ns": st.st_mtime_ns,
                                   "how": how, "verified_utc": utc_now_iso()}
        atomic_write_json(own, doc)
