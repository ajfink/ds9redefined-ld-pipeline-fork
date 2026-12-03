"""Media sent directly from one app to the other over the network (owner, 2026-12-01; ADR 0014).

The shared folder has little room, and a hand-off before the stack carries 300–600 GiB of captures. Instead the
sending app serves the hand-off's own files over HTTP on the local network and the receiving app downloads them
straight to their places: captures into its default LaserDisc download folder, everything else into its working
folder (``SharedTree._check_media``). Nothing goes through the shared folder but a few bytes of address.

Safety:
* only files a *standing* hand-off of this machine lists are served, looked up by artifact key in its inventory —
  never a path from the request;
* every request carries that hand-off's random token (``X-FSTK-Token``), written only into the hand-off record in
  the shared folder; without it, or for any other episode, the answer is 404;
* a captures row the receiver no longer needs (the episode is stacked) is not served.

The receiver resumes an interrupted file from its ``.partial`` (HTTP Range), checks size and head/tail hash as for
any copy, and for the files the final encode is made from asks the sender for the whole-file SHA-256 (computed while
streaming, or on request) and compares it with what it received and with its own copy.

Each machine's firewall asks once to let the app accept connections (Windows: allow on Private networks).
"""
from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import os
import socket
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fstk.core.errors import FstkError
from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_now_iso

API = "/fstk/v1"
DEFAULT_PORT = 47820
PORT_TRIES = 10
CHUNK = 8 * 1024 * 1024
ADDRESS_FILE = "direct.json"          # in this machine's own device folder of the shared tree
TOKEN_HEADER = "X-FSTK-Token"


class DirectError(FstkError):
    pass


def local_addresses() -> list[str]:
    """This machine's IPv4 addresses on the network (the one with the default route first) and its host name."""
    out: list[str] = []
    with contextlib.suppress(OSError):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))              # no packet is sent: picks the outgoing interface
            out.append(s.getsockname()[0])
        finally:
            s.close()
    with contextlib.suppress(OSError):
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            out.append(info[4][0])
    seen, ips = set(), []
    for ip in out:
        if ip not in seen and not ip.startswith("127."):
            seen.add(ip)
            ips.append(ip)
    return [*ips, socket.gethostname()]


