"""The lossless intermediate: the finished chain's frames written once to FFV1 while video-quality reads them.

Video-quality already runs the whole chain (the QTGMC repairs make it the slow part) to measure it. With the
lossless intermediate on, the same y4m stream goes to an FFmpeg FFV1 writer as it is read, and the finishing
script (and so the encode) reads that file instead of running the chain a second time.

A scan that is interrupted and continued (``ScanCheckpoint``) leaves one segment per run: segment files are
named by their first frame, trimmed to where the next run continued, and joined by stream copy at the end. Any
segment that cannot be proven complete makes the whole intermediate unusable for this run (the encode then reads
the chain as before; nothing is guessed).
"""
from __future__ import annotations

import contextlib
import subprocess
from pathlib import Path

from fstk.core.errors import ArtifactError
from fstk.tools import process

#: Intra-only FFV1 (every frame a keyframe, so any frame boundary is a clean cut), with slice CRCs.
FFV1_ARGS = ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "16", "-slicecrc", "1"]


class SegmentWriter:
    """``tee`` for ``VapourSynth.iter_planes``: writes every frame from index ``write_from`` on to ``path``."""

    def __init__(self, ffmpeg: str | Path, path: Path, *, first_index: int, write_from: int,
                 log: Path | None = None):
        self.ffmpeg, self.path, self.log = str(ffmpeg), Path(path), log
        self.index, self.write_from = first_index, write_from
        self.header: bytes | None = None
        self.proc: subprocess.Popen | None = None
        self.written = 0
        self._err = None

    def __call__(self, kind: str, data: bytes) -> None:
        if kind == "header":
            self.header = data
            return
        n, self.index = self.index, self.index + 1
        if n < self.write_from:
            return
        if self.proc is None:
            self._start()
        try:
            self.proc.stdin.write(data)
        except (BrokenPipeError, OSError) as exc:
            raise ArtifactError(f"the lossless writer stopped at frame {n}: {exc}") from None
        self.written += 1

    def _start(self) -> None:
        if self.header is None:
            raise ArtifactError("lossless writer: no y4m header before the first frame")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._err = open(self.log, "ab") if self.log else subprocess.DEVNULL  # noqa: SIM115
        self.proc = subprocess.Popen([self.ffmpeg, "-y", "-hide_banner", "-nostdin", "-v", "error",
                                      "-f", "yuv4mpegpipe", "-i", "-", *FFV1_ARGS, "-f", "matroska", str(self.path)],
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self._err,
                                     **process._popen_kwargs())
        self.proc.stdin.write(self.header)

    def close(self) -> int:
        """Finish the file; the FFmpeg exit code (0 also when nothing was written)."""
        if self.proc is None:
            return 0
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        code = self.proc.wait()
        if self._err not in (None, subprocess.DEVNULL):
            self._err.close()
        return code

    def abort(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        if self._err not in (None, subprocess.DEVNULL):
            with contextlib.suppress(OSError):
                self._err.close()


def segments(folder: Path) -> list[tuple[int, Path]]:
    """(first frame, file) of every segment in ``folder``, in order."""
    out = []
    for p in Path(folder).glob("seg-*.mkv"):
        with contextlib.suppress(ValueError):
            out.append((int(p.stem.split("-", 1)[1]), p))
    return sorted(out)


def frame_count(ff, path: Path, *, expected: int | None = None) -> int:
    """Pictures in an FFV1 segment or intermediate. Every FFV1 frame is its own packet (``-g 1``), so the packets are
    counted, which reads the container only; a count that does not match ``expected`` is confirmed by decoding.
    The Mac's 2026-12-08 bundle: ``ffprobe -count_frames`` decoded the joined intermediate on one thread for 21 min
    (CP166, as CP147 did for the stack master and the encode)."""
    try:
        packets = ff.count_packets(path)
    except Exception:
        packets = None
    if packets is not None and (expected is None or packets == expected):
        return packets
    return ff.count_frames(path)


def prepare_resume(ff, folder: Path, resume_at: int) -> bool:
    """Make the segments cover exactly frames 0 … ``resume_at``-1 (trim the last one by stream copy). False when
    they cannot (a gap, or a segment shorter than needed): the caller then gives up the intermediate."""
    expected = 0
    for start, path in segments(folder):
        if start >= resume_at:
            path.unlink(missing_ok=True)                    # written past the checkpoint: redone by this run
            continue
        if start != expected:
            return False
        need = resume_at - start
        try:
            have = frame_count(ff, path)
        except Exception:
            return False
        nxt = [s for s, _ in segments(folder) if start < s < resume_at]
        want = (nxt[0] - start) if nxt else need
        if have < want:
            return False
        if have > want:
            trimmed = path.with_name(path.stem + ".trim.mkv")
            res = ff.run(["-y", "-v", "error", "-i", str(path), "-map", "0:v:0", "-c", "copy", "-frames:v", str(want),
                          str(trimmed)], name="lossless-trim")
            if res.returncode != 0 or frame_count(ff, trimmed, expected=want) != want:
                trimmed.unlink(missing_ok=True)
                return False
            trimmed.replace(path)
        expected = start + want
    return expected == resume_at


def join(ff, folder: Path, out: Path, frames: int) -> Path:
    """Join the segments into ``out`` (stream copy) and prove it has exactly ``frames`` frames."""
    parts = segments(folder)
    if not parts or parts[0][0] != 0:
        raise ArtifactError("lossless intermediate: the segments do not start at frame 0")
    tmp = out.with_name(out.stem + ".tmp.mkv")
    if len(parts) == 1:
        parts[0][1].replace(tmp)
    else:
        listing = folder / "segments.txt"
        listing.write_text("".join(f"file '{p.as_posix()}'\n" for _, p in parts), encoding="utf-8")
        res = ff.run(["-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing), "-map", "0:v:0",
                      "-c", "copy", str(tmp)], name="lossless-join")
        if res.returncode != 0:
            tmp.unlink(missing_ok=True)
            raise ArtifactError(f"lossless intermediate: joining the segments failed ({res.describe()})")
    got = frame_count(ff, tmp, expected=frames)
    if got != frames:
        tmp.unlink(missing_ok=True)
        raise ArtifactError(f"lossless intermediate has {got} frames, the chain has {frames}")
    tmp.replace(out)
    return out


def source_script(path: Path, chain_sha: str) -> str:
    """The script the finishing builds on when the intermediate exists: the FFV1 file, read frame-exactly.
    ``# fstk-lossless-of-chain-sha256`` names the chain it was rendered from (the encode refuses a stale one)."""
    return "\n".join([f"# fstk-lossless-of-chain-sha256: {chain_sha}",
                      "import vapoursynth as vs",
                      "core = vs.core",
                      f"out = core.bs.VideoSource({str(path)!r})",
                      "out.set_output()", ""])


def chain_sha_of(script_text: str) -> str:
    for line in script_text.splitlines():
        if line.startswith("# fstk-lossless-of-chain-sha256:"):
            return line.split(":", 1)[1].strip()
    return ""
