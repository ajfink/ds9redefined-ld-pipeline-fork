"""Stream-copy remux of the verified encode with LD stereo (+ optional retimed DVD 5.1 / SRT)."""
from __future__ import annotations

import os
from pathlib import Path

from fstk.core.errors import ArtifactError, FstkError, GateError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json
from fstk.core.timeutil import utc_now_iso
from fstk.media.remux import (
    check_layout,
    ld_audio_key,
    remux_tracks_args,
    tracks_from_settings,
    transcode_args,
)

from .base import ArtifactExists, Stage, StepOutput, StepPlan, ValueSet, register

#: Series as written in the delivered file's name (owner, 2026-11-30: "Deep Space 9 - S02E08 - Necessary Evil - LD.mkv").
SERIES_FILE_NAMES = {"DS9": "Deep Space 9", "VOY": "Voyager", "TNG": "The Next Generation"}
_UNSAFE = str.maketrans({c: "" for c in '<>"/\\|?*'} | {":": " -"})


def _safe(text) -> str:
    return " ".join(str(text or "").translate(_UNSAFE).split()).strip(" .")


def series_display_name(episode, identity: dict | None = None) -> str:
    """How a series is written in file names: the Trek table, else the name the person gave it (ADR 0015), else its
    code."""
    return SERIES_FILE_NAMES.get(episode.series) or _safe((identity or {}).get("series_name")) or episode.series


def _rates(d):
    from fstk.media.rates import rates_for

    return rates_for(**(d.get("rates") or {}))


def final_stem(episode, title: str | None, identity: dict | None = None) -> str:
    """The delivered file's name without ".mkv". A series episode: "<Series> - <SxxEyy> - <Title> - LD"; a film
    (ADR 0015): "<Title> (<Year>) - LD". Characters Windows or macOS refuse in a file name are dropped (":" becomes
    " -"); without a title the title part is left out. ``identity`` is the manifest's ``sources.identity``."""
    ident = identity or {}
    if episode.is_film:
        name = _safe(title or ident.get("title")) or episode.code
        year = ident.get("year")
        # one side of a film on several sides (ADR 0017): "<Title> (<Year>) - Side 2 - LD"
        side = f"Side {int(ident['side'])}" if int(ident.get("sides") or 0) > 1 and ident.get("side") else ""
        return " - ".join(p for p in (f"{name} ({int(year)})" if year else name, side, "LD") if p)
    count = int(ident.get("episodes") or 1)
    if count > 1:
        # a side with several episodes (ADR 0018): "<Series> - S01E01-E03 - LD", the episodes' own titles not here
        last = episode.number + count - 1
        code = f"{episode.code}-E{last:02d}"
        return " - ".join(p for p in (series_display_name(episode, ident), code, "LD") if p)
    return " - ".join(p for p in (series_display_name(episode, ident), episode.code, _safe(title), "LD") if p)


def episode_stem(episode, k: int, identity: dict | None = None, title: str | None = None) -> str:
    """The file of the ``k``-th episode (0-based) of a side with several episodes: "<Series> - S01E02 - LD"."""
    from fstk.core.identity import EpisodeId

    ident = {kk: v for kk, v in (identity or {}).items() if kk != "episodes"}
    ep = EpisodeId.episode(episode.series, episode.season, episode.number + k)
    return final_stem(ep, title, ident)


def is_final_output(name: str, code: str, stem: str | None = None) -> bool:
    """A delivered file of this episode, in the current naming or the earlier ``<code>-23.976-final-output``;
    ``stem`` (a film's "<Title> (<Year>) - LD") also counts, with its "-r2"… revisions."""
    if not name.lower().endswith(".mkv"):
        return False
    if stem and (name[:-4] == stem or name[:-4].startswith(f"{stem}-r")):
        return True
    return name.startswith(f"{code}-23.976-final-output") or (f" - {code} - " in name and " - LD" in name)


