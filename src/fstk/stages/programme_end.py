"""``programme-end``: where a side of a film on several sides ends, before the next side takes over (ADR 0017).

Owner, 2026-12-10: "choose the cut at each side change from thumbnails"; if the person does not choose, "join the
sides end to end and cut only detected black or blank frames at the change".

* Only for a side that another side follows (``workspace.sides.ends_at_a_side_change``), with no DVD.
* Without a choice, the step writes ``THUMBS`` thumbnails, one per second of the side's last two minutes, and stops:
  "choose where this side ends". The next side's start is chosen the same way (``programme-start``, whose
  thumbnails show its first two minutes).
* The choice, the step's parameter ``end``: ``"auto"`` (the default offered: black or blank at the end is cut),
  ``"all"`` (keep to the last frame) or a thumbnail 0–119, meaning *end just before this picture*. Recorded in
  ``video.programme_end`` and ``CHOICE_FILE``, an input of ``video-trim``. ``chosen_utc`` as for the start.
"""
from __future__ import annotations

import io
import math
from fractions import Fraction
from pathlib import Path

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso

from .base import ArtifactExists, Stage, StepOutput, StepPlan, ValueSet, register
from .programme_start import THUMB_H, THUMB_W, THUMBS, _master

CHOICE_FILE = "programme-end-choice.json"
THUMB_DIR = "programme-end"
INDEX = "index.json"


def needs_end_choice(episode, manifest) -> bool:
    from fstk.workspace.sides import ends_at_a_side_change

    return manifest.get("mode.dvd_reference_available") is False and ends_at_a_side_change(manifest)


def window_start(frames: int, master: Fraction) -> int:
    """The first master frame of the last two minutes (0 for a side shorter than that)."""
    return max(0, frames - math.ceil(THUMBS * master))


def thumb_frame(k: int, frames: int, master: Fraction) -> int:
    """Master frame of thumbnail ``k`` (0–119): the first frame at or after second ``k`` of the last two minutes."""
    return window_start(frames, master) + math.ceil(k * master)


def parse_end(value) -> str | int:
    if value in ("auto", "black"):
        return "auto"
    if value in ("all", "everything"):
        return "all"
    try:
        k = int(value)
    except (TypeError, ValueError):
        raise GateError(f"end must be 'auto', 'all' or a thumbnail 0–{THUMBS - 1}, got {value!r}") from None
    if not 0 <= k < THUMBS or str(value).strip() not in (str(k), f"{k}.0"):
        raise GateError(f"end must be 'auto', 'all' or a thumbnail 0–{THUMBS - 1}, got {value!r}")
    return k


def describe(choice: dict | None) -> str:
    if not choice:
        return "not chosen"
    if choice.get("end") == "all":
        return "to the side's last frame"
    if choice.get("end") == "auto":
        return "at the last picture (black or blank at the side change cut away)"
    return f"just before master frame {int(choice['master_frame'])} ({choice.get('before_end_s', 0):.0f} s before the end)"


