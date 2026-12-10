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
from fractions import Fraction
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


def signature_mismatches(a: list[dict], b: list[dict], names: tuple[str, str] = ("Part I", "Part II")) -> list[str]:
    if len(a) != len(b):
        return [f"{names[0]} has {len(a)} streams, {names[1]} {len(b)}"]
    issues = []
    for n, (x, y) in enumerate(zip(a, b, strict=True)):
        for key in x:
            if x[key] != y[key]:
                issues.append(f"stream {n} ({x['type']}) {key}: {names[0]} {x[key]!r}, {names[1]} {y[key]!r}")
    return issues


def join_stream_args(streams: list[dict], audio: list[dict]) -> list[str]:
    """Maps, codecs, titles, languages and default flags for the joined file, in Part I's stream order.

    Video, lossless audio and subtitles are copied; a primed track is encoded again from its lossless source
    (``join_audio_plan``). The concat demuxer keeps no default flags and a re-made track would carry its source's
    title, so every stream's title, language and flag is set from Part I explicitly."""
    from fstk.config.output import AUDIO_CODECS, AudioTrack

    maps, codecs, meta = [], ["-c", "copy"], []
    a = 0
    for n, st in enumerate(streams):
        kind = st.get("codec_type")
        tags = st.get("tags") or {}
        if kind == "video":
            maps += ["-map", f"0:{n}"]
        elif kind == "audio":
            plan = audio[a]
            if plan["how"] == "encode":
                track = AudioTrack(plan["role"], AUDIO_CODECS[plan["codec"]], plan["channels"], plan["bitrate_kbps"],
                                   plan["title"], plan["default"])
                maps += ["-map", f"0:a:{plan['source_index']}"]
                codecs += [*track.args(a), f"-ac:a:{a}", str(plan["channels"])]
            else:
                maps += ["-map", f"0:{n}"]
            a += 1
        else:
            maps += ["-map", f"0:{n}"]
        for key in ("title", "language"):
            if tags.get(key):
                meta += [f"-metadata:s:{n}", f"{key}={tags[key]}"]
        meta += [f"-disposition:{n}", "default" if (st.get("disposition") or {}).get("default") else "0"]
    return [*maps, *codecs, *meta]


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


def concat_list(paths: list[Path], lengths: list[float] | None = None) -> str:
    """The concat demuxer's list (single quotes escaped as the demuxer expects).

    Every part starts at its own zero (``inpoint 0``) and each part but the last is as long as its pictures
    (``duration``). Left to itself the demuxer starts a part at its earliest packet and makes it as long as its
    longest stream; an AAC track's priming starts 21 ms before zero, so the whole join moved 21 ms and Part II
    another 21 ms (Flex 2026-12-08: "every picture within 21.0 ms of its part's time")."""
    lines = ["ffconcat version 1.0"]
    for n, p in enumerate(paths):
        lines += ["file '" + str(p).replace("'", "'\\''") + "'", "inpoint 0"]
        if lengths is not None and n < len(paths) - 1:
            lines.append(f"duration {lengths[n]!r}")
    return "\n".join(lines) + "\n"


#: delivered codecs whose encoder primes the stream (it starts before zero): such a track is not stream copied
#: across the join (the second part's priming would overlap the first part's end) but made again for the whole
#: joined programme from the lossless track it was made from, with the same settings
PRIMED_CODECS = {"aac", "mp3", "opus", "vorbis"}


def join_audio_plan(layout: list[dict]) -> list[dict]:
    """Per delivered audio track (``deliverable.audio_layout``): copied from the join, or encoded again from the
    joined lossless track of the role it was made from (the compatibility track is made from the LD audio)."""
    sources = {"compat": "ld"}
    roles = [t.get("role") for t in layout]
    out = []
    for t in layout:
        if str(t.get("codec_name") or t.get("codec")) not in PRIMED_CODECS:
            out.append({**t, "how": "copy"})
            continue
        src_role = sources.get(t.get("role"), t.get("role"))
        src = next((i for i, (r, u) in enumerate(zip(roles, layout, strict=True))
                    if r == src_role and str(u.get("codec_name") or u.get("codec")) not in PRIMED_CODECS), None)
        if src is None:
            raise GateError(f"{t.get('title')}: no lossless track to make it again from for the joined file")
        out.append({**t, "how": "encode", "source_index": src})
    return out


