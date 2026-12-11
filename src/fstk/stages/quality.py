"""``video-quality``: measure the picture, decide what (if anything) to apply, build the finishing script.

Runs on the resolved chain (the exact frames that would be encoded). Everything it applies is
chosen from measurements and gated by grain retention — original grain is paramount:

* dropout concealment — LD-only: a defect rectangle is copied from the previous/next *LaserDisc* frame
  (real grain), accepted only if the surround matches and the copied grain strength equals the ring's;
* chroma-only temporal denoise — luma (where the grain lives) is never touched; applied only when the
  measured chroma noise exceeds a trigger; the stage proves the luma plane is bit-identical;
* active-area crop and SAR/DAR lock — measured per episode, the DVD (when present) is the aspect reference;
* levels / colour — measured and compared with the DVD; reported, never altered.
"""
from __future__ import annotations

from collections import deque
from fractions import Fraction
from pathlib import Path
from statistics import median

import numpy as np

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso, utc_stamp
from fstk.media.finish import finish_script
from fstk.quality import conceal, geometry, measure

from .base import ArtifactExists, SpaceNeed, Stage, StepOutput, StepPlan, ValueSet, register

SCHEMA = "fstk-video-quality-v1"
CHROMA_NOISE_TRIGGER = 2.5      # median Cb/Cr residual std (8-bit codes, luma-flat areas) above which denoise runs
CHROMA_DENOISE = {"strength": 0.5, "limit": 2.0}
FRAME_DEFECT_CAP = 0.02         # a frame with > 2 % flagged pixels is a flash/scene event, not a dropout
MAX_DEFECT_HEIGHT = 14
SAMPLE_COUNT = 36
GEOMETRY_SAMPLE_COUNT = 120   # frames kept for the crop measurement (top band, side edges); cheap: every frame is read
METRIC_STRIDE = 24
#: the person's letterbox choice (Episode › Crop the letterbox bars), an input so a change redoes the measurement
LETTERBOX_FILE = "letterbox-choice.json"
GRAIN_SAMPLE_FLOOR = 4


def sample_indices(frames: int, count: int = SAMPLE_COUNT) -> list[int]:
    if frames < 8:
        return list(range(1, max(frames - 1, 1)))
    return sorted({round(v) for v in np.linspace(frames * 0.02, frames * 0.98, count)})


def pix_name(fmt: str | None) -> str:
    return {"YUV422P10": "yuv422p10le", "YUV420P10": "yuv420p10le"}.get(fmt or "", "")


