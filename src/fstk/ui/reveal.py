"""Show a file in its folder, the way each system does it.

On Windows, ``QProcess.startDetached("explorer", ["/select,<path>"])`` quotes the *whole* argument when the path has a
space, and Explorer does not understand ``"/select,C:\\a b\\c.mkv"``: it gives up and opens the Documents folder. The
command line has to be ``/select,"C:\\a b\\c.mkv"``, which Qt only passes through as native arguments.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from PySide6.QtCore import QDir, QProcess, QUrl
from PySide6.QtGui import QDesktopServices


def reveal_command(path: Path, platform: str | None = None) -> tuple[str, list[str], str]:
    """``(program, arguments, native command line)``. The native line is used on Windows only (arguments is then empty)."""
    platform = platform or sys.platform
    if platform == "win32":
        native = str(path).replace("/", "\\")
        if path.is_file():
            return "explorer.exe", [], f'/select,"{native}"'
        folder = _existing_folder(path)
        return "explorer.exe", [], f'"{str(folder).replace("/", chr(92))}"'
    if platform == "darwin":
        return ("open", ["-R", str(path)], "") if path.exists() else ("open", [str(_existing_folder(path))], "")
    return "xdg-open", [str(_existing_folder(path))], ""


def _existing_folder(path: Path) -> Path:
    """The folder holding ``path``, or the nearest parent that exists (a drive that went away, a deleted file)."""
    p = path if path.is_dir() else path.parent
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


def started(result) -> bool:
    """``QProcess.startDetached()`` gives a bool on some PySide6 builds and ``(bool, pid)`` on others (Legion
    2026-11-30: unpacking the bool raised TypeError at the end of a run)."""
    return bool(result[0]) if isinstance(result, tuple) else bool(result)


def reveal(path: Path) -> bool:
    """Open the folder holding ``path`` with the file selected where the system can do it. True if something opened."""
    program, args, native = reveal_command(path)
    if sys.platform == "win32":
        proc = QProcess()
        proc.setProgram(program)
        proc.setNativeArguments(native)
        if started(proc.startDetached()):
            return True
    elif QProcess.startDetached(program, args):
        return True
    return QDesktopServices.openUrl(QUrl.fromLocalFile(QDir.toNativeSeparators(str(_existing_folder(path)))))


def open_folder(folder: Path) -> bool:
    """Open a folder (never a file) in the file manager."""
    folder = _existing_folder(folder / "x") if not folder.is_dir() else folder
    if sys.platform == "win32" and hasattr(os, "startfile"):
        try:
            os.startfile(str(folder))
            return True
        except OSError:
            pass
    return QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))
