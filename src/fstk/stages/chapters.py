"""``disc-chapters``: the disc's own chapter numbers as chapters of the delivered file (ADR 0016 phase 2, B6).

For a disc that is not Star Trek, with no DVD. The reference capture's ``.tbc.json`` carries, per field, the
Philips-code lines; where a chapter number changes (and holds a few frames) a chapter starts. The capture frame is
placed on the stack master by the reference capture's frame map (the CLV time-code PADs taken out, as for the
render), then on the delivered picture through the encode's own chain (``frame_probe``). Fails closed: if the map
does not have exactly one entry per master frame, the chapters are not placed (and the step says why). A disc
without chapter numbers gets none, and the step passes saying so. ``remux`` writes the chapters it finds here.
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path

from fstk.core.errors import GateError
from fstk.core.fsio import atomic_write_json
from fstk.core.timeutil import utc_now_iso

from .base import ArtifactExists, Stage, StepOutput, StepPlan, ValueSet, register

REPORT = "disc-chapters.json"


def needs_disc_chapters(episode, manifest) -> bool:
    from .programme_start import needs_choice

    return needs_choice(episode, manifest)


@register
class DiscChapters(Stage):
    id = "disc-chapters"
    title = "The disc's chapters"
    description = ("Not Star Trek: reads the chapter numbers the disc carries (in the reference capture's VBI) and "
                   "places them on the delivered picture, for the file's chapters.")
    requires = (ArtifactExists("encode_script"), ArtifactExists("stack_project"), ValueSet("stack.reference"),
                ValueSet("video.frames"), ValueSet("stack.frames"))
    writes_artifacts = ("disc_chapters",)
    resource = "prep"

    def plan(self, ctx, params):
        from fstk.media.rates import project_rates

        from .frame_probe import trim_report
        from .stack import _capture_file, _downloads

        m = ctx.manifest
        label = m.require("stack.reference")
        tbc = _capture_file(_downloads(ctx, m), m, label)
        json_path = Path(str(tbc) + ".json")
        project = ctx.artifact_path("stack_project", m)
        rates = project_rates(m)
        report = ctx.root("reports") / REPORT
        return StepPlan(self.id, params, inputs=[json_path, project, ctx.artifact_path("encode_script", m)],
                        outputs=[report], input_scope={str(json_path): "head-tail"},
                        summary=f"the chapter numbers in {json_path.name}",
                        data={"json": str(json_path), "project": str(project), "label": label,
                              "stack_frames": int(m.require("stack.frames")), "frames": int(m.require("video.frames")),
                              "trim": trim_report(ctx, m), "master_rate": rates.master_text,
                              "output_rate": rates.output_text, "report": str(report)})

    def run(self, ctx, plan):
        from fstk.media.vbi import chapter_starts, expand_map, frame_chapters
        from fstk.tools.orc_project import frame_map_ranges, strip_timecode_pads

        from .frame_probe import output_frames

        d = plan.data
        ctx.report(0.05, "reading the chapter numbers in the capture's VBI")
        starts = chapter_starts(frame_chapters(d["json"]))
        doc = {"schema": "fstk-disc-chapters-v1", "created_utc": utc_now_iso(), "episode": str(ctx.episode),
               "capture": d["label"], "found": [{"capture_frame": f, "chapter": c} for f, c in starts],
               "chapters": []}
        out = StepOutput(report=Path(d["report"]))
        if len(starts) < 2:
            doc["note"] = ("the disc carries no chapter numbers" if not starts else
                           "the disc carries one chapter number only")
            atomic_write_json(d["report"], doc)
            out.notes.append(doc["note"])
            out.artifacts["disc_chapters"] = {"root": "reports", "name": REPORT}
            return out
        text = Path(d["project"]).read_text(encoding="utf-8")
        ranges = frame_map_ranges(strip_timecode_pads(text).text).get(d["label"])
        if not ranges:
            raise GateError(f"the stack project has no frame map for {d['label']}: the chapters cannot be placed")
        positions = expand_map(ranges)
        if len(positions) != d["stack_frames"]:
            raise GateError(f"{d['label']}'s frame map has {len(positions)} entries for {d['stack_frames']} master "
                            "frames: the chapters cannot be placed exactly, so none are written")
        where = {cf: k for k, cf in enumerate(positions) if cf is not None}
        masters = []
        for cf, ch in starts:
            k = where.get(cf)
            if k is None:                          # the capture frame is not in the render: the next one that is
                k = next((where[c] for c in sorted(where) if c >= cf), None)
            masters.append((k, ch))
        placed = [(k, ch) for k, ch in masters if k is not None]
        outs = output_frames(ctx, d["trim"], [k for k, _ in placed], master_rate=Fraction(d["master_rate"]),
                             output_rate=Fraction(d["output_rate"]), name="disc-chapters")
        rate = Fraction(d["output_rate"])
        chapters = []
        for (k, ch), o in zip(placed, outs, strict=True):
            if o is None:
                continue                            # after the programme's end
            if o < 0:                               # before its start: the chapter in effect at its first frame
                chapters = [{"chapter": ch, "master_frame": k, "frame": 0, "start_s": 0.0, "before_start": True}]
                continue
            chapters.append({"chapter": ch, "master_frame": k, "frame": o, "start_s": round(float(o / rate), 6)})
        chapters = [c for i, c in enumerate(chapters)
                    if i + 1 == len(chapters) or chapters[i + 1]["frame"] != c["frame"]]   # one per frame: the last
        if chapters and chapters[0]["frame"] > 0:
            chapters[0] = {**chapters[0], "frame": 0, "start_s": 0.0, "moved_to_start": True}
        doc["chapters"] = chapters
        atomic_write_json(d["report"], doc)
        out.notes.append(f"{len(chapters)} chapter(s) from the disc" if chapters else
                         "the disc's chapters all fall outside the delivered programme")
        out.artifacts["disc_chapters"] = {"root": "reports", "name": REPORT}
        return out