# ------------------------------------------------------------------------------ sender
class MediaServer:
    """Serves the files of this machine's standing hand-offs. ``lookup(episode, key, token)`` → path or None."""

    def __init__(self, lookup: Callable[[EpisodeId, str, str], Path | None], *, device: str, port: int = DEFAULT_PORT,
                 bind: str = "0.0.0.0"):
        self.lookup, self.device, self.want_port, self.bind = lookup, device, port, bind
        self.httpd: ThreadingHTTPServer | None = None
        self.port = 0
        self._hashes: dict[tuple, str] = {}
        self._lock = threading.Lock()
        self._sending: dict[int, dict] = {}          # one entry per file being sent or hashed right now
        self._tokens = itertools.count(1)

    def sending(self) -> list[dict]:
        """Files a peer is fetching from this machine right now: {"name", "peer", "done", "total", "what"}."""
        with self._lock:
            return [dict(v) for v in self._sending.values()]

    def _begin(self, path: Path, peer: str, what: str, total: int, start: int = 0) -> int:
        with self._lock:
            token = next(self._tokens)
            self._sending[token] = {"name": path.name, "peer": peer, "done": start, "total": total, "what": what}
            return token

    def _end(self, token: int) -> None:
        with self._lock:
            self._sending.pop(token, None)

    def start(self) -> int:
        if self.httpd is not None:
            return self.port
        handler = self._handler()
        last: OSError | None = None
        for port in range(self.want_port, self.want_port + PORT_TRIES):
            try:
                self.httpd = ThreadingHTTPServer((self.bind, port), handler)
                break
            except OSError as exc:
                last = exc
        if self.httpd is None:
            raise DirectError(f"no free port from {self.want_port} to {self.want_port + PORT_TRIES - 1}: {last}")
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, name="fstk-media-server", daemon=True).start()
        return self.port

    def stop(self) -> None:
        if self.httpd is not None:
            self.httpd.shutdown()
            self.httpd.server_close()
            self.httpd = None

    def _key(self, path: Path) -> tuple:
        st = path.stat()
        return (str(path), st.st_size, st.st_mtime_ns)

    def full_hash(self, path: Path) -> str:
        key = self._key(path)
        with self._lock:
            known = self._hashes.get(key)
        if known:
            return known
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            while block := fh.read(CHUNK):
                digest.update(block)
        with self._lock:
            self._hashes[key] = digest.hexdigest()
        return self._hashes[key]

    def _handler(self):
        server = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):         # the app log, not stderr
                import logging

                logging.getLogger("fstk.direct").info("%s %s", self.address_string(), fmt % args)

            def _json(self, code: int, doc: dict) -> None:
                body = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):                          # http.server's name
                parts = [urllib.parse.unquote(p) for p in self.path.split("?")[0].split("/") if p]
                if parts == ["fstk", "v1", "ping"]:
                    return self._json(200, {"app": "fstk", "device": server.device})
                if len(parts) not in (5, 6) or parts[:3] != ["fstk", "v1", "media"]:
                    return self._json(404, {"error": "not found"})
                try:
                    ep = EpisodeId.parse(parts[3])
                except Exception:
                    return self._json(404, {"error": "not found"})
                path = server.lookup(ep, parts[4], self.headers.get(TOKEN_HEADER, ""))
                if path is None or not path.is_file():
                    return self._json(404, {"error": "not found"})
                if len(parts) == 6:
                    if parts[5] != "sha256":
                        return self._json(404, {"error": "not found"})
                    token = server._begin(path, self.client_address[0], "checking", path.stat().st_size)
                    try:
                        return self._json(200, {"sha256": server.full_hash(path), "bytes": path.stat().st_size})
                    finally:
                        server._end(token)
                return self._send(path)

            def _send(self, path: Path) -> None:
                size = path.stat().st_size
                start = 0
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes=") and rng.endswith("-"):
                    with contextlib.suppress(ValueError):
                        start = int(rng[6:-1])
                if start > size:
                    return self._json(416, {"error": "range"})
                self.send_response(206 if start else 200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(size - start))
                if start:
                    self.send_header("Content-Range", f"bytes {start}-{size - 1}/{size}")
                self.end_headers()
                key = server._key(path)
                digest = hashlib.sha256() if start == 0 else None
                sent = 0
                token = server._begin(path, self.client_address[0], "sending", size, start)
                entry = server._sending[token]
                try:
                    with path.open("rb") as fh:
                        fh.seek(start)
                        while block := fh.read(CHUNK):
                            self.wfile.write(block)
                            sent += len(block)
                            entry["done"] = start + sent
                            if digest is not None:
                                digest.update(block)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return                              # the receiver stopped; it resumes from its .partial
                finally:
                    server._end(token)
                if digest is not None and sent == size:
                    with server._lock:
                        server._hashes[key] = digest.hexdigest()

        return Handler


def publish_address(device_dir: Path, *, device: str, port: int) -> dict:
    doc = {"schema": "fstk-direct-v1", "device": device, "port": port, "hosts": local_addresses(),
           "pid": os.getpid(), "utc": utc_now_iso()}
    device_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(device_dir / ADDRESS_FILE, doc)
    return doc


def withdraw_address(device_dir: Path) -> None:
    with contextlib.suppress(OSError):
        (device_dir / ADDRESS_FILE).unlink()


