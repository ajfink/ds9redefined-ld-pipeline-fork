"""Several episodes on one side (ADR 0018; PLAN-ANY-LASERDISC phase 2): the side is one project, delivered and
approved as one file, then split into one file per episode at the points the person marks.

* ``episode-splits`` (after ``video-trim``, before the encode): suggests where each episode after the first starts,
  at the black or blank run between episodes (``episodes - 1`` runs, the longest ones spread over the side; near the
  times the person gave, when given), and writes one thumbnail per second of the two minutes around each
  suggestion. It waits for the person: "Use the suggested points", or a picture per change ("this episode starts
  here"). The chosen master frames become output frames through the same chain the encode uses (the IVTC probe,
  exact), recorded in ``video.splits`` and ``CHOICE_FILE``, an input of the encode, which puts a key frame at each.
* ``episode-split`` (after the side's own report, once its delivery is approved): one file per episode,
  "<Series> - SxxEyy - LD.mkv", the picture copied (each part starts on its key frame), every sound cut at the exact
  sample and stored losslessly again (a lossy track made again from its lossless source), the same titles, languages
  and default flags. Checked: frame counts, durations, a full decode.
"""
from __future__ import annotations

import io
import itertools
import math
from fractions import Fraction
from pathlib import Path

import numpy as np

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso

from .base import ArtifactExists, Stage, StepOutput, StepPlan, ValueSet, register

CHOICE_FILE = "episode-splits-choice.json"
THUMB_DIR = "episode-splits"
INDEX = "index.json"
WINDOW_S = 120                 # thumbnails per change: one per second, a minute either side of the suggestion
MIN_BLACK_S = 0.3              # a break between episodes is at least this much black or blank
PROBE_REACH = 12               # output frames probed either side of a chosen picture's estimated output frame


def episodes_on_side(manifest) -> int:
    ident = (manifest.doc.get("sources") or {}).get("identity") or {}
    try:
        n = int(ident.get("episodes") or 0)
    except (TypeError, ValueError):
        return 0
    return n if n > 1 and not manifest.episode.is_film else 0


def needs_splits(episode, manifest) -> bool:
    return manifest.get("mode.dvd_reference_available") is False and episodes_on_side(manifest) > 1


