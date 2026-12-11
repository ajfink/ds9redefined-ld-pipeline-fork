"""Final encode stage (video only; encoder and quality from the output settings).

``encode-final`` (v38 ``encode_episode_mac.py --pass final`` + ``validate_encoded_video.py``):
* the chain encoded is ``encode_script`` plus any operator frame fixes and the measured finishing, each verified
  against the script it was built on (there is no PAD splice any more: ADR 0004);
* the chain must report exactly the measured ``video.frames``;
* the encode goes to ``<name>.tmp.mkv`` and is moved into place only after the encoded stream
  passes every check (profile, pixel format, rate, raster, decode-counted frames, a clean full
  decode, duration within 2 ms); an existing deliverable is never overwritten;
* audio is handled separately (remux), so audio fixes never re-run x265;
* encoder, quality, preset and tune come from the output settings (machine defaults or this episode's
  own, ``fstk.config.output``); x265 always uses tune grain; average-bitrate mode runs two passes;
  the settings used and the stream properties expected are recorded as ``deliverable.video_encoding``;
* no human review (owner decision 2026-11-21): the settings are fixed and every check above is
  automatic, so a verified encode goes straight on to remux.
"""
from __future__ import annotations

import os
import re
from datetime import UTC
from fractions import Fraction
from pathlib import Path

from fstk.core.errors import ArtifactError, FstkError, GateError, WorkflowError
from fstk.core.fsio import atomic_write_json
from fstk.core.timeutil import utc_now_iso
from fstk.media import fidelity as fid
from fstk.media.encode import (
    check_encoded_stream,
    display_aspect,
    final_encode_args,
)
from fstk.media.finish import finish_matches_base
from fstk.tools import process

from .base import ArtifactExists, SpaceNeed, Stage, StepOutput, StepPlan, ValueSet, register


def finished_anyway(res, served: dict, frames: int) -> bool:
    """vspipe ended with STATUS_CONTROL_C_EXIT that fstk did not send, after reporting it served every frame,
    and FFmpeg exited 0 (the encoded stream is still fully verified afterwards)."""
    stages = res.stages or [res]
    return (len(stages) == 2 and process.interrupted_unasked(stages[0]) and stages[1].returncode == 0
            and served.get("frames") == frames)

