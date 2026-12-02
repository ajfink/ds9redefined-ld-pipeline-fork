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
from pathlib import Path

from fstk.core.errors import ArtifactError, FstkError, GateError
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
        set_aside = None
        if tmp.exists():
            # a failed or cut-off attempt left its file: kept for inspection beside the new one, not in its way
            # (S01E20 2026-11-25: the leftover of a failed encode blocked the next encode for the whole night)
            set_aside = out.with_name(out.stem + ".previous-attempt" + out.suffix)
            os.replace(tmp, set_aside)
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
        return StepPlan(self.id, params, inputs=[script, master], outputs=[out, report],
                        space=SpaceNeed("out", planned, basis),
                        summary=f"{describe_video(settings)} → {out.name}"
                                + (f" (the previous attempt's file was kept as {set_aside.name})" if set_aside else ""),
                        data={"script": str(script), "master": str(master), "out": str(out), "tmp": str(tmp),
                              "report": str(report), "frames": m.require("video.frames"),
                              "duration": m.require("video.duration_s"), "capture": m.require("audio.capture"),
                              "locked_dar": m.get("quality.dar"),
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
        ctx.report(0.0, f"encoding {d['frames']} frames")
        from fstk.config.output import OutputSettings, expected_video, two_pass
        from fstk.tools.progress_lines import LineProgress

        sd = d["settings"]
        settings = OutputSettings(sd["video"], sd["audio"], tuple(sd.get("overridden") or ()))
        common = dict(aspect=aspect, frames=d["frames"], duration_s=d["duration"], capture=d["capture"],
                      out=d["tmp"], settings=settings)
        served: dict[str, int] = {}

        def watched(progress):
            def on_line(name: str, line: str) -> None:
                hit = re.match(r"Output (\d+) frames", line) if name.startswith("vspipe") else None
                if hit:
                    served["frames"] = int(hit.group(1))
                progress(name, line)
            return on_line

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
        expected = expected_video(settings)
        ctx.check_cancel()
        tmp = Path(d["tmp"])
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise ArtifactError(f"encoder produced no output ({res.describe()})")
        ctx.report(0.9, "verifying encoded stream (full decode)")
        info_out = ff.probe(tmp)
        stream = info_out.only("video")
        decode = ff.null_decode(tmp, progress=LineProgress(ctx.report, total_frames=d["frames"], base=0.9, span=0.09,
                                                           label="verifying"))
        issues = check_encoded_stream(stream.raw, probe_frames=ff.count_frames(tmp), decoded_frames=decode.frames,
                                      decode_errors=decode.errors, duration_s=info_out.duration_s,
                                      expected_frames=d["frames"], expected_duration_s=d["duration"],
                                      expected_raster=(int(info.get("width", src.raw["width"])), int(info.get("height", src.raw["height"]))),
                                      chroma=d["chroma"], expected=expected)
        notes: list[str] = []
        fidelity = None
        if not issues:
            ctx.report(0.99, "comparing sampled frames of the encode with its source")
            fidelity = encode_fidelity(vs, ff, Path(d["script"]), tmp, int(d["frames"]), cancel=ctx.cancel)
            issues += fidelity.issues
            if fidelity.not_run:
                notes.append(f"encode check not run: {fidelity.not_run}. The stream itself was verified above "
                             f"(frame count, duration, raster, decode); re-run the check by running this step again")
        if res.returncode not in (0,):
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
                                        "status": "PASS" if not issues else "FAIL",
                                        "encoded": str(d["out"]) if not issues else str(tmp)})
        if not issues:
            os.replace(tmp, d["out"])
        out = StepOutput(report=Path(d["report"]))
        out.data["issues"] = issues
        out.artifacts["padfixed_video"] = {"root": "out", "name": Path(d["out"]).name}
        if not issues:
            out.measure("deliverable.video_encoding", {**expected, "settings": d["settings"]["video"],
                                                       "description": d["description"],
                                                       "recipe_override": d["recipe_override"]},
                        note=d["description"])
        return out

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])


def _read_source_luma(vs, script: Path, runs, *, cancel=None) -> dict:
    """Luma of the sampled frames from the chain. One retry of a failed run, then the same range through FFmpeg
    (``vs.frames`` as gray): both read the same chain, but the second does not use the raw y4m reader that failed
    on Flex (2026-12-01, exit 0xFFFFFFFF, no message)."""
    source: dict = {}
    for run in runs:
        got = None
        for attempt in (1, 2):
            try:
                got = {i: p.y for i, p in enumerate(vs.iter_planes(script, run[0], run[-1], cancel=cancel),
                                                    start=run[0])}
                break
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

