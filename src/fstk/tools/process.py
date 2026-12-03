"""Run external tools: one implementation for every subprocess in the pipeline.

Ported from v38 ``run_workflow._run_child``/``_stop_child_tree``, ``streamutil`` and
``pipeline.ps1``'s ``Invoke-LdFfmpeg`` (which existed because PowerShell 5.1 corrupted native
stderr). Behaviour:

* each tool starts in its own process group/session so the whole tree can be stopped;
* stderr (and optionally stdout) is streamed line by line, splitting on ``\\n`` *and* ``\\r``
  so ffmpeg/x265 progress lines arrive as they are printed;
* every line is written to a log file (optionally redacted) and offered to ``on_line``;
* a ``cancel`` event or ``timeout`` stops the process tree (CTRL_BREAK → taskkill /T on
  Windows, SIGTERM → SIGKILL to the process group on POSIX);
* producer→consumer pipelines (``vspipe | ffmpeg``) run with both processes monitored; a
  failure in either stops both.

The result never claims success. Callers must validate the artifact (PORTING §5: Orc,
blackdetect and the downloader exit non-zero on success and zero on truncation).
"""
from __future__ import annotations

import contextlib
import logging
import os
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from fstk.core.errors import ToolError
from fstk.core.timeutil import utc_now_iso

LOG = logging.getLogger("fstk.process")
LineCallback = Callable[[str, str], None]  # (stream_name, line)
TAIL_LINES = 60
STOP_GRACE_SECONDS = 8.0


@dataclass
class ProcessResult:
    args: list[str]
    returncode: int | None
    duration_s: float
    stdout: bytes | None
    tail: list[str]
    log_path: Path | None
    cancelled: bool = False
    timed_out: bool = False
    stages: list[ProcessResult] = field(default_factory=list)

    @property
    def exited_cleanly(self) -> bool:
        """Exit status 0 and not stopped. Not proof of success — validate the artifact."""
        return self.returncode == 0 and not (self.cancelled or self.timed_out)

    def describe(self) -> str:
        status = ("cancelled" if self.cancelled else "timed out" if self.timed_out
                  else f"exit {self.returncode}")
        tail = "\n".join(self.tail[-12:])
        return f"{Path(self.args[0]).name} {status} after {self.duration_s:.1f}s\n{tail}"


#: Priority of the tools fstk starts: "normal", "below_normal" (default; keeps the computer usable) or "idle".
PRIORITY = {"value": "below_normal"}
PRIORITIES = ("normal", "below_normal", "idle")


def set_priority(value: str) -> None:
    if value not in PRIORITIES:
        raise ValueError(f"priority must be one of {PRIORITIES}")
    PRIORITY["value"] = value


#: Windows: the app runs without a console (pythonw, started detached), so every console tool it starts would
#: open a console window of its own — one flashing window per ffprobe/ffmpeg/vspipe call, and a click on one
#: stops that tool (exit 0xC000013A). CREATE_NO_WINDOW runs them with no window; their pipes are unchanged.
CREATE_NO_WINDOW = 0x08000000


def hidden() -> dict:
    """Popen keyword arguments that start a console tool without a window (Windows; nothing elsewhere)."""
    return {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}


def _popen_kwargs() -> dict:
    if os.name == "nt":
        flag = {"normal": 0, "below_normal": 0x00004000, "idle": 0x00000040}[PRIORITY["value"]]
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | flag}
    nice = {"normal": 0, "below_normal": 10, "idle": 19}[PRIORITY["value"]]
    if nice:
        def lower() -> None:
            with contextlib.suppress(OSError):
                os.nice(nice)
        return {"start_new_session": True, "preexec_fn": lower}
    return {"start_new_session": True}