# ------------------------------------------------------------------------------ receiver
class Remote:
    """The sending app, as reached from here. ``device_dir``: the sender's own device folder (its address)."""

    def __init__(self, device_dir: Path, *, device: str, episode: EpisodeId, token: str, timeout: float = 15.0):
        self.device_dir, self.device, self.episode, self.token, self.timeout = device_dir, device, episode, token, timeout
        self.base = ""
        self._open = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never through a proxy

    def connect(self) -> str:
        """Find the sender: the first of its published addresses that answers as that device."""
        path = self.device_dir / ADDRESS_FILE
        if not path.is_file():
            raise DirectError(f"{self.device} is not offering its media right now: open FromStunToKill there "
                              "(it offers a hand-off's media while it is open)")
        doc = read_json(path)
        tried = []
        for host in doc.get("hosts") or []:
            base = f"http://{host}:{int(doc['port'])}{API}"
            try:
                with self._open.open(f"{base}/ping", timeout=4) as resp:
                    if json.loads(resp.read().decode()).get("device") == self.device:
                        self.base = base
                        return base
            except (OSError, ValueError) as exc:
                tried.append(f"{host}: {getattr(exc, 'reason', exc)}")
        raise DirectError(f"could not reach {self.device} on port {doc.get('port')} ({'; '.join(tried) or 'no address'}). "
                          "Is FromStunToKill open there, and allowed through that machine's firewall on Private "
                          "networks?")

    def _url(self, key: str, *extra: str) -> str:
        if not self.base:
            self.connect()
        parts = [self.base, "media", urllib.parse.quote(self.episode.canonical, safe=""),
                 urllib.parse.quote(key, safe=""), *extra]
        return "/".join(parts)

    def sha256(self, key: str) -> str:
        req = urllib.request.Request(self._url(key, "sha256"), headers={TOKEN_HEADER: self.token})
        try:
            with self._open.open(req, timeout=None) as resp:    # may hash a large file first
                return str(json.loads(resp.read().decode())["sha256"])
        except (OSError, ValueError, KeyError) as exc:
            raise DirectError(f"{self.device} did not give the whole-file hash of {key}: {exc}") from None

    def fetch(self, key: str, part: Path, *, on_block: Callable[[bytes], None], cancel=None) -> None:
        """Download ``key`` into ``part``, continuing from what ``part`` already holds. ``on_block`` sees every
        byte of the file in order (the bytes already in ``part`` first)."""
        have = part.stat().st_size if part.is_file() else 0
        headers = {TOKEN_HEADER: self.token}
        if have:
            headers["Range"] = f"bytes={have}-"
        req = urllib.request.Request(self._url(key), headers=headers)
        try:
            resp = self._open.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            if exc.code == 416 and have:                         # our partial is longer than the file: start again
                part.unlink()
                return self.fetch(key, part, on_block=on_block, cancel=cancel)
            raise DirectError(f"{self.device} refused {key} ({exc.code}): the hand-off may have been taken back "
                              "or changed") from None
        except OSError as exc:
            raise DirectError(f"lost {self.device} while asking for {key}: {getattr(exc, 'reason', exc)}") from None
        with resp:
            mode = "ab"
            if have and resp.status != 206:                      # the server sent the whole file: start again
                have, mode = 0, "wb"
            length = resp.headers.get("Content-Length")
            expect = have + int(length) if length and length.isdigit() else None
            if have:
                with part.open("rb") as fh:
                    while block := fh.read(CHUNK):
                        on_block(block)
            part.parent.mkdir(parents=True, exist_ok=True)
            with part.open(mode) as out:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise DirectError("stopped by the person; the part already here is kept and resumed next time")
                    try:
                        block = resp.read(CHUNK)
                    except OSError as exc:
                        raise DirectError(f"lost {self.device} during {key}: {exc}; it resumes from here next "
                                          "time") from None
                    if not block:
                        break
                    out.write(block)
                    on_block(block)
            got = part.stat().st_size
        if expect is not None and got != expect:
            # http.client's read(n) returns b"" when the connection closes early rather than raising: a cut-off
            # stream once looked complete and a 60 GiB part was renamed into place (Legion 2026-12-02, S02E15)
            raise DirectError(f"{self.device} stopped sending {key} after {got} of {expect} bytes; it resumes from "
                              "here next time")