@register
class EncodeFinal(Stage):
    id = "encode-final"
    title = "Final encode (video only)"
    description = ("One fresh encode from the measured IVTC script with the episode's output settings "
                   "(default x265 CRF 14 / slow / grain, 10-bit 4:2:2); verified before use.")
    requires = (ValueSet("video.frames"), ValueSet("video.duration_s"), ValueSet("audio.capture"),
                ArtifactExists("encode_script"), ArtifactExists("stack_master"))
    writes_artifacts = ("padfixed_video",)
    writes = ("deliverable.video_encoding",)
    resource = "compute"

    def plan(self, ctx, params):
        try:
            planned, basis = float(params["planned_gib"]), str(params["estimate_basis"])
        except (KeyError, TypeError, ValueError):
            raise GateError("encode-final needs planned_gib and estimate_basis (a defensible estimate)") from None
        m = ctx.manifest
        out = ctx.root("out") / f"{ctx.episode.code}-23.976-padfixed-video.mkv"
        rev = 2
        while out.exists():          # a fresh encode after review choices: never overwrite, number the revision
            out = ctx.root("out") / f"{ctx.episode.code}-23.976-padfixed-video-r{rev}.mkv"
            rev += 1
        tmp = out.with_name(out.stem + ".tmp" + out.suffix)
        from .framefix import resolve_chain

        script = resolve_chain(ctx, m)   # encode script → operator fixes, verified
        if m.artifact("finish_script"):   # measured finishing (crop, concealment, optional chroma denoise)
            fin = ctx.artifact_path("finish_script", m)
            fin_text, chain_text = fin.read_text(encoding="utf-8"), script.read_text(encoding="utf-8")
            if not finish_matches_base(fin_text, chain_text) and not lossless_finish_matches(ctx, m, fin_text,
                                                                                               chain_text):
                raise GateError("finish_script was built from an older chain; re-run video-quality")
            script = fin
        master = ctx.artifact_path("stack_master", m)
        from .splits import CHOICE_FILE as SPLITS_FILE
        from .splits import needs_splits

        keyframes: list[int] = []
        extra_inputs: list[Path] = []
        if needs_splits(ctx.episode, m):
            # several episodes on one side: a key frame where each starts, so each can be cut out by copying
            extra_inputs.append(ctx.root("reports") / SPLITS_FILE)
            keyframes = [int(p) for p in m.require("video.splits")["points"]]
        report = ctx.root("reports") / "encode-final.json"
        from fstk.config.output import OutputSettings, describe_video, effective, validate_group

        try:
            settings = effective(ctx.profile, m)
        except FstkError as exc:
            raise GateError(str(exc)) from None
        video = dict(settings.video)
        chosen_chroma = m.get("mode.chroma_output")
        if chosen_chroma and "video" not in settings.overridden:
            video["chroma"] = chosen_chroma        # the episode's earlier chroma decision wins over a default
        if "preset" in params:
            video["preset"] = str(params["preset"])   # smoke runs only; recorded as a recipe override
        problems = validate_group("video", video)
        if problems:
            raise GateError("; ".join(problems))
        settings = OutputSettings(video, settings.audio, settings.overridden)
        frames = int(m.require("video.frames"))
        estimate = frames * settings.encoder.bytes_per_frame / 2**30
        if estimate > planned:
            planned = round(estimate, 2)
            basis = f"{frames} frames × {settings.encoder.bytes_per_frame} B ({settings.encoder.label})"
        encode_gib = planned
        head = f"{describe_video(settings)} → {out.name}"
        reuse = None
        if tmp.is_file():
            ident = attempt_identity(script, master, settings.to_dict(), chroma=video["chroma"],
                                     preset=str(video["preset"]), frames=frames, out_name=out.name,
                                     keyframes=keyframes)
            reuse = reuse_basis(tmp, ident, ctx.previous, f"{self.id}: {head}", [script, master])
        if reuse:
            # the file is already on disk: promoting it needs no new space
            planned, basis = 0.001, f"reusing the finished encode already on disk ({reuse})"
            tail = f" (reusing the finished encode from {reuse}; it is verified again before it is accepted)"
        elif tmp.exists():
            # a failed or cut-off attempt left its file: kept for inspection beside the new one, not in its way
            # (S01E20 2026-11-25: the leftover of a failed encode blocked the next encode for the whole night)
            tail = f" (the previous attempt's file will be kept as {_set_aside_path(out).name})"
        else:
            tail = ""
        return StepPlan(self.id, params, inputs=[script, master, *extra_inputs], outputs=[out, report],
                        space=SpaceNeed("out", planned, basis),
                        summary=head + tail,
                        data={"reuse": reuse, "encode_gib": encode_gib, "script": str(script), "master": str(master), "out": str(out), "tmp": str(tmp),
                              "report": str(report), "frames": m.require("video.frames"),
                              "duration": m.require("video.duration_s"), "capture": m.require("audio.capture"),
                              "locked_dar": m.get("quality.dar"), "keyframes": keyframes,
                              "rates": {"system": m.get("video.system"), "picture": m.get("mode.picture")},
                              "chroma": video["chroma"], "settings": settings.to_dict(),
                              "description": describe_video(settings),
                              # anything but the settings' preset is a recorded override (smoke runs only)
                              "preset": str(video["preset"]),
                              "recipe_override": "preset" in params})

    def run(self, ctx, plan):
        d = plan.data
        vs, ff = ctx.tool("vapoursynth"), ctx.tool("ffmpeg")
        info = vs.info(Path(d["script"]))
        if info["frames"] != d["frames"]:
            raise ArtifactError(f"script reports {info['frames']} frames but video.frames={d['frames']}")
        src = ff.probe(Path(d["master"])).only("video")
        aspect = d.get("locked_dar") or display_aspect(src.raw.get("sample_aspect_ratio", ""), int(src.raw["width"]),
                                                       int(src.raw["height"]))
        Path(d["tmp"]).parent.mkdir(parents=True, exist_ok=True)
        from fstk.config.output import OutputSettings, expected_video
        from fstk.tools.progress_lines import LineProgress

        sd = d["settings"]
        settings = OutputSettings(sd["video"], sd["audio"], tuple(sd.get("overridden") or ()))
        from fstk.media.rates import rates_for

        rates = rates_for(**(d.get("rates") or {}))
        common = dict(aspect=aspect, frames=d["frames"], duration_s=d["duration"], capture=d["capture"],
                      out=d["tmp"], settings=settings, rates=rates,
                      # half a frame early: FFmpeg forces the first frame at or after each time, so it is exactly frame k
                      keyframes=[float((k - Fraction(1, 2)) / rates.output) for k in d.get("keyframes") or []])
        served: dict[str, int] = {}
        tmp = Path(d["tmp"])
        out_path = Path(d["out"])
        reused_plan = bool(d.get("reuse"))

        def encode():
            if tmp.exists():
                _set_aside(tmp, out_path)
            if reused_plan:   # planned as a reuse (no space reserved): make sure a full encode fits first
                import shutil

                free = shutil.disk_usage(tmp.parent).free / 2**30
                if free < float(d["encode_gib"]):
                    raise ArtifactError(f"the kept encode failed its checks and a new encode needs about "
                                        f"{d['encode_gib']} GiB, but {free:.1f} GiB is free on {tmp.parent}")
            ctx.report(0.0, f"encoding {d['frames']} frames")
            served.clear()
            res = _encode()
            ctx.check_cancel()
            if not tmp.is_file() or tmp.stat().st_size == 0:
                raise ArtifactError(f"encoder produced no output ({res.describe()})")
            if res.returncode in (0,) or finished_anyway(res, served, d["frames"]):
                # what this file was made from, so a later run can reuse it if a check after the encode fails
                ident = attempt_identity(Path(d["script"]), Path(d["master"]), d["settings"], chroma=d["chroma"],
                                         preset=d["preset"], frames=int(d["frames"]), out_name=out_path.name,
                                         keyframes=d.get("keyframes"))
                write_attempt_record(tmp, ident)
            return res

        def watched(progress):
            def on_line(name: str, line: str) -> None:
                hit = re.match(r"Output (\d+) frames", line) if name.startswith("vspipe") else None
                if hit:
                    served["frames"] = int(hit.group(1))
                progress(name, line)
            return on_line

        def _encode():
            return self._encode_passes(ctx, vs, d, settings, common, served, watched)

        reused = None
        if d.get("reuse") and tmp.is_file():
            reused = d["reuse"]
            ctx.resume_from(0.88, f"checking the finished encode kept from {reused}")
            res = None
        else:
            res = encode()
        expected = expected_video(settings)

        def check_stream():
            ctx.report(0.9, "verifying encoded stream (full decode)")
            info_out = ff.probe(tmp)
            stream = info_out.only("video")
            decode = ff.null_decode(tmp, progress=LineProgress(ctx.report, total_frames=d["frames"], base=0.9,
                                                               span=0.09, label="verifying"))
            # a second, independent count without a second decode (it took 14-15 minutes): the container's packets,
            # one per picture in this output; any other number is settled by decoding as before
            try:
                counted = ff.count_packets(tmp)
            except Exception:
                counted = None
            if counted != d["frames"]:
                counted = ff.count_frames(tmp)
            return check_encoded_stream(stream.raw, probe_frames=counted, decoded_frames=decode.frames,
                                        decode_errors=decode.errors, duration_s=info_out.duration_s,
                                        expected_frames=d["frames"], expected_duration_s=d["duration"],
                                        expected_raster=(int(info.get("width", src.raw["width"])),
                                                         int(info.get("height", src.raw["height"]))),
                                        chroma=d["chroma"], expected=expected, rate=rates.output_text)

        issues = check_stream()
        notes: list[str] = []
        if reused and issues:
            # the kept file was not a complete, correct encode after all: set it aside and encode as usual
            notes.append(f"the kept encode from {reused} failed its checks ({'; '.join(issues)[:200]}); re-encoded")
            reused = None
            res = encode()
            issues = check_stream()
        elif reused:
            notes.append(f"reused the finished encode from {reused} (stream verified again: frame count, duration, "
                         f"raster, full decode)")
        fidelity = None
        if not issues:
            ctx.report(0.99, "comparing sampled frames of the encode with its source")
            fidelity = encode_fidelity(vs, ff, Path(d["script"]), tmp, int(d["frames"]), cancel=ctx.cancel)
            issues += fidelity.issues
            if fidelity.not_run:
                notes.append(f"encode check not run: {fidelity.not_run}. The stream itself was verified above "
                             f"(frame count, duration, raster, decode); re-run the check by running this step again")
        if res is not None and res.returncode not in (0,):
            if finished_anyway(res, served, d["frames"]):
                notes.append(f"vspipe ended with 0xC000013A (a console control event fstk did not send) after it had "
                             f"served all {d['frames']} frames; FFmpeg finished cleanly and the stream verified above")
            else:
                issues.append(f"encode pipeline exit codes {[s.returncode for s in res.stages]}")
        atomic_write_json(d["report"], {"schema": "fstk-encode-final-v1", "created_utc": utc_now_iso(),
                                        "episode": str(ctx.episode), "aspect": aspect, "chroma": d["chroma"], "preset": d["preset"],
                                        "settings": d["settings"], "description": d["description"],
                                        "expected_stream": expected,
                                        "fidelity": fidelity.to_dict() if fidelity is not None else None,
                                        "recipe_override": d["recipe_override"], "issues": issues, "notes": notes,
                                        "reused_attempt": reused,
                                        "status": "PASS" if not issues else "FAIL",
                                        "encoded": str(d["out"]) if not issues else str(tmp)})
        if not issues:
            os.replace(tmp, d["out"])
            _attempt_record(tmp).unlink(missing_ok=True)
        out = StepOutput(report=Path(d["report"]), notes=list(notes))
        out.data["issues"] = issues
        out.artifacts["padfixed_video"] = {"root": "out", "name": Path(d["out"]).name}
        if not issues:
            out.measure("deliverable.video_encoding", {**expected, "settings": d["settings"]["video"],
                                                       "description": d["description"],
                                                       "recipe_override": d["recipe_override"]},
                        note=d["description"])
        return out


    @staticmethod
    def _encode_passes(ctx, vs, d, settings, common, served, watched):
        from fstk.config.output import two_pass
        from fstk.tools.progress_lines import LineProgress

        if two_pass(settings):
            stats = str(Path(d["tmp"]).with_suffix(".passlog"))
            first = LineProgress(ctx.report, total_frames=d["frames"], span=0.44, label="pass 1 of 2:")
            res = vs.encode(Path(d["script"]), final_encode_args(**common, pass_no=1, stats=stats), name="encode-pass1",
                            cancel=ctx.cancel, on_line=watched(first))
            ctx.check_cancel()
            if res.returncode not in (0,) and not finished_anyway(res, served, d["frames"]):
                raise ArtifactError(f"first pass failed ({res.describe()})")
            second = LineProgress(ctx.report, total_frames=d["frames"], base=0.44, span=0.44, label="pass 2 of 2:")
            served.clear()
            res = vs.encode(Path(d["script"]), final_encode_args(**common, pass_no=2, stats=stats),
                            cancel=ctx.cancel, on_line=watched(second))
        else:
            encode_progress = LineProgress(ctx.report, total_frames=d["frames"], span=0.88, label="encoding")
            res = vs.encode(Path(d["script"]), final_encode_args(**common), cancel=ctx.cancel,
                            on_line=watched(encode_progress))
        return res

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])


