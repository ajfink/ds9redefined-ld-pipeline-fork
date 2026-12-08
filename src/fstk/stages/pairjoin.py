"""``pair-join``: a two-part story's approved Part I and Part II joined into one delivered file (ADR 0008 option C).

The owner, 2026-12-08: "The individual episode outputs of episodes I and II are fine; but they weren't combined into
one video clip, which is the goal for dual-episodes." Each part is still made, checked and approved on its own; this
step runs last in Part II's delivery and puts the two approved files end to end, stream copy only, with a chapter at
the start of each part. Part II's LD-only front (recap, its own main title) was already trimmed because the DVD
carries straight on from Part I, so the joined file plays like the DVD's feature.

Nothing is re-encoded, so the join can only be made of files whose streams match: the same streams in the same
order with the same codecs and formats, and the same video parameter sets (VPS/SPS/PPS: x265 writes them once, in the
file header, so a Part II with different ones would not decode after the join; the header's x265 option text may
differ and does not matter, and so may a pixel aspect ratio a fraction of a percent apart, see
``SAR_TOLERANCE``). A mismatch stops the step with what
differs. The result is checked: the same stream layout as Part I, a video packet count equal to the two parts'
frames, a duration equal to theirs, a full decode without errors, and every subtitle cue of both parts.
"""
from __future__ import annotations

import itertools
import os
from pathlib import Path

from fstk.core.errors import ArtifactError, FstkError, GateError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json
from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_now_iso

from .base import Stage, StepOutput, StepPlan, register
from .remux import _UNSAFE, SERIES_FILE_NAMES

#: stream fields that must agree for a stream-copy join (anything else, e.g. bit rate or a FLAC header's sample
#: count, may differ between the parts)
MATCH_FIELDS = {"video": ("codec_name", "profile", "width", "height", "pix_fmt", "r_frame_rate", "field_order",
                          "color_range", "color_space", "color_transfer", "color_primaries"),
                "audio": ("codec_name", "sample_rate", "channels", "channel_layout", "sample_fmt", "bits_per_raw_sample"),
                "subtitle": ("codec_name",)}
DURATION_TOLERANCE_S = 0.25
TIMING_TOLERANCE_S = 0.0015          # Matroska keeps millisecond times: a moved picture may round 1 ms the other way
NULL_MUXER_NOTE = "non monotonically increasing dts to muxer"
#: two parts whose SPS differ only in the pixel aspect ratio (each episode's own measurement, e.g. Caretaker Part I
#: 3131:2410 and Part II 682:525, 0.02 % apart) are joined if the ratios are this close: the joined file shows
#: Part II with Part I's ratio, a difference nobody can see. Further apart, the picture would look stretched.
SAR_TOLERANCE = 0.005


def joined_stem(first: EpisodeId, second: EpisodeId, title: str | None) -> str:
    """"Voyager - S01E01-E02 - Caretaker - LD": both parts' codes and the story's title (``sources.pair.title``)."""
    series = SERIES_FILE_NAMES.get(first.series, first.series)
    code = f"{first.code}-E{second.code.split('E')[-1]}" if first.season == second.season else \
        f"{first.code}-{second.code}"
    clean = " ".join(str(title or "").translate(_UNSAFE).split()).strip(" .")
    return " - ".join(p for p in (series, code, clean, "LD") if p)


#: HEVC NAL unit types a decoder needs from the header: VPS, SPS, PPS. The header also carries x265's own
#: "info" SEI (type 39): its build and full option text, which differs between two encodes with identical
#: parameter sets (Flex 2026-12-08, Caretaker: the whole-header hashes differed and the join was refused)
HEVC_PARAMETER_SETS = {32: "VPS", 33: "SPS", 34: "PPS"}


def hexdump_bytes(text: str) -> bytes:
    """The bytes of ffprobe's ``-show_data`` hex dump (``00000000: 0101 6000 …  ascii``)."""
    out = bytearray()
    for line in (text or "").splitlines():
        if len(line) > 10 and line[8:10] == ": ":
            out += bytes.fromhex(line[10:49].replace(" ", ""))
    return bytes(out)


def hvcc_nal_units(extradata: bytes) -> list[tuple[int, bytes]]:
    """(NAL unit type, NAL unit) of every unit in an ``hvcC`` record (ISO/IEC 14496-15), in order."""
    if len(extradata) < 23 or extradata[0] != 1:
        raise ValueError("not an hvcC record")
    units, pos = [], 23
    for _ in range(extradata[22]):
        kind = extradata[pos] & 0x3F
        count = int.from_bytes(extradata[pos + 1:pos + 3], "big")
        pos += 3
        for _ in range(count):
            size = int.from_bytes(extradata[pos:pos + 2], "big")
            units.append((kind, extradata[pos + 2:pos + 2 + size]))
            pos += 2 + size
    if pos > len(extradata):
        raise ValueError("hvcC record is cut short")
    return units


