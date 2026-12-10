# ADR 0018 — Several episodes on one side: one project, split after approval

Date: 2026-12-10 · Status: accepted (owner, 2026-12-10)

## Context
TV LaserDiscs often hold two to four episodes per side. PLAN-ANY-LASERDISC phase 2 (project doc): "split one side into
several deliverables at points the person marks. This is the reverse of A5, using the same thumbnail picker."
Rendering the side once per episode would decode and stack the whole side several times; cutting a finished HEVC
file anywhere but a key frame needs a re-encode.

## Decision
1. **One project for the side.** The naming window's series page asks "Episodes on this side"; the project is named
   for its first episode (`SERIES:SxxEyy`) with `sources.identity.episodes`. The side's own file is
   "<Series> - S02E01-E03 - LD.mkv"; the episodes' files "<Series> - S02E0n - LD.mkv".
2. **`episode-splits`** (after `video-trim`, before the encode): from the whole side read at thumbnail size, the
   black or blank runs; the longest ones spread over the side (or the ones nearest rough times the person gives)
   are suggested as episode starts (the first picture after the run). One thumbnail per second of the two minutes
   around each, and it waits: keep the suggestions, or pick the first picture of each next episode. The chosen
   master frames become output frames through the encode's own chain: `video-trim` now records the arguments of the
   encode script (`script_args`), and the step probes that chain at the frames around each choice (the IVTC
   probe, `probe_indices`), so the cut is the exact frame. Recorded in `video.splits` (new choice field).
3. **The encode** puts a closed key frame at each start (`-force_key_frames` half a frame early, x265
   `forced-idr=1`, x264 `-forced-idr 1`); the key frames are part of the encode's identity.
4. **`episode-split`** (after the side's report, once the side's delivery is approved): the picture is cut by
   stream copy at those key frames (a missing key frame refuses the step); every sound is cut at the exact sample
   and stored losslessly again; a lossy track is made again from the lossless track it came from (never a second
   lossy generation); titles, languages and default flags as the side's. Each file is checked: picture count,
   duration, a full decode. The side's file stays.

## Consequences
- The A/V check is done once, on the side; the episode files are cut from the approved file.
- Owed: episode titles per file (the files carry series and episode code only), and a first run on a real TV disc.