def _read_source_luma(vs, script: Path, runs, *, cancel=None) -> dict:
    """Luma of the sampled frames from the chain. One retry of a failed run, then the same range through FFmpeg
    (``vs.frames`` as gray): both read the same chain, but the second does not use the raw y4m reader that failed
    on a second machine (2026-12-01, exit 0xFFFFFFFF, no message)."""
    source: dict = {}
    for run in runs:
        got = None
        for attempt in (1, 2):
            try:
                got = {i: p.y for i, p in enumerate(vs.iter_planes(script, run[0], run[-1], cancel=cancel),
                                                    start=run[0])}
                break
            except WorkflowError:
                raise                                    # cancelled: not a vspipe failure to retry
            except FstkError:
                if attempt == 2:
                    break
        if got is None or len(got) != len(run):
            info = vs.info(script)
            arr = vs.frames(script, run[0], run[-1], width=int(info["width"]), height=int(info["height"]),
                            pix_fmt="gray", name="fidelity-source", cancel=cancel)
            got = {run[0] + k: arr[k] for k in range(len(arr))}
        source.update(got)
    return source


def encode_fidelity(vs, ff, script: Path, encoded: Path, frames: int, *, cancel=None) -> fid.Fidelity:
    """Sampled luma PSNR/SSIM of the encode against the chain it was fed (``media.fidelity``). The source frames
    come from the chain itself (one short vspipe read per place); the encode's from one decode per 32 frames.
    When the chain's frames cannot be read at all the check is reported as not run (``not_run``) rather than as a
    failed encode: the stream was already verified, and a check that could not look says nothing about it."""
    runs = fid.sample_frames(frames)
    try:
        source = _read_source_luma(vs, script, runs, cancel=cancel)
    except FstkError as exc:
        out = fid.Fidelity()
        out.not_run = f"the chain's frames could not be read for the comparison ({exc})"
        return out
    if not source:
        return fid.compare({}, {})
    h, w = next(iter(source.values())).shape
    try:
        encoded_y = ff.luma_frames(encoded, [i for r in runs for i in r], w, h, cancel=cancel)
    except FstkError as exc:
        out = fid.Fidelity()
        out.issues.append(f"encode check: could not read the encode's frames ({exc})")
        return out
    return fid.compare(source, encoded_y)