def parameter_set_differences(a: bytes, b: bytes) -> list[str]:
    """What a decoder of the joined file would get wrong: the VPS/SPS/PPS of two HEVC headers that differ.
    A header that is not ``hvcC`` (another codec) is compared whole."""
    try:
        ua, ub = hvcc_nal_units(a), hvcc_nal_units(b)
    except ValueError:
        return [] if a == b else ["the video headers differ"]
    issues = []
    for kind, name in HEVC_PARAMETER_SETS.items():
        if [u for k, u in ua if k == kind] != [u for k, u in ub if k == kind]:
            issues.append(f"the video's {name} differs")
    return issues


def stream_signature(streams: list[dict]) -> list[dict]:
    """What has to match per stream, in order."""
    out = []
    for s in streams:
        kind = s.get("codec_type")
        out.append({"type": kind, **{f: s.get(f) for f in MATCH_FIELDS.get(kind, ("codec_name",))}})
    return out


def signature_mismatches(a: list[dict], b: list[dict]) -> list[str]:
    if len(a) != len(b):
        return [f"Part I has {len(a)} streams, Part II {len(b)}"]
    issues = []
    for n, (x, y) in enumerate(zip(a, b, strict=True)):
        for key in x:
            if x[key] != y[key]:
                issues.append(f"stream {n} ({x['type']}) {key}: Part I {x[key]!r}, Part II {y[key]!r}")
    return issues


def chapters_metadata(title: str, parts: list[tuple[str, float]]) -> str:
    """An FFMETADATA1 document: the story's title and a chapter at the start of each part (ms timebase)."""
    def esc(text: str) -> str:
        return "".join("\\" + c if c in "=;#\\\n" else c for c in text)

    lines = [";FFMETADATA1", f"title={esc(title)}"]
    start = 0.0
    for name, dur in parts:
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(start * 1000)}",
                  f"END={round((start + dur) * 1000)}", f"title={esc(name)}"]
        start += dur
    return "\n".join(lines) + "\n"


def concat_list(paths: list[Path]) -> str:
    """The concat demuxer's list (single quotes escaped as the demuxer expects)."""
    return "ffconcat version 1.0\n" + "".join("file '" + str(p).replace("'", "'\\''") + "'\n" for p in paths)


def count_srt_cues(ff, path: Path) -> int | None:
    """Subtitle packets of the first subtitle stream (None: there is none)."""
    try:
        return ff.count_packets(path, "s:0")
    except FstkError:
        return None


