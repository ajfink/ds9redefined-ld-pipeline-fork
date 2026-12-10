"""``sound-tracks``: which of a disc's sounds the delivery carries (owner, 2026-12-10, any LaserDisc).

A LaserDisc may carry digital sound (EFM, decoded by Orc in ``efm-decode``) and analogue sound (ld-decode writes it
next to the capture as ``<name>.pcm``: 16-bit little-endian stereo at 44.1 kHz; a ``.wav``/``.flac`` of the same name is
taken too). Owner: "Options should be to select one of the tracks if there are multiple or to include them all as
separate tracks in the output."

* One kind of sound: it is the track; nothing to choose.
* Both: the step stops ("choose the sound") until the person picks ``digital``, ``analogue`` or ``all`` (both, the
  digital one first). The choice carries ``chosen_utc`` (an older job never puts back a replaced choice).
* Analogue sound is taken from the capture the EFM choice picked when it has one, else the stack reference, else the
  first capture that has it, and made into a 44.1 kHz 16-bit stereo WAV (``ld_analogue_native``). Its origin is that
  capture's lead-in in the Orc alignment map, as for EFM audio.
* With no digital sound this step records ``audio.capture`` and ``audio.pad_frames`` (the picture and the sound start
  at that capture's lead-in), which ``efm-select`` records otherwise; it then runs before ``cadence-evidence``.
* Track titles say what was measured: digital or analogue, stereo, mono, or one channel only.

Only in the delivery plan of a project on the no-DVD route that is not Star Trek or whose captures carry analogue
sound; a Star Trek episode with only digital sound keeps its route and its "LD 2.0 (original Dolby Surround)" title.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_json
from fstk.core.timeutil import utc_now_iso

from .base import Stage, StepOutput, StepPlan, ValueSet, register

ANALOGUE_SUFFIXES = (".pcm", ".wav", ".flac")
CHOICES = ("digital", "analogue", "all")
RATE = 44100
TREK = ("DS9", "VOY", "TNG")
PROBE_WINDOWS, PROBE_S, PROBE_RATE = 12, 5.0, 11025
SILENT_RMS = 10 ** (-60 / 20)          # −60 dBFS
MONO_DIFF = 0.01                       # L−R at most 1 % of the louder channel: one programme in both


def analogue_file(folder: Path, tbc_name: str) -> str:
    """The analogue sound file ld-decode wrote beside ``tbc_name`` (``x.tbc`` → ``x.pcm``), or "". ``x.efm.pcm`` is
    older ld-decode's decoded *digital* sound and is never taken for analogue."""
    stem = tbc_name[:-4] if tbc_name.casefold().endswith(".tbc") else tbc_name
    for suffix in ANALOGUE_SUFFIXES:
        p = folder / f"{stem}{suffix}"
        if p.is_file() and not p.is_symlink():
            return p.name
    return ""


def captures_with_analogue(manifest) -> list[str]:
    return [c["label"] for c in manifest.doc["sources"].get("captures") or []
            if (c.get("files") or {}).get("analogue")]


def needs_sound_step(episode, manifest) -> bool:
    """The delivery plan has ``sound-tracks``: no DVD, and not Star Trek or analogue sound present."""
    if manifest.get("mode.dvd_reference_available") is not False:
        return False
    return episode.series not in TREK or bool(captures_with_analogue(manifest))


def has_digital(manifest) -> bool:
    return bool(manifest.artifact("ld_native")) and manifest.is_set("audio.capture")


def parse_choice(value) -> str:
    v = str(value or "").strip().lower()
    v = {"both": "all", "analog": "analogue"}.get(v, v)
    if v not in CHOICES:
        raise GateError(f"sound must be one of {', '.join(CHOICES)}, got {value!r}")
    return v


def channel_layout(samples: np.ndarray) -> str:
    """``stereo``, ``mono`` (the same programme in both channels), ``left`` / ``right`` (one channel silent) or
    ``silent``, from float samples shaped (n, 2)."""
    if samples.size == 0:
        return "silent"
    left, right = samples[:, 0], samples[:, 1]
    rl, rr = float(np.sqrt(np.mean(left ** 2))), float(np.sqrt(np.mean(right ** 2)))
    loud = max(rl, rr)
    if loud < SILENT_RMS:
        return "silent"
    if rl < SILENT_RMS:
        return "right"
    if rr < SILENT_RMS:
        return "left"
    diff = float(np.sqrt(np.mean((left - right) ** 2)))
    return "mono" if diff <= MONO_DIFF * loud else "stereo"


