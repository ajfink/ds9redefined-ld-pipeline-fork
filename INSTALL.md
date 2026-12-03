# Installing and starting FromStunToKill

The app folder is **unzipped once** (or sits on a shared folder that several computers use). On each computer you
start the launcher for that system; it checks what is there, asks before installing anything, and starts the app.
The folder itself is never written to, so one copy can serve Windows, Mac and Linux at once.

| System | Start this (double-click, or run from a terminal) |
|---|---|
| Windows 10/11 | `FromStunToKill.cmd` |
| Apple Silicon Mac (macOS 15 or newer) | `FromStunToKill.command` |
| Linux | `./FromStunToKill.sh` |

**With the app's icon.** On Windows, run once per machine (and again after the app folder moves):
`powershell -NoProfile -ExecutionPolicy Bypass -File W:\FromStunToKill\tools\windows\make-shortcut.ps1`. It puts a
FromStunToKill shortcut with the icon on the Desktop and in the Start menu; pin that one (unpin any old FromStunToKill
or Python button first), and the pinned button and the running app are one taskbar button with the icon. On the Mac,
double-click `FromStunToKill.app` in the app folder (drag it to the Dock to keep it there); the first time, right-click
→ Open. Both start the app as the launchers above do.

On every start in a terminal window the launcher also checks that the tools the profile names still exist (for example a
folder you cleaned up) and, if one is gone, offers to run setup to find or install it again before the app opens.

