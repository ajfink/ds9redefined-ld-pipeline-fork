# ADR 0011 — Build identity on every machine, and an install kit

Date: 2026-12-01 · Status: accepted (review of 2026-12-01, items P1, P2, P4)

## Context
`__version__` was fixed at `1.0.0.dev0`, so three machines' debug bundles did not say which code they ran, and a
running app kept old code after a sync until someone restarted it. Each new machine downloaded its Python packages,
FFmpeg and Decode-Orc separately, so machines could end up with different builds (x265 differs between winget and
Homebrew), which the per-episode tool record could only report afterwards.

## Decision
1. **Build identity** (`fstk.build`): the newest `## CPnnn` heading of `docs/DEVLOG.md` and the commit `HEAD` names,
   read from `.git` directly (no git program needed), or a `BUILD.json` stamp in a copy without git. Shown in the
   window title and Help › About; written into the debug bundle and its name; published in `machine.json` and every
   `status.json`. The Machines table shows each machine's version and flags a difference.
2. **Update ready**: the window compares the folder's build with the one it started with. When it changes it says
   which checkpoint arrived and offers "Restart now", or "Restart when idle" while work runs: no new queue item starts
   in this app, and the app restarts as soon as the running work ends (the queue carries on after a restart, ADR
   0009). A setting makes this automatic.
3. **Install kit** (`fstk.install.kit`, `FromStunToKill kit`): per platform, a pinned wheelhouse, the working
   machine's FFmpeg/FFprobe/7-Zip, and the pinned Orc installer. The launcher installs from the wheelhouse when it
   matches the requirement set exactly; setup prefers the kit's tools (copied locally, kept only if they run there)
   and installs Orc from the kit's installer after checking its SHA-256.

## Consequences
* Version differences between machines are visible before they cause a mixed-version hand-off.
* Machines of one kind run identical packages and FFmpeg. The Mac's Homebrew FFmpeg is not relocatable, so the Mac
  may still differ from the Windows machines; the per-episode drift report remains the check there.
