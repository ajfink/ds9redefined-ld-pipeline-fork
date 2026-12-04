"""Tool/library requirements: a tested version *range* plus capability probes.

Policy (owner decision 2026-11-22):

* ``minimum``      — below it the check FAILS (a feature we rely on is missing).
* ``tested_up_to`` — above it the check WARNS (a newer release may change an API or the pixels;
  the QTGMC option rename that broke the S01E20 smoke run was a *newer* library). ``None`` = no known ceiling.
* ``probe``        — a capability test that does not trust version numbers (plugin loads, encoder and pixel
  format exist, API symbol present). A failed probe FAILS regardless of version.
* ``pinned``       — output-affecting tools (Orc, RIFE model, x265 build): never fail on version, but any
  difference from the version an episode was last built with is reported as drift (see ``compare_versions``).

Actual resolved versions are recorded per run (``record_versions``) so every output is traceable.
"""
from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from fstk.core.fsio import atomic_write_json, read_json
from fstk.core.timeutil import utc_now_iso
from fstk.tools import process


def parse_version(text: str) -> tuple[int, ...] | None:
    """First dotted number in ``text`` ("ffmpeg version n7.1-3-gabc" -> (7, 1)); None if there is none."""
    m = re.search(r"(\d+(?:\.\d+)*)", text or "")
    return tuple(int(p) for p in m.group(1).split(".")) if m else None


def _cmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = max(len(a), len(b))
    a, b = a + (0,) * (n - len(a)), b + (0,) * (n - len(b))
    return (a > b) - (a < b)


@dataclass(frozen=True)
class Requirement:
    name: str
    minimum: str | None = None
    tested_up_to: str | None = None       # compared on the components given: "2" means any 2.x is fine
    pinned: bool = False
    required: bool = True


def judge(req: Requirement, found: str | None) -> tuple[str, str]:
    """(status, why) for a version string against the range. Pure; no I/O."""
    if req.pinned:
        return "PASS", "pinned: reported for drift tracking, not range-checked"
    v = parse_version(found or "")
    if v is None:
        return ("FAIL" if req.required else "WARN"), f"version not readable from {found!r}"
    if req.minimum and _cmp(v, parse_version(req.minimum)) < 0:
        return "FAIL", f"{found} is below the minimum {req.minimum}"
    if req.tested_up_to:
        top = parse_version(req.tested_up_to)
        if _cmp(v[:len(top)], top) > 0:
            return "WARN", f"{found} is newer than the tested range (<= {req.tested_up_to}.x); re-check outputs"
    return "PASS", f"{found} (range {req.minimum or 'any'} .. {req.tested_up_to or 'open'})"


#: Python packages (distribution names). Ranges are what we have run; widen them only after a test.
PACKAGES = (
    Requirement("numpy", "1.26"),
    Requirement("opencv-python", "4.8", required=False),          # either the full or the headless wheel
    Requirement("opencv-python-headless", "4.8", required=False),
    Requirement("Pillow", "10.0"),
    Requirement("soxr", "0.3"),
    Requirement("vsjetpack", "2.2", "2", required=False),         # vsdeinterlace/vstools/vskernels bundle
)
#: Executables whose version we can read.
EXECUTABLES = (
    Requirement("ffmpeg", "4.4"),          # smoke-tested on 4.4.2; production Windows build: no ceiling known
    Requirement("ffprobe", "4.4"),
)
PINNED = (Requirement("orc", pinned=True), Requirement("x265", pinned=True))

# resize2: default bobber of QTempGaussMC; mvu (mvutensils): vsjetpack 2.2's QTempGaussMC motion search;
# zsmooth: its median/repair filters (vsrgtools)
VS_NAMESPACES = ("bs", "tivtc", "mv", "mvu", "zsmooth", "znedi3", "eedi3m", "resize2")


def package_version(dist: str) -> str | None:
    try:
        return metadata.version(dist)
    except metadata.PackageNotFoundError:
        return None