def lossless_finish_matches(ctx, m, finish_text: str, chain_text: str) -> bool:
    """The finishing was built on the lossless intermediate (``mode.lossless_intermediate``): its source script
    must name the current chain, the finishing must be built on that source script, and the file must exist."""
    from fstk.media.frame_replace import base_sha
    from fstk.tools import lossless as ll

    if not (m.artifact("lossless_script") and m.artifact("lossless_intermediate")):
        return False
    try:
        source_text = ctx.artifact_path("lossless_script", m).read_text(encoding="utf-8")
        present = ctx.artifact_path("lossless_intermediate", m).is_file()
    except (OSError, GateError):
        return False
    return (present and ll.chain_sha_of(source_text) == base_sha(chain_text)
            and finish_matches_base(finish_text, source_text))


# ------------------------------------------------------------------ reuse of a finished encode (CP123)
def _set_aside_path(out: Path) -> Path:
    return out.with_name(out.stem + ".previous-attempt" + out.suffix)


def _attempt_record(tmp: Path) -> Path:
    return tmp.with_name(tmp.name + ".attempt.json")


def _set_aside(tmp: Path, out: Path) -> None:
    kept = _set_aside_path(out)
    os.replace(tmp, kept)
    rec = _attempt_record(tmp)
    if rec.exists():
        os.replace(rec, _attempt_record(kept))