class PauseControl:
    """Pause/resume every tool this process runs: running trees are suspended (SIGSTOP / NtSuspendProcess via
    psutil) and continued exactly where they stopped. Python-side stages wait at ``StageContext.report`` /
    ``check_cancel``. One switch for the whole run (the GUI runs one plan at a time)."""

    def __init__(self) -> None:
        self._flag = threading.Event()
        self._lock = threading.Lock()
        self._suspended: dict[int, list] = {}          # pid -> psutil processes suspended for this pause
        self.paused_total = 0.0
        self._since = 0.0

    @property
    def is_paused(self) -> bool:
        return self._flag.is_set()

    def pause(self) -> None:
        if not self._flag.is_set():
            self._since = time.monotonic()
            self._flag.set()

    def resume(self) -> None:
        if self._flag.is_set():
            self.paused_total += time.monotonic() - self._since
            self._flag.clear()

    def wait_while_paused(self, cancel: threading.Event | None = None, poll: float = 0.2) -> None:
        while self._flag.is_set() and not (cancel is not None and cancel.is_set()):
            time.sleep(poll)

    def sync(self, procs: Sequence[subprocess.Popen]) -> None:
        """Called by each running pipeline's monitor loop: bring its processes in line with the flag."""
        try:
            import psutil
        except ImportError:                            # pragma: no cover - psutil is a dependency
            return
        with self._lock:
            for p in procs:
                if p.poll() is not None:
                    self._suspended.pop(p.pid, None)
                    continue
                if self._flag.is_set() and p.pid not in self._suspended:
                    self._suspended[p.pid] = self._tree(psutil, p.pid, suspend=True)
                elif not self._flag.is_set() and p.pid in self._suspended:
                    for q in self._suspended.pop(p.pid):
                        with contextlib.suppress(psutil.Error):
                            q.resume()

    @staticmethod
    def _tree(psutil, pid: int, *, suspend: bool) -> list:
        try:
            root = psutil.Process(pid)
            tree = [root, *root.children(recursive=True)]
        except psutil.Error:
            return []
        done = []
        for q in tree:
            with contextlib.suppress(psutil.Error):
                q.suspend()
                done.append(q)
        return done

    def release(self, p: subprocess.Popen) -> None:
        """Continue ``p`` if it is suspended (before stopping it: a stopped process cannot handle a signal)."""
        with self._lock:
            for q in self._suspended.pop(p.pid, []):
                with contextlib.suppress(Exception):
                    q.resume()


PAUSE = PauseControl()


def stop_tree(proc: subprocess.Popen, *, grace: float = STOP_GRACE_SECONDS) -> None:
    """Stop ``proc`` and its descendants. Safe to call on an exited process."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            proc.send_signal(signal.CTRL_BREAK_EVENT)
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=grace)
            return
        except subprocess.TimeoutExpired:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, check=False, **hidden())
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


class _LineSplitter:
    """Incremental decoder splitting on \\n, \\r\\n and bare \\r."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, data: bytes) -> list[str]:
        self._buf += data
        out: list[str] = []
        while True:
            idx_n, idx_r = self._buf.find(b"\n"), self._buf.find(b"\r")
            candidates = [i for i in (idx_n, idx_r) if i >= 0]
            if not candidates:
                break
            i = min(candidates)
            if i == idx_r and i + 1 == len(self._buf):
                break  # may be the first half of \r\n; wait for more data
            line = self._buf[:i]
            skip = 2 if self._buf[i:i + 2] == b"\r\n" else 1
            self._buf = self._buf[i + skip:]
            out.append(line.decode("utf-8", errors="replace"))
        return out

    def flush(self) -> list[str]:
        rest, self._buf = self._buf, b""
        text = rest.rstrip(b"\r").decode("utf-8", errors="replace")
        return [text] if text else []


class _Log:
    def __init__(self, path: Path | None, redact: Callable[[str], str] | None):
        self.path = path
        self.redact = redact or (lambda s: s)
        self._lock = threading.Lock()
        self._stream: IO[str] | None = None
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._stream = path.open("a", encoding="utf-8", newline="\n")

    def write(self, text: str) -> None:
        if self._stream:
            with self._lock:
                self._stream.write(self.redact(text))
                self._stream.flush()

    def close(self) -> None:
        if self._stream:
            self._stream.close()