def track_title(kind: str, layout: str) -> str:
    """The delivered track's title: "LD digital stereo", "LD analogue mono", "LD analogue (left channel only)"."""
    words = {"stereo": "stereo", "mono": "mono", "left": "(left channel only)", "right": "(right channel only)",
             "silent": "(silent)"}[layout]
    return f"LD {kind} {words}"


@register
class SoundTracks(Stage):
    id = "sound-tracks"
    title = "Which sound to deliver"
    description = ("No DVD, not Star Trek or analogue sound present: digital (EFM) and/or analogue (ld-decode) "
                   "sound; with both, the person picks one or both as separate tracks. Titles from what is measured.")
    requires = (ValueSet("stack.reference"), ValueSet("stack.alignment_map"))
    writes = ("audio.sound_tracks", "audio.capture", "audio.pad_frames")
    writes_artifacts = ("ld_analogue_native",)
    resource = "prep"

    def plan(self, ctx, params):
        from fstk.stages.stack import _capture_paths, _downloads
        from fstk.tools.orc import project_source_labels
        from fstk.tools.orc_efm import parse_alignment_map

        m = ctx.manifest
        digital = has_digital(m)
        with_analogue = captures_with_analogue(m)
        if not digital and not with_analogue:
            raise GateError("the captures carry no sound: no digital (EFM) and no analogue (.pcm) sound was found")
        order = project_source_labels(ctx.artifact_path("stack_project", m))
        pads = parse_alignment_map(m.require("stack.alignment_map"), order)
        label = ""
        if with_analogue:
            for want in (m.get("audio.capture"), m.get("stack.reference"), sorted(with_analogue)[0]):
                if want in with_analogue:
                    label = want
                    break
        analogue_src = ""
        if label:
            folder = _downloads(ctx, m)
            name = m.capture(label)["files"]["analogue"]["name"]
            analogue_src = str(folder / name)
            _capture_paths(ctx, m)                   # the captures are where the manifest says
        available = (["digital"] if digital else []) + (["analogue"] if label else [])
        recorded = m.get("audio.sound_tracks")
        when = str(params.get("chosen_utc") or "")
        choice = parse_choice(params["choice"]) if params.get("choice") else None
        if choice and recorded and str(recorded.get("chosen_utc") or "") > when:
            choice = None                            # a newer choice is on record
        if choice is None and recorded and recorded.get("available") == available:
            choice = recorded["choice"]
        if choice is None and len(available) == 1:
            choice = "digital" if digital else "analogue"
        if choice in ("digital", "all") and not digital:
            raise GateError("this disc has no digital sound")
        if choice in ("analogue", "all") and not label:
            raise GateError("this disc has no analogue sound")
        wav = ctx.root("audio") / f"{ctx.episode.code}-LD-analogue-{label}.wav" if label else None
        report = ctx.root("reports") / "sound-tracks.json"
        inputs = [Path(analogue_src)] if analogue_src else []
        summary = (f"sound: {choice}" if choice else
                   "this disc has digital and analogue sound: choose one, or both as separate tracks")
        return StepPlan(self.id, params, inputs=inputs, outputs=[report] + ([wav] if wav and choice in
                                                                             ("analogue", "all") else []),
                        summary=summary,
                        data={"choice": choice, "chosen_utc": when or (recorded or {}).get("chosen_utc") or "",
                              "available": available, "label": label, "analogue_src": analogue_src,
                              "wav": str(wav) if wav else "", "report": str(report),
                              "pads": {k: int(v) for k, v in pads.items()},
                              "efm_capture": m.get("audio.capture"), "digital": digital})

    def run(self, ctx, plan):
        d = plan.data
        ff = ctx.tool("ffmpeg")
        if d["choice"] is None:
            raise GateError("choose the sound: this disc has digital and analogue sound. Deliver one, or both as "
                            "separate tracks (Episode › Sound…)")
        layouts: dict[str, str] = {}
        uses_analogue = d["choice"] in ("analogue", "all")
        out = StepOutput(report=Path(d["report"]))
        if uses_analogue:
            wav = Path(d["wav"])
            self._analogue_wav(ctx, ff, Path(d["analogue_src"]), wav)
            layouts["analogue"] = self._layout(ctx, ff, wav)
            out.artifacts["ld_analogue_native"] = {"root": "audio", "name": wav.name}
        if d["choice"] in ("digital", "all"):
            layouts["digital"] = self._layout(ctx, ff, ctx.artifact_path("ld_native"))
        main = "digital" if d["choice"] in ("digital", "all") else "analogue"
        extra = "analogue" if d["choice"] == "all" else ""
        pad = {"digital": int(d["pads"][d["efm_capture"]]) if d["digital"] else None,
               "analogue": int(d["pads"][d["label"]]) if d["label"] else None}
        record = {"choice": d["choice"], "available": d["available"], "main": main, "extra": extra,
                  "analogue_capture": d["label"] or None, "pads": {k: v for k, v in pad.items() if v is not None},
                  "titles": {"ld": track_title(main, layouts[main]),
                             **({"ld2": track_title(extra, layouts[extra])} if extra else {})},
                  "layouts": layouts, "by": ctx.actor, "chosen_utc": d["chosen_utc"] or utc_now_iso()}
        atomic_write_json(d["report"], {"schema": "fstk-sound-tracks-v1", "created_utc": utc_now_iso(),
                                        "episode": str(ctx.episode), **record})
        out.measure("audio.sound_tracks", record,
                    note=f"{'chosen by ' + ctx.actor if len(d['available']) > 1 else 'the only sound'}: "
                         + " + ".join(record["titles"].values()))
        if not d["digital"]:
            # no EFM choice exists: the picture and the sound start at the analogue capture's lead-in
            out.measure("audio.capture", d["label"], note="the capture whose analogue sound is delivered")
            out.measure("audio.pad_frames", pad["analogue"], note=f"{d['label']}'s lead-in in the Orc alignment map")
        out.notes.append(" + ".join(record["titles"].values()))
        return out

    @staticmethod
    def _analogue_wav(ctx, ff, src: Path, wav: Path) -> None:
        """ld-decode's analogue sound as a 44.1 kHz 16-bit stereo WAV (``.pcm`` is raw s16le stereo 44.1 kHz)."""
        if wav.is_file() and wav.stat().st_mtime >= src.stat().st_mtime:
            return
        if src.suffix.casefold() == ".pcm":
            head = ["-f", "s16le", "-ar", str(RATE), "-ac", "2", "-i", str(src)]
        else:
            a = ff.probe(src).of_type("audio")
            if not a:
                raise ArtifactError(f"{src.name} has no audio stream")
            raw = a[0].raw
            if int(raw.get("sample_rate") or 0) != RATE or int(raw.get("channels") or 0) not in (1, 2):
                raise GateError(f"{src.name} is {raw.get('sample_rate')} Hz, {raw.get('channels')} channel(s); "
                                "analogue sound must be 44.1 kHz mono or stereo, as ld-decode writes it")
            head = ["-i", str(src)]
        tmp = wav.with_name(wav.stem + ".partial.wav")
        wav.parent.mkdir(parents=True, exist_ok=True)
        ctx.report(0.1, f"reading the analogue sound of {src.name}")
        res = ff.run(["-y", "-loglevel", "error", *head, "-map", "0:a:0", "-ac", "2", "-c:a", "pcm_s16le", str(tmp)],
                     name="analogue-wav", cancel=ctx.cancel)
        if not tmp.is_file() or tmp.stat().st_size <= 44:
            raise ArtifactError(f"the analogue sound of {src.name} could not be read ({res.describe()})")
        tmp.replace(wav)

    @staticmethod
    def _layout(ctx, ff, wav: Path) -> str:
        """Stereo, mono or one channel, from short windows spread over the whole sound."""
        from fstk.media.audio_timing import wav_info

        info = wav_info(wav)
        dur = float(info["duration_s"])
        starts = [max(0.0, dur * (k + 0.5) / PROBE_WINDOWS - PROBE_S / 2) for k in range(PROBE_WINDOWS)]
        chunks = [ff.pcm_f32(wav, "0:a:0", 2, start_s=s, duration_s=PROBE_S, sample_rate=PROBE_RATE, cancel=ctx.cancel)
                  for s in starts if dur > 0]
        return channel_layout(np.concatenate(chunks) if chunks else np.zeros((0, 2), np.float32))

    def verify(self, ctx, plan, output):
        if plan.data["choice"] is None:
            return []
        return [] if Path(plan.data["report"]).is_file() else ["the sound-tracks report is missing"]