def attempt_identity(script: Path, master: Path, settings: dict, *, chroma: str, preset: str, frames: int,
                     out_name: str, keyframes: list[int] | None = None) -> dict:
    """What an encode was made from: the exact chain (full hash), the master (head/tail hash, as the engine records
    it), the output settings and the frame count. Two encodes with the same identity are the same encode."""
    import json

    from fstk.core.hashing import SCOPE_HEAD_TAIL, Fingerprint

    fs, fm = Fingerprint.of(script), Fingerprint.of(master, scope=SCOPE_HEAD_TAIL)
    ident = {"script": {"sha256": fs.sha256, "size": fs.size_bytes},
             "master": {"sha256": fm.sha256, "size": fm.size_bytes, "scope": fm.scope},
             "settings": settings, "chroma": chroma, "preset": preset, "frames": int(frames), "out": out_name}
    if keyframes:
        ident["keyframes"] = [int(k) for k in keyframes]       # episode starts (ADR 0018); absent otherwise
    return json.loads(json.dumps(ident))      # the form it takes in the record on disk


def write_attempt_record(tmp: Path, identity: dict) -> None:
    st = tmp.stat()
    atomic_write_json(_attempt_record(tmp), {"schema": "fstk-encode-attempt-v1", "created_utc": utc_now_iso(),
                                             "identity": identity, "size": st.st_size, "mtime_ns": st.st_mtime_ns})


def reuse_basis(tmp: Path, identity: dict, previous: dict | None, summary_head: str, inputs) -> str | None:
    """Why the finished encode at ``tmp`` may be used instead of encoding again, or None.

    - Its attempt record (written when the encoder finished) names the same identity and the file is unchanged.
    - No record (an encode by a build before CP123): the step's previous run planned the same encode
      (``summary_head``), recorded the same inputs (hashes), and the file was last written during that run.
    Either way the caller verifies the file in full again before accepting it."""
    import json
    from datetime import datetime, timedelta

    from fstk.core.hashing import Fingerprint

    st = tmp.stat()
    rec_path = _attempt_record(tmp)
    if rec_path.exists():
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        ok = (rec.get("identity") == identity and rec.get("size") == st.st_size
              and rec.get("mtime_ns") == st.st_mtime_ns)
        return "the previous attempt (its record matches)" if ok else None   # a record that disagrees is final
    if not previous or previous.get("status") not in ("failed", "cancelled", "interrupted"):
        return None
    summary = str(previous.get("plan_summary") or "")
    if not (summary == summary_head or summary.startswith(summary_head + " (") or summary.startswith(summary_head + "\n")):
        return None
    recorded = {str(Path(r.get("path", ""))): r for r in previous.get("inputs") or []}
    for p in inputs:
        r = recorded.get(str(Path(p)))
        if r is None:
            return None
        try:
            fp = Fingerprint.of(p, scope=r.get("scope") or "full")
        except (OSError, ValueError):
            return None
        if fp.sha256 != r.get("sha256") or fp.size_bytes != r.get("size_bytes"):
            return None
    try:
        start = datetime.fromisoformat(previous["started_utc"])
        end = datetime.fromisoformat(previous["finished_utc"])
    except (KeyError, TypeError, ValueError):
        return None
    written = datetime.fromtimestamp(st.st_mtime_ns / 1e9, tz=UTC)
    slack = timedelta(minutes=2)
    if not (start - slack <= written <= end + slack):
        return None
    return f"the previous run ({previous['started_utc'][:16].replace('T', ' ')} UTC)"
