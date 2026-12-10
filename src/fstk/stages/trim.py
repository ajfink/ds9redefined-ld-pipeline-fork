"""``video-trim``: head/tail trims, ``video.delta_s``, output frame count and the encode script.

Both routes. With a DVD, the head is the alignment's programme origin. Without one, it is the fade-up
after the LD front matter that ``media.trim.no_dvd_programme_start`` finds from the first two
minutes of the master (prior from 12 v38 episodes). Steps:

1. Write the IVTC script untrimmed, in probe mode (``cadence_map.ivtc_vpy_script``):
   every source frame is tagged with its index before TFM/TDecimate. Evaluating it
   (``vspipe --info``) records the exact master frame of the head and tail output frames.
2. Decide the trims (``fstk.media.trim.decide``) from the accepted DVD alignment (programme
   origin, LD-only tail) and the master descriptors (black around the fade-up).
3. Write the final encode script with those trims and the expected frame count, and confirm with
   ``vspipe --info`` that it delivers exactly that many 24000/1001 frames.
"""
from __future__ import annotations

import csv
from fractions import Fraction
from pathlib import Path

import numpy as np

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso, utc_stamp
from fstk.media import alignment as al
from fstk.media.cadence_map import ivtc_vpy_script, parse_ranges
from fstk.media.encode import DEFAULT_CHROMA
from fstk.media.trim import decide, no_dvd_programme_start, tail_ld_only_start

from .base import ArtifactExists, Custom, Stage, StepOutput, StepPlan, ValueSet, register

PACK_SEARCH_S = 240.0         # no DVD, opening pack: where on the LD the programme may start
HEAD_PROBE_MARGIN = 600       # output frames beyond the expected head trim point
TAIL_PROBE = 3000             # output frames probed at the tail


def _route(ctx, manifest):
    dvd = manifest.get("mode.dvd_reference_available")
    if dvd is True:
        from fstk.media.rates import project_rates

        r = project_rates(manifest)
        if not r.ivtc:
            return False, (f"the DVD route is for NTSC film only; this project is {r.system} {r.picture} "
                           f"({r.label}): choose no DVD")
        rec = manifest.get("video.dvd_alignment") or {}
        ok = (bool(rec.get("acts")) and rec.get("origin_master_frame") is not None
              and bool(manifest.artifact("master_descriptors")) and bool(manifest.artifact("alignment_report")))
        return ok, "DVD route: accepted alignment" if ok else "DVD route needs an accepted video.dvd_alignment"
    if dvd is False:
        ok = manifest.get("mode.no_dvd_proceed_approved") is True
        return ok, "no-DVD route approved" if ok else "no-DVD route needs mode.no_dvd_proceed_approved"
    return False, "record mode.dvd_reference_available first"


def automatic_start(ctx, master: Path) -> tuple[int, np.ndarray, list[str]]:
    """Star Trek without a DVD: (programme start master frame, flat mask of the head read, notes), from the DVD
    opening pack when one is packaged for the episode, else the fade-up rule. GateError when neither finds it."""
    from fstk.media import opening_pack as packs

    pack = packs.find_pack(ctx.episode.series, ctx.episode.code)
    seconds = PACK_SEARCH_S + 30 if pack else 120
    ctx.report(0.02, f"reading the first {seconds / 60:.1f} minutes of the master (no DVD)")
    head = ctx.tool("ffmpeg").gray_thumbnails(master, al.W, al.H, cancel=ctx.cancel, max_frames=int(seconds * al.FPS))
    flat = al.flat_rows(head, al.DEFAULTS["flat_std"])
    pack_note: list[str] = []
    if pack is not None:
        # the DVD's opening pictures from the packaged pack: the programme start is identified, not estimated
        op = packs.find_start(head, pack, search_s=PACK_SEARCH_S)
        if op.get("found"):
            return int(op["master_frame"]), flat, [
                f"programme start from the DVD opening pack {pack.meta['series']} {pack.meta['code']}: LD frame "
                f"{op['master_frame']} matches DVD frame {op['dvd_frame']} (NCC {op['ncc']}, next best "
                f"{op['runner_up_ncc']})"]
        best = max(op.get("tried") or [{}], key=lambda t: t.get("ncc", -1))
        pack_note = [f"the DVD opening pack for {ctx.episode.code} did not match this LD clearly (best NCC "
                     f"{best.get('ncc')} at LD frame {best.get('master_frame')}, next best "
                     f"{best.get('runner_up_ncc')}); the fade-up rule was used"]
    try:
        start, notes = no_dvd_programme_start(flat[:int(120 * al.FPS)])
    except ValueError as exc:
        raise GateError(f"no-DVD programme start: {exc}") from None
    return start, flat, [*pack_note, *notes]