# ------------------------------------------------------------------------------ suggestions
def black_runs(flat: np.ndarray, min_len: int) -> list[tuple[int, int]]:
    """(first, end) of every run of at least ``min_len`` black or blank frames."""
    runs, start = [], None
    for i, f in enumerate([*np.asarray(flat, bool).tolist(), False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            if i - start >= min_len:
                runs.append((start, i))
            start = None
    return runs


def suggest(flat: np.ndarray, count: int, *, lo: int, hi: int, rate: float, near: list[float] | None = None
            ) -> list[int]:
    """``count`` master frames where the next episode starts: the first picture after a black/blank run. With
    ``near`` (seconds from the master's start) the run nearest each; otherwise the longest runs at least a fifth of an
    episode's share of the side apart (and from the ends), longest first. Where no run is found, the time itself."""
    runs = [(a, b) for a, b in black_runs(flat, max(1, round(MIN_BLACK_S * rate))) if lo < b < hi]
    if near:
        out = []
        for t in near[:count]:
            f = round(t * rate)
            best = min(runs, key=lambda r: abs(r[1] - f), default=None)
            out.append(best[1] if best and abs(best[1] - f) <= 60 * rate else f)
        return sorted(out)
    share = (hi - lo) / (count + 1)
    chosen: list[int] = []
    for _a, b in sorted(runs, key=lambda r: r[0] - r[1]):
        if len(chosen) == count:
            break
        if b - lo < share / 5 or hi - b < share / 5 or any(abs(b - c) < share / 5 for c in chosen):
            continue
        chosen.append(b)
    while len(chosen) < count:                    # not enough breaks: evenly spaced, for the person to correct
        chosen.append(lo + round(share * (len(chosen) + 1)))
    return sorted(chosen)


def window(center: int, frames: int, rate: Fraction) -> list[int]:
    """Master frames of the thumbnails around ``center``: one per second from a minute before."""
    first = center - math.ceil(WINDOW_S / 2 * rate)
    return [f for f in (first + math.ceil(k * rate) for k in range(WINDOW_S)) if 0 <= f < frames]


def output_frame_for(master_frame: int, probe_map: dict[int, int]) -> int:
    """The first output frame that shows ``master_frame`` or a later one."""
    after = [k for k, m in probe_map.items() if m >= master_frame]
    if not after:
        raise GateError(f"the encode chain does not reach master frame {master_frame} near there")
    k = min(after)
    if k - 1 not in probe_map and k > 0:
        raise GateError(f"the probe did not cover the frames before output frame {k}")
    return k


@register
class EpisodeSplits(Stage):
    id = "episode-splits"
    title = "Where each episode starts"
    description = ("Several episodes on one side: suggests where each episode starts (the black between them), shows "
                   "the two minutes around each, and records the points the person keeps or picks.")
    requires = (ArtifactExists("encode_script"), ArtifactExists("stack_master"), ValueSet("video.frames"),
                ValueSet("video.head_trim"), ValueSet("audio.pad_frames"))
    writes = ("video.splits",)
    resource = "compute"

    def plan(self, ctx, params):
        m = ctx.manifest
        from fstk.media.rates import project_rates

        rates = project_rates(m)
        count = episodes_on_side(m) - 1
        if count < 1:
            raise GateError("this project has one episode: nothing to split")
        reports = ctx.root("reports")
        choice_file = reports / CHOICE_FILE
        thumbs = ctx.root("evidence") / THUMB_DIR
        recorded = m.get("video.splits")
        when = str(params.get("chosen_utc") or "")
        points = params.get("points")
        accept = bool(params.get("accept"))
        if (points or accept) and recorded and choice_file.is_file() and str(recorded.get("chosen_utc") or "") > when:
            points, accept = None, False            # a newer choice is on record
        if points is not None:
            try:
                points = [int(p) for p in points]
            except (TypeError, ValueError):
                raise GateError(f"points must be master frames, got {points!r}") from None
            if len(points) != count or points != sorted(set(points)):
                raise GateError(f"give {count} increasing master frame(s), one where each episode after the first "
                                "starts")
        script = ctx.artifact_path("encode_script", m)
        trim = next((read_json(p) for p in sorted(reports.glob("video-trim-*.json"), reverse=True)
                     if read_json(p).get("script") == str(script)), None)
        if trim is None or "script_args" not in trim:
            raise GateError("the trim report of the current encode script is missing: run video-trim again")
        near = params.get("near")
        summary = (f"record where each of {count + 1} episodes starts" if points is not None or accept else
                   f"keep where each of {count + 1} episodes starts" if recorded and choice_file.is_file() else
                   f"suggest where each of {count + 1} episodes starts, with thumbnails, for you to keep or change")
        return StepPlan(self.id, params, inputs=[script], outputs=[choice_file] if points or accept or recorded else [],
                        summary=summary,
                        data={"count": count, "points": points, "accept": accept, "chosen_utc": when,
                              "near": [float(x) for x in near] if near else None, "choice_file": str(choice_file),
                              "thumbs": str(thumbs), "master": str(ctx.artifact_path("stack_master", m)),
                              "stack_frames": int(m.require("stack.frames")), "master_rate": rates.master_text,
                              "output_rate": rates.output_text, "frames": int(m.require("video.frames")),
                              "trim": trim, "probe_json": str(ctx.root("probe") / "episode-splits-probe.json"),
                              "probe_script": str(ctx.root("scripts") / "episode-splits-probe.vpy")})

    def run(self, ctx, plan):
        d, m = plan.data, ctx.manifest
        if d["points"] is None and not d["accept"]:
            recorded = m.get("video.splits")
            if recorded and Path(d["choice_file"]).is_file():
                out = StepOutput()
                out.notes.append(f"episode starts already chosen: output frames {recorded['points']}")
                return out
            self.thumbnails(ctx, d)
            raise GateError("choose where each episode starts: keep the suggested points, or pick a picture at each "
                            "change (Episode › Episodes on this side…)")
        masters = d["points"]
        if masters is None:
            index = read_json(Path(d["thumbs"]) / INDEX)
            masters = [int(c["suggested"]) for c in index["changes"]]
        points = self._to_output(ctx, d, masters)
        if points != sorted(set(points)) or points[0] <= 0 or points[-1] >= d["frames"]:
            raise GateError(f"the episode starts {points} are not inside the side's {d['frames']} frames in order")
        now = utc_now_iso()
        record = {"points": points, "master_frames": masters, "by": ctx.actor if d["points"] is not None else
                  f"{ctx.actor} (suggested points kept)", "chosen_utc": d["chosen_utc"] or now}
        atomic_write_json(d["choice_file"], {"schema": "fstk-episode-splits-v1", **record, "utc": now})
        out = StepOutput(report=Path(d["choice_file"]))
        rate = Fraction(d["output_rate"])
        out.measure("video.splits", record, note="episodes start at " + ", ".join(
            f"{int(p // rate // 60)}:{int(p / rate) % 60:02d}" for p in points))
        return out

    def _to_output(self, ctx, d, masters: list[int]) -> list[int]:
        """Chosen master frames → output frames, through the encode's own chain (exact for IVTC)."""
        from fstk.media.cadence_map import ivtc_vpy_script

        args = dict(d["trim"]["script_args"])
        picture = args.get("picture", "ivtc")
        per = Fraction(d["output_rate"]) / Fraction(d["master_rate"])
        if picture != "ivtc":                           # no decimation: the map is arithmetic
            per = int(per)
            return [max(0, (mf - int(args["pad"])) * per - int(args["trim_start"])) for mf in masters]
        estimates = [int((mf - int(args["pad"])) * per) - int(args["trim_start"]) for mf in masters]
        indices = sorted({i for e in estimates for i in range(e - PROBE_REACH, e + PROBE_REACH + 1) if i >= 0})
        script = ivtc_vpy_script(args["source"], int(args["pad"]), int(args["trim_start"]), int(args["trim_end"]),
                                 [tuple(r) for r in args["ranges"]], args["repair"],
                                 expected_frames=int(args["expected_frames"]), probe_json=d["probe_json"],
                                 chroma=args["chroma"], video_cycles={int(k): v for k, v in
                                                                      (args.get("video_cycles") or {}).items()},
                                 picture=picture, probe_indices=indices)
        Path(d["probe_script"]).parent.mkdir(parents=True, exist_ok=True)
        Path(d["probe_json"]).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(d["probe_script"], script.encode())
        ctx.report(0.5, "finding the chosen pictures in the encode's frames")
        ctx.tool("vapoursynth").info(Path(d["probe_script"]))
        if not Path(d["probe_json"]).is_file():
            raise ArtifactError("the probe did not write its frame map")
        probe = {int(k): int(v) for k, v in read_json(d["probe_json"])["map"].items()}
        return [output_frame_for(mf, probe) for mf in masters]

    def thumbnails(self, ctx, d) -> dict:
        from PIL import Image

        from fstk.media import alignment as al

        from .programme_start import THUMB_H, THUMB_W

        rate = Fraction(d["master_rate"])
        frames = int(d["stack_frames"])
        args = d["trim"]["script_args"]
        per = Fraction(d["output_rate"]) / rate
        lo = int(args["pad"]) + int(int(args["trim_start"]) / per)
        hi = lo + int(int(args["expected_frames"]) / per)
        ctx.report(0.05, "looking for the black between episodes (reading the whole side)")
        grey = ctx.tool("ffmpeg").gray_thumbnails(Path(d["master"]), al.W, al.H, cancel=ctx.cancel)
        flat = al.flat_rows(grey, al.DEFAULTS["flat_std"])
        suggested = suggest(flat, d["count"], lo=lo, hi=min(hi, len(flat)), rate=float(rate), near=d.get("near"))
        wins = [window(s, frames, rate) for s in suggested]
        ctx.report(0.5, f"making thumbnails around {len(suggested)} change(s)")
        got = ctx.tool("ffmpeg").frames_by_index(d["master"], sorted({f for w in wins for f in w}), THUMB_W, THUMB_H,
                                                  cancel=ctx.cancel, frame_count=frames)
        folder = Path(d["thumbs"])
        folder.mkdir(parents=True, exist_ok=True)
        changes = []
        for n, (s, w) in enumerate(zip(suggested, wins, strict=True), start=1):
            rows = []
            for k, f in enumerate(w):
                pic = got.get(f)
                if pic is None:
                    raise ArtifactError(f"thumbnail at master frame {f} was not decoded")
                name = f"c{n}-{k:03d}.jpg"
                buf = io.BytesIO()
                Image.fromarray(pic).save(buf, "JPEG", quality=85)
                atomic_write_bytes(folder / name, buf.getvalue())
                rows.append({"master_frame": f, "seconds": round(float(Fraction(f) / rate), 2), "file": name})
            changes.append({"change": n, "suggested": s, "suggested_s": round(float(Fraction(s) / rate), 2),
                            "thumbs": rows})
        index = {"schema": "fstk-episode-splits-thumbs-v1", "episode": str(ctx.episode), "created_utc": utc_now_iso(),
                 "count": d["count"], "changes": changes}
        atomic_write_json(folder / INDEX, index)
        return index

    def verify(self, ctx, plan, output):
        if plan.data["points"] is None and not plan.data["accept"]:
            return []
        return [] if Path(plan.data["choice_file"]).is_file() else ["the episode starts were not recorded"]


# ------------------------------------------------------------------------------ the split
def split_audio_plan(layout: list[dict]) -> list[dict]:
    """Per delivered track (``deliverable.audio_layout``), which delivered track it is made from: a lossless track from
    itself, a lossy one from the lossless track of the role it was made from (the compatibility track from the LD
    sound), so no part is a second generation of a lossy encode."""
    from fstk.config.output import AUDIO_CODECS

    def lossless(t: dict) -> bool:
        c = AUDIO_CODECS.get(str(t.get("codec") or ""))
        return bool(c.lossless) if c else str(t.get("codec_name")) in ("flac", "alac", "pcm_s24le")

    roles = [t.get("role") for t in layout]
    out = []
    for n, t in enumerate(layout):
        if lossless(t):
            out.append({**t, "source_index": n})
            continue
        want = {"compat": "ld"}.get(t.get("role"), t.get("role"))
        src = next((i for i, (r, u) in enumerate(zip(roles, layout, strict=True)) if r == want and lossless(u)), None)
        if src is None:
            raise GateError(f"{t.get('title')}: no lossless track to make it again from for each episode")
        out.append({**t, "source_index": src})
    return out



@register
class EpisodeSplit(Stage):
    id = "episode-split"
    title = "One file per episode"
    description = ("Several episodes on one side: once the side's delivery is approved, one file per episode (picture "
                   "copied from its key frame, sound cut at the exact sample), checked.")
    requires = (ValueSet("video.splits"), ValueSet("video.frames"))
    writes_artifacts = ("episode_files",)
    deliverable = True
    resource = "prep"

    def plan(self, ctx, params):
        from .qc import _deliverable_key
        from .remux import episode_stem

        m = ctx.manifest
        if not m.is_set("qc.video_md5"):
            raise GateError("the side's delivery is not approved yet (the A/V check after its QC); it is split into "
                            "episodes once it is approved")
        spec = m.artifact(_deliverable_key(m))
        if not spec:
            raise GateError("the side has no delivered file recorded")
        src = Path(spec["path"]) if "path" in spec else ctx.root(spec["root"]) / spec["name"]
        if not src.is_file():
            raise GateError(f"the side's delivered file is not on this machine: {src}")
        frames = int(m.require("video.frames"))
        points = [int(p) for p in m.require("video.splits")["points"]]
        bounds = [0, *points, frames]
        ident = (m.doc.get("sources") or {}).get("identity") or {}
        outs = [ctx.root("out") / f"{episode_stem(ctx.episode, k, ident)}.mkv" for k in range(len(bounds) - 1)]
        report = ctx.root("reports") / "episode-split.json"
        layout = m.get("deliverable.audio_layout")
        if not isinstance(layout, list) or not layout:
            raise GateError("the side has no recorded audio layout (deliverable.audio_layout): remux it again")
        audio = split_audio_plan(layout)
        from fstk.media.rates import project_rates

        from .base import SpaceNeed

        return StepPlan(self.id, params, inputs=[src], outputs=[*outs, report],
                        space=SpaceNeed("out", src.stat().st_size / 2**30 * 1.1, "the side's file, cut into episodes"),
                        summary=f"{src.name} → {len(outs)} episode files",
                        data={"src": str(src), "outs": [str(o) for o in outs], "bounds": bounds,
                              "report": str(report), "rate": project_rates(m).output_text, "audio": audio,
                              "work": str(ctx.root("reports") / "episode-split")})

    def run(self, ctx, plan):
        d = plan.data
        ff = ctx.tool("ffmpeg")
        src, work = Path(d["src"]), Path(d["work"])
        work.mkdir(parents=True, exist_ok=True)
        bounds, rate = d["bounds"], Fraction(d["rate"])
        info = ff._probe_json(["-show_streams", "-show_format"], src, what="streams")
        streams = info.get("streams") or []
        key = self._keyframes(ff, src)
        missing = [b for b in bounds[1:-1] if b not in key]
        if missing:
            raise ArtifactError(f"no key frame at output frame(s) {missing}: encode the side again (its encode puts "
                                "one at each episode start)")
        ctx.report(0.05, "cutting the picture at the episode starts (stream copy)")
        seg = work / "video-%03d.mkv"
        for old in work.glob("video-*.mkv"):
            old.unlink()
        ff.run(["-y", "-loglevel", "warning", "-i", str(src), "-map", "0:v:0", "-c", "copy", "-f", "segment",
                "-segment_frames", ",".join(str(b) for b in bounds[1:-1]), "-reset_timestamps", "1", str(seg)],
               name="episode-split-video", cancel=ctx.cancel)
        videos = [work / f"video-{k:03d}.mkv" for k in range(len(bounds) - 1)]
        if not all(v.is_file() for v in videos):
            raise ArtifactError(f"the picture was not cut into {len(videos)} parts")
        checks, outs = [], [Path(o) for o in d["outs"]]
        for k, (a, b) in enumerate(itertools.pairwise(bounds)):
            ctx.check_cancel()
            ctx.report(0.1 + 0.8 * k / len(outs), f"episode {k + 1} of {len(outs)}")
            out = outs[k]
            tmp = out.with_name(out.stem + ".tmp.mkv")
            args = ["-y", "-loglevel", "warning", "-i", str(videos[k]), "-i", str(src), "-map", "0:v:0"]
            codecs, meta = ["-c:v", "copy"], []
            t0, t1 = Fraction(a) / rate, Fraction(b) / rate
            audio_streams = [st for st in streams if st.get("codec_type") == "audio"]
            video = next(st for st in streams if st.get("codec_type") == "video")
            meta += self._meta("v:0", video.get("tags") or {}, video)
            for na, plan_t in enumerate(d["audio"]):
                src_st = audio_streams[plan_t["source_index"]]
                sr = int(src_st.get("sample_rate") or 0)
                s0, s1 = round(t0 * sr), round(t1 * sr)
                args += ["-map", f"1:a:{plan_t['source_index']}"]
                codecs += [f"-filter:a:{na}", f"atrim=start_sample={s0}:end_sample={s1},asetpts=PTS-STARTPTS"]
                codecs += self._codec(na, plan_t, src_st)
                st = audio_streams[na] if na < len(audio_streams) else src_st
                meta += self._meta(f"a:{na}", st.get("tags") or {}, st)
            res = ff.run([*args, *codecs, *meta, "-map_metadata", "-1", "-max_interleave_delta", "0", str(tmp)],
                         name=f"episode-split-{k + 1}", cancel=ctx.cancel)
            if not tmp.is_file():
                raise ArtifactError(f"episode {k + 1} was not written ({res.describe()})")
            checks.append(self._check(ctx, ff, tmp, b - a, float(t1 - t0), k + 1))
        problems = [c["detail"] for c in checks if not c["ok"]]
        if not problems:
            for out in outs:
                out.with_name(out.stem + ".tmp.mkv").replace(out)
        atomic_write_json(d["report"], {"schema": "fstk-episode-split-v1", "created_utc": utc_now_iso(),
                                        "episode": str(ctx.episode), "source": str(src), "bounds": bounds,
                                        "outputs": [str(o) for o in outs], "checks": checks,
                                        "status": "PASS" if not problems else "FAIL"})
        result = StepOutput(report=Path(d["report"]))
        result.data["issues"] = problems
        if not problems:
            result.artifacts["episode_files"] = {"root": "out", "name": outs[0].name}
            result.notes.append(f"{len(outs)} episode files: " + ", ".join(o.name for o in outs))
        return result

    @staticmethod
    def _codec(n: int, plan_t: dict, src_st: dict) -> list[str]:
        """Each part's sound, made from the side's: a lossless track stored losslessly again at its own sample
        format, a lossy one encoded again (from its lossless source) with the delivered settings."""
        from fstk.config.output import AUDIO_CODECS

        codec = AUDIO_CODECS.get(str(plan_t.get("codec") or "flac"), AUDIO_CODECS["flac"])
        if codec.lossless:
            fmt = src_st.get("sample_fmt") or "s32"
            return [f"-c:a:{n}", codec.codec, f"-sample_fmt:a:{n}", fmt]
        return [f"-c:a:{n}", codec.codec, f"-b:a:{n}", f"{int(plan_t.get('bitrate_kbps') or 192)}k",
                f"-ac:a:{n}", str(int(plan_t.get("channels") or 2))]

    @staticmethod
    def _meta(sel: str, tags: dict, st: dict) -> list[str]:
        out = []
        for key in ("title", "language"):
            if tags.get(key):
                out += [f"-metadata:s:{sel}", f"{key}={tags[key]}"]
        out += [f"-disposition:{sel}", "default" if (st.get("disposition") or {}).get("default") else "0"]
        return out

    @staticmethod
    def _keyframes(ff, path: Path) -> set[int]:
        idx = ff.packet_index(path)
        order = sorted(range(len(idx["pts"])), key=lambda i: idx["pts"][i])
        return {n for n, i in enumerate(order) if idx["key"][i]}

    @staticmethod
    def _check(ctx, ff, path: Path, frames: int, seconds: float, n: int) -> dict:
        got = ff.count_packets(path, "v:0", cancel=ctx.cancel)
        dur = float((ff._probe_json(["-show_format"], path, what="episode").get("format") or {}).get("duration") or 0)
        from .pairjoin import NULL_MUXER_NOTE

        dec = ff.null_decode(path, cancel=ctx.cancel)
        errors = [e for e in dec.errors if NULL_MUXER_NOTE not in e]     # the throwaway output's, not the file's
        ok = got == frames and abs(dur - seconds) <= 0.25 and dec.returncode == 0 and not errors
        return {"name": f"episode {n}", "ok": ok,
                "detail": f"episode {n}: {got} pictures (want {frames}), {dur:.3f} s (want {seconds:.3f}), decode "
                          f"{'clean' if dec.returncode == 0 and not errors else errors[:2]}"}

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])
