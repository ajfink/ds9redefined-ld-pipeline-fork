"""``rf-decode``: raw RF captures decoded inside fstk (ADR 0019; owner 2026-12-10: "decode raw RF inside fstk").

A project added from a folder of raw RF captures (``.ldf``, ``.lds``, …: a Domesday Duplicator's output) records the
folder as ``sources.rf_folder`` and decodes into its own ``decoded`` folder, which is then its capture folder: the
intake goes on from there exactly as for decoded captures (inventory, stack or single capture, EFM, …).

* ld-decode is the profile's ``tools.lddecode`` or fstk's own pinned install, installed the first time it is needed
  (``fstk.install.lddecode``).
* ld-decode needs to be told NTSC or PAL. ``mode.rf_system`` holds the answer: the person's, or the files' names
  when they say (``…_PAL_…``). Otherwise the step stops and asks.
* Each capture is decoded once: a marker beside its outputs records the RF file it came from (name, size, time);
  a stopped decode starts that capture again, finished ones are kept.
* Checked: the TBC, its JSON (and that the JSON says the system asked for), the analogue sound.
* The RF files are never deleted here. Once decoded, the app offers to delete them (owner: "Offer to delete them").
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from fstk.core.errors import ArtifactError, FstkError, GateError
from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso

from .base import Custom, SpaceNeed, Stage, StepOutput, StepPlan, register

RF_SUFFIXES = (".ldf", ".lds", ".s16", ".r16", ".raw")
MARKER = ".rf-decoded.json"
#: composite TBC bytes per frame (4fsc, 16-bit): NTSC 910×525, PAL 1135×625
TBC_FRAME_BYTES = {"NTSC": 910 * 525 * 2, "PAL": 1135 * 625 * 2}
#: RF bytes per second as captured, for the space estimate: 40 MSPS packed 10-bit (.lds) or 16-bit; .ldf is FLAC,
#: about half of 16-bit
RF_BYTES_PER_S = {".lds": 50e6, ".ldf": 40e6, ".s16": 80e6, ".r16": 80e6, ".raw": 80e6}
SYSTEM_RE = re.compile(r"(?:^|[^A-Za-z])(NTSC|PAL)(?:[^A-Za-z]|$)", re.IGNORECASE)


def rf_files(folder: Path) -> list[Path]:
    return sorted((p for p in Path(folder).iterdir() if p.is_file() and p.suffix.casefold() in RF_SUFFIXES),
                  key=lambda p: p.name.casefold())


def system_from_names(names: list[str]) -> str | None:
    """NTSC or PAL when every RF file's name that says one says the same (``Volcanoes_…_CAV_PAL_…``)."""
    found = {m.group(1).upper() for n in names for m in SYSTEM_RE.finditer(Path(n).stem)}
    return next(iter(found)) if len(found) == 1 else None


def is_rf_project(manifest) -> bool:
    return bool((manifest.doc.get("sources") or {}).get("rf_folder"))


def decoded(manifest) -> bool:
    """Every RF capture of the project has its decoded outputs and marker (with AC-3 when it is asked for)."""
    src = manifest.doc.get("sources") or {}
    folder, out = Path(src.get("rf_folder") or ""), Path(src.get("downloads_override") or "")
    if not folder.is_dir() or not out.is_dir():
        return False
    ac3 = manifest.get("mode.rf_ac3") is True
    return all(_marker_ok(out, rf, ac3=ac3) for rf in rf_files(folder))


def _marker(out: Path, rf: Path) -> Path:
    return out / f"{rf.stem}{MARKER}"


def _marker_ok(out: Path, rf: Path, *, ac3: bool = False) -> bool:
    mk = _marker(out, rf)
    if not mk.is_file():
        return False
    try:
        doc = read_json(mk)
        st = rf.stat()
    except (OSError, ValueError):
        return False
    return (doc.get("rf") == rf.name and doc.get("bytes") == st.st_size and doc.get("mtime_ns") == st.st_mtime_ns
            and (out / f"{rf.stem}.tbc").is_file() and (out / f"{rf.stem}.tbc.json").is_file()
            and (not ac3 or (bool(doc.get("ac3")) and (out / f"{rf.stem}.ac3").is_file())))


def _system(ctx, manifest):
    if manifest.get("mode.rf_system"):
        return True, f"{manifest.get('mode.rf_system')} (recorded)"
    src = manifest.doc.get("sources") or {}
    guess = system_from_names([p.name for p in rf_files(Path(src.get("rf_folder") or "."))]) \
        if Path(src.get("rf_folder") or "").is_dir() else None
    if guess:
        return True, f"{guess} (from the file names)"
    return False, "is this disc NTSC or PAL? (Episode › Video system…)"


def _rf_present(ctx, manifest):
    folder = Path((manifest.doc.get("sources") or {}).get("rf_folder") or "")
    if not folder.is_dir():
        return False, f"the RF capture folder is not on this machine: {folder}"
    files = rf_files(folder)
    return bool(files), f"{len(files)} RF capture(s)" if files else f"no RF capture in {folder}"