def _start_chosen(ctx, manifest):
    """Not Star Trek and no DVD: the person chose where the programme starts (programme-start)."""
    from fstk.stages.programme_start import CHOICE_FILE, needs_choice

    if not needs_choice(ctx.episode, manifest):
        return True, "start found by the route's own rule"
    ok = manifest.is_set("video.programme_start") and (ctx.root("reports") / CHOICE_FILE).is_file()
    return ok, "programme start chosen" if ok else "choose where the programme starts first (programme-start)"


def _end_chosen(ctx, manifest):
    """A side that another side follows: where it ends is recorded (programme-end, ADR 0017)."""
    from fstk.stages.programme_end import CHOICE_FILE, needs_end_choice

    if not needs_end_choice(ctx.episode, manifest):
        return True, "not a side that another follows"
    ok = manifest.is_set("video.programme_end") and (ctx.root("reports") / CHOICE_FILE).is_file()
    return ok, "side end chosen" if ok else "choose where this side ends first (programme-end)"


def _picture_chosen(ctx, manifest):
    """Not Star Trek and no DVD: how the picture is delivered is recorded (picture, ADR 0016)."""
    from fstk.stages.picture import CHOICE_FILE, needs_picture_step

    if not needs_picture_step(ctx.episode, manifest):
        return True, "NTSC film (Star Trek or the DVD route)"
    ok = manifest.is_set("mode.picture") and (ctx.root("reports") / CHOICE_FILE).is_file()
    return ok, "picture recorded" if ok else "choose how the picture is delivered first (picture)"


def tail_probe(master_frames: int, tail_cut: int | None, per_master=Fraction(4, 5)) -> int:
    """Output frames to probe at the tail: the usual window, or enough to reach back past an LD-only tail that is
    longer (Part I of a story the DVD has as one feature may end on credits or a "to be continued" the DVD does
    not have; prepared 2026-12-03 for Voyager's Caretaker)."""
    if tail_cut is None or master_frames <= tail_cut:
        return TAIL_PROBE
    return max(TAIL_PROBE, int((master_frames - tail_cut) * Fraction(per_master)) + HEAD_PROBE_MARGIN)


def side_change_start(flat: np.ndarray, pad: int) -> int:
    """The first picture that is neither black nor blank, at or after the capture lead-in (``pad``)."""
    for f in range(max(0, int(pad)), len(flat)):
        if not flat[f]:
            return f
    return max(0, int(pad))


def side_change_end(flat: np.ndarray) -> int | None:
    """The first frame of the black or blank run that ends the side (None: the side ends on a picture)."""
    last = len(flat) - 1
    while last >= 0 and flat[last]:
        last -= 1
    return None if last < 0 or last == len(flat) - 1 else last + 1


