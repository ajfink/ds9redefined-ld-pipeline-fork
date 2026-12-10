"""``ac3-sound``: the disc's Dolby Digital (AC-3, decoded from NTSC raw RF by ``rf-decode``) as the file's 5.1 track
(ADR 0019).

The AC-3 comes from the same capture, and starts with it, as that capture's analogue sound: it is placed with the
same AudioSkip ``dvd-free-audio`` measured (``audio.skip_s``), at 48 kHz, cut or padded to exactly the delivered
picture's length, stored losslessly (FLAC) from the decode, and delivered as the "51" track titled for what it is.
A 2.0 AC-3 (no surround) is not a 5.1 track: the step says so and adds nothing.
Owed on a real disc: the AC-3 demodulator's delay against the picture (assumed none).
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_json
from fstk.core.timeutil import utc_now_iso

from .base import Stage, StepOutput, StepPlan, ValueSet, register

RATE = 48000
TITLE = "LD Dolby Digital 5.1 (AC-3 from RF)"


def needs_ac3(episode, manifest) -> bool:
    return (episode.series not in ("DS9", "VOY", "TNG") and manifest.get("mode.dvd_reference_available") is False
            and manifest.get("mode.rf_ac3") is True)


@register
class Ac3Sound(Stage):
    id = "ac3-sound"
    title = "Dolby Digital (AC-3) track"
    description = ("NTSC raw RF with Dolby Digital: the decoded AC-3 placed like the LD sound, cut to the picture, "
                   "as the file's 5.1 track.")
    requires = (ValueSet("audio.skip_s"), ValueSet("video.frames"), ValueSet("deliverable.mux_tracks"))
    writes = ("deliverable.mux_tracks", "audio.ac3")
    writes_artifacts = ("retimed_51",)
    resource = "prep"

    def plan(self, ctx, params):
        from fstk.media.rates import project_rates

        from .stack import _capture_file, _downloads

        m = ctx.manifest
        label = m.get("audio.capture") or m.get("stack.reference")
        if not label:
            raise GateError("no capture is chosen for the sound yet")
        tbc = _capture_file(_downloads(ctx, m), m, label)
        ac3 = tbc.with_suffix(".ac3")
        if not ac3.is_file() or ac3.stat().st_size == 0:
            raise GateError(f"{label} has no decoded AC-3 ({ac3.name}): decode the RF again with Dolby Digital on")
        rates = project_rates(m)
        frames = int(m.require("video.frames"))
        target = round(Fraction(frames) * RATE / rates.output)
        out = ctx.root("audio") / f"{ctx.episode.code}-AC3-51-synced.flac"
        report = ctx.root("reports") / "ac3-sound.json"
        return StepPlan(self.id, params, inputs=[ac3], outputs=[report], optional_outputs=[out],   # none for a 2.0 AC-3
                        summary=f"{ac3.name} → 5.1 FLAC, {target} samples, AudioSkip {m.get('audio.skip_s'):.6f}s",
                        data={"ac3": str(ac3), "label": label, "out": str(out), "report": str(report),
                              "skip": float(m.require("audio.skip_s")), "target": target,
                              "tracks": list(m.require("deliverable.mux_tracks"))})

    def run(self, ctx, plan):
        d = plan.data
        ff = ctx.tool("ffmpeg")
        ac3, out = Path(d["ac3"]), Path(d["out"])
        info = ff._probe_json(["-show_streams"], ac3, what="AC-3")
        stream = next((s for s in info.get("streams") or [] if s.get("codec_type") == "audio"), {})
        channels = int(stream.get("channels") or 0)
        result = StepOutput(report=Path(d["report"]))
        record = {"capture": d["label"], "source": ac3.name, "channels": channels,
                  "channel_layout": stream.get("channel_layout"), "skip_s": d["skip"], "samples": d["target"]}
        if channels != 6:
            atomic_write_json(d["report"], {"schema": "fstk-ac3-sound-v1", "created_utc": utc_now_iso(), **record,
                                            "delivered": False, "why": f"the AC-3 is {channels} channels, not 5.1"})
            result.notes.append(f"the disc's AC-3 is {stream.get('channel_layout') or channels} (not 5.1): no 5.1 "
                                "track; the LD sound is delivered as before")
            result.measure("audio.ac3", {**record, "delivered": False})
            return result
        start = round(d["skip"] * RATE)
        lead = f"adelay=delays={-start}S:all=1," if start < 0 else ""
        cut = f"atrim=start_sample={max(start, 0)}," if start > 0 else ""
        chain = f"{lead}{cut}asetpts=PTS-STARTPTS,aresample={RATE},apad=whole_len={d['target']},atrim=end_sample={d['target']}"
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.stem + ".tmp.flac")
        tmp.unlink(missing_ok=True)
        res = ff.run(["-y", "-loglevel", "warning", "-f", "ac3", "-i", str(ac3), "-af", chain, "-c:a", "flac",
                      "-sample_fmt", "s32", "-ar", str(RATE), str(tmp)], name=self.id, cancel=ctx.cancel)
        if not tmp.is_file():
            raise ArtifactError(f"the AC-3 track was not written ({res.describe()})")
        got = ff._probe_json(["-show_streams", "-count_packets"], tmp, what="5.1 track")
        a = next((s for s in got.get("streams") or [] if s.get("codec_type") == "audio"), {})
        samples = int(a.get("duration_ts") or 0)
        if int(a.get("channels") or 0) != 6 or int(a.get("sample_rate") or 0) != RATE:
            raise ArtifactError(f"the 5.1 track is {a.get('channels')} channels at {a.get('sample_rate')} Hz")
        if samples and samples != d["target"]:
            raise ArtifactError(f"the 5.1 track has {samples} samples; the picture needs {d['target']}")
        tmp.replace(out)
        atomic_write_json(d["report"], {"schema": "fstk-ac3-sound-v1", "created_utc": utc_now_iso(), **record,
                                        "delivered": True, "output": str(out), "title": TITLE})
        tracks = d["tracks"] if "51" in d["tracks"] else [*d["tracks"], "51"]
        result.measure("deliverable.mux_tracks", tracks, note="the disc's Dolby Digital as the 5.1 track")
        result.measure("audio.ac3", {**record, "delivered": True, "title": TITLE})
        result.artifacts["retimed_51"] = {"root": "audio", "name": out.name}
        result.notes.append(f"Dolby Digital 5.1 from {ac3.name}: {d['target']} samples at 48 kHz")
        return result