def exe_version(path: str | Path, args: list[str] | None = None) -> str | None:
    try:
        res = process.run([str(path), *(args or ["-version"])], capture_stdout=True, timeout=30)
    except Exception:
        return None
    text = (res.stdout or b"").decode("utf-8", errors="replace")
    return next((ln.strip() for ln in text.splitlines() if ln.strip()), None)


# ------------------------------------------------------------------------------ capability probes
def probe_ffmpeg(path: str | Path) -> list[tuple[str, str, str]]:
    """Encoder + pixel format the 4:2:2 chain needs; read from ffmpeg itself."""
    out = []
    for label, args, needle in (("libx265 encoder", ["-hide_banner", "-encoders"], "libx265"),
                                ("yuv422p10le pixel format", ["-hide_banner", "-pix_fmts"], "yuv422p10le")):
        try:
            res = process.run([str(path), *args], capture_stdout=True, timeout=30)
            text = (res.stdout or b"").decode("utf-8", errors="replace")
        except Exception as exc:
            out.append((label, "FAIL", f"could not run ffmpeg ({exc.__class__.__name__})"))
            continue
        out.append((label, "PASS" if needle in text else "FAIL", "available" if needle in text else "missing"))
    return out


def probe_vapoursynth() -> list[tuple[str, str, str]]:
    """Plugins and the QTGMC API, tested by loading them (not by version)."""
    try:
        import vapoursynth as vs
    except Exception as exc:
        return [("vapoursynth", "WARN", f"python module not importable ({exc.__class__.__name__}); plugin probe skipped")]
    have = {p.namespace for p in vs.core.plugins()}
    out = []
    for ns in VS_NAMESPACES:
        # resize2 is only needed by the qtgmc repair; pp2 works without it, so a miss is a WARN.
        status = "PASS" if ns in have else ("WARN" if ns == "resize2" else "FAIL")
        note = "loaded" if ns in have else ("missing — `repair=qtgmc` will fail; `pp2` still works" if ns == "resize2"
                                            else "missing")
        out.append((f"vs plugin {ns}", status, note))
    out.append(probe_qtgmc())
    return out