def _pump(stream: IO[bytes], name: str, log: _Log, tail: deque, on_line: LineCallback | None,
          sink) -> None:
    """Read a stream: stderr lines go to the log; stdout goes to ``sink`` (a list, or a callable that takes each
    chunk as it arrives, for output too large to keep)."""
    splitter = _LineSplitter()
    try:
        while chunk := stream.read1(1 << 20) if hasattr(stream, "read1") else stream.read(1 << 20):
            if callable(sink):
                sink(chunk)
                continue
            if sink is not None:
                sink.append(chunk)
                continue
            for line in splitter.feed(chunk):
                _emit(name, line, log, tail, on_line)
        if sink is None:
            for line in splitter.flush():
                _emit(name, line, log, tail, on_line)
    finally:
        stream.close()


def _emit(name: str, line: str, log: _Log, tail: deque, on_line: LineCallback | None) -> None:
    log.write(f"[{name}] {line}\n")
    tail.append(f"[{name}] {line}")
    if on_line:
        try:
            on_line(name, line)
        except Exception as exc:  # a broken observer must not kill a long encode
            log.write(f"[runner] on_line callback raised {exc!r}\n")


def _check_args(args: Sequence[str]) -> list[str]:
    out = [str(a) for a in args]
    if not out:
        raise ToolError("empty command")
    return out


#: Windows exit status STATUS_CONTROL_C_EXIT: the tool's console got a Ctrl+C/Ctrl+Break/close event. fstk sends one
#: only when it stops a tool (``cancelled``/``timed_out`` then say so). Measured on the owner's PC-A (2026-11-24 debug
#: bundle): it also hits now and then on its own — ``ffprobe -version`` after 0.4 s, and vspipe after it had written
#: all 65392 frames of a 95-minute encode — with nothing stopped.
STATUS_CONTROL_C_EXIT = 0xC000013A
#: A short tool ended that way without being stopped is run once more (its outputs are rewritten whole).
RETRY_INTERRUPTED_S = 30.0


def interrupted_unasked(res: ProcessResult) -> bool:
    """``res`` ended with STATUS_CONTROL_C_EXIT although fstk did not stop it."""
    return res.returncode == STATUS_CONTROL_C_EXIT and not (res.cancelled or res.timed_out)


def run(args: Sequence[str | os.PathLike], *, log_path: Path | None = None, cwd: Path | None = None,
        env: Mapping[str, str] | None = None, capture_stdout: bool = False,
        stdout_path: Path | None = None, stdin_bytes: bytes | None = None,
        on_line: LineCallback | None = None, timeout: float | None = None,
        cancel: threading.Event | None = None, redact: Callable[[str], str] | None = None,
        poll_interval: float = 0.2, on_stdout: Callable[[bytes], None] | None = None) -> ProcessResult:
    """Run one tool. stdout is captured in memory, written to ``stdout_path``, handed chunk by chunk to
    ``on_stdout``, or streamed as lines. A short run ended by a console control event fstk did not send is
    repeated once (see ``STATUS_CONTROL_C_EXIT``); a streamed ``on_stdout`` run is not, its chunks are gone."""
    def once() -> ProcessResult:
        return run_pipeline([args], log_path=log_path, cwd=cwd, env=env, capture_stdout=capture_stdout,
                            stdout_path=stdout_path, stdin_bytes=stdin_bytes, on_line=on_line,
                            timeout=timeout, cancel=cancel, redact=redact, poll_interval=poll_interval,
                            on_stdout=on_stdout)

    res = once()
    if interrupted_unasked(res) and res.duration_s < RETRY_INTERRUPTED_S and on_stdout is None:
        LOG.warning("%s ended with 0xC000013A (console control event) though fstk did not stop it; running it "
                    "once more", Path(str(args[0])).name)
        res = once()
    return res


#: seconds between samples of a running tool's processor and disk use; samples go to its log every minute
USAGE_EVERY_S = 30.0