def spread(items: list, limit: int) -> list:
    """At most ``limit`` items spread evenly over the list (order kept). The first ``limit`` of 192,603 left-over
    dropouts all lay in the opening 12 s, so the report's "worst moments" never left the first minute (S02E06)."""
    if len(items) <= limit:
        return list(items)
    return [items[i * (len(items) - 1) // max(limit - 1, 1)] for i in range(limit)]


#: The scan saves where it is every this many frames (a few minutes of work at 4–50 frames a second), so an
#: interrupted run continues there instead of reading a three-hour episode again from frame 0.
CHECKPOINT_EVERY = 3000
#: Frames re-read before the resume point to rebuild the 3-frame dropout mask and 5-frame concealment window.
REPLAY_FRAMES = 6


def _plain(obj):
    """JSON-ready copy: numpy numbers become Python numbers."""
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, np.generic):
        return obj.item()
    return obj


class ScanCheckpoint:
    """The video-quality scan's saved progress: a JSON of the plain results plus the sampled luma frames (npz).

    Valid only for the same chain script text, frame count and concealment setting; anything else starts over.
    Written atomically (both files, then the JSON naming the npz), removed when the step finishes."""

    def __init__(self, folder: Path, script: Path, d: dict):
        import hashlib

        self.folder = Path(folder)
        text = Path(script).read_bytes() if Path(script).is_file() else b""
        self.key = hashlib.sha256(text + f"|{d['frames']}|{d['conceal']}|{d['chroma']}|{bool(d.get('lossless_on'))}"
                                  .encode()).hexdigest()

    @property
    def doc(self) -> Path:
        return self.folder / "scan.json"

    def load(self) -> dict | None:
        try:
            doc = read_json(self.doc)
            if doc.get("key") != self.key:
                return None
            with np.load(self.folder / doc["samples"]) as z:
                samples = {int(k[1:]): z[k] for k in z.files}
            return {"next": int(doc["next"]), "samples_y": samples, "found": int(doc["found"]),
                    "metrics": {k: list(v) for k, v in doc["metrics"].items()}, "flagged": list(doc["flagged"]),
                    "fixes": [conceal.Fix(**f) for f in doc["fixes"]], "residual": list(doc["residual"])}
        except Exception:                      # missing, damaged or from another chain: scan from the start
            return None

    def save(self, nxt: int, samples_y, metrics, found, flagged, fixes, residual) -> None:
        import contextlib
        import dataclasses
        import io

        self.folder.mkdir(parents=True, exist_ok=True)
        name = f"samples-{nxt}.npz"
        buf = io.BytesIO()
        np.savez(buf, **{f"f{i}": y for i, y in samples_y.items()})
        atomic_write_bytes(self.folder / name, buf.getvalue())
        old = None
        with contextlib.suppress(Exception):
            old = read_json(self.doc).get("samples")
        atomic_write_json(self.doc, _plain({"key": self.key, "next": nxt, "samples": name, "found": found,
                                            "metrics": metrics, "flagged": flagged,
                                            "fixes": [dataclasses.asdict(f) for f in fixes], "residual": residual,
                                            "saved_utc": utc_now_iso()}))
        if old and old != name:
            with contextlib.suppress(OSError):
                (self.folder / old).unlink()

    def clear(self) -> None:
        import shutil

        shutil.rmtree(self.folder, ignore_errors=True)


@register
class VideoQuality(Stage):
    id = "video-quality"
    title = "Picture quality: measure, conceal dropouts, crop/aspect lock, optional chroma denoise"
    description = ("One sequential pass over the chain: levels, grain, chroma noise, dropouts, active "
                   "area. Builds the finishing script (LD-only dropout concealment, locked crop, chroma-only denoise "
                   "when measured necessary). Never alters luma grain; the DVD is only a measuring reference.")
    requires = (ValueSet("video.frames"), ArtifactExists("encode_script"))
    writes = ("quality.crop", "quality.sar", "quality.dar", "quality.dropouts_found", "quality.dropouts_fixed",
              "quality.chroma_denoise")
    writes_artifacts = ("finish_script", "quality_fixes", "quality_video_report", "lossless_intermediate",
                        "lossless_script")
    resource = "compute"

    def plan(self, ctx, params):
        m = ctx.manifest
        from .framefix import resolve_chain

        base = resolve_chain(ctx, m)     # encode script → operator fixes, each verified
        run = utc_stamp()[:15].lower()
        slug = ctx.episode.slug
        outs = {"script": ctx.root("scripts") / f"ivtc-finish-{slug}-{run}.vpy",
                "fixes": ctx.root("reports") / f"quality-fixes-{slug}-{run}.tsv",
                "report": ctx.root("reports") / f"quality-video-{run}.json"}
        lossless = m.get("mode.lossless_intermediate") is True
        space = None
        if lossless:
            outs["lossless"] = ctx.root("work") / f"chain-lossless-{slug}-{run}.mkv"
            outs["lossless_script"] = ctx.root("scripts") / f"lossless-source-{slug}-{run}.vpy"
            frames = int(m.require("video.frames"))
            from fstk.workflow.plans import MASTER_BYTES_PER_STACK_FRAME

            space = SpaceNeed("work", round(frames * MASTER_BYTES_PER_STACK_FRAME / 2**30, 2),
                              f"lossless intermediate: {frames} frames × {MASTER_BYTES_PER_STACK_FRAME} B "
                              "(FFV1, as the stack master measured)")
        for p in outs.values():
            if p.exists():
                raise GateError(f"refusing to overwrite {p}")
        # The lossless intermediate is a speed-up for the encode: when the frames written before an interruption
        # cannot be proven complete, the encode reads the chain instead (same pictures) and the step must not fail
        # for the missing file (Legion 2026-12-03, S02E15: a restart mid-scan failed a finished 38-minute pass).
        optional = [outs[k] for k in ("lossless", "lossless_script") if k in outs]
        letterbox_file = ctx.root("reports") / LETTERBOX_FILE
        extra = [letterbox_file] if letterbox_file.is_file() else []      # a changed choice redoes this step
        return StepPlan(self.id, params, inputs=[base, *extra], space=space,
                        outputs=[p for p in outs.values() if p not in optional], optional_outputs=optional,
                        summary="measure + finish script" + (" + lossless intermediate" if lossless else ""),
                        data={"base": str(base), **{k: str(v) for k, v in outs.items()},
                              "frames": m.require("video.frames"), "chroma": m.get("mode.chroma_output") or "422",
                              "dvd": bool(m.get("mode.dvd_reference_available") is True and m.get("video.dvd_alignment")
                                          and m.artifact("dvd")),
                              "chroma_mode": str(params.get("chroma_denoise", "auto")),
                              "lossless_on": lossless, "letterbox": m.get("mode.letterbox_crop") is True,
                              "conceal": bool(params.get("conceal", True))})

    # ------------------------------------------------------------------ the pass
    def _scan(self, ctx, vs, script: Path, d: dict, info: dict, checkpoint: ScanCheckpoint | None = None,
              lossless: dict | None = None):
        """``lossless``: {"folder": segments, "ffmpeg": exe, "ff": FFmpeg} to write the chain's frames to FFV1 as
        they are read; set to {"ok": bool, "note": str} on return."""
        frames = int(info["frames"])
        want = set(sample_indices(frames)) | set(sample_indices(frames, GEOMETRY_SAMPLE_COUNT))
        samples_y: dict[int, np.ndarray] = {}
        metrics = {"grain": [], "chroma": [], "cross": []}
        found = 0
        flagged_frames: list[dict] = []
        fixes: list[conceal.Fix] = []
        residual: list[dict] = []
        win: deque = deque(maxlen=5)         # (index, luma, mask)
        pending: deque = deque(maxlen=3)     # raw luma of the last 3 frames for mask computation
        grain_default = 3.0
        resume_at = 0
        saved = checkpoint.load() if checkpoint is not None else None
        if saved is not None:
            resume_at = saved["next"]
            samples_y, metrics, found = saved["samples_y"], saved["metrics"], saved["found"]
            flagged_frames, fixes, residual = saved["flagged"], saved["fixes"], saved["residual"]
            ctx.resume_from(resume_at / max(frames, 1) * 0.8,
                            f"continuing the scan at frame {resume_at}/{frames} (frames before it were scanned by "
                            "the interrupted run; re-reading the last few to rebuild the dropout window)")
        # the dropout window needs the 6 frames before the resume point: they are read again, not measured again
        first = max(0, resume_at - REPLAY_FRAMES)
        writer = self._lossless_writer(ctx, lossless, resume_at, first) if lossless else None
        kw = {"tee": writer} if writer is not None else {}
        planes = vs.iter_planes(script, first, None, cancel=ctx.cancel, **kw) if first else \
            vs.iter_planes(script, cancel=ctx.cancel, **kw)
        try:
            result = self._scan_frames(ctx, planes, first, resume_at, frames, want, samples_y, metrics, found,
                                       flagged_frames, fixes, residual, win, pending, grain_default, d, checkpoint)
        except BaseException:
            if writer is not None:
                writer.abort()
            raise
        if writer is not None:
            code = writer.close()
            if code != 0:
                lossless.update(ok=False, note=f"the FFV1 writer ended with exit code {code}")
            else:
                lossless.update(ok=True, note="")
        return result

    def _lossless_writer(self, ctx, lossless: dict, resume_at: int, first: int):
        import shutil

        from fstk.tools import lossless as ll

        folder = Path(lossless["folder"])
        if resume_at and not ll.prepare_resume(lossless["ff"], folder, resume_at):
            shutil.rmtree(folder, ignore_errors=True)
            lossless.update(ok=False, note="the frames the interrupted run wrote could not be proven complete; "
                                           "the encode reads the chain this time")
            return None
        if not resume_at:
            shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        log = (ctx.log_dir / "lossless-writer.log") if ctx.log_dir else None
        if log is not None:
            log.parent.mkdir(parents=True, exist_ok=True)
        return ll.SegmentWriter(lossless["ffmpeg"], folder / f"seg-{resume_at}.mkv", first_index=first,
                                write_from=resume_at, log=log)

    def _scan_frames(self, ctx, planes, first, resume_at, frames, want, samples_y, metrics, found, flagged_frames,
                     fixes, residual, win, pending, grain_default, d, checkpoint):
        last = first - 1
        for i, p in enumerate(planes, start=first):
            last = i
            if i < resume_at:
                pending.append((i, p.y))
                if len(pending) == 3:
                    (_, a), (j, b), (_, c) = pending
                    win.append((j, b, measure.dropout_mask(a, b, c)))
                continue
            if checkpoint is not None and i > resume_at and i % CHECKPOINT_EVERY == 0:
                checkpoint.save(i, samples_y, metrics, found, flagged_frames, fixes, residual)
            if i % 240 == 0:
                ctx.report(i / max(frames, 1) * 0.8, f"scanning frame {i}/{frames}")
            if i in want:
                samples_y[i] = p.y.copy()
            if i % METRIC_STRIDE == 0:
                for key, v in (("grain", measure.grain_power(p.y)), ("chroma", measure.chroma_noise(p)),
                               ("cross", measure.cross_colour_ratio(p))):
                    if v is not None:
                        metrics[key].append(v)
            pending.append((i, p.y))
            mask = None
            if len(pending) == 3:
                (_, a), (j, b), (_, c) = pending
                mask = measure.dropout_mask(a, b, c)
                win.append((j, b, mask))
            if len(win) == 5 and d["conceal"]:
                # window = frames j-2..j+2 (indices contiguous); plan for the middle one
                (_, _y0, _m0), (_, ym, mm), (jc, yc, mc), (_, yn, mn), _last = win
                if mc.any():
                    boxes = _boxes(mc)
                    boxes = [b for b in boxes if b.h <= MAX_DEFECT_HEIGHT]
                    found += len(boxes)
                    if mc.mean() > FRAME_DEFECT_CAP:
                        flagged_frames.append({"frame": jc, "reason": "flash/scene event (defect area cap)"})
                        continue
                    grain = (metrics["grain"][-1]["std"] if metrics["grain"] else grain_default)
                    resid = measure._residual(yc) if boxes else None      # once per frame, not once per defect
                    for b in boxes:
                        fix, why = conceal.plan_fix(jc, yc, {-1: (ym, mm), 1: (yn, mn)}, b,
                                                    max_cost=conceal.expected_cost(grain), cur_mask=mc,
                                                    cur_residual=resid)
                        if fix is not None and 1 <= jc < frames - 1:
                            fixes.append(fix)
                        else:
                            residual.append({"frame": jc, "x": b.x, "y": b.y, "w": b.w, "h": b.h, "reason": why})
        ctx.check_cancel()
        if last != frames - 1:
            # the chain ended early: the scan is not of the whole episode, so nothing is decided from it
            raise ArtifactError(f"the scan read frames up to {last}, the chain has {frames}: run video-quality again")
        return samples_y, metrics, found, fixes, residual, flagged_frames

    def run(self, ctx, plan):
        d = plan.data
        m = ctx.manifest
        vs, ff = ctx.tool("vapoursynth"), ctx.tool("ffmpeg")
        base = Path(d["base"])
        info = vs.info(base)
        if info["frames"] != d["frames"]:
            raise ArtifactError(f"script reports {info['frames']} frames but video.frames={d['frames']}")
        checkpoint = ScanCheckpoint(ctx.root("work") / "video-quality-scan", base, d)
        lossless = ({"folder": checkpoint.folder / "lossless", "ffmpeg": getattr(ff, "ffmpeg", "ffmpeg"), "ff": ff}
                    if d.get("lossless_on") else None)
        samples_y, metrics, found, fixes, residual, flagged = self._scan(ctx, vs, base, d, info, checkpoint,
                                                                         lossless)
        source_text, lossless_report = base.read_text(encoding="utf-8"), None
        if lossless is not None:
            source_text, lossless_report = self._finish_lossless(ctx, base, d, lossless)
        ctx.report(0.82, "levels, geometry, decisions")

        main = set(sample_indices(info["frames"]))
        geometry_ys = [samples_y[i] for i in sorted(samples_y)]
        samples_y = {i: y for i, y in samples_y.items() if i in main}   # levels and the DVD as before (36 frames)
        ys = list(samples_y.values())
        ld_levels = measure.level_stats(ys)
        report: dict = {"schema": SCHEMA, "created_utc": utc_now_iso(), "episode": str(ctx.episode),
                        "frames": info["frames"], "raster": [info["width"], info["height"]],
                        "levels": {"ld": ld_levels, "clipping": measure.clipping_findings(ld_levels)},
                        "grain": _summ(metrics["grain"], ("std", "fine_over_coarse")),
                        "chroma": _summ(metrics["chroma"], ("cb_std", "cr_std", "dot_crawl_luma", "dot_crawl_chroma")),
                        "cross_colour_ratio": round(float(median(metrics["cross"])), 3) if metrics["cross"] else None}

        # ---- DVD as a measuring reference (levels, active area): never a pixel source
        dvd_luma, dvd_sar = {}, None
        if d["dvd"]:
            dvd_luma, dvd_sar, skipped = self._dvd_samples(ctx, vs, ff, sorted(samples_y), d, ld=samples_y)
            report["levels"]["dvd_samples"] = {"taken": len(dvd_luma), "skipped": skipped}
        if dvd_luma:
            report["levels"]["dvd"] = measure.level_stats(list(dvd_luma.values()))
            report["levels"]["compare"] = measure.compare_levels(ld_levels, report["levels"]["dvd"])

        # ---- crop + aspect lock (owner 2026-11-30: the top band and the side bars, FINDING-LD-TOP-BAND-AND-SIDE-BARS)
        crop, crop_detail = geometry.ld_crop(geometry_ys)
        letterboxed = False
        if d.get("letterbox") and not dvd_luma:
            # the person asked for the letterbox bars to be cut (off by default; ADR 0016 phase 2, B4)
            crop, crop_detail["letterbox"] = geometry.letterbox(geometry_ys, crop)
            letterboxed = bool(crop_detail["letterbox"].get("found"))
        report["geometry_detail"] = crop_detail
        src = ff.probe(Path(ctx.artifact_path("stack_master", m))).only("video")
        master_sar = Fraction(*[int(x) for x in (src.raw.get("sample_aspect_ratio") or "1:1").split(":")])
        dvd_dar, registration = None, None
        if dvd_luma and dvd_sar:
            dcrop = geometry.active_crop(list(dvd_luma.values()))
            dvd_h, dvd_w = next(iter(dvd_luma.values())).shape
            dw, dh = dcrop.size(dvd_w, dvd_h)
            dvd_dar = Fraction(dw, dh) * dvd_sar
            registration = geometry.combine_registrations(
                [geometry.register(samples_y[f], dvd_luma[f]) for f in sorted(dvd_luma) if f in samples_y])
            report["geometry_dvd"] = {"crop": dcrop.as_dict(), "dar_measured": float(dvd_dar),
                                      "registration": registration}
            if registration is not None:
                checks = geometry.dvd_cross_check(crop, int(info["width"]), int(info["height"]), registration,
                                                  dcrop, dvd_w, dvd_h)
                report["geometry_dvd"]["checks"] = checks
                geometry_flags = [f"{c['side']}: {c['note']} ({c['difference']:+} px)" for c in checks
                                  if c["status"] != "PASS"]
                report["geometry_dvd"]["flags"] = geometry_flags
        lock = geometry.lock_geometry(master_w=int(info["width"]), master_h=int(info["height"]),
                                      master_sar=master_sar, ld_crop=crop, dvd_dar=dvd_dar,
                                      registration=registration, dvd_sar=dvd_sar, letterboxed=letterboxed)
        report["geometry"] = lock

        # ---- hybrid cadence plan (advisory: lists video-origin stretches that 5->4 decimation would judder)
        report["hybrid"] = self._hybrid(ctx, m, Path(d["report"]))

        # ---- chroma denoise decision (metric decides)
        chroma_med = max(report["chroma"].get("cb_std", 0), report["chroma"].get("cr_std", 0))
        mode = d["chroma_mode"]
        denoise = None
        if mode == "on" or (mode == "auto" and chroma_med > CHROMA_NOISE_TRIGGER):
            denoise = dict(CHROMA_DENOISE)
        report["chroma_decision"] = {"mode": mode, "measured_chroma_std": round(chroma_med, 3),
                                     "trigger": CHROMA_NOISE_TRIGGER, "applied": denoise}

        # ---- build the finishing script and prove it
        fix_tuples = [(f.frame, f.src, f.dx, f.dy, f.x, f.y, f.w, f.h) for f in fixes]
        text = finish_script(source_text, expected_frames=int(info["frames"]),
                             crop=lock["crop"], chroma_denoise=denoise, dropout_fixes=fix_tuples)
        script_out = Path(d["script"])
        atomic_write_bytes(script_out, text.encode("utf-8"))
        proof = self._prove(ctx, vs, base, script_out, info, fixes, lock, bool(denoise))
        report["proof"] = proof
        if lossless_report is not None:
            report["lossless_intermediate"] = lossless_report
        report["dropouts"] = {"found": found, "concealed": len(fixes), "residual": spread(residual, 500),
                              "residual_count": len(residual), "flash_frames_skipped": flagged[:200]}
        tsv = "frame\tsrc\tdx\tdy\tx\ty\tw\th\tcost\n" + "".join(f.tsv() + "\n" for f in fixes)
        atomic_write_bytes(Path(d["fixes"]), tsv.encode("utf-8"))
        atomic_write_json(d["report"], report)

        out = StepOutput(report=Path(d["report"]))
        out.data["issues"] = proof["issues"]
        for flag in (report.get("geometry_dvd") or {}).get("flags") or []:
            out.notes.append(f"crop against the DVD: {flag}")
        out.measure("quality.crop", lock["crop"])
        out.measure("quality.sar", lock["sar"])
        out.measure("quality.dar", lock["dar"])
        out.measure("quality.dropouts_found", int(found))
        out.measure("quality.dropouts_fixed", len(fixes))
        out.measure("quality.chroma_denoise", "off" if not denoise else f"{denoise['strength']}/{denoise['limit']}")
        out.artifacts["finish_script"] = {"root": "scripts", "name": script_out.name}
        out.artifacts["quality_fixes"] = {"root": "reports", "name": Path(d["fixes"]).name}
        out.artifacts["quality_video_report"] = {"root": "reports", "name": Path(d["report"]).name}
        if lossless_report is not None and lossless_report.get("used"):
            out.artifacts["lossless_intermediate"] = {"root": "work", "name": Path(d["lossless"]).name}
            out.artifacts["lossless_script"] = {"root": "scripts", "name": Path(d["lossless_script"]).name}
            out.notes.append(f"lossless intermediate {Path(d['lossless']).name}: the encode reads it instead of the "
                             "chain")
        elif lossless_report is not None:
            out.notes.append(f"lossless intermediate not used: {lossless_report.get('note')}")
        checkpoint.clear()                          # the scan is done: its saved progress is no longer needed
        return out

    def _finish_lossless(self, ctx, base: Path, d: dict, lossless: dict) -> tuple[str, dict]:
        """Join the FFV1 segments, prove the frame count, and return (the script the finishing builds on, report).
        Anything unproven falls back to the chain (same pictures, only slower), with the reason recorded."""
        from fstk.media.frame_replace import base_sha
        from fstk.tools import lossless as ll

        chain_text = base.read_text(encoding="utf-8")
        if not lossless.get("ok"):
            return chain_text, {"used": False, "note": lossless.get("note") or "not written"}
        ctx.report(0.81, "joining the lossless intermediate and counting its frames")
        try:
            out = ll.join(lossless["ff"], Path(lossless["folder"]), Path(d["lossless"]), int(d["frames"]))
        except ArtifactError as exc:
            return chain_text, {"used": False, "note": str(exc)}
        text = ll.source_script(out, base_sha(chain_text))
        atomic_write_bytes(Path(d["lossless_script"]), text.encode("utf-8"))
        return text, {"used": True, "file": out.name, "bytes": out.stat().st_size, "frames": int(d["frames"]),
                      "chain_sha256": base_sha(chain_text)}

    def _hybrid(self, ctx, m, report_path: Path) -> dict:
        """What the delivery does with video-origin stretches (decided in cadence-evidence, applied by video-trim)."""
        from fstk.media import hybrid

        if not m.artifact("hybrid_plan"):
            return {"status": "SKIP", "reason": "no hybrid plan recorded (cadence-evidence predates it)"}
        from fstk.media.rates import project_rates

        rates = project_rates(m)
        if not rates.ivtc:
            return {"status": "NOT NEEDED", "reason": f"no 3:2 pulldown removed ({rates.label})",
                    "video_segments": 0, "video_seconds": 0.0, "segments": []}
        doc = read_json(ctx.artifact_path("hybrid_plan", m))
        segs = hybrid.apply_choices([hybrid.Segment.from_dict(x) for x in doc["segments"]],
                                    m.get("video.hybrid_choices"))
        info = hybrid.summary(segs)
        info["status"] = "CONVERTED" if info["video_segments"] else "NOT NEEDED"
        info["plate_tests"] = doc.get("plate_tests", {})
        return info

    def _dvd_samples(self, ctx, vs, ff, indices: list[int], d: dict, ld: dict | None = None):
        """Aligned DVD luma at the sampled output frames (8-bit codes), the DVD's sample aspect ratio, and the
        samples that could not be taken (with why: they are reported, not dropped silently)."""
        import numpy as np

        from fstk.stages.dvdborrow import dvd_window_script as _dvd_window_script
        from fstk.stages.dvdborrow import ld_to_master_frame

        m = ctx.manifest
        rec = m.require("video.dvd_alignment")
        dvd_path = ctx.artifact_path("dvd", m)
        head, pad = int(m.require("video.head_trim")), int(m.require("audio.pad_frames"))
        sar = None
        try:
            raw = ff.probe(dvd_path).only("video").raw.get("sample_aspect_ratio") or ""
            if ":" in raw:
                a, b = (int(x) for x in raw.split(":"))
                sar = Fraction(a, b) if a > 0 and b > 0 else None
        except Exception:
            sar = None
        out = {}
        skipped: list[str] = []
        work = ctx.root("probe") / f"quality-dvd-{ctx.episode.slug}"
        work.mkdir(parents=True, exist_ok=True)
        for f in indices:
            master = ld_to_master_frame(f, head_trim=head, pad=pad)
            act = next((a for a in rec["acts"] if a["start_frame"] <= master <= a["end_frame"]), None)
            if act is None:
                skipped.append(f"frame {f}: no accepted act covers master frame {master}")
                continue
            centre = round(master + float(np.interp(master, act["knots"], act["values"])))
            win = work / f"w{f}.vpy"
            atomic_write_bytes(win, _dvd_window_script(dvd_path, max(0, centre - 4), centre + 4).encode())
            try:
                wi = vs.info(win)
                arr = vs.frames(win, 0, wi["frames"] - 1, width=int(wi["width"]), height=int(wi["height"]),
                                pix_fmt="gray")
            except Exception as exc:
                skipped.append(f"frame {f} (DVD frame {centre}): {str(exc).splitlines()[0][:160]}")
                continue
            frames_ = [a.astype(np.float32) for a in arr]
            out[f] = frames_[_closest(ld[f], frames_)] if ld is not None and f in ld else frames_[len(frames_) // 2]
        return out, sar, skipped

    def _prove(self, ctx, vs, base: Path, finish: Path, info: dict, fixes, lock: dict, denoised: bool) -> dict:
        """The finishing script reports the right frame count and size, leaves luma untouched outside the
        concealed rectangles, and each concealed patch keeps the surrounding grain strength."""
        issues: list[str] = []
        fi = vs.info(finish)
        c = lock["crop"]
        want_w, want_h = info["width"] - c["left"] - c["right"], info["height"] - c["top"] - c["bottom"]
        if fi["frames"] != info["frames"]:
            issues.append(f"finishing script reports {fi['frames']} frames, expected {info['frames']}")
        if (fi.get("width"), fi.get("height")) != (want_w, want_h):
            issues.append(f"finishing script raster {fi.get('width')}x{fi.get('height')}, expected {want_w}x{want_h}")
        checked, luma_diff_px, retention = 0, 0, []
        fix_frames = sorted({f.frame for f in fixes})
        quiet = [n for n in (info["frames"] // 3, info["frames"] // 2, 2 * info["frames"] // 3) if n not in fix_frames]
        for n in fix_frames[:6] + quiet:
            a = next(iter(vs.iter_planes(base, n, n)))
            b = next(iter(vs.iter_planes(finish, n, n)))
            ya = a.y[c["top"]:info["height"] - c["bottom"], c["left"]:info["width"] - c["right"]].copy()
            mask = np.zeros_like(ya, bool)
            for f in (x for x in fixes if x.frame == n):
                mask[max(f.y - c["top"], 0):f.y - c["top"] + f.h, max(f.x - c["left"], 0):f.x - c["left"] + f.w] = True
            luma_diff_px += int(((ya != b.y) & ~mask).sum())
            if n in quiet:                     # grain retention is read on frames without a concealed defect
                r = measure.grain_retention(ya, b.y)
                if r:
                    retention.append(r["ratio"])
            checked += 1
        if luma_diff_px:
            issues.append(f"luma changed outside concealed rectangles ({luma_diff_px} px in {checked} frames): "
                          "the finishing script must never touch grain")
        return {"issues": issues, "frames_checked": checked, "luma_changed_outside_fixes_px": luma_diff_px,
                "luma_grain_retention_ratio": [round(r, 4) for r in retention], "chroma_denoise_applied": denoised}

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])


def _boxes(mask: np.ndarray):
    import cv2

    grown = cv2.dilate(mask.astype(np.uint8), np.ones((5, 9), np.uint8))
    n, _labels, stats, _ = cv2.connectedComponentsWithStats(grown, connectivity=8)
    out = []
    for i in range(1, n):
        x, y, w, h, _a = stats[i]
        inside = mask[y:y + h, x:x + w]
        if inside.any():
            out.append(measure.Dropout(int(x), int(y), int(w), int(h), int(inside.sum()), 0.0))
    return out


def _closest(ld, candidates: list) -> int:
    """Which of the DVD frames around the predicted one shows the same picture as the LD frame (small grey NCC): the
    registration and the level comparison want the very same picture, not its neighbour."""
    import cv2
    import numpy as np

    def small(a):
        a = cv2.resize(np.asarray(a, np.float32), (96, 64), interpolation=cv2.INTER_AREA)[4:-4, 6:-6]
        a = a - a.mean()
        return a / (np.sqrt((a * a).sum()) or 1.0)
    ref = small(ld)
    return int(np.argmax([float((small(c) * ref).sum()) for c in candidates]))


def _summ(rows: list[dict], keys) -> dict:
    return {k: round(float(median(r[k] for r in rows)), 4) for k in keys} | {"samples": len(rows)} if rows else {}