@register
class VideoTrim(Stage):
    id = "video-trim"
    title = "Trims, DELTA and the encode script"
    description = ("Exact IVTC frame map (tagged probe); head at the programme's fade-up (DVD origin, or the "
                   "v38-prior fade-up without a DVD); tail only if the LD has picture the DVD lacks; writes "
                   "the verified encode script.")
    requires = (Custom("route", _route), Custom("programme start", _start_chosen), Custom("picture", _picture_chosen),
                Custom("side end", _end_chosen), ValueSet("audio.pad_frames"),
                ValueSet("stack.frames"),
                ValueSet("video.repair_frames"), ArtifactExists("stack_master"), ArtifactExists("di_map"))
    writes = ("video.head_trim", "video.tail_trim", "video.frames", "video.duration_s", "video.delta_s",
              "video.fade_up_output")
    writes_artifacts = ("encode_script",)
    resource = "compute"

    def plan(self, ctx, params):
        m = ctx.manifest
        from fstk.media.cadence_map import picture_chain
        from fstk.media.rates import project_rates

        rates = project_rates(m)
        chain = picture_chain(rates)
        repair = params.get("repair")
        ranges = parse_ranges(ctx.artifact_path("di_map", m).read_text(encoding="utf-8"))
        if chain != "ivtc":
            ranges, repair = [], "none"     # no pulldown removal: nothing to repair (ADR 0016)
        if repair is None:
            repair = "qtgmc" if ranges else "none"
        if repair not in ("qtgmc", "pp2", "none"):
            raise GateError("param repair must be qtgmc, pp2 or none")
        run = utc_stamp()[:15].lower()
        slug = ctx.episode.slug
        files = {"probe_script": ctx.root("scripts") / f"ivtc-probe-{slug}-{run}.vpy",
                 "probe_json": ctx.root("probe") / f"ivtc-probe-{slug}-{run}.json",
                 "script": ctx.root("scripts") / f"ivtc-encode-{slug}-{run}.vpy",
                 "report": ctx.root("reports") / f"video-trim-{run}.json"}
        dvd = m.get("mode.dvd_reference_available") is True
        keys = ("stack_master", "di_map") + (("master_descriptors", "alignment_report") if dvd else ())
        inputs = [ctx.artifact_path(k, m) for k in keys]
        from fstk.stages.picture import CHOICE_FILE as PICTURE_FILE
        from fstk.stages.picture import needs_picture_step
        from fstk.stages.programme_start import CHOICE_FILE, needs_choice, offers_choice

        if needs_picture_step(ctx.episode, m):
            inputs.append(ctx.root("reports") / PICTURE_FILE)      # a new choice makes the trim out of date
        chosen = None
        if needs_choice(ctx.episode, m) or (offers_choice(ctx.episode, m) and (ctx.root("reports") / CHOICE_FILE).is_file()):
            # the person's choice (a file, so a new choice makes this step out of date); Star Trek without a DVD
            # has one only when its own rule found no start, or the person chose another
            inputs.append(ctx.root("reports") / CHOICE_FILE)
            chosen = read_json(inputs[-1])
        from fstk.stages.programme_end import CHOICE_FILE as END_FILE
        from fstk.stages.programme_end import needs_end_choice

        chosen_end = None
        if needs_end_choice(ctx.episode, m):
            # a film on several sides: where this side ends before the next (programme-end, ADR 0017)
            inputs.append(ctx.root("reports") / END_FILE)
            chosen_end = read_json(inputs[-1])
        video_cycles, hybrid_info = {}, None
        if m.artifact("hybrid_plan") and chain == "ivtc":
            from fstk.media import hybrid
            doc = read_json(ctx.artifact_path("hybrid_plan", m))
            try:
                segs = hybrid.apply_choices([hybrid.Segment.from_dict(x) for x in doc["segments"]],
                                            m.get("video.hybrid_choices"))
            except ValueError as exc:
                raise GateError(f"video.hybrid_choices: {exc}") from None
            video_cycles = hybrid.cycle_treatments(segs)
            hybrid_info = hybrid.summary(segs)
            inputs.append(ctx.artifact_path("hybrid_plan", m))
        return StepPlan(self.id, params, inputs=inputs, outputs=[files["script"], files["probe_json"], files["report"]],
                        input_scope={str(inputs[0]): "head-tail"},
                        summary=(f"probe the IVTC frame map, trim, write the encode script (repair {repair})"
                                 if chain == "ivtc" else f"trim and write the encode script ({rates.label}, {chain})"),
                        data={**{k: str(v) for k, v in files.items()}, "repair": repair, "ranges": ranges, "dvd": dvd,
                              "master": str(inputs[0]), "pad": int(m.require("audio.pad_frames")),
                              "chroma": m.get("mode.chroma_output") or DEFAULT_CHROMA,
                              "stack_frames": int(m.require("stack.frames")),
                              "video_cycles": {str(k): v for k, v in video_cycles.items()}, "hybrid": hybrid_info,
                              "chosen_start": chosen, "chosen_end": chosen_end, "picture": chain,
                              "rates": {"system": rates.system, "picture": rates.picture}})

    def _origin(self, ctx, d, m) -> tuple[int, np.ndarray, int | None, list[str]]:
        """(programme start master frame, flat mask, LD-only tail start, notes) for the episode's route."""
        from fstk.media.rates import rates_for

        r = rates_for(**(d.get("rates") or {}))
        if d["dvd"]:
            rec = m.require("video.dvd_alignment")
            desc = np.load(ctx.artifact_path("master_descriptors", m), mmap_mode="r")
            flat = al.flat_rows(np.asarray(desc), al.DEFAULTS["flat_std"])
            with open(ctx.artifact_path("alignment_report", m), newline="", encoding="utf-8") as f:
                samples = list(csv.DictReader(f, delimiter="\t"))
            step = int((rec.get("params") or {}).get("step", 15))
            tail_cut = tail_ld_only_start(samples, int(rec["acts"][-1]["end_frame"]), step)
            return int(rec["origin_master_frame"]), flat, tail_cut, []
        chosen = d.get("chosen_start")
        if chosen:
            # not Star Trek: the start the person chose (programme-start); only the black mask is read here
            from fstk.stages.programme_start import describe

            end = d.get("chosen_end")
            whole = bool(end and end.get("end") == "auto")
            ctx.report(0.02, "reading the whole side for black or blank at its end" if whole else
                       "reading the first two minutes of the master (no DVD)")
            head = ctx.tool("ffmpeg").gray_thumbnails(Path(d["master"]), al.W, al.H, cancel=ctx.cancel,
                                                      max_frames=None if whole else int(120 * r.master_fps))
            flat = al.flat_rows(head, al.DEFAULTS["flat_std"])
            notes = [f"programme start chosen by {chosen.get('by') or 'the person'}: {describe(chosen)}"]
            start = int(chosen["master_frame"])
            if chosen.get("start") == "auto":
                start = side_change_start(flat, d["pad"])
                notes.append(f"a later side: black or blank cut before master frame {start}")
            tail_cut = None
            if end and end.get("end") == "auto":
                tail_cut = side_change_end(flat)
                notes.append(f"another side follows: black or blank cut from master frame {tail_cut}"
                             if tail_cut is not None else "another side follows: no black or blank at the end")
            elif end and end.get("end") not in (None, "all"):
                tail_cut = int(end["master_frame"])
                notes.append(f"another side follows: this side ends before master frame {tail_cut} (chosen)")
            return start, flat, tail_cut, notes
        try:
            start, flat, notes = automatic_start(ctx, Path(d["master"]))
        except GateError as exc:
            raise GateError(f"{exc}: choose where the programme starts (Episode › Programme start…)") from None
        return start, flat, None, notes

    def run(self, ctx, plan):
        d, m = plan.data, ctx.manifest
        from fstk.media.rates import rates_for

        rates = rates_for(**(d.get("rates") or {}))
        chain = d.get("picture") or "ivtc"
        vs = ctx.tool("vapoursynth")
        origin, flat, tail_cut, route_notes = self._origin(ctx, d, m)
        expected_head = max(0, int((origin - d["pad"]) * rates.per_master))
        vc = {int(k): v for k, v in (d.get("video_cycles") or {}).items()}
        script = ivtc_vpy_script(d["master"], d["pad"], 0, 0, [tuple(r) for r in d["ranges"]], d["repair"],
                                 probe_json=d["probe_json"], probe_head=expected_head + HEAD_PROBE_MARGIN,
                                 probe_tail=tail_probe(len(flat) if d["dvd"] else int(d["stack_frames"]), tail_cut,
                                                      rates.per_master),
                                 chroma=d["chroma"], video_cycles=vc,
                                 picture=chain)
        Path(d["probe_script"]).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(d["probe_script"], script.encode())
        ctx.report(0.05, "probing the IVTC frame map (head and tail)")
        info = vs.info(Path(d["probe_script"]))
        if not Path(d["probe_json"]).is_file():
            raise ArtifactError("the IVTC probe did not write its frame map (FstkN property not readable?)")
        probe = read_json(d["probe_json"])
        if probe.get("frames") != info["frames"]:
            raise ArtifactError(f"probe frame count {probe.get('frames')} != vspipe {info['frames']}")
        try:
            dec = decide(probe, flat=flat, origin=origin, tail_cut=tail_cut, exact=bool(d.get("chosen_start")),
                         master_fps=rates.master_fps)
        except ValueError as exc:
            raise GateError(f"trim decision: {exc}") from None
        dec.notes = route_notes + dec.notes
        final = ivtc_vpy_script(d["master"], d["pad"], dec.head_trim, dec.tail_trim, [tuple(r) for r in d["ranges"]],
                                d["repair"], expected_frames=dec.frames, chroma=d["chroma"], video_cycles=vc,
                                picture=chain)
        atomic_write_bytes(d["script"], final.encode())
        ctx.report(0.6, "confirming the trimmed script")
        info2 = vs.info(Path(d["script"]))
        want = (rates.output.numerator, rates.output.denominator)
        if info2["frames"] != dec.frames or (info2["fps_num"], info2["fps_den"]) != want:
            raise ArtifactError(f"trimmed script gives {info2['frames']} frames at {info2['fps_num']}/{info2['fps_den']}; "
                                f"expected {dec.frames} at {rates.output_text}")
        fade_out = None
        for k, mf in sorted((int(a), int(b)) for a, b in probe["map"].items()):
            if mf >= dec.fade_up_master_frame:
                fade_out = k - dec.head_trim
                break
        report = {"schema": "fstk-video-trim-v1", "episode": str(ctx.episode), "created_utc": utc_now_iso(),
                  "decision": dec.summary(), "origin_master_frame": origin, "route": "dvd" if d["dvd"] else "no-dvd", "tail_ld_only_from": tail_cut,
                  "repair": d["repair"], "repair_ranges": len(d["ranges"]), "video_stretches": d.get("hybrid"), "probe": d["probe_json"],
                  "script": d["script"], "vspipe_info": info2, "picture": chain, "output_rate": rates.output_text,
                  # how the encode script was made, so a later step can probe the same chain (episode-splits)
                  "script_args": {"source": d["master"], "pad": d["pad"], "trim_start": dec.head_trim,
                                  "trim_end": dec.tail_trim, "ranges": [list(r) for r in d["ranges"]],
                                  "repair": d["repair"], "expected_frames": dec.frames, "chroma": d["chroma"],
                                  "video_cycles": {str(k): v for k, v in vc.items()}, "picture": chain},
                  "v38_priors": "delta_s 49.5–52.4 s and tail_trim 0 across 12 completed v38 episodes"}
        atomic_write_json(d["report"], report)
        out = StepOutput(report=Path(d["report"]))
        why = f"head at master {dec.head_master_frame} (fade-up {dec.fade_up_master_frame}); " + "; ".join(dec.notes)
        out.measure("video.head_trim", dec.head_trim, note=why)
        out.measure("video.tail_trim", dec.tail_trim, note="; ".join(dec.notes) or "LD and DVD end together")
        out.measure("video.frames", dec.frames, note="vspipe --info on the trimmed encode script")
        out.measure("video.duration_s", rates.output_seconds(dec.frames))
        out.measure("video.delta_s", dec.delta_s, note=f"exact: master frame {dec.head_master_frame} via the IVTC probe")
        if fade_out is not None:
            out.measure("video.fade_up_output", int(fade_out))
        out.artifacts["encode_script"] = {"root": "scripts", "name": Path(d["script"]).name}
        return out

    def verify(self, ctx, plan, output):
        rep = read_json(plan.data["report"])
        return [] if rep["vspipe_info"]["frames"] == rep["decision"]["frames"] else ["frame count changed"]
