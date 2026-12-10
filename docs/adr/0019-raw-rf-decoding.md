# ADR 0019 — Raw RF captures decoded inside fstk

Date: 2026-12-10 · Status: accepted (owner, 2026-12-10)

## Context
Most collectors capture with a Domesday Duplicator and keep raw RF (`.ldf`, FLAC-packed, or `.lds`); every capture
on ld-decode's reference page is raw RF. Owner decisions (2026-12-09/10): decode raw RF inside fstk; "Use the
existing setup wizard method, but make sure we automatically download/install it when necessary"; after a good
decode, "Offer to delete them" (the RF files), never automatically.

## Decision
1. **ld-decode** comes from PyPI's `vhs-decode` package (its `ld-decode` command), pinned (`fstk.install.lddecode`,
   0.3.8.1), installed into its own virtual environment in fstk's per-machine tools folder. The profile's
   `tools.lddecode` wins when set. Setup finds it like any tool and offers to install it when interactive (never
   under `--yes`: it is large and most owners have decoded captures); a raw RF intake installs it by itself the
   first time it is needed.
2. **A folder of raw RF captures** (no `.tbc`) is added with Episode › Add captures from a folder…; it is always
   named by the person. The project records `sources.rf_folder` and decodes into `work/decoded`, which is its
   capture folder from then on (`downloads_override`). Its intake starts with `rf-decode`, then goes on exactly as
   for decoded captures.
3. **`rf-decode`**: ld-decode is told NTSC or PAL: the person's answer (`mode.rf_system`, Episode › Video system…
   or the banner), or the file names when they say (`…_PAL_…`); otherwise the step stops and asks. Each capture is
   decoded once (a marker records the RF file's name, size and time; a stopped decode starts that capture again).
   Checked: the TBC (at least one frame), its JSON, and that the JSON says the system asked for. Space is
   estimated from the RF files' size.
4. **The RF files** are deleted only from the app, after every capture is decoded and the person confirms the list
   and the size (Episode › Delete the RF captures…, or the banner's offer, which "Keep them" silences).
5. **No digital sound.** A disc that is not Star Trek whose captures carry no EFM passes `efm-decode` and
   `efm-select` saying so; `sound-tracks` then takes the analogue sound. Star Trek is unchanged.

## Consequences
- Not done: ld-dropout-correct (Orc's stack handles dropouts; a single capture is rendered as decoded), AC-3 RF
  (next), and an ld-decode build check on Windows and macOS (the wheels exist for both; first run owed).
- ld-decode's `.efm` from a disc without digital sound may be noise; the EFM decode then fails for that disc and
  the person sees why (owed: a real analogue-only RF disc).

## Addendum (CP184): Dolby Digital (AC-3) RF
- Off by default; Episode › Dolby Digital (AC-3) on this disc (`mode.rf_ac3`), NTSC only (ld-decode decodes AC-3 RF
  from NTSC only; PAL refuses it). ld-decode pipes the AC-3 carrier through SoX, ld-ac3-demodulate and ld-ac3-decode:
  new optional tools (`sox`, `ldac3demodulate`, `ldac3decode`), found by setup like the others and never installed
  unasked; SoX has package-manager commands, the two AC-3 tools come from ld-decode's own builds (setup says where).
  They are put first on PATH for that decode. Turning AC-3 on after a decode makes the next intake decode again.
- `ac3-sound` (delivery, after the LD sound): the decoded AC-3 placed with the LD sound's AudioSkip at 48 kHz, cut
  or padded to the picture's exact length, stored as 5.1 FLAC, delivered as the "51" track titled
  "LD Dolby Digital 5.1 (AC-3 from RF)". A 2.0 AC-3 adds nothing (said in the notes).
- Owed on a real disc: the AC-3 chain's delay against the picture (assumed none).