class _Usage:
    """What a running tool uses: processor (all its processes, summed: 100 % = one core) and bytes read and written
    (where the system reports them; not on macOS). Written to the tool's log while it runs and summed up at the end,
    so a slow step shows whether the processor or the disk held it back (2026-12-03: the stack render ran at
    8, 16.5 and 31 frames a second on three machines, and nothing said why)."""

    def __init__(self, procs: list, every: float | None = None):
        every = USAGE_EVERY_S if every is None else every
        self.every, self.started, self.next = every, time.monotonic(), time.monotonic() + every
        self.tracked: dict[int, Any] = {}
        self.cpu: list[float] = []
        self.io0: tuple[int, int] | None = None
        self.io_last: tuple[int, int] | None = None
        self.last_line = 0.0
        try:
            import psutil

            self.psutil = psutil
            self.cores = psutil.cpu_count() or 1
            for p in procs:
                self._track(p.pid)
            self.io0 = self._io()
        except Exception:                   # usage is evidence only: never a reason for a tool run to fail
            self.psutil = None

    def _track(self, pid: int) -> None:
        if pid in self.tracked:
            return
        with contextlib.suppress(Exception):
            proc = self.psutil.Process(pid)
            proc.cpu_percent(None)          # primes the counter: the next call reports the time since
            self.tracked[pid] = proc

    def _io(self) -> tuple[int, int] | None:
        read = written = 0
        seen = False
        for proc in list(self.tracked.values()):
            with contextlib.suppress(Exception):
                io = proc.io_counters()
                read, written, seen = read + io.read_bytes, written + io.write_bytes, True
        return (read, written) if seen else None

    def maybe_sample(self, log: _Log) -> None:
        now = time.monotonic()
        if self.psutil is None or now < self.next:
            return
        self.next = now + self.every
        with contextlib.suppress(Exception):
            for proc in list(self.tracked.values()):
                with contextlib.suppress(Exception):
                    for child in proc.children(recursive=True):
                        self._track(child.pid)
            total = 0.0
            for pid, proc in list(self.tracked.items()):
                try:
                    total += proc.cpu_percent(None)
                except Exception:
                    self.tracked.pop(pid, None)
            self.cpu.append(total)
            io = self._io()
            if io is not None:
                self.io_last = io
            if now - self.last_line >= 60:
                self.last_line = now
                log.write(f"[{utc_now_iso()}] [usage] {self._text(now, latest=True)}\n")

    def _text(self, now: float, *, latest: bool = False) -> str:
        cpu = self.cpu[-1] if latest else (sum(self.cpu) / len(self.cpu))
        text = f"processor {cpu:.0f}% of {self.cores * 100}%" + ("" if latest else f" on average (peak {max(self.cpu):.0f}%)")
        if self.io0 is not None and self.io_last is not None:
            secs = max(now - self.started, 1e-6)
            read, written = (self.io_last[0] - self.io0[0]), (self.io_last[1] - self.io0[1])
            text += (f", read {read / 2**30:.1f} GiB ({read / secs / 2**20:.0f} MB/s since start), "
                     f"wrote {written / 2**30:.1f} GiB")
        return text

    def summary(self) -> str:
        """One line for the end of the run ("" when nothing was measured)."""
        if self.psutil is None or not self.cpu:
            return ""
        return self._text(time.monotonic())


