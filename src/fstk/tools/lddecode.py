"""ld-decode adapter: one raw RF capture → ``<base>.tbc``, ``.tbc.json``, ``.pcm`` (analogue sound) and ``.efm``
(digital sound, EFM) (ADR 0019).

The program is the profile's ``tools.lddecode`` when set, else fstk's own pinned install
(``fstk.install.lddecode``), installed on first use. Exit status is not proof: the stage checks the files.
"""
from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path

from fstk.core.errors import ToolError
from fstk.tools import process

PROGRESS = re.compile(r"Frame (\d+)/(\d+)")


class LdDecode:
    def __init__(self, exe: str | Path, *, log_dir: Path | None = None):
        self.exe = str(exe)
        self.log_dir = log_dir

    @classmethod
    def from_profile(cls, profile, *, log_dir: Path | None = None, say: Callable[[str], None] = lambda _t: None
                     ) -> LdDecode:
        """The configured ld-decode, else fstk's own (installed now if missing: owner 2026-12-10)."""
        configured = (profile.tools or {}).get("lddecode")
        if configured and Path(configured).is_file():
            return cls(configured, log_dir=log_dir)
        from fstk.config.profile import current_os
        from fstk.install import lddecode as inst

        system = current_os()
        tools = inst.default_tools_dir(system)
        exe = inst.executable(inst.venv_dir(tools), system)
        if not exe.is_file():
            say(f"installing ld-decode {inst.VERSION} (first raw RF capture on this machine)")

            def run(cmd: list[str]) -> int:
                return process.run(cmd, log_path=log_dir / "ld-decode-install.log" if log_dir else None).returncode or 0

            try:
                exe = inst.install(tools, system, run, say=say)
            except RuntimeError as exc:
                raise ToolError(str(exc)) from None
        return cls(exe, log_dir=log_dir)

    def decode(self, rf: Path, out_base: Path, *, system: str, threads: int | None = None, cancel=None,
               on_progress: Callable[[int, int], None] | None = None, ac3_tools: list[Path] | None = None
               ) -> process.ProcessResult:
        """``ac3_tools``: SoX, ld-ac3-demodulate and ld-ac3-decode, put first on PATH for ``--AC3`` (NTSC only)."""
        flag = "--PAL" if system == "PAL" else "--NTSC"
        env = None
        extra = []
        if ac3_tools:
            if system == "PAL":
                raise ToolError("ld-decode decodes AC-3 RF from NTSC discs only")
            dirs = list(dict.fromkeys(str(Path(t).parent) for t in ac3_tools))
            env = {**os.environ, "PATH": os.pathsep.join([*dirs, os.environ.get("PATH", "")])}
            extra = ["--AC3"]
        threads = threads or max(1, min(8, (os.cpu_count() or 2) - 1))

        def line(_stream: str, text: str) -> None:
            m = PROGRESS.search(text)
            if m and on_progress:
                on_progress(int(m.group(1)), int(m.group(2)))

        log = self.log_dir / f"ld-decode-{rf.stem}.log" if self.log_dir else None
        return process.run([self.exe, flag, *extra, "-t", str(threads), str(rf), str(out_base)], log_path=log,
                           on_line=line, cancel=cancel, env=env)