def probe_qtgmc() -> tuple[str, str, str]:
    """Run the generated scripts' QTempGaussMC call (``cadence_map.QTGMC_LINES``) on a small moving test clip and
    render frames from it. Loading plugins by name is not enough: vsjetpack reaches new plugins from release to
    release (`mvu` on 2026-11-24 07:57, `zsmooth` at 13:48), and only running the filter shows every one it needs."""
    try:
        import vapoursynth as vs

        from fstk.media.cadence_map import QTGMC_LINES
    except Exception as exc:
        return ("QTempGaussMC renders", "WARN", f"vapoursynth not importable ({exc.__class__.__name__})")
    try:
        core = vs.core
        src = core.std.BlankClip(width=176, height=120, format=vs.YUV422P10, length=12, fpsnum=30000, fpsden=1001)
        src = core.std.FrameEval(src, lambda n, c=src: core.std.BlankClip(c, color=[(n * 97) % 1024, 512, 512]))
        src = core.std.SetFieldBased(src, 2)
        scope = {"src": src, "core": core, "vs": vs}
        exec("\n".join(QTGMC_LINES), scope)  # our own constant: the scripts' exact text
        di = scope["di"]
        for n in (0, di.num_frames // 2, di.num_frames - 1):
            di.get_frame(n)
    except Exception as exc:
        text = str(exc).strip().splitlines()
        return ("QTempGaussMC renders", "FAIL",
                f"the scripts' QTGMC call fails: {exc.__class__.__name__}: {text[-1] if text else ''}")
    return ("QTempGaussMC renders", "PASS", f"{di.num_frames} frames from a test clip with the scripts' settings")


# ------------------------------------------------------------------------------ the report
def check_requirements(profile=None) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []

    def add(name: str, status: str, detail: str) -> None:
        rows.append({"name": name, "status": status, "detail": detail})

    cv_seen = False
    for req in PACKAGES:
        ver = package_version(req.name)
        if ver is None:
            if not req.name.startswith("opencv"):
                add(f"req:{req.name}", "FAIL" if req.required else "WARN", "not installed")
            continue
        cv_seen = cv_seen or req.name.startswith("opencv")
        add(f"req:{req.name}", *judge(req, ver))
    if not cv_seen:
        add("req:opencv", "FAIL", "neither opencv-python nor opencv-python-headless is installed")
    if profile is not None:
        for req in EXECUTABLES:
            try:
                path = profile.tool(req.name)
            except Exception:
                continue                      # the existing tool:* check already reports a missing tool
            add(f"req:{req.name}", *judge(req, exe_version(path)))
        try:
            for label, status, detail in probe_ffmpeg(profile.tool("ffmpeg")):
                add(f"probe:ffmpeg {label}", status, detail)
        except Exception:
            pass
    for label, status, detail in probe_vapoursynth():
        add(f"probe:{label}", status, detail)
    return rows


# ------------------------------------------------------------------------------ per-episode record
#: one lookup at a time, and each answer kept for this process: two queue items starting together after a restart
#: looked the versions up at the same moment, and one of them never got past it (Legion 2026-12-03, S02E15)
_VERSIONS_LOCK = threading.Lock()
_PACKAGES: dict[str, str | None] | None = None
_EXE_SEEN: dict[tuple[str, tuple[str, ...]], tuple[tuple[int, int] | None, str | None]] = {}


def _exe_stamp(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _cached_exe_version(path: str, args: list[str]) -> str | None:
    """``exe_version``, run again only when the program file changed (an update) or the last answer was unknown."""
    key = (path, tuple(args))
    stamp = _exe_stamp(path)
    seen = _EXE_SEEN.get(key)
    if seen is not None and stamp is not None and seen[0] == stamp and seen[1] is not None:
        return seen[1]
    text = exe_version(path, args)
    _EXE_SEEN[key] = (stamp, text)
    return text


def resolve_versions(profile) -> dict[str, Any]:
    """Actual versions in use right now (best effort; unknowns are recorded as null)."""
    global _PACKAGES
    with _VERSIONS_LOCK:
        if _PACKAGES is None:              # installed packages cannot change under a running app
            _PACKAGES = {r.name: package_version(r.name) for r in PACKAGES}
        v: dict[str, Any] = {"packages": dict(_PACKAGES)}
        tools: dict[str, str | None] = {}
        for name, args in (("ffmpeg", ["-version"]), ("ffprobe", ["-version"]), ("vspipe", ["--version"])):
            try:
                tools[name] = _cached_exe_version(str(profile.tool(name)), args)
            except Exception:
                tools[name] = None
    try:
        tools["orc"] = str(profile.tool("orc"))               # no --version; the path identifies the install
    except Exception:
        tools["orc"] = None
    v["tools"] = tools
    return v


def compare_versions(previous: dict[str, Any] | None, current: dict[str, Any]) -> list[str]:
    """Differences that can change output. Pinned tools always count; others only when the version moved."""
    if not previous:
        return []
    notes = []
    for group in ("tools", "packages"):
        for k, now in (current.get(group) or {}).items():
            before = (previous.get(group) or {}).get(k)
            if before is not None and now is not None and before != now:
                notes.append(f"{group[:-1]} {k}: {before!r} -> {now!r}")
    return notes


def record_versions(profile, reports_dir: Path) -> list[str]:
    """Write ``tool-versions.json`` (current + history) and return drift notes against the last record."""
    path = reports_dir / "tool-versions.json"
    doc = read_json(path) if path.is_file() else {"history": []}
    now = resolve_versions(profile)
    last = doc["history"][-1]["versions"] if doc.get("history") else None
    drift = compare_versions(last, now)
    if last != now:                                           # only changes extend the history
        doc["history"].append({"at": utc_now_iso(), "versions": now, "drift_from_previous": drift})
    doc["current"] = now
    atomic_write_json(path, doc)
    return drift