def run_pipeline(commands: Sequence[Sequence[str | os.PathLike]], *, log_path: Path | None = None,
                 cwd: Path | None = None, env: Mapping[str, str] | None = None,
                 capture_stdout: bool = False, stdout_path: Path | None = None,
                 stdin_bytes: bytes | None = None, on_line: LineCallback | None = None,
                 timeout: float | None = None, cancel: threading.Event | None = None,
                 redact: Callable[[str], str] | None = None,
                 poll_interval: float = 0.2, on_stdout: Callable[[bytes], None] | None = None) -> ProcessResult:
    """Run ``cmd1 | cmd2 | ...``; stderr of every stage is logged as ``[name#i]``."""
    if sum(bool(x) for x in (capture_stdout, stdout_path, on_stdout)) > 1:
        raise ToolError("choose one of capture_stdout, stdout_path or on_stdout")
    argv = [_check_args(c) for c in commands]
    if not argv:
        raise ToolError("no commands")
    log = _Log(log_path, redact)
    names = [f"{Path(a[0]).stem}#{i}" if len(argv) > 1 else Path(a[0]).stem for i, a in enumerate(argv)]
    tail: deque[str] = deque(maxlen=TAIL_LINES)
    started = time.monotonic()
    log.write(f"\n[{utc_now_iso()}] RUN: {' | '.join(_display(a) for a in argv)}\n")
    LOG.info("RUN %s%s", " | ".join(_display(a) for a in argv)[:600], f"  (log {log_path})" if log_path else "")
    procs: list[subprocess.Popen] = []
    threads: list[threading.Thread] = []
    sink: list[bytes] | None = [] if capture_stdout else None
    out_file = stdout_path.open("wb") if stdout_path else None
    full_env = {**os.environ, **(env or {})} if env is not None else None
    try:
        for i, a in enumerate(argv):
            last = i == len(argv) - 1
            stdin = procs[-1].stdout if procs else (subprocess.PIPE if stdin_bytes is not None
                                                    else subprocess.DEVNULL)
            if last:
                stdout = out_file if out_file else subprocess.PIPE
            else:
                stdout = subprocess.PIPE
            try:
                p = subprocess.Popen(a, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, cwd=cwd,
                                     env=full_env, **_popen_kwargs())
            except OSError as exc:
                for q in procs:
                    stop_tree(q)
                raise ToolError(f"could not start {a[0]}: {exc}") from exc
            if procs and procs[-1].stdout:
                procs[-1].stdout.close()  # allow SIGPIPE to reach the producer
            procs.append(p)
            threads.append(threading.Thread(target=_pump, args=(p.stderr, names[i], log, tail, on_line, None),
                                            daemon=True, name=f"stderr-{names[i]}"))
        last_proc = procs[-1]
        if not out_file and last_proc.stdout is not None:
            threads.append(threading.Thread(target=_pump, args=(last_proc.stdout, "stdout", log, tail,
                                                                on_line, on_stdout or sink), daemon=True))
        for t in threads:
            t.start()
        if stdin_bytes is not None and procs[0].stdin:
            try:
                procs[0].stdin.write(stdin_bytes)
            except BrokenPipeError:
                pass
            finally:
                procs[0].stdin.close()
        cancelled = timed_out = False
        paused_before = PAUSE.paused_total
        usage = _Usage(procs)
        while any(p.poll() is None for p in procs):
            usage.maybe_sample(log)
            if cancel is not None and cancel.is_set():
                cancelled = True
            elif (timeout is not None and not PAUSE.is_paused
                  and time.monotonic() - started - (PAUSE.paused_total - paused_before) > timeout):
                timed_out = True
            if cancelled or timed_out:
                for p in reversed(procs):
                    PAUSE.release(p)
                    stop_tree(p)
                break
            PAUSE.sync(procs)
            time.sleep(poll_interval)
        for p in procs:
            p.wait()
        for t in threads:
            t.join(timeout=10)
        duration = time.monotonic() - started
        stage_results = [ProcessResult(argv[i], p.returncode, duration, None, [], log_path,
                                       cancelled, timed_out) for i, p in enumerate(procs)]
        failing = next((r.returncode for r in stage_results if r.returncode not in (0,)), 0)
        rc = failing if len(procs) > 1 else procs[0].returncode
        LOG.log(logging.INFO if not failing and not cancelled and not timed_out else logging.WARNING,
                "EXIT %s after %.1fs%s%s", [p.returncode for p in procs], duration,
                " (cancelled)" if cancelled else "", " (timed out)" if timed_out else "")
        log.write(f"[{utc_now_iso()}] EXIT: {[p.returncode for p in procs]} after {duration:.1f}s"
                  f"{' (cancelled)' if cancelled else ''}{' (timed out)' if timed_out else ''}\n")
        used = usage.summary()
        if used:
            log.write(f"[{utc_now_iso()}] [usage] {used}\n")
            LOG.info("usage of %s: %s", " | ".join(names), used)
        return ProcessResult(argv[-1] if len(argv) == 1 else argv[0], rc, duration,
                             b"".join(sink) if sink is not None else None, list(tail), log_path,
                             cancelled, timed_out, stage_results if len(procs) > 1 else [])
    except BaseException:
        for p in procs:
            stop_tree(p)
        raise
    finally:
        if out_file:
            out_file.close()
        log.close()


def _display(args: Sequence[str]) -> str:
    return " ".join(f'"{a}"' if (" " in a or not a) else a for a in args)