Extra words after the launcher name: `setup` (run the setup wizard again), `check` (read-only readiness report),
`cli ...` (an `fstk` command line), `env` (where this computer keeps its files), `reset-env` (delete this
computer's Python environment; it is rebuilt on the next start).

## What happens on a new computer

1. **Python.** The launcher looks for Python 3.12–3.15. If there is none it offers to download a private copy
   (python-build-standalone, sha256-verified, ~40 MB) into this computer's own folder. No administrator rights.
2. **Environment.** It creates a per-computer Python environment (one time, a few minutes) with the window toolkit,
   VapourSynth and the plugin set. Versions are pinned in `vendor/vapoursynth-plugins/LOCK.json`; on an Apple
   Silicon Mac the verified wheels in `vendor/` are installed first.
3. **Setup wizard** (only when the computer has no profile yet, or on `setup`). It finds FFmpeg, FFprobe, VapourSynth,
   Decode-Orc, RIFE, 7-Zip and curl; offers to install FFmpeg and 7-Zip through the system package manager
   (winget / Homebrew / apt / pacman) and shows the exact command first; asks for the data and media folders
   (checking free space), and optionally the downloads, DVD and shared folders. It then runs the readiness check
   and lists anything still failing.
4. **The app starts.**

Where things live on each computer (never inside the app folder):

| | Windows | macOS | Linux |
|---|---|---|---|
| Environment and private Python | `%LOCALAPPDATA%\fstk` | `~/Library/Application Support/FromStunToKill` | `~/.local/share/fstk` |
| Machine profile | `%APPDATA%\FromStunToKill\machine.json` | `~/Library/Application Support/FromStunToKill/machine.json` | `~/.config/FromStunToKill/machine.json` |

### What setup can install, and what it cannot

| Tool | Windows | macOS | Linux |
|---|---|---|---|
| FFmpeg + FFprobe (needs libx265) | `winget install Gyan.FFmpeg` | `brew install ffmpeg` | apt / pacman (Fedora: RPM Fusion, instructions only) |
| 7-Zip (unpacks the .7z EFM archives) | `winget install 7zip.7zip` | `brew install sevenzip` (the program is `7zz`) | p7zip |
| VapourSynth + plugins | in fstk's own environment (pinned wheels) | same | same |
| Decode-Orc 2.11.1 | downloaded from its GitHub release: MSI (+ Visual C++ runtime if missing) | DMG → `~/Applications/orc-gui.app` | Flatpak for this user + `orc-cli` wrapper |
| RIFE engine (rife-ncnn-vulkan) | downloaded from nihui's GitHub release (zip) into fstk's tools folder | same | same (Vulkan driver needed) |
| RIFE model `rife-v4.26` | downloaded (ncnn files, pinned + verified) next to the engine | same | same |

Setup offers each install and shows the exact command first; nothing is installed without a yes. It looks for
programs on PATH **and** in the places a double-clicked launcher cannot see — on macOS `/opt/homebrew/bin`,
`/usr/local/bin`, `/opt/local/bin`, `~/.local/bin` — because a process started from Finder or the Dock inherits
the system PATH, not your shell's. Homebrew is found the same way, so the install offer appears even when `brew`
is not on the launcher's PATH. If a tool is still missing, run `FromStunToKill.command setup` again after
installing it by hand; `check` re-reports without changing anything.

If you keep tools in the shared folder (Settings → Folders → shared folder), setup also looks in
`<shared folder>/tools`, so one copy of the RIFE engine and model can serve every machine. A file there is used
even without the executable bit, which a Windows share often drops.

## What is never installed for you

* **The RIFE model** is `rife-v4.26` on every platform (it changes the repaired frames, so all machines must match).
  The engine zip only carries models up to 4.6, so setup downloads 4.26 separately: the ncnn files from
  TNTwise's `rife-ncnn-vulkan` at one fixed commit, each checked against a recorded size and SHA-256, into the folder
  next to the engine. It is a converted Practical-RIFE 4.26; if your other machines use a different conversion, copy
  that folder over it so every machine matches. A `rife-v4.26` folder already next to the engine or in the shared
  `tools` folder is used instead of downloading. A profile that still names another model is moved to the standard one
  (and the start-time check reports it).
* **Decode-Orc** is installed for you, but only the *pinned* release (2.11.1 on the owner's machines), because its
  version changes the pixels and the audio. Setup asks first, reads GitHub's release list, downloads the file
  for your system, checks its size and SHA-256, and installs it: Windows runs the (unsigned) MSI, so Windows asks
  for permission once, after installing the Visual C++ runtime if the PC lacks it; macOS (Apple silicon) copies
  `orc-gui.app` to `~/Applications` and clears the quarantine mark (the app is only ad-hoc signed); Linux installs the
  Flatpak `io.github.decode_orc.decode-orc` for your user (Flatpak itself must be installed) and writes the `orc-cli`
  wrapper. If 2.11.1 is not on GitHub's list setup names the newest one and asks before installing it; if the
  network or the installer fails it prints the manual steps and carries on.
* Fedora/RHEL: FFmpeg with x265 needs RPM Fusion, so the wizard gives instructions instead of installing.
* **RIFE on macOS and Linux.** Only needed to repair single-frame PAD blanks. Unpack the release to
  `~/tools/rife-ncnn-vulkan` (the macOS build runs on Metal through MoltenVK; Linux needs a Vulkan driver) and put
  **the same model folder the other machines use** beside it — `rife-v4.26` on the owner's Windows machines — or in
  the shared folder's `tools` directory. A different model repairs frames differently, which is why setup never
  picks one for you.

## Using one folder from several computers

Put the app folder (e.g. `W:\FromStunToKill`) where every computer can read it. Each computer keeps its own
environment and profile (table above), so nothing collides. Work folders for an episode can also be shared:
see `docs/adr/0002-*` and Settings → Folders (shared folder and volumes). A second computer must see captures and
the work folders at paths its own profile knows; the wizard asks.

Notes:

* macOS needs **15 or newer**: the plugin wheels (BestSource, TIVTC, MVTools, znedi3) are tagged `macosx_15_0`.
* If Finder will not open `FromStunToKill.command` (a share can drop the executable flag), run
  `sh FromStunToKill.command` in Terminal. The first time macOS may ask you to right-click → Open.
* Linux needs the Qt runtime libraries; if the window cannot start the launcher prints the missing package
  (Debian/Ubuntu: `sudo apt install libxcb-cursor0 libegl1 libgl1 libxkbcommon-x11-0 libdbus-1-3 libxcb-icccm4 libxcb-keysyms1 libxcb-shape0`)
  and `python3-venv` if the `venv` module is split out.
* Windows may show a SmartScreen prompt for a launcher run from a network location: choose "Run anyway".
* Retire `tools\windows\setup-fstk.ps1` / `tools\windows\FromStunToKill.cmd` (the old Windows-only scripts): this
  launcher does the same and more.

## Install kit: setting up more computers without the internet

On one computer of each kind (one Windows PC, the Mac) that already works, run `FromStunToKill.cmd kit`
(`FromStunToKill.command kit` on the Mac). It writes that platform's part of the kit into
`<shared folder>/kit/<platform>/` (or `--into PATH`):

* `wheels/` — every Python package of the app at the pinned versions, with `kit.json` naming the exact requirement set;
* `tools/` — this computer's FFmpeg, FFprobe and 7-Zip (with the DLLs beside them on Windows);
* `installers/` — the pinned Decode-Orc installer, with its SHA-256.

Another computer of the same kind then:

* builds its Python environment from the kit with no download (`pip --no-index`), as long as the kit was built
  for exactly this version of the app's requirements (otherwise it uses the internet, as before);
* has setup take FFmpeg/FFprobe/7-Zip from the kit first, copied into its own tools folder and used only if they run
  there, so machines of one kind encode with the same FFmpeg/x265 build;
* installs Decode-Orc from the kit's installer (checked against the recorded SHA-256) instead of downloading it.

The kit is looked for in `FSTK_KIT`, then a `kit` folder inside the app folder (a zip of the app with its kit can be
unzipped and run offline), then `<shared folder>/kit`. The private Python itself (about 40 MB, when the computer has
none) is still downloaded by the launcher. A Homebrew FFmpeg on the Mac is not self-contained, so on the Mac the
kit's copy is skipped when it does not run and setup falls back to Homebrew as before.

## Every start checks the tools

`FromStunToKill.command` / `.cmd` / `.sh` look at this computer's profile on every start. A tool whose file has
disappeared, a required tool that was never found, or an optional one (RIFE, 7-Zip) that was never set up is listed,
and — in a terminal only — setup is offered right there. Answer `n` to start the app anyway.
