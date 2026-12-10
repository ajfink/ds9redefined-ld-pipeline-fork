"""ld-decode, fetched and installed by fstk when a raw RF capture needs it (owner 2026-12-10: "Use the existing
setup wizard method, but make sure we automatically download/install it when necessary").

ld-decode's Python decoder is published on PyPI inside the ``vhs-decode`` package (its ``ld-decode`` command). It is
installed, pinned, into a virtual environment of its own in fstk's per-machine tools folder
(``<tools>/ld-decode-venv``), never into fstk's environment (its numba/scipy pins are its own) and never system-wide.
The version is pinned because the decoder's version changes the pictures, as Orc's does.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

PACKAGE = "vhs-decode"
VERSION = "0.3.8.1"          # PyPI, 2025-12-14; ld-decode's command is lddecode.main:main
VENV = "ld-decode-venv"


def venv_dir(tools: Path) -> Path:
    return tools / VENV


def executable(venv: Path, system: str) -> Path:
    return venv / ("Scripts/ld-decode.exe" if system == "windows" else "bin/ld-decode")


def install_commands(venv: Path, system: str, python: str | None = None) -> list[list[str]]:
    """The commands that make the environment and install the pinned decoder into it."""
    py = python or sys.executable
    pip = str(venv / ("Scripts/python.exe" if system == "windows" else "bin/python"))
    return [[py, "-m", "venv", str(venv)],
            [pip, "-m", "pip", "install", "--disable-pip-version-check", "--upgrade", "pip"],
            [pip, "-m", "pip", "install", "--disable-pip-version-check", f"{PACKAGE}=={VERSION}"]]


def install(tools: Path, system: str, run: Callable[[list[str]], int], *, python: str | None = None,
            say: Callable[[str], None] = lambda _t: None) -> Path:
    """Install the pinned ld-decode into ``tools``; returns its ``ld-decode`` program. Raises ``RuntimeError`` with
    what failed."""
    venv = venv_dir(tools)
    exe = executable(venv, system)
    if exe.is_file() and run([str(exe), "--help"]) == 0:
        return exe
    tools.mkdir(parents=True, exist_ok=True)
    for cmd in install_commands(venv, system, python):
        say("  " + " ".join(cmd))
        rc = run(cmd)
        if rc != 0:
            raise RuntimeError(f"installing ld-decode failed: `{' '.join(cmd)}` exited with {rc}")
    if not exe.is_file() or run([str(exe), "--help"]) != 0:
        raise RuntimeError(f"ld-decode was installed but {exe} does not run")
    return exe


def default_tools_dir(system: str | None = None, env: Mapping[str, str] | None = None,
                      home: Path | None = None) -> Path:
    from fstk.config.profile import current_os
    from fstk.install.discover import tools_dir

    return tools_dir(system or current_os(), os.environ if env is None else env, home or Path.home())