def count_srt_cues(ff, path: Path) -> int | None:
    """Subtitle packets of the first subtitle stream (None: there is none)."""
    try:
        return ff.count_packets(path, "s:0")
    except FstkError:
        return None


class _Join(Stage):
    """Approved deliveries of linked projects put end to end by stream copy, a chapter at the start of each (shared by
    ``pair-join`` and ``side-join``). Subclasses say which projects, in order, and what the file and chapters are
    called (``_members``)."""
    deliverable = True
    resource = "prep"
    report_schema = ""
    artifact = ""

    def _members(self, ctx) -> dict:
        """``{"parts": [(EpisodeId, Manifest)], "names": [chapter titles], "stem": file stem, "report": report name,
        "title": programme title}``; the current project is one of them."""
        raise NotImplementedError

    def plan(self, ctx, params):
        from .qc import _deliverable_key

        info = self._members(ctx)
        parts, names = info["parts"], info["names"]

        def approved_file(man, ep) -> tuple[Path, int]:
            if not man.is_set("qc.video_md5"):
                raise GateError(f"{ep}'s delivery is not approved yet (the A/V check after its QC); the parts are "
                                "joined once all are approved")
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

        files = [approved_file(man, ep) for ep, man in parts]

        def layout_of(man, ep) -> list[dict]:
            lay = man.get("deliverable.audio_layout")
            if not isinstance(lay, list) or not lay:
                raise GateError(f"{ep} has no recorded audio layout (deliverable.audio_layout): remux it again")
            return [{k: t.get(k) for k in ("role", "codec", "codec_name", "channels", "bitrate_kbps", "title",
                                           "default")} for t in lay]

        layout = layout_of(parts[0][1], parts[0][0])
        for ep, man in parts[1:]:
            if layout_of(man, ep) != layout:
                raise GateError(f"the {'two parts' if len(parts) == 2 else 'parts'} were delivered with different "
                                "audio tracks (Settings → Output); make them alike before joining")
        audio = join_audio_plan(layout)
        stem = info["stem"]
        out_dir = ctx.root("out")
        out, version = out_dir / f"{stem}.mkv", 1
        while out.exists():                       # a stopped or refused join's .tmp.mkv is its own: the run replaces it
            version += 1
            out = out_dir / f"{stem}-r{version}.mkv"
        base = info["report"]
        report = ctx.root("reports") / (f"{base}.json" if version == 1 else f"{base}-r{version}.json")
        from .base import SpaceNeed

        what = "the two approved parts" if len(parts) == 2 else f"the {len(parts)} approved parts"
        return StepPlan(self.id, params, inputs=[p for p, _ in files], outputs=[out, report],
                        space=SpaceNeed("out", sum(s for _, s in files) / 2**30, f"{what}, stream copied"),
                        summary=" + ".join(p.name for p, _ in files) + f" → {out.name}",
                        data={"files": [str(p) for p, _ in files], "out": str(out), "report": str(report),
                              "tmp": str(out.with_name(out.stem + ".tmp.mkv")), "title": info["title"],
                              "frames": [int(man.require("video.frames")) for _, man in parts],
                              "durations": [float(man.require("video.duration_s")) for _, man in parts],
                              "parts": [str(ep) for ep, _ in parts], "names": names, "audio": audio,
                              "work": info["report"]})

    def run(self, ctx, plan):
        d = plan.data
        ff = ctx.tool("ffmpeg")
        files, names = [Path(p) for p in d["files"]], list(d["names"])
        out, tmp = Path(d["out"]), Path(d["tmp"])
        ctx.report(0.02, "comparing the parts' streams" if len(files) > 2 else "comparing the two parts' streams")
        probes = [ff._probe_json(["-show_streams", "-show_format"], p, what="streams") for p in files]
        sig = [stream_signature(pr.get("streams") or []) for pr in probes]
        issues = [i for n in range(1, len(files)) for i in signature_mismatches(sig[0], sig[n], (names[0], names[n]))]
        if not issues:
            heads = [hexdump_bytes(((ff._probe_json(["-select_streams", "v:0", "-show_streams", "-show_data"], p,
                                                    what="video header").get("streams") or [{}])[0])
                                   .get("extradata") or "") for p in files]
            for n in range(1, len(files)):
                found = parameter_set_differences(heads[0], heads[n])
                if found == ["the video's SPS differs"]:
                    same, note = self._only_aspect_differs(ctx, ff, (files[0], files[n]), (probes[0], probes[n]),
                                                           (names[0], names[n]))
                    if same:
                        found = []
                        d["aspect_note"] = "; ".join(filter(None, [d.get("aspect_note"), note]))
                        ctx.report(None, note)
                    elif note:
                        found = [f"the video's SPS differs: {note}"]
                issues += found if len(files) == 2 else [f"{names[n]}: {i}" for i in found]
        if issues:
            what = "the two parts" if len(files) == 2 else "the parts"
            raise GateError(f"{what} cannot be joined without re-encoding: " + "; ".join(issues[:6]))
        work = ctx.root("reports") / d.get("work", "pair-join")
        work.mkdir(parents=True, exist_ok=True)
        listing, meta = work / "parts.ffconcat", work / "chapters.txt"
        num, den = (int(x) for x in str(sig[0][0].get("r_frame_rate") or "0/1").split("/"))
        if sig[0][0].get("type") != "video" or not num:
            raise ArtifactError(f"{files[0].name}: the first stream is not video with a frame rate")
        lengths = [f * den / num for f in d["frames"]]        # each exactly as long as its pictures
        atomic_write_bytes(listing, concat_list(files, lengths[:-1]).encode("utf-8"))
        durs = [float((pr.get("format") or {}).get("duration") or 0) for pr in probes]
        atomic_write_bytes(meta, chapters_metadata(d["title"], list(zip(names, lengths, strict=True)))
                           .encode("utf-8"))
        tmp.parent.mkdir(parents=True, exist_ok=True)
        tmp.unlink(missing_ok=True)
        ctx.check_cancel()
        ctx.report(0.05, "joining (stream copy; " + ", ".join(t["title"] for t in d["audio"] if t["how"] == "encode")
                   + " made again)" if any(t["how"] == "encode" for t in d["audio"]) else "joining (stream copy)")
        # -copyts: the parts' own times go through unchanged (an AAC track starts 21 ms before zero, as in the
        # parts); without it ffmpeg moves the whole file so nothing is below zero (Flex 2026-12-08: +21 ms)
        res = ff.run(["-y", "-loglevel", "warning", "-copyts", "-f", "concat", "-safe", "0", "-i", str(listing),
                      "-i", str(meta), *join_stream_args(probes[0].get("streams") or [], d["audio"]),
                      "-map_metadata", "1", "-map_chapters", "1", "-max_interleave_delta", "0", str(tmp)],
                     name=self.id, cancel=ctx.cancel)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise ArtifactError(f"the join produced no file ({res.describe()})")
        ctx.check_cancel()
        ctx.report(0.15, "checking the joined file")
        checks = self._check(ctx, ff, d, tmp, probes, durs)
        problems = [c["detail"] for c in checks if not c["ok"]]
        atomic_write_json(d["report"], {"schema": self.report_schema, "created_utc": utc_now_iso(),
                                        "episode": str(ctx.episode), "parts": d["parts"],
                                        "aspect": d.get("aspect_note") or (
                                            "the same in both parts" if len(files) == 2 else "the same in every part"),
                                        "inputs": [str(p) for p in files], "output": str(out), "checks": checks,
                                        "status": "PASS" if not problems else "FAIL"})
        if not problems:
            os.replace(tmp, out)
        result = StepOutput(report=Path(d["report"]))
        result.data["issues"] = problems
        if not problems:
            result.artifacts[self.artifact] = {"root": "out", "name": out.name}
            result.notes.append(f"{out.name}: {' + '.join(names)}, {sum(durs) / 60:.1f} min, chapters at each part")
        return result

    def _only_aspect_differs(self, ctx, ff, parts, probes, names=("Part I", "Part II")) -> tuple[bool, str]:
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
                         name=f"{self.id}-aspect-{n}", cancel=ctx.cancel)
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
            return True, (f"the {names[0]} and {names[1]} SPS differ only in the pixel aspect ratio; the joined file "
                          f"uses {names[0]}'s" if names != ("Part I", "Part II") else
                          "the two parts' SPS differ only in the pixel aspect ratio; the joined file uses Part I's")
        gap = abs(ra - rb) / ra
        if gap > SAR_TOLERANCE:
            return False, (f"the pixel aspect ratio is {a} in {names[0]} and {b} in {names[1]} ({gap:.2%} apart): "
                           f"{names[1]} would look stretched in the joined file")
        return True, (f"pixel aspect ratio {a} ({names[0]}) and {b} ({names[1]}), {gap:.3%} apart: the joined file "
                      f"shows both with {names[0]}'s")

    def _check(self, ctx, ff, d, joined: Path, probes, durs) -> list[dict]:
        names = list(d["names"])
        files = [Path(p) for p in d["files"]]
        checks = []
        info = ff._probe_json(["-show_streams", "-show_format", "-show_chapters"], joined, what="joined file")

        def layout(streams):
            # the formats, and what a player shows: each track's title, language and default flag
            return [{**sig,
                     "title": (s.get("tags") or {}).get("title"), "language": (s.get("tags") or {}).get("language"),
                     "default": (s.get("disposition") or {}).get("default")}
                    for sig, s in zip(stream_signature(streams), streams, strict=True)]

        got, want = layout(info.get("streams") or []), layout(probes[0]["streams"])
        diffs = [f"stream {n} {k}: {names[0]} {w.get(k)!r}, joined {g.get(k)!r}"
                 for n, (w, g) in enumerate(zip(want, got, strict=False)) for k in w if w.get(k) != g.get(k)]
        if len(got) != len(want):
            diffs.insert(0, f"{len(got)} streams; {names[0]} has {len(want)}")
        checks.append({"name": "stream layout", "ok": not diffs,
                       "detail": f"same streams as {names[0]}" if not diffs else "; ".join(diffs[:8])})
        frames = ff.count_packets(joined, "v:0", cancel=ctx.cancel)
        want_frames = sum(d["frames"])
        each = " + ".join(str(f) for f in d["frames"])
        checks.append({"name": "video frames", "ok": frames == want_frames,
                       "detail": f"{frames} video packets == {each}" if frames == want_frames
                       else f"{frames} video packets; the parts have {each} = {want_frames}"})
        total = float((info.get("format") or {}).get("duration") or 0)
        ok = abs(total - sum(durs)) <= DURATION_TOLERANCE_S
        checks.append({"name": "duration", "ok": ok,
                       "detail": f"{total:.3f} s; the parts " + " + ".join(f"{x:.3f}" for x in durs) + " s"})
        chapters = info.get("chapters") or []
        rate = float(Fraction(str(probes[0]["streams"][0].get("r_frame_rate") or "0/1")))
        starts = list(itertools.accumulate([f / rate for f in d["frames"][:-1]], initial=0.0))
        ok = len(chapters) == len(files) and all(abs(float(c.get("start_time", -1)) - s) < 0.01
                                                  for c, s in zip(chapters, starts, strict=False))
        checks.append({"name": "chapters", "ok": ok,
                       "detail": f"{len(chapters)} chapter(s): " + ", ".join(
                           f"{(c.get('tags') or {}).get('title', '?')} at {float(c.get('start_time', 0)):.3f} s"
                           for c in chapters)})
        parts_cues = [count_srt_cues(ff, p) for p in files]
        if parts_cues[0] is not None:
            cues = count_srt_cues(ff, joined)
            ok = cues == sum(c or 0 for c in parts_cues)
            checks.append({"name": "subtitles", "ok": ok,
                           "detail": f"{cues} cues; the parts " + " + ".join(str(c) for c in parts_cues)})
        checks.append(self._timing_check(ff, files, joined, starts[1:]))
        if d["audio"] and d["audio"][0]["how"] == "copy":
            checks.append(self._timing_check(ff, files, joined, starts[1:], stream="a:0", name="sound timing"))
        from fstk.tools.progress_lines import LineProgress

        ctx.report(0.25, "decoding the joined file")
        dec = ff.null_decode(joined, map_spec="0:V", cancel=ctx.cancel,
                             progress=LineProgress(ctx.report, total_frames=want_frames, base=0.25, span=0.7,
                                                   label="decoding"))
        audio = ff.null_decode(joined, map_spec="0:a", cancel=ctx.cancel)
        # ffmpeg 9 complains about the throwaway output's timestamps ("non monotonically increasing dts to muxer")
        # from the second part on: that is the null muxer, not the decoder; the file's own timing is checked above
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
    def _timing_check(ff, parts: list[Path], joined: Path, offset_s, *, stream: str = "v:0",
                      name: str = "picture timing") -> dict:
        """Every picture of the joined file is shown when it was in its part (each later part moved by the length of
        the parts before it), to within a millisecond, with none missing, repeated or reordered. ``offset_s``: where
        each part after the first starts (one number for two parts)."""
        offsets = [0.0, *([offset_s] if isinstance(offset_s, (int, float)) else list(offset_s))]

        def times(path: Path) -> list[float]:
            data = ff._probe_json(["-select_streams", stream, "-show_entries", "packet=pts_time"], path,
                                  what=f"{name} times")
            return sorted(float(p["pts_time"]) for p in data.get("packets") or []
                          if str(p.get("pts_time", "N/A")) != "N/A")

        each = [times(p) for p in parts]
        j = times(joined)
        want = [t + off for ts, off in zip(each, offsets, strict=True) for t in ts]
        if len(j) != len(want):
            return {"name": name, "ok": False,
                    "detail": f"{len(j)} picture times; the parts have " + " + ".join(str(len(x)) for x in each)}
        worst = max((abs(x - y) for x, y in zip(j, want, strict=True)), default=0.0)
        repeats = sum(1 for x, y in itertools.pairwise(j) if y <= x)
        ok = worst <= TIMING_TOLERANCE_S and not repeats
        return {"name": name, "ok": ok,
                "detail": f"every picture within {worst * 1000:.1f} ms of its part's time"
                          + ("" if not repeats else f"; {repeats} picture(s) share or go back in time")}

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])


@register
class PairJoin(_Join):
    id = "pair-join"
    title = "Join the two parts"
    description = ("Put the approved Part I and Part II of a two-part story end to end in one file (stream copy, a "
                   "chapter per part), and check it.")
    writes_artifacts = ("pair_joined",)
    report_schema = "fstk-pair-join-v1"
    artifact = "pair_joined"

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

    def _members(self, ctx) -> dict:
        first, second, title, m1 = self._parts(ctx)
        return {"parts": [(first, m1), (second, ctx.manifest)], "names": ["Part I", "Part II"],
                "stem": joined_stem(first, second, title), "report": "pair-join", "title": title}
