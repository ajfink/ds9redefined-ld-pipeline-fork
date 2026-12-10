"""Delivery QC gate logic (pure), ported from v38 ``qc_report.py`` and ``scan_padfixed_black.py``.

Statuses: PASS · WARN · FAIL · ERROR · SKIP. A SKIP counts as *unverified* (a failure for the
delivery decision) unless the gate is genuinely not applicable to this deliverable (no DVD → no
absolute A/V; no 5.1 → no between-track sync or retime gaps; no SRT → no subtitle check).
Gates that fstk has not ported yet report SKIP with ``not ported`` and are therefore unverified:
the report is still produced for review, but delivery cannot be approved on it.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from fstk.core.errors import FstkError

F24 = 24000.0 / 1001.0
BLIP_MAX_S = 0.10          # one frame is 0.042 s; a little encoder slack
SEEK_WINDOW_S = 5.0
SEEK_TOLERANCE_S = 0.15
DURATION_TOLERANCE_S = 0.002
#: a lossy audio track ends on a whole codec frame (AAC: 1024 samples, 21 ms at 48 kHz) plus the encoder's
#: priming, so it may run this much past the picture; it may never be shorter
LOSSY_TAIL_S = 0.050
LOSSLESS_AUDIO = ("flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_f32le")
#: the stack master's raster; the finished picture is this minus the recorded ``quality.crop``
STACK_RASTER = (768, 484)
LD_RATES = ("44100", "48000")    # 44.1 kHz: v38 and the synced LD track; 48 kHz: audio-quality's finished track

STATUSES = ("PASS", "WARN", "FAIL", "ERROR", "SKIP")
NOT_PORTED = "not ported to fstk yet; this gate is unverified"

STANDING_WARNINGS = [
    "validate artifacts, not exit codes: Orc refresh, blackdetect and curl have all returned non-zero "
    "while reporting success - check the produced report/log/frame count",
    "reference DVDs have non-monotonic PTS: never seek them with -ss; decode sequentially and index with showinfo",
    "ffmpeg select expressions: keep each expression to <=32 terms or extraction silently mis-selects",
    "never make A/B copies as hardlinks then overwrite them in place (writes through the inode)",
    "respect the machine profile's resource limits; never run two downloaders for one item",
    "measure every episode: never copy another episode's AudioSkip, DELTA, rate or trim",
    "DVD-free deliveries can verify the capture-origin/duration model and exact audio/video endpoint, "
    "but cannot claim an external absolute A/V cross-correlation",
    "retime output gaps below the verifier's position-resolution limit remain WARN/LIMIT, not a confident PASS",
    "if input-seek audio is truncated while output-seek control succeeds, remux Matroska with "
    "-max_interleave_delta 0; this prevents audio-less clusters caused by the default 10 s interleave flush",
]


@dataclass
class Gate:
    name: str
    status: str
    detail: str = ""
    metrics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"unknown QC status {self.status!r}")

    def to_dict(self) -> dict[str, Any]:
        return {"gate": self.name, "status": self.status, "detail": self.detail, "metrics": self.metrics}


# --------------------------------------------------------------------------- A/V check chunks
AV_CHUNK_S = 15.0
AV_CHUNKS = 8


def av_check_chunks(duration_s: float, black: list[tuple[float, float, float]], *, n: int = AV_CHUNKS,
                    length: float = AV_CHUNK_S, margin: float = 20.0) -> list[dict]:
    """Chunks for the human A/V check: ``n`` windows of ``length`` s spread across the programme.

    One per equal-width bin, as close to the bin centre as possible while avoiding black (fades,
    act breaks), where lip sync cannot be judged. Short files get fewer, shorter chunks.
    """
    if duration_s <= 0:
        return []
    if duration_s <= length + 2:
        return [{"start_s": 0.0, "end_s": round(duration_s, 3), "t_s": round(duration_s / 2, 3)}]
    lo, hi = min(margin, duration_s * 0.1), duration_s - min(margin, duration_s * 0.1)
    n = max(1, min(n, int((hi - lo) // length)))
    width = (hi - lo) / n
    spans = [(float(a), float(b)) for a, b, *_ in black]

    def clear(a: float) -> bool:
        return all(b0 >= a + length or b1 <= a for b0, b1 in spans)

    out = []
    for i in range(n):
        b0, b1 = lo + i * width, lo + (i + 1) * width
        centre = (b0 + b1 - length) / 2
        best = None
        for step in range(int(width)):
            for cand in (centre - step, centre + step):
                if b0 <= cand <= b1 - min(length, width) and clear(cand):
                    best = cand
                    break
            if best is not None:
                break
        start = centre if best is None else best
        end = min(start + length, duration_s)
        out.append({"start_s": round(start, 3), "end_s": round(end, 3), "t_s": round((start + end) / 2, 3),
                    "black_free": best is not None})
    return out


# --------------------------------------------------------------------------- single black frames
#: Black in the last seconds of an episode is the end of the programme (the closing fade's last frame), not a
#: missing picture (owner 2026-12-02, after S02E12's last frame was flagged).
END_GRACE_S = 3.0


def single_black_frames(events: list[tuple[float, float, float]], *, end_s: float | None = None,
                        fps: float = F24) -> list[dict]:
    """Black that lasts about one frame. Real fades and breaks last longer; a single black frame is a picture
    missing from every capture (the stacker had nothing to show), for the reviewer to see and fix with
    Frame fixes (ADR 0004: the stack master no longer has PAD frames, so none are expected).
    With ``end_s`` (the episode's length), one in the last ``END_GRACE_S`` is marked ``at_end`` and is no error."""
    out = [{"frame": round(a * fps), "start_s": round(a, 3), "end_s": round(b, 3), "duration_s": d}
           for a, b, d in events if d <= BLIP_MAX_S]
    if end_s is not None:
        for h in out:
            h["at_end"] = h["start_s"] >= end_s - END_GRACE_S
    return out


#: A picture missing from every capture is black between two ordinary pictures; a dark programme frame sits in a
#: dark scene, its neighbours nearly as dark (Mac 2026-12-10: S03E03 frame 48826, a dark scene, was flagged as
#: missing). Grain alone does not tell them apart: the encode rings a flat black frame cut in hard (std ≈ 5 codes).
#: The largest difference, in 8-bit luma codes, between the frame's mean and either neighbour's for a dark scene.
DARK_SCENE_STEP = 12.0


def split_dark_programme(blips: list[dict], luma: dict) -> tuple[list[dict], list[dict]]:
    """(missing pictures, dark programme frames). ``luma``: decoded luma planes by frame index for each blip and its
    two neighbours. A blip without both neighbours stays missing."""
    missing, dark = [], []
    for h in blips:
        f = h["frame"]
        if not all(i in luma for i in (f - 1, f, f + 1)):
            missing.append(h)
            continue
        mean = float(luma[f].mean())
        step = max(abs(float(luma[i].mean()) - mean) for i in (f - 1, f + 1))
        row = {**h, "luma_mean": round(mean, 2), "neighbour_step": round(step, 2)}
        (dark if step <= DARK_SCENE_STEP else missing).append(row)
    return missing, dark


# --------------------------------------------------------------------------- stream inventory
def expected_raster(crop: dict | None, master: tuple[int, int] = STACK_RASTER) -> tuple[int, int]:
    """The delivered picture size: the stack raster less the crop video-quality recorded (none: uncropped).
    ``master``: the stack master's raster (Orc's NTSC raster unless measured otherwise, ADR 0016)."""
    c = crop or {}
    w, h = master
    return (w - int(c.get("left") or 0) - int(c.get("right") or 0),
            h - int(c.get("top") or 0) - int(c.get("bottom") or 0))


def stream_seconds(s: dict) -> float | None:
    """A stream's own duration: ffprobe's ``duration``, else Matroska's ``DURATION`` tag (hh:mm:ss.fff)."""
    if s.get("duration") not in (None, "", "N/A"):
        return float(s["duration"])
    tag = (s.get("tags") or {}).get("DURATION")
    if not tag:
        return None
    h, mi, sec = tag.split(":")
    return int(h) * 3600 + int(mi) * 60 + float(sec)


def stream_inventory(streams: list[dict], fmt: dict, tracks: list[str], duration_s: float,
                     chroma: str | None = None, *, video_expected: dict | None = None,
                     audio_layout: list[dict] | None = None, raster: tuple[int, int] = STACK_RASTER,
                     rate: str = "24000/1001", rate_label: str = "23.976") -> Gate:
    """``video_expected``/``audio_layout`` are what the encode and remux recorded from the output settings;
    without them (v38-era and older deliverables) the original x265 + FLAC expectations apply. ``raster`` is
    the finished picture size (``expected_raster``).

    Durations: the picture and every lossless audio track must match ``duration_s`` within
    ``DURATION_TOLERANCE_S``; a lossy track may run up to ``LOSSY_TAIL_S`` longer (whole codec frames), and the
    container (the longest stream) likewise."""
    vid = [s for s in streams if s.get("codec_type") == "video"]
    aud = [s for s in streams if s.get("codec_type") == "audio"]
    sub = [s for s in streams if s.get("codec_type") == "subtitle"]
    want_a = len(audio_layout) if audio_layout else (2 if "51" in tracks else 1)
    want_s = 1 if "srt" in tracks else 0
    problems = []

    def disp(s: dict) -> dict:
        return s.get("disposition") or {}

    def tags(s: dict) -> dict:
        return s.get("tags") or {}

    if len(vid) != 1:
        problems.append(f"video streams={len(vid)}")
    else:
        v = vid[0]
        from fstk.media.encode import chroma_spec

        spec = video_expected or chroma_spec(chroma)
        if spec.get("codec_name") and v.get("codec_name") != spec["codec_name"]:
            problems.append(f"codec={v.get('codec_name')}")
        if (spec.get("profile") and v.get("profile") != spec["profile"]) or (not video_expected and v.get("profile") != spec["profile"]):
            problems.append(f"profile={v.get('profile')}")
        if v.get("pix_fmt") != spec["pix_fmt"]:
            problems.append(f"pix_fmt={v.get('pix_fmt')}")
        if v.get("r_frame_rate") not in ((rate if "/" in rate else f"{rate}/1"), rate_label):
            problems.append(f"rate={v.get('r_frame_rate')}")
        if (v.get("width"), v.get("height")) != tuple(raster):
            problems.append(f"raster={v.get('width')}x{v.get('height')}")
        if disp(v).get("default") != 1:
            problems.append("video not default")
        if "LaserDisc" not in tags(v).get("title", ""):
            problems.append("video title missing LaserDisc provenance")
    if len(aud) != want_a:
        problems.append(f"audio streams={len(aud)} want {want_a}")
    else:
        layout = audio_layout or ([{"role": "ld", "codec_name": "flac", "channels": 2, "default": True,
                                     "title": "LD 2.0 (original Dolby Surround)"}]
                                   + ([{"role": "51", "codec_name": "flac", "channels": 6, "default": False,
                                        "title": "DVD 5.1 (retimed)"}] if want_a == 2 else []))
        for a, t in zip(aud, layout, strict=True):
            role = {"ld": "LD", "51": "5.1", "compat": "compatibility"}.get(t["role"], t["role"])
            if t["role"] == "ld" and t["codec_name"] == "flac":
                if (a.get("codec_name") != "flac" or a.get("channels") != 2 or str(a.get("sample_rate")) not in LD_RATES
                        or str(a.get("bits_per_raw_sample")) not in ("16", "24")):
                    # 24-bit since the exact-ratio resampler (fstk.media.resample); 16-bit for v38-built tracks;
                    # 48 kHz once audio-quality has finished the track
                    problems.append(f"LD track is not 44.1/48 kHz 16/24-bit FLAC stereo ({a.get('codec_name')} "
                                    f"{a.get('channels')}ch/{a.get('sample_rate')}Hz/{a.get('bits_per_raw_sample')}bit)")
            elif t["role"] == "51" and t["codec_name"] == "flac" and not audio_layout:
                if (a.get("codec_name") != "flac" or a.get("channels") != 6 or str(a.get("sample_rate")) != "48000"
                        or str(a.get("bits_per_raw_sample")) != "24"):
                    problems.append(f"5.1 track wrong: {a.get('codec_name')} {a.get('channels')}ch/"
                                    f"{a.get('sample_rate')}Hz/{a.get('bits_per_raw_sample')}bit")
            elif a.get("codec_name") != t["codec_name"] or int(a.get("channels") or 0) != t["channels"]:
                problems.append(f"{role} track is {a.get('codec_name')} {a.get('channels')}ch, expected "
                                f"{t['codec_name']} {t['channels']}ch")
            if disp(a).get("default") != (1 if t["default"] else 0):
                problems.append(f"{role} is not the default track" if t["default"] else f"{role} must be non-default")
            if tags(a).get("language") != "eng":
                problems.append(f"{role} missing language=eng")
            if tags(a).get("title") != t["title"]:
                problems.append(f"{role} track title is missing or unexpected")
    if len(sub) != want_s:
        problems.append(f"subtitle streams={len(sub)} want {want_s}")
    elif sub:
        s0 = sub[0]
        if s0.get("codec_name") != "subrip":
            problems.append(f"subtitle codec={s0.get('codec_name')} (wanted SubRip)")
        if disp(s0).get("default") != 0:
            problems.append("subtitles must be non-default")
        if tags(s0).get("language") != "eng":
            problems.append("subtitle missing language=eng")
        if tags(s0).get("title") != "English SDH (retimed)":
            problems.append("subtitle title is missing or unexpected")
    dur = float(fmt.get("duration") or 0.0)
    lossy = False
    for s in [*vid, *aud]:
        sd = stream_seconds(s)
        if s.get("codec_type") == "audio" and s.get("codec_name") not in LOSSLESS_AUDIO:
            lossy = True
            if sd is not None and not (-DURATION_TOLERANCE_S <= sd - duration_s <= LOSSY_TAIL_S):
                problems.append(f"{s.get('codec_name')} track duration {sd:.3f} s is outside manifest {duration_s:.3f} s "
                                f"(-{DURATION_TOLERANCE_S * 1000:.0f}/+{LOSSY_TAIL_S * 1000:.0f} ms)")
        elif sd is not None and abs(sd - duration_s) > DURATION_TOLERANCE_S:
            problems.append(f"{s.get('codec_type')} {s.get('codec_name')} duration {sd:.3f} s != manifest {duration_s:.3f} s")
    over = dur - duration_s
    if not (abs(over) <= DURATION_TOLERANCE_S or (lossy and 0 < over <= LOSSY_TAIL_S)):
        problems.append(f"container duration {dur} != manifest {duration_s}")
    summary = {"video": len(vid), "audio": len(aud), "subtitle": len(sub), "duration_s": dur,
               "size_bytes": int(fmt.get("size") or 0)}
    if problems:
        return Gate("stream inventory", "FAIL", "; ".join(problems), summary)
    return Gate("stream inventory", "PASS",
                f"1 video {(video_expected or {}).get('codec_name', 'hevc')} {raster[0]}x{raster[1]} {rate_label}, {len(aud)} audio "
                f"(LD default), {len(sub)} subtitle, "
                f"{dur:.6f}s, {fmt.get('size')} bytes", summary)


# --------------------------------------------------------------------------- seekability
def seek_points(duration_s: float, window_s: float = SEEK_WINDOW_S) -> list[float] | None:
    """Centre a full window inside each timeline quarter (v38); None if the file is too short."""
    quarter = duration_s / 4.0
    if quarter < window_s:
        return None
    return [i * quarter + (quarter - window_s) / 2.0 for i in range(4)]


def seekability(duration_s: float, audio_count: int,
                decode: Callable[[int, float, float, bool], float],
                *, window_s: float = SEEK_WINDOW_S, tolerance_s: float = SEEK_TOLERANCE_S) -> Gate:
    """Input-seek and output-seek control decodes at four points for every audio track."""
    name = "audio seekability"
    if audio_count < 1:
        return Gate(name, "FAIL", "deliverable contains no audio streams to seek-test")
    points = seek_points(duration_s, window_s)
    if points is None:
        return Gate(name, "ERROR", f"duration {duration_s:.3f}s is too short for a {window_s:.1f}s window "
                                   "inside each timeline quarter")
    samples, failures = [], []
    for stream in range(audio_count):
        for at in points:
            try:
                got_in = decode(stream, at, window_s, True)
            except FstkError as exc:
                return Gate(name, "ERROR", f"{exc}. If this is Matroska, keep the suspect file, remux with "
                                           "-max_interleave_delta 0, and rerun QC")
            try:
                got_out = decode(stream, at, window_s, False)
            except FstkError as exc:
                return Gate(name, "ERROR", str(exc))
            samples.append({"stream": stream, "at_s": round(at, 1), "input_s": got_in, "control_s": got_out})
            if abs(got_in - window_s) > tolerance_s:
                failures.append(f"a:{stream}@{at:.1f}s input seek decoded {got_in:.3f}s (wanted {window_s:.3f}s)")
            if abs(got_out - window_s) > tolerance_s:
                failures.append(f"a:{stream}@{at:.1f}s output-seek control decoded {got_out:.3f}s "
                                f"(wanted {window_s:.3f}s)")
    if failures:
        detail = "; ".join(failures)
        if any("input seek" in f for f in failures):
            detail += (". Likely Matroska interleave/index defect: re-remux with -max_interleave_delta 0, "
                       "then rerun QC")
        return Gate(name, "FAIL", detail, {"samples": samples})
    return Gate(name, "PASS", f"{audio_count} audio track(s), 4 points each; input and output seeks decoded "
                              f"{window_s:.1f}s windows (±{tolerance_s:.2f}s)", {"samples": samples})


# --------------------------------------------------------------------------- subtitles
def parse_srt(text: str) -> tuple[int, list[float], list[float], bool, bool]:
    items = re.findall(r"(?m)^\s*(\d+)\s*\n(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})", text)

    def sec(t: str) -> float:
        h, m, rest = t.split(":")
        s, ms = rest.split(",")
        return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000

    starts = [sec(a) for _, a, _ in items]
    ends = [sec(b) for _, _, b in items]
    seq = all(int(items[i][0]) == i + 1 for i in range(len(items)))
    mono = all(starts[i] <= starts[i + 1] for i in range(len(starts) - 1)) if len(starts) > 1 else True
    return len(items), starts, ends, seq, mono


def subtitle_timeline(srt_text: str | None, duration_s: float, recorded_cues: int | None) -> Gate:
    name = "subtitle timeline"
    if srt_text is None:
        return Gate(name, "FAIL", "retimed SRT file not found; cannot verify the requested subtitle track")
    n, starts, ends, seq, mono = parse_srt(srt_text)
    if not starts:
        return Gate(name, "FAIL", "retimed SRT has no cues")
    in_range = min(starts) >= 0 and max(ends) <= duration_s + 1e-6
    detail = f"{n} cues, monotonic={mono}, sequential={seq}, {min(starts):.3f}..{max(ends):.3f}s"
    if recorded_cues is not None and n != recorded_cues:
        return Gate(name, "FAIL", detail + f"; manifest says {recorded_cues}")
    if not (mono and seq and in_range):
        return Gate(name, "FAIL", detail + f", in_range={in_range}")
    return Gate(name, "PASS", detail, {"cues": n})


# --------------------------------------------------------------------------- retime gaps
def retime_gap_status(report: dict | None, has_fiveone: bool, accepted: dict | None = None) -> tuple[str, str]:
    """Sub-resolution/legacy gap evidence stays visibly non-PASS (v38 verbatim).

    ``accepted``: the person's approval of the ``retime-audio`` review, bound to this very report (``actor``, ``utc``,
    ``note``). Edits that did not line up are then a WARN that says who accepted them, never a PASS."""
    if not has_fiveone:
        return "SKIP", "no retimed DVD 5.1 track in this deliverable"
    if report is None:
        return "WARN", "retime output-gap verification report is missing; gap positions are unverified"
    status = report.get("status")
    gaps = report.get("gaps")
    if not isinstance(gaps, list):
        return "ERROR", "retime output-gap verification report has no gap-results array"
    if status == "PASS" and all(row.get("status") == "PASS" for row in gaps):
        return "PASS", f"{len(gaps)} inserted gaps independently matched output silence"
    if status == "LIMIT" or any(row.get("status") == "LIMIT" for row in gaps):
        limited = sum(row.get("status") == "LIMIT" for row in gaps)
        return "WARN", f"{limited} sub-resolution gap(s) remain LIMIT/unverified; see verification report"
    if status == "FAIL" or any(row.get("status") == "FAIL" for row in gaps):
        failed = sum(row.get("status") == "FAIL" for row in gaps)
        if accepted:
            who = str(accepted.get("actor") or "the operator").split("@")[0]
            when = str(accepted.get("utc") or "")[:10]
            note = str(accepted.get("note") or "").strip()
            return "WARN", (f"{failed} retime edit(s) did not line up; accepted by {who} on {when}"
                            + (f": {note!r}" if note else "") + " (retime-audio review)")
        return "FAIL", f"{failed} retime output gap(s) disagree with the plan"
    return "ERROR", f"unsupported retime output-gap verification status: {status!r}"


# --------------------------------------------------------------------------- summary
def allowed_skips(*, dvd_available: bool | None, tracks: list[str]) -> set[str]:
    allowed = set()
    if dvd_available is False:
        allowed.add("absolute A/V")
    if "51" not in tracks:
        allowed.update(("between-track sync", "retime output gaps"))
    if "srt" not in tracks:
        allowed.add("subtitle timeline")
    return allowed


def summarize(gates: list[Gate], allowed: set[str]) -> dict[str, Any]:
    unverified = [g.name for g in gates if g.status == "SKIP" and g.name not in allowed]
    failed = [g.name for g in gates if g.status in ("FAIL", "ERROR")]
    return {"pass": sum(g.status == "PASS" for g in gates), "warn": sum(g.status == "WARN" for g in gates),
            "skip": sum(g.status == "SKIP" for g in gates), "fail": len(failed) + len(unverified),
            "failed_gates": failed, "unverified_gates": unverified}


def black_review_intervals(blips: list[dict]) -> list[dict]:
    return [{"id": f"black-f{h['frame']}", "gate": "full decode + single black frames",
             "start_s": max(0.0, h["start_s"] - 2.0), "end_s": h["end_s"] + 2.0,
             "reason": "a single black frame (a picture missing from every capture): fix it with Frame fixes",
             "metrics": h} for h in blips]


def retime_review_intervals(report: dict | None) -> list[dict]:
    out = []
    for row in (report or {}).get("gaps", []) or []:
        if row.get("status") not in ("FAIL", "LIMIT"):
            continue
        try:
            start, end = float(row.get("expected_start_s")), float(row.get("expected_end_s"))
        except (TypeError, ValueError):
            continue
        out.append({"id": f"retime-gap-{row.get('label', 'unknown')}", "gate": "retime output gaps",
                    "start_s": start, "end_s": end, "reason": "retimed audio gap verification needs review",
                    "metrics": row})
    return out


def render_markdown(title: str, deliverable: str, gates: list[Gate], summary: dict[str, Any]) -> str:
    lines = [f"# {title} - delivery QC", "", f"- deliverable: `{deliverable}`", "",
             "| gate | status | detail |", "|---|---|---|"]
    lines += [f"| {g.name} | {g.status} | {g.detail.replace('|', '/')} |" for g in gates]
    lines += ["", f"**{summary['pass']} pass, {summary['warn']} warn, {summary['skip']} skip, "
                  f"{summary['fail']} fail/unverified**", "", "## Standing warnings", ""]
    lines += [f"- {w}" for w in STANDING_WARNINGS]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- A/V pre-screen
PRESCREEN = {"constant_ms": 20.0, "slope_ppm": 10.0, "rms_ms": 15.0, "window_ms": 30.0}


def av_prescreen(av: dict | None, chunks: list[dict]) -> dict:
    """Advice for the human A/V check from the DVD cross-correlation (never an approval).

    ``confident`` only when the absolute fit is tight (±20 ms, ±10 ppm, rms ≤ 15 ms — well inside the
    ±100/±30/≤40 hard gates) **and** every fit window that overlaps a chunk agrees with the fit within
    30 ms. The review window then pre-marks the chunks "in sync" for the reviewer to confirm by eye; a
    no-DVD episode (no measurement) always gets the full manual check.
    """
    if not av or "rows" not in av:
        return {"available": False, "confident": False, "reason": "no DVD cross-correlation for this episode"}
    reasons = []
    if abs(av["constant_ms"]) > PRESCREEN["constant_ms"]:
        reasons.append(f"constant {av['constant_ms']:+.1f} ms")
    if abs(av["slope_ppm"]) > PRESCREEN["slope_ppm"]:
        reasons.append(f"slope {av['slope_ppm']:+.1f} ppm")
    if av["rms_ms"] > PRESCREEN["rms_ms"]:
        reasons.append(f"rms {av['rms_ms']:.1f} ms")
    per_chunk = []
    for c in chunks:
        near = [r for r in av["rows"]
                if r["out_time_s"] < c["end_s"] and r["out_time_s"] + r["window_duration_s"] > c["start_s"]]
        worst = max((abs(r["av_ms"] - av["constant_ms"]) for r in near), default=None)
        per_chunk.append({"start_s": c["start_s"], "windows": len(near), "worst_local_ms": worst})
        if worst is None:
            reasons.append(f"no fit window under the chunk at {c['start_s']:.0f} s")
        elif worst > PRESCREEN["window_ms"]:
            reasons.append(f"chunk at {c['start_s']:.0f} s: local {worst:.0f} ms from the fit")
    return {"available": True, "confident": not reasons, "reason": "; ".join(reasons) or "tight fit, every chunk agrees",
            "chunks": per_chunk, "limits": PRESCREEN}