@register
class PairJoin(Stage):
    id = "pair-join"
    title = "Join the two parts"
    description = ("Put the approved Part I and Part II of a two-part story end to end in one file (stream copy, a "
                   "chapter per part), and check it.")
    writes_artifacts = ("pair_joined",)
    deliverable = True
    resource = "prep"

    def _parts(self, ctx) -> tuple[EpisodeId, EpisodeId, str, object]:
        from fstk.workflow.engine import EpisodeWorkspace
        from fstk.workspace.episodes import pair_of

        m = ctx.manifest
        link = pair_of(m)
        if not link or int(link.get("part", 0)) != 2:
            raise GateError("only Part II of a linked two-part story is joined")
        first, second = (EpisodeId.parse(p) for p in link["parts"])
        try:
            m1 = EpisodeWorkspace(ctx.profile, first).store.load()
        except FstkError as exc:
            raise GateError(f"Part I ({first}) cannot be read here: {exc}") from None
        return first, second, str(link.get("title") or m.title or ""), m1

    def plan(self, ctx, params):
        m = ctx.manifest
        first, second, title, m1 = self._parts(ctx)
        from .qc import _deliverable_key

        def approved_file(man, ep) -> tuple[Path, int]:
            if not man.is_set("qc.video_md5"):
                raise GateError(f"{ep}'s delivery is not approved yet (the A/V check after its QC); the parts are "
                                "joined once both are approved")
            spec = man.artifact(_deliverable_key(man))
            if not spec:
                raise GateError(f"{ep} has no delivered file recorded")
            path = Path(spec["path"]) if "path" in spec else ctx.profile.root(spec["root"], ep) / spec["name"]
            if not path.is_file():
                raise GateError(f"{ep}'s delivered file is not on this machine: {path}")
            size = path.stat().st_size
            want = man.get("qc.delivered_bytes")
            if isinstance(want, int) and want and size != want:
                raise GateError(f"{path.name} is {size:,} bytes; its approved QC recorded {want:,}. Is it the "
                                "approved file?")
            return path, size

        p1, s1 = approved_file(m1, first)
        p2, s2 = approved_file(m, second)
        stem = joined_stem(first, second, title)
        out_dir = ctx.root("out")
        out, version = out_dir / f"{stem}.mkv", 1
        while out.exists():                       # a stopped or refused join's .tmp.mkv is its own: the run replaces it
            version += 1
            out = out_dir / f"{stem}-r{version}.mkv"
        report = ctx.root("reports") / ("pair-join.json" if version == 1 else f"pair-join-r{version}.json")
        from .base import SpaceNeed

        return StepPlan(self.id, params, inputs=[p1, p2], outputs=[out, report],
                        space=SpaceNeed("out", (s1 + s2) / 2**30, "the two approved parts, stream copied"),
                        summary=f"{p1.name} + {p2.name} → {out.name}",
                        data={"first": str(p1), "second": str(p2), "out": str(out), "report": str(report),
                              "tmp": str(out.with_name(out.stem + ".tmp.mkv")), "title": title,
                              "frames": [int(m1.require("video.frames")), int(m.require("video.frames"))],
                              "durations": [float(m1.require("video.duration_s")),
                                            float(m.require("video.duration_s"))],
                              "parts": [str(first), str(second)]})

    def run(self, ctx, plan):
        d = plan.data
        ff = ctx.tool("ffmpeg")
        p1, p2, out, tmp = Path(d["first"]), Path(d["second"]), Path(d["out"]), Path(d["tmp"])
        ctx.report(0.02, "comparing the two parts' streams")
        probes = [ff._probe_json(["-show_streams", "-show_format"], p, what="streams") for p in (p1, p2)]
        sig = [stream_signature(pr.get("streams") or []) for pr in probes]
        issues = signature_mismatches(*sig)
        if not issues:
            heads = [hexdump_bytes(((ff._probe_json(["-select_streams", "v:0", "-show_streams", "-show_data"], p,
                                                    what="video header").get("streams") or [{}])[0])
                                   .get("extradata") or "") for p in (p1, p2)]
            issues = parameter_set_differences(*heads)
            if issues == ["the video's SPS differs"]:
                same, note = self._only_aspect_differs(ctx, ff, (p1, p2), probes)
                if same:
                    issues = []
                    d["aspect_note"] = note
                    ctx.report(None, note)
                elif note:
                    issues = [f"the video's SPS differs: {note}"]
        if issues:
            raise GateError("the two parts cannot be joined without re-encoding: " + "; ".join(issues[:6]))
        work = ctx.root("reports") / "pair-join"
        work.mkdir(parents=True, exist_ok=True)
        listing, meta = work / "parts.ffconcat", work / "chapters.txt"
        atomic_write_bytes(listing, concat_list([p1, p2]).encode("utf-8"))
        durs = [float((pr.get("format") or {}).get("duration") or 0) for pr in probes]
        atomic_write_bytes(meta, chapters_metadata(d["title"], [("Part I", durs[0]), ("Part II", durs[1])])
                           .encode("utf-8"))
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.unlink(missing_ok=True)
        ctx.check_cancel()
        ctx.report(0.05, "joining (stream copy)")
        # the concat demuxer does not keep the tracks' default flags (Flex 2026-12-08: the joined file lost the
        # video's), so each track gets Part I's, explicitly
        flags = []
        for n, st in enumerate(probes[0].get("streams") or []):
            flags += [f"-disposition:{n}", "default" if (st.get("disposition") or {}).get("default") else "0"]
        res = ff.run(["-y", "-loglevel", "warning", "-f", "concat", "-safe", "0", "-i", str(listing),
                      "-i", str(meta), "-map", "0", "-map_metadata", "1", "-map_chapters", "1", "-c", "copy",
                      *flags, "-max_interleave_delta", "0", str(tmp)], name="pair-join", cancel=ctx.cancel)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise ArtifactError(f"the join produced no file ({res.describe()})")
        ctx.check_cancel()
        ctx.report(0.15, "checking the joined file")
        checks = self._check(ctx, ff, d, tmp, probes, durs)
        problems = [c["detail"] for c in checks if not c["ok"]]
        atomic_write_json(d["report"], {"schema": "fstk-pair-join-v1", "created_utc": utc_now_iso(),
                                        "episode": str(ctx.episode), "parts": d["parts"],
                                        "aspect": d.get("aspect_note") or "the same in both parts",
                                        "inputs": [str(p1), str(p2)], "output": str(out), "checks": checks,
                                        "status": "PASS" if not problems else "FAIL"})
        if not problems:
            os.replace(tmp, out)
        result = StepOutput(report=Path(d["report"]))
        result.data["issues"] = problems
        if not problems:
            result.artifacts["pair_joined"] = {"root": "out", "name": out.name}
            result.notes.append(f"{out.name}: Part I + Part II, {sum(durs) / 60:.1f} min, chapters at each part")
        return result

    def _only_aspect_differs(self, ctx, ff, parts, probes) -> tuple[bool, str]:
        """Whether two HEVC headers differ only in the pixel aspect ratio of the SPS's VUI.

        One second of each part is copied with the same ratio written into its SPS (``hevc_metadata``, no decode);
        if the VPS/SPS/PPS are then identical, the ratio was the only difference. Returns (joinable, what to say)."""
        def sar(probe) -> str:
            v = next((x for x in probe.get("streams") or [] if x.get("codec_type") == "video"), {})
            return str(v.get("sample_aspect_ratio") or "")

        work = ctx.root("reports") / "pair-join"
        work.mkdir(parents=True, exist_ok=True)
        sets = []
        for n, path in enumerate(parts, start=1):
            probe_out = work / f"part{n}-aspect-probe.mkv"
            probe_out.unlink(missing_ok=True)
            res = ff.run(["-y", "-loglevel", "error", "-i", str(path), "-map", "0:v:0", "-t", "1", "-c", "copy",
                          "-bsf:v", "hevc_metadata=sample_aspect_ratio=1/1", str(probe_out)],
                         name=f"pair-join-aspect-{n}", cancel=ctx.cancel)
            if not probe_out.is_file():
                return False, f"could not check whether only the aspect ratio differs ({res.describe()})"
            head = hexdump_bytes(((ff._probe_json(["-select_streams", "v:0", "-show_streams", "-show_data"],
                                                  probe_out, what="video header").get("streams") or [{}])[0])
                                 .get("extradata") or "")
            probe_out.unlink(missing_ok=True)
            try:
                sets.append([(k, u) for k, u in hvcc_nal_units(head) if k in HEVC_PARAMETER_SETS])
            except ValueError as exc:
                return False, f"could not read the checked header ({exc})"
        if sets[0] != sets[1]:
            return False, "more than the pixel aspect ratio"
        a, b = sar(probes[0]), sar(probes[1])
        try:
            ra, rb = (int(x) / int(y) for x, y in (r.split(":") for r in (a, b)))
        except (ValueError, ZeroDivisionError):
            return True, "the two parts' SPS differ only in the pixel aspect ratio; the joined file uses Part I's"
        gap = abs(ra - rb) / ra
        if gap > SAR_TOLERANCE:
            return False, (f"the pixel aspect ratio is {a} in Part I and {b} in Part II ({gap:.2%} apart): Part II "
                           "would look stretched in the joined file")
        return True, (f"pixel aspect ratio {a} (Part I) and {b} (Part II), {gap:.3%} apart: the joined file shows "
                      "both with Part I's")

    def _check(self, ctx, ff, d, joined: Path, probes, durs) -> list[dict]:
        checks = []
        info = ff._probe_json(["-show_streams", "-show_format", "-show_chapters"], joined, what="joined file")
        def layout(streams):
            # the formats, and what a player shows: each track's title, language and default flag
            return [{**sig,
                     "title": (s.get("tags") or {}).get("title"), "language": (s.get("tags") or {}).get("language"),
                     "default": (s.get("disposition") or {}).get("default")}
                    for sig, s in zip(stream_signature(streams), streams, strict=True)]

        got, want = layout(info.get("streams") or []), layout(probes[0]["streams"])
        diffs = [f"stream {n} {k}: Part I {w.get(k)!r}, joined {g.get(k)!r}"
                 for n, (w, g) in enumerate(zip(want, got, strict=False)) for k in w if w.get(k) != g.get(k)]
        if len(got) != len(want):
            diffs.insert(0, f"{len(got)} streams; Part I has {len(want)}")
        checks.append({"name": "stream layout", "ok": not diffs,
                       "detail": "same streams as Part I" if not diffs else "; ".join(diffs[:8])})
        frames = ff.count_packets(joined, "v:0", cancel=ctx.cancel)
        want_frames = sum(d["frames"])
        checks.append({"name": "video frames", "ok": frames == want_frames,
                       "detail": f"{frames} video packets == {d['frames'][0]} + {d['frames'][1]}" if frames == want_frames
                       else f"{frames} video packets; the parts have {d['frames'][0]} + {d['frames'][1]} = {want_frames}"})
        total = float((info.get("format") or {}).get("duration") or 0)
        ok = abs(total - sum(durs)) <= DURATION_TOLERANCE_S
        checks.append({"name": "duration", "ok": ok,
                       "detail": f"{total:.3f} s; the parts {durs[0]:.3f} + {durs[1]:.3f} s"})
        chapters = info.get("chapters") or []
        ok = len(chapters) == 2 and abs(float(chapters[1].get("start_time", -1)) - durs[0]) < 0.01
        checks.append({"name": "chapters", "ok": ok,
                       "detail": f"{len(chapters)} chapter(s): " + ", ".join(
                           f"{(c.get('tags') or {}).get('title', '?')} at {float(c.get('start_time', 0)):.3f} s"
                           for c in chapters)})
        parts_cues = [count_srt_cues(ff, Path(p)) for p in (d["first"], d["second"])]
        if parts_cues[0] is not None:
            cues = count_srt_cues(ff, joined)
            ok = cues == sum(c or 0 for c in parts_cues)
            checks.append({"name": "subtitles", "ok": ok,
                           "detail": f"{cues} cues; the parts {parts_cues[0]} + {parts_cues[1]}"})
        checks.append(self._timing_check(ff, [Path(d["first"]), Path(d["second"])], joined, durs[0]))
        from fstk.tools.progress_lines import LineProgress

        ctx.report(0.25, "decoding the joined file")
        dec = ff.null_decode(joined, map_spec="0:V", cancel=ctx.cancel,
                             progress=LineProgress(ctx.report, total_frames=want_frames, base=0.25, span=0.7,
                                                   label="decoding"))
        audio = ff.null_decode(joined, map_spec="0:a", cancel=ctx.cancel)
        # ffmpeg 9 complains about the throwaway output's timestamps ("non monotonically increasing dts to muxer")
        # from Part II on: that is the null muxer, not the decoder; the file's own timing is the timing check above
        muxer = [e for e in [*dec.errors, *audio.errors] if NULL_MUXER_NOTE in e]
        errors = [e for e in [*dec.errors, *audio.errors] if NULL_MUXER_NOTE not in e]
        ok = dec.returncode == 0 and audio.returncode == 0 and not errors and dec.frames == want_frames
        checks.append({"name": "full decode", "ok": ok,
                       "detail": (f"{dec.frames} pictures and every audio track decode without an error"
                                  + (f" ({len(muxer)} timestamp notes from the throwaway output)" if muxer else ""))
                       if ok else
                       f"video exit {dec.returncode} ({dec.frames} pictures of {want_frames}), audio exit {audio.returncode}; "
                       f"{len(errors)} error line(s): {errors[:3]}"})
        return checks

    @staticmethod
    def _timing_check(ff, parts: list[Path], joined: Path, offset_s: float) -> dict:
        """Every picture of the joined file is shown when it was in its part (Part II's moved by Part I's length),
        to within a millisecond, with none missing, repeated or reordered."""
        def times(path: Path) -> list[float]:
            data = ff._probe_json(["-select_streams", "v:0", "-show_entries", "packet=pts_time"], path,
                                  what="picture times")
            return sorted(float(p["pts_time"]) for p in data.get("packets") or []
                          if str(p.get("pts_time", "N/A")) != "N/A")

        a, b, j = times(parts[0]), times(parts[1]), times(joined)
        want = [*a, *(t + offset_s for t in b)]
        if len(j) != len(want):
            return {"name": "picture timing", "ok": False,
                    "detail": f"{len(j)} picture times; the parts have {len(a)} + {len(b)}"}
        worst = max((abs(x - y) for x, y in zip(j, want, strict=True)), default=0.0)
        repeats = sum(1 for x, y in itertools.pairwise(j) if y <= x)
        ok = worst <= TIMING_TOLERANCE_S and not repeats
        return {"name": "picture timing", "ok": ok,
                "detail": f"every picture within {worst * 1000:.1f} ms of its part's time"
                          + ("" if not repeats else f"; {repeats} picture(s) share or go back in time")}

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])