@register
class ProgrammeEnd(Stage):
    id = "programme-end"
    title = "Where the side ends"
    description = ("A film on several sides: 120 thumbnails, one per second of this side's last two minutes, to "
                   "choose where it ends before the next side; or cut only black or blank at the change.")
    requires = (ArtifactExists("stack_master"), ValueSet("stack.frames"))
    writes = ("video.programme_end",)
    resource = "compute"

    def plan(self, ctx, params):
        m = ctx.manifest
        from fstk.media.rates import project_rates

        rates = project_rates(m)
        end = parse_end(params["end"]) if params.get("end") not in (None, "") else None
        reports, thumbs = ctx.root("reports"), ctx.root("evidence") / THUMB_DIR
        master = ctx.artifact_path("stack_master", m)
        recorded = m.get("video.programme_end")
        choice_file = reports / CHOICE_FILE
        when = str(params.get("chosen_utc") or "")
        if end is not None and recorded and choice_file.is_file() and str(recorded.get("chosen_utc") or "") > when:
            end = None                           # a newer choice is on record: this job's own is out of date
        if end is None and recorded and choice_file.is_file():
            summary = f"keep the chosen end: {describe(recorded)}"
        elif end is None:
            summary = f"make {THUMBS} thumbnails of the side's last two minutes for you to choose where it ends"
        else:
            summary = f"record where the side ends: {end}"
        return StepPlan(self.id, params, inputs=[master], outputs=[choice_file] if end is not None or recorded else [],
                        input_scope={str(master): "head-tail"}, summary=summary,
                        data={"end": end, "chosen_utc": when, "master": str(master), "choice_file": str(choice_file),
                              "thumbs": str(thumbs), "frames": int(m.require("stack.frames")),
                              "master_rate": rates.master_text})

    def run(self, ctx, plan):
        d, m = plan.data, ctx.manifest
        if d["end"] is None:
            recorded = m.get("video.programme_end")
            if recorded and Path(d["choice_file"]).is_file():
                out = StepOutput()
                out.notes.append(f"side end already chosen: {describe(recorded)}")
                if not (Path(d["thumbs"]) / INDEX).is_file():
                    self.thumbnails(ctx, d)          # so the choice can be changed from Episode › Side end…
                return out
            self.thumbnails(ctx, d)
            raise GateError("choose where this side ends: pick one of the 120 thumbnails of its last two minutes, or "
                            "cut only black at the side change (Episode › Side end…)")
        end, rate, frames = d["end"], _master(d), int(d["frames"])
        if end == "all":
            frame = frames
        elif end == "auto":
            frame = frames                       # video-trim finds the black or blank at the end
        else:
            frame = thumb_frame(int(end), frames, rate)
        if frame > frames or frame <= 0:
            raise GateError(f"the master has {frames} frames; that end (frame {frame}) is outside it")
        now = utc_now_iso()
        choice = {"schema": "fstk-programme-end-v1", "end": end, "master_frame": frame,
                  "before_end_s": round(float((frames - frame) / rate), 3), "by": ctx.actor,
                  "chosen_utc": d.get("chosen_utc") or now, "utc": now}
        atomic_write_json(d["choice_file"], choice)
        out = StepOutput(report=Path(d["choice_file"]))
        out.measure("video.programme_end",
                    {k: choice[k] for k in ("end", "master_frame", "before_end_s", "by", "chosen_utc")},
                    note=f"chosen by {ctx.actor}: {describe(choice)}")
        out.notes.append(f"side ends {describe(choice)}")
        return out

    def thumbnails(self, ctx, d) -> dict:
        """One thumbnail per second of the master's last two minutes, and their index."""
        from PIL import Image

        folder = Path(d["thumbs"])
        folder.mkdir(parents=True, exist_ok=True)
        rate, frames = _master(d), int(d["frames"])
        picks = {k: thumb_frame(k, frames, rate) for k in range(THUMBS)}
        picks = {k: f for k, f in picks.items() if f < frames}
        ctx.report(0.05, f"making {len(picks)} thumbnails of the side's last two minutes (reading the whole side)")
        got = ctx.tool("ffmpeg").frames_by_index(d["master"], sorted(set(picks.values())), THUMB_W, THUMB_H,
                                                  cancel=ctx.cancel, frame_count=frames)
        rows = []
        for k, f in sorted(picks.items()):
            pic = got.get(f)
            if pic is None:
                raise ArtifactError(f"thumbnail {k} (master frame {f}) was not decoded")
            name = f"e{k:03d}.jpg"
            buf = io.BytesIO()
            Image.fromarray(pic).save(buf, "JPEG", quality=85)
            atomic_write_bytes(folder / name, buf.getvalue())
            rows.append({"second": k, "master_frame": f, "before_end_s": round(float((frames - f) / rate), 3),
                         "file": name})
        index = {"schema": "fstk-programme-end-thumbs-v1", "episode": str(ctx.episode), "created_utc": utc_now_iso(),
                 "master": Path(d["master"]).name, "frames": frames, "width": THUMB_W, "height": THUMB_H,
                 "thumbs": rows}
        atomic_write_json(folder / INDEX, index)
        ctx.report(1.0, f"{len(rows)} thumbnails ready: choose where this side ends")
        return index

    def verify(self, ctx, plan, output):
        if plan.data["end"] is None:
            return []
        doc = read_json(plan.data["choice_file"])
        return [] if doc.get("end") == plan.data["end"] else ["the recorded choice is not the one made"]