@register
class RfDecode(Stage):
    id = "rf-decode"
    title = "Decode the RF captures"
    description = ("Raw RF captures: ld-decode makes each one a TBC capture with its JSON, analogue sound and EFM, "
                   "into the project's own folder; the intake goes on from there.")
    requires = (Custom("rf captures", _rf_present), Custom("video system", _system))
    writes = ("mode.rf_system",)
    resource = "compute"

    def plan(self, ctx, params):
        m = ctx.manifest
        src = m.doc["sources"]
        folder, out = Path(src["rf_folder"]), Path(src["downloads_override"])
        system = m.get("mode.rf_system") or system_from_names([p.name for p in rf_files(folder)])
        files = rf_files(folder)
        ac3 = m.get("mode.rf_ac3") is True
        ac3_tools: list[str] = []
        if ac3:
            # Dolby Digital (AC-3) RF (ADR 0019): NTSC only, through SoX and ld-decode's two AC-3 tools
            if system == "PAL":
                raise GateError("AC-3 RF is on NTSC discs only: turn Dolby Digital (AC-3) off for this PAL disc")
            missing = []
            for name in ("sox", "ldac3demodulate", "ldac3decode"):
                try:
                    ac3_tools.append(str(ctx.profile.tool(name)))
                except FstkError:
                    missing.append(name)
            if missing:
                from fstk.install.providers import guidance

                raise GateError("Dolby Digital (AC-3) needs " + ", ".join(missing) + ". "
                                + " ".join(dict.fromkeys(guidance(n, "") for n in missing)))
        todo = [p for p in files if not _marker_ok(out, p, ac3=ac3)]
        frames = 0.0
        for p in todo:
            frames += p.stat().st_size / RF_BYTES_PER_S.get(p.suffix.casefold(), 80e6) * (25 if system == "PAL"
                                                                                           else 30000 / 1001)
        gib = frames * TBC_FRAME_BYTES[system] * 1.15 / 2**30
        return StepPlan(self.id, params, inputs=todo, outputs=[out / f"{p.stem}.tbc" for p in todo],
                        input_scope={str(p): "head-tail" for p in todo},
                        space=SpaceNeed("work", max(round(gib, 2), 0.01), f"~{frames:,.0f} frames of {system} TBC, estimated from "
                                        "the RF files' size") if todo else None,
                        summary=(f"decode {len(todo)} RF capture(s) as {system}" if todo
                                 else f"{len(files)} RF capture(s) already decoded"),
                        data={"folder": str(folder), "out": str(out), "system": system,
                              "todo": [str(p) for p in todo], "kept": [p.name for p in files if p not in todo],
                              "ac3_tools": ac3_tools,
                              "from_names": not m.get("mode.rf_system")})

    def run(self, ctx, plan):
        from fstk.media.rates import system_from_json

        d = plan.data
        out_dir, system = Path(d["out"]), d["system"]
        out_dir.mkdir(parents=True, exist_ok=True)
        done = []
        if d["todo"]:
            ld = ctx.tool("lddecode")
            for n, name in enumerate(d["todo"]):
                rf = Path(name)
                base = out_dir / rf.stem
                for suffix in (".tbc", ".tbc.json", ".pcm", ".efm", ".ac3", MARKER):
                    Path(str(base) + suffix).unlink(missing_ok=True)       # a stopped decode starts again
                share = 1 / len(d["todo"])

                def progress(frame: int, total: int, n=n, share=share, rf=rf) -> None:
                    ctx.report(min(0.99, (n + min(frame / max(total, 1), 1.0)) * share),
                               f"decoding {rf.name}: frame {frame:,} of about {total:,}")

                started = time.monotonic()
                res = ld.decode(rf, base, system=system, cancel=ctx.cancel, on_progress=progress,
                                ac3_tools=[Path(t) for t in d.get("ac3_tools") or []] or None)
                ctx.check_cancel()
                tbc, js = Path(str(base) + ".tbc"), Path(str(base) + ".tbc.json")
                if not tbc.is_file() or tbc.stat().st_size == 0 or not js.is_file():
                    raise ArtifactError(f"ld-decode made no TBC for {rf.name} ({res.describe()})")
                said = system_from_json(js)
                if said and said != system and not (said == "PAL-M" and system == "NTSC"):
                    raise ArtifactError(f"{rf.name} was decoded as {system} but its JSON says {said}")
                frames = tbc.stat().st_size // TBC_FRAME_BYTES[system]
                ac3_file = Path(str(base) + ".ac3")
                if d.get("ac3_tools") and (not ac3_file.is_file() or ac3_file.stat().st_size == 0):
                    raise ArtifactError(f"Dolby Digital (AC-3) was asked for but {rf.name} gave none "
                                        f"(see {ac3_file.name}.log)")
                if frames < 1:
                    raise ArtifactError(f"{tbc.name} holds less than one {system} frame")
                st = rf.stat()
                atomic_write_json(_marker(out_dir, rf), {
                    "schema": "fstk-rf-decoded-v1", "rf": rf.name, "bytes": st.st_size, "mtime_ns": st.st_mtime_ns,
                    "system": system, "frames": frames, "decoder": Path(ld.exe).name,
                    "seconds": round(time.monotonic() - started, 1), "utc": utc_now_iso(),
                    "analogue_sound": Path(str(base) + ".pcm").is_file(),
                    "efm": Path(str(base) + ".efm").is_file(),
                    "ac3": bool(d.get("ac3_tools")) and ac3_file.is_file()})
                done.append(f"{rf.name} → {tbc.name} ({frames:,} frames)")
        result = StepOutput()
        result.measure("mode.rf_system", system,
                       note="from the RF files' names" if d.get("from_names") else "recorded")
        result.notes += done or [f"already decoded: {', '.join(d['kept'])}"]
        result.notes.append("the RF captures can be deleted now (Episode › Delete the RF captures…)")
        return result

    def verify(self, ctx, plan, output):
        out = Path(plan.data["out"])
        missing = [Path(n).name for n in plan.data["todo"] if not _marker_ok(out, Path(n))]
        return [f"not decoded: {', '.join(missing)}"] if missing else []
