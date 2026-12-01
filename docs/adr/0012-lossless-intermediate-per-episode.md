# ADR 0012 — Lossless intermediate, chosen per episode at intake

Date: 2026-12-01 · Status: accepted (owner, 2026-12-01: "an on/off global setting, but the state it's at on intake
holds if the setting is changed before another intake starts"; open decision 1 of 2026-11-24)

## Context
Video quality reads the whole chain (stack master → IVTC → frame fixes → QTGMC repairs), and the encode ran the
same chain again: about half the video time is spent twice (S01E20: 1,497 QTGMC repair spots).

## Decision
1. An app setting, Settings › General › "Lossless intermediate" (off by default).
2. When an episode's intake starts (a new intake plan, not a resumed one), the setting as it is then is recorded as
   `mode.lossless_intermediate`. Changing the setting later does not touch episodes already started; their next
   intake takes the setting again. Episodes from before this have no value and run as before (off).
3. With it on, video quality writes the chain's y4m stream to an intra-only FFV1 file **as it scans** (no second
   chain run), one segment per run when an interrupted scan continues (U6 checkpoints), trimmed and joined by stream
   copy and frame-counted. The finishing script is built on a small source script that reads that file
   (`core.bs.VideoSource`) and records the chain's SHA-256; the encode refuses it when the chain has changed since.
4. Anything not proven (a segment short of frames, a failed join) falls back to the chain for that run, with the
   reason in the step's notes: the pictures are the same, only slower.

## Consequences
* About 30 GB more per episode in the working folder while it exists (planned as the step's space need).
* The encode's own sampled check against its source (Q5) reads the intermediate, which is cheap.
* Not measured yet: BestSource's indexing time for the FFV1 file on the owner's machines, and the time saved.
