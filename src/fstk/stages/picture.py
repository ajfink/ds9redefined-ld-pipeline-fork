"""``picture``: how the picture is delivered, for a disc that is not Star Trek (ADR 0016; owner, 2026-12-10).

A film transferred to LaserDisc carries 3:2 pulldown (NTSC) or two fields a frame (PAL) and is delivered as film:
23.976p or 25p. A programme shot on video (a concert, a TV special) has a new picture in every field; removing
pulldown that is not there judders, so it is delivered with every field a frame (59.94p / 50p, the owner's default
for video) or interlaced as on the disc (29.97i / 25i).

* NTSC: ``cadence-evidence`` measures the film pattern. Inside the ranges of every finished Star Trek episode the
  picture is film and nothing is asked. Otherwise the step stops and asks, recommending **video** when the steady
  film pattern covers less than ``VIDEO_BELOW`` of the programme, else **film**.
* PAL: nothing measures it (there is no pulldown to find); film is recorded, and the person can change it
  (Episode › Picture…).
* The choice carries ``chosen_utc`` (an older job never puts back a replaced choice) and is written to a file that
  ``video-trim`` reads, so a new choice makes the trim and everything after it out of date.

Star Trek and DVD episodes have no such step: they are NTSC film.
"""
from __future__ import annotations

from pathlib import Path

from fstk.core.errors import GateError
from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso
from fstk.media.rates import PICTURES, rates_for

from .base import ArtifactExists, Stage, StepOutput, StepPlan, register

TREK = ("DS9", "VOY", "TNG")
CHOICE_FILE = "picture-choice.json"
VIDEO_BELOW = 50.0          # % of steady film pattern below which the programme is taken for video


def needs_picture_step(episode, manifest) -> bool:
    """The delivery plan has ``picture``: not Star Trek, and no DVD (the DVD route is NTSC film only)."""
    return episode.series not in TREK and manifest.get("mode.dvd_reference_available") is False


def parse_choice(value) -> str:
    v = str(value or "").strip().lower()
    v = {"progressive": "video", "bob": "video", "fields": "video", "interlace": "interlaced"}.get(v, v)
    if v not in PICTURES:
        raise GateError(f"picture must be one of {', '.join(PICTURES)}, got {value!r}")
    return v


def recommendation(system: str | None, cadence: dict | None) -> tuple[str, bool, str]:
    """(recommended picture, whether to ask the person, why) from the cadence report."""
    if (system or "NTSC") == "PAL":
        return "film", False, "PAL: film is carried two fields a frame; nothing measures video against film"
    analysis = (cadence or {}).get("analysis") or {}
    issues = (cadence or {}).get("auto_accept_issues") or []
    if not analysis or "period5_agreement_pct" not in analysis:
        return "film", True, "the film pattern was not measured"
    pct = float(analysis["period5_agreement_pct"])
    if not issues:
        return "film", False, f"steady film pattern in {pct:.0f}% of the programme"
    if pct < VIDEO_BELOW:
        return "video", True, (f"the film pattern is steady in only {pct:.0f}% of the programme: it looks like "
                               "video")
    return "film", True, f"film, with places outside the usual ranges ({'; '.join(issues)})"


def describe(choice: str, system: str | None) -> str:
    r = rates_for(system, choice)
    return {"film": f"film ({r.label})", "video": f"every field a frame ({r.label})",
            "interlaced": f"interlaced as on the disc ({r.label})"}[choice]


@register
class PictureChoice(Stage):
    id = "picture"
    title = "How the picture is delivered"
    description = ("Not Star Trek, no DVD: film (pulldown removed or fields matched), every field a frame, or "
                   "interlaced. Recorded without asking when the film pattern is clear; asked otherwise.")
    requires = (ArtifactExists("cadence_summary"),)
    writes = ("mode.picture",)
    resource = "prep"

    def plan(self, ctx, params):
        m = ctx.manifest
        cadence_path = ctx.artifact_path("cadence_summary", m)
        cadence = read_json(cadence_path)
        system = m.get("video.system")
        recommended, ask, why = recommendation(system, cadence)
        recorded = m.get("mode.picture")
        choice_file = ctx.root("reports") / CHOICE_FILE
        on_file = read_json(choice_file) if choice_file.is_file() else {}
        when = str(params.get("chosen_utc") or "")
        choice = parse_choice(params["choice"]) if params.get("choice") else None
        by = "person" if choice else ""
        if choice and on_file and str(on_file.get("chosen_utc") or "") > when:
            choice = None                                  # a newer choice is on record
        if choice is None and recorded and on_file.get("choice") == recorded:
            choice, when, by = recorded, str(on_file.get("chosen_utc") or ""), str(on_file.get("by") or "measured")
        if choice is None and not ask:
            choice, by = recommended, "measured"
        summary = (f"picture: {describe(choice, system)}" if choice else
                   f"choose how the picture is delivered (recommended: {describe(recommended, system)})")
        return StepPlan(self.id, params, inputs=[cadence_path], outputs=[choice_file] if choice else [],
                        summary=summary,
                        data={"choice": choice, "chosen_utc": when, "recommended": recommended, "ask": ask,
                              "why": why, "system": system, "choice_file": str(choice_file), "by": by})

    def run(self, ctx, plan):
        d = plan.data
        if d["choice"] is None:
            raise GateError(f"choose how the picture is delivered: {d['why']}. Recommended: "
                            f"{describe(d['recommended'], d['system'])} (Episode › Picture…)")
        now = utc_now_iso()
        by = ctx.actor if d["by"] == "person" else d["by"]
        record = {"schema": "fstk-picture-choice-v1", "choice": d["choice"], "system": d["system"] or "NTSC",
                  "recommended": d["recommended"], "why": d["why"], "by": by,
                  "chosen_utc": d["chosen_utc"] or now, "utc": now}
        path = Path(d["choice_file"])
        old = read_json(path) if path.is_file() else {}
        if any(old.get(k) != record[k] for k in ("choice", "system", "by", "chosen_utc")):
            atomic_write_json(path, record)        # unchanged: left as it is, so video-trim stays up to date
        out = StepOutput(report=Path(d["choice_file"]))
        note = d["why"] if by == "measured" else f"chosen by {by}"
        out.measure("mode.picture", d["choice"], note=f"{describe(d['choice'], d['system'])}: {note}")
        out.notes.append(f"picture: {describe(d['choice'], d['system'])}")
        return out

    def verify(self, ctx, plan, output):
        return [] if Path(plan.data["choice_file"]).is_file() else ["the picture choice file is missing"]