@register
class Remux(Stage):
    """Stream-copy only; LD stereo default; packet-identity proof per copied stream (v38 remux)."""

    id = "remux"
    title = "Remux (stream copy)"
    description = ("Combine the verified encode with LD stereo, the retimed DVD 5.1 and SRT when present, and a "
                   "compatibility stereo track, each in the codec the output settings ask for.")
    writes = ("deliverable.audio_layout",)
    requires = (ArtifactExists("padfixed_video"), ValueSet("deliverable.mux_tracks"),
                ValueSet("deliverable.ld_audio_source"), ValueSet("video.duration_s"), ValueSet("audio.capture"))
    writes_artifacts = ("padfixed",)
    deliverable = True
    resource = "prep"

    def plan(self, ctx, params):
        m = ctx.manifest
        want_51, want_srt = tracks_from_settings(m.require("deliverable.mux_tracks"))
        ld_key = ld_audio_key(m)
        inputs = {"video": ctx.artifact_path("padfixed_video", m), "ld": ctx.artifact_path(ld_key, m)}
        second_ld = "ld2" in m.require("deliverable.mux_tracks")
        if second_ld:
            inputs["ld2"] = ctx.artifact_path("ld2_synced", m)
        if want_51:
            inputs["fiveone"] = ctx.artifact_path("retimed_51", m)
        if want_srt:
            inputs["srt"] = ctx.artifact_path("retimed_srt", m)
        missing = [str(p) for p in inputs.values() if not p.is_file()]
        if missing:
            raise GateError(f"remux inputs missing: {missing}")
        from fstk.config.output import audio_tracks, describe_audio, effective

        try:
            settings = effective(ctx.profile, m)
        except FstkError as exc:
            raise GateError(str(exc)) from None
        titles = dict((m.get("audio.sound_tracks") or {}).get("titles") or {})
        ac3 = m.get("audio.ac3") or {}
        if ac3.get("delivered") and ac3.get("title"):
            titles["51"] = ac3["title"]          # the disc's Dolby Digital, not a DVD's 5.1 (ADR 0019)
        tracks = audio_tracks(settings, has_51=want_51, second_ld=second_ld, titles=titles)
        # A/V-check reruns make new versions; nothing is ever overwritten.
        stem = final_stem(ctx.episode, m.title, m.doc["sources"].get("identity"))
        version = 1
        out = ctx.root("out") / f"{stem}.mkv"
        while out.exists() or out.with_name(out.stem + ".tmp.mkv").exists():
            version += 1
            out = ctx.root("out") / f"{stem}-r{version}.mkv"
        report = ctx.root("reports") / ("remux.json" if version == 1 else f"remux-r{version}.json")
        chapters: list = []
        extra: list[Path] = []
        if m.artifact("disc_chapters"):
            # the disc's own chapter numbers, placed on the delivered picture (disc-chapters)
            from fstk.core.fsio import read_json

            path = ctx.artifact_path("disc_chapters", m)
            if path.is_file():
                chapters = [(f"Chapter {c['chapter']}", float(c["start_s"]))
                            for c in read_json(path).get("chapters") or []]
                extra = [path]
        return StepPlan(self.id, params, inputs=[*inputs.values(), *extra], outputs=[out, report],
                        summary=describe_audio(settings, has_51=want_51)
                        + (" · SDH subtitles" if want_srt else ""),
                        data={**{k: str(v) for k, v in inputs.items()}, "out": str(out), "report": str(report),
                              "tmp": str(out.with_name(out.stem + ".tmp" + out.suffix)),
                              "duration": m.require("video.duration_s"), "capture": m.require("audio.capture"),
                              "rates": {"system": m.get("video.system"), "picture": m.get("mode.picture")},
                              "want_51": want_51, "want_srt": want_srt, "chapters": chapters,
                              "layout": [t.to_dict() for t in tracks],
                              "encoded_dir": str(ctx.root("audio") / "delivery" / out.stem)})

    def run(self, ctx, plan):
        from fstk.config.output import AUDIO_CODECS, AudioTrack

        d = plan.data
        ff = ctx.tool("ffmpeg")
        sources = {"ld": Path(d["ld"]), "compat": Path(d["ld"])}
        if d.get("ld2"):
            sources["ld2"] = Path(d["ld2"])
        if d.get("fiveone"):
            sources["51"] = Path(d["fiveone"])
        delivered: list[tuple[Path, AudioTrack]] = []
        encoded_dir = Path(d["encoded_dir"])
        for n, t in enumerate(d["layout"]):
            track = AudioTrack(t["role"], AUDIO_CODECS[t["codec"]], t["channels"], t["bitrate_kbps"], t["title"],
                               t["default"])
            src = sources[t["role"]]
            if track.copy:              # delivered as the pipeline built it (FLAC; never re-encode a lossy source)
                found = ff.probe(src).of_type("audio")
                if found and found[0].codec_name:
                    d["layout"][n] = {**t, "codec_name": found[0].codec_name}
                delivered.append((src, track))
                continue
            ctx.check_cancel()
            ctx.report(n / (len(d["layout"]) + 2), f"encoding {track.title} as {track.codec.label}")
            encoded_dir.mkdir(parents=True, exist_ok=True)
            target = encoded_dir / f"{t['role']}-{track.codec.id}.mka"
            res = ff.run(transcode_args(src, track, target), name=f"audio-{t['role']}", cancel=ctx.cancel)
            if not target.is_file() or target.stat().st_size == 0:
                raise ArtifactError(f"{track.title}: audio encode produced no output ({res.describe()})")
            delivered.append((target, track))
        ctx.check_cancel()
        ctx.report(0.8, "muxing")
        chapter_file = None
        if len(d.get("chapters") or []) > 1:
            from fstk.media.remux import chapters_at

            chapter_file = Path(d["encoded_dir"]) / "chapters.txt"
            chapter_file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(chapter_file, chapters_at([tuple(c) for c in d["chapters"]],
                                                         float(d["duration"])).encode("utf-8"))
        args, pairs = remux_tracks_args(video=Path(d["video"]), audio=delivered,
                                        srt=Path(d["srt"]) if d.get("srt") else None, capture=d["capture"],
                                        duration_s=d["duration"], out=Path(d["tmp"]), rates=_rates(d),
                                        chapters=chapter_file)
        Path(d["tmp"]).parent.mkdir(parents=True, exist_ok=True)
        res = ff.run(args, name="remux", cancel=ctx.cancel)
        tmp = Path(d["tmp"])
        if not tmp.is_file():
            raise ArtifactError(f"remux produced no output ({res.describe()})")
        info = ff.probe(tmp)
        issues = check_layout([s.raw for s in info.streams], d["layout"], want_srt=d["want_srt"])
        files = [Path(d["video"])] + [p for p, _ in delivered]
        identity = []
        for (label, idx, src_sel, out_sel) in pairs:
            a, b = ff.packet_md5(files[idx], src_sel), ff.packet_md5(tmp, out_sel)
            identity.append({"stream": label, "source_md5": a, "output_md5": b, "match": a == b})
            if a != b:
                issues.append(f"{label} packet hash changed: source={a} output={b}")
        layout = [{**t, "file": str(p)} for t, (p, _) in zip(d["layout"], delivered, strict=True)]
        atomic_write_json(d["report"], {"schema": "fstk-remux-v1", "created_utc": utc_now_iso(),
                                        "episode": str(ctx.episode), "issues": issues, "identity": identity,
                                        "audio_layout": layout,
                                        "status": "PASS" if not issues else "FAIL"})
        if not issues:
            os.replace(tmp, d["out"])
        out = StepOutput(report=Path(d["report"]))
        out.data["issues"] = issues
        out.artifacts["padfixed"] = {"root": "out", "name": Path(d["out"]).name}
        if not issues:
            out.measure("deliverable.audio_layout", layout, note=" · ".join(t["title"] for t in layout))
        return out

    def verify(self, ctx, plan, output):
        return list(output.data["issues"])
