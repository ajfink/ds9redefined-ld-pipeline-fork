"""The install kit: everything a new computer needs, kept once in the shared folder (or next to an unzipped app).

    <kit>/<platform>/wheels/          every Python package of the app, pinned (``pip download``), + kit.json
    <kit>/<platform>/tools/<name>/    tools copied from a machine where they work (FFmpeg + FFprobe, 7-Zip)
    <kit>/<platform>/installers/      the pinned Decode-Orc installer for that platform, with its SHA-256

``<platform>`` is ``windows-amd64``, ``macos-arm64``, ``linux-x86_64`` …: a kit is built on one computer of each
kind (``FromStunToKill kit`` there) and serves every other computer of that kind. With a kit:

* the launcher builds the Python environment from the wheels with no internet (``pip --no-index``), so every
  machine of a kind runs the same package versions; it falls back to the internet when the kit does not match;
* setup finds the tools in the kit before looking anywhere else, so those machines run the same FFmpeg/x265
  build (the drift the per-episode tool record reports can no longer arise between them);
* setup installs Decode-Orc from the kit's installer (checked against the SHA-256 recorded when it was fetched)
  instead of downloading it.

Where a kit is looked for, first found wins: ``FSTK_KIT``; a ``kit`` folder inside the app folder (a zip made to
be unzipped and run); ``<shared folder>/kit``.

A copied tool is used only after it runs on the new machine (setup's usual version check), so a tool that is not
self-contained on that system is skipped, never trusted.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

KIT_SCHEMA = "fstk-kit-v1"
#: Tools copied into a kit (name → files to take from the tool's own folder besides the program itself).
COPY_TOOLS = ("ffmpeg", "ffprobe", "sevenzip")


def platform_tag(system: str | None = None, machine: str | None = None) -> str:
    system = system or {"Windows": "windows", "Darwin": "macos"}.get(platform.system(), "linux")
    arch = (machine or platform.machine() or "").lower()
    arch = {"x86_64": "amd64" if system == "windows" else "x86_64", "amd64": "amd64" if system == "windows" else
            "x86_64", "aarch64": "arm64", "arm64": "arm64"}.get(arch, arch or "unknown")
    return f"{system}-{arch}"


def kit_roots(*, app_root: Path | None = None, shared_root: Path | None = None,
              env: Mapping[str, str] | None = None) -> list[Path]:
    """Candidate kit folders, in the order they are tried (only existing ones)."""
    env = os.environ if env is None else env
    out = []
    if env.get("FSTK_KIT"):
        out.append(Path(env["FSTK_KIT"]))
    if app_root is not None:
        out.append(Path(app_root) / "kit")
    if shared_root is not None:
        out.append(Path(shared_root) / "kit")
    return [p for p in out if p.is_dir()]


def for_platform(roots: Iterable[Path], tag: str | None = None) -> Path | None:
    tag = tag or platform_tag()
    for root in roots:
        if (Path(root) / tag).is_dir():
            return Path(root) / tag
    return None


def requirements_key(requirements: list[str]) -> str:
    return hashlib.sha256("\n".join(sorted(requirements)).encode()).hexdigest()


def wheels_match(kit: Path, requirements: list[str]) -> bool:
    """The kit's wheelhouse was built for exactly these requirements."""
    try:
        doc = json.loads((kit / "wheels" / "kit.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return doc.get("schema") == KIT_SCHEMA and doc.get("requirements") == requirements_key(requirements)


def tool_dirs(kit: Path | None) -> list[Path]:
    """The kit's tool folders (for setup's search, before everything else)."""
    if kit is None or not (kit / "tools").is_dir():
        return []
    out = []
    for d in sorted(p for p in (kit / "tools").iterdir() if p.is_dir()):
        out += [d, d / "bin"]
    return out


def orc_installer(kit: Path | None) -> tuple[Path, str] | None:
    """(installer file, recorded SHA-256) of the kit's Decode-Orc installer, if it has one."""
    if kit is None:
        return None
    try:
        doc = json.loads((kit / "installers" / "orc.json").read_text(encoding="utf-8"))
        path = kit / "installers" / doc["file"]
    except (OSError, ValueError, KeyError):
        return None
    return (path, str(doc.get("sha256") or "")) if path.is_file() else None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while block := f.read(1 << 20):
            h.update(block)
    return h.hexdigest()


# ------------------------------------------------------------------------ build
def build(kit_root: Path, *, python: str, requirements: list[str], tools: Mapping[str, str],
          say: Callable[[str], None] = print, run: Callable[[list[str]], int] | None = None,
          fetch_orc: Callable[[Path], tuple[str, str] | None] | None = None, tag: str | None = None) -> Path:
    """Build (or refresh) this platform's part of the kit under ``kit_root``. ``tools``: profile name → path of
    a tool that works on this machine. ``fetch_orc(folder)`` downloads the pinned Orc installer into ``folder`` and
    returns (file name, sha256), or None. Returns the platform folder."""
    if run is None:
        from fstk.tools import process

        def run(cmd: list[str]) -> int:
            return subprocess.call(cmd, **process.hidden())
    tag = tag or platform_tag()
    base = Path(kit_root) / tag
    wheels = base / "wheels"
    wheels.mkdir(parents=True, exist_ok=True)
    say(f"Kit for {tag}: {base}")
    say("  Python packages (pip download)…")
    if run([python, "-m", "pip", "download", "--dest", str(wheels), *requirements]) != 0:
        raise RuntimeError("pip download failed; the kit's wheelhouse is incomplete (nothing recorded)")
    (wheels / "kit.json").write_text(json.dumps({
        "schema": KIT_SCHEMA, "platform": tag, "python": platform.python_version(),
        "requirements": requirements_key(requirements), "packages": sorted(requirements)}, indent=2),
        encoding="utf-8")
    for name in COPY_TOOLS:
        src = tools.get(name)
        if not src:
            continue
        copied = copy_tool(name, Path(src), base / "tools" / name)
        if copied:
            say(f"  {name}: {len(copied)} file(s) from {src}")
    if fetch_orc is not None:
        folder = base / "installers"
        folder.mkdir(parents=True, exist_ok=True)
        got = fetch_orc(folder)
        if got:
            file, digest = got
            (folder / "orc.json").write_text(json.dumps({"file": file, "sha256": digest}, indent=2), encoding="utf-8")
            say(f"  Decode-Orc installer: {file}")
    return base


def copy_tool(name: str, src: Path, dest: Path) -> list[Path]:
    """Copy a tool into the kit: a program with the libraries beside it (Windows DLLs), never the whole folder it
    sits in (e.g. a system bin directory)."""
    if not src.exists():
        return []
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    if src.is_dir():
        shutil.copytree(src, dest, dirs_exist_ok=True)
        return [p for p in dest.rglob("*") if p.is_file()]
    out = [Path(shutil.copy2(src, dest / src.name))]
    if sys.platform == "win32" or src.suffix.lower() == ".exe":
        for lib in src.parent.glob("*.dll"):
            out.append(Path(shutil.copy2(lib, dest / lib.name)))
    return out


def localise(tool: Path, kit_tools: Path, local_tools: Path) -> Path:
    """A tool found in the kit is copied to this machine's own tools folder and used from there (a share that is
    offline later must not take the encoder with it). Returns the local program."""
    tool = Path(tool)
    folder = tool.parent
    rel = folder.relative_to(kit_tools) if folder.is_relative_to(kit_tools) else Path(folder.name)
    dest = Path(local_tools) / "kit" / rel
    dest.mkdir(parents=True, exist_ok=True)
    for f in folder.iterdir():
        if f.is_file():
            target = dest / f.name
            if not target.is_file() or target.stat().st_size != f.stat().st_size:
                shutil.copy2(f, target)
    out = dest / tool.name
    if os.name != "nt":
        out.chmod(out.stat().st_mode | 0o111)
    return out

