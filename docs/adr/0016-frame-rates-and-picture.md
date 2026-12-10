# ADR 0016 — Frame rates from the project: PAL, and how the picture is delivered

Date: 2026-12-10 · Status: accepted (owner, 2026-12-10)

## Context
Every stage assumed NTSC film: a 30000/1001 stack master, inverse-telecined to 24000/1001. The constant appeared in
about thirty places (descriptors, trim, the audio budget, the encode and QC checks, stream titles). Phase 2 of
`PLAN-ANY-LASERDISC.md` (project doc) adds PAL discs and programmes shot on video. Owner decisions (2026-12-10):
- PAL film keeps its original rate and speed ("Keep the original framerates"): 25p, nothing slowed to 23.976;
- video-native output defaults to every field a frame (59.94p), with interlaced (29.97i) as the option;
- the order is: rates from the project, PAL, video-native, multi-side join, several episodes per side,
  letterbox crop and chapters, then raw RF decoding and AC-3 (Phase 3).

## Decision
1. Two manifest fields decide every rate (`fstk.media.rates`):
   - `video.system` (measurement): `NTSC`, `PAL` or `PAL-M`, read by `capture-inventory` from ld-decode's JSON
     (`videoParameters.system`, or the older `isSourcePal`), from either end of the file without parsing it whole.
     Captures that disagree are refused. A JSON that says nothing leaves it unset.
   - `mode.picture` (choice): `film` (unset), `video`, `interlaced`.

   | picture | NTSC (master 30000/1001) | PAL (master 25) | chain (`cadence_map.picture_chain`) |
   |---|---|---|---|
   | film | 24000/1001p | 25p | `ivtc` (TFM + TDecimate) / `match` (TFM, PP=6, nothing decimated) |
   | video | 60000/1001p | 50p | `bob` (QTGMC, the same call as the IVTC repairs) |
   | interlaced | 30000/1001i | 25i | `interlaced` (the fields as on the disc, flagged top field first) |

2. **Both fields unset give exactly the NTSC film numbers.** Every Star Trek manifest, in progress or finished, has
   neither, and its scripts, sample budgets, titles and checks are byte-for-byte what they were (tests compare them).
3. Only the IVTC chain takes repair ranges and video-origin stretches. The other chains map output frames to master
   frames by arithmetic (``(TRIM_START + i) // PER_MASTER``), so the probe needs no frame tags.
4. PAL: Orc's project says `video_format: PAL` with the Transform 3D chroma decoder (`transform3d`, NTSC phase
   compensation off); `cadence-evidence` records that there is no 3:2 pulldown (empty repair map, no TFM run; the TFM
   measurements stay unset because they were not made); colour is signalled BT.470BG; QC reads the delivered raster
   from the PAL stack master (Orc's NTSC raster, 768×484, is kept for NTSC).
5. The DVD route (alignment, DVD-referenced audio, retime, DVD frame borrowing) stays NTSC film only: `video-trim`
   refuses it for anything else, with "choose no DVD".
6. An interlaced output is encoded as whole frames and flagged top field first (`-field_order tt`); HEVC's field
   coding is not used because players handle it poorly.

7. **Who decides the picture** (CP179): a project that is not Star Trek and has no DVD gets a `picture` step after
   `cadence-evidence`. NTSC inside the Star Trek ranges: film, recorded without asking. Otherwise it asks, recommending
   every field a frame when the steady film pattern covers less than half the programme, else film. PAL: film,
   recorded without asking (nothing measures it); Episode › Picture… changes it. Such a project is not held for the
   cadence review (the picture step asks instead); Star Trek is. The choice file is a `video-trim` input.

## Consequences
- New code must take rates from `project_rates(manifest)`, not from a constant. The constants that remain are on the
  DVD route or in v38-era evidence readers.
- Owed on real material: Orc's PAL decoder name and raster, the field order ld-decode gives PAL captures (top field
  first is assumed, as for NTSC), TFM's field matching on a real PAL film disc.

## Addendum (CP182): letterbox crop and the disc's chapters
- **Letterbox crop** is an option, off by default (owner: "the full frame" is the safe default). Episode › Crop the
  letterbox bars records `mode.letterbox_crop` and a choice file `video-quality` reads. On, `geometry.letterbox` cuts
  rows black on every sampled frame when each bar is 4–30 % of the height (rounded down: no picture row is lost) and
  the ratio snaps to the nearest film ratio within 3 % (16:9, 1.85, 2.00, 2.20, 2.35, 2.40), with the SAR made to
  show it. Never with a DVD (its own geometry rules).
- **Chapters** come from the disc's own chapter numbers (`disc-chapters`, not Star Trek): read from the reference
  capture's VBI, placed on the master through its frame map (time-code PADs out; refused unless the map has one entry
  per master frame) and on the delivered picture through the encode's chain (`frame_probe`, shared with
  `episode-splits`); `remux` writes them. The chapter in effect at the first delivered frame starts at 0. A joined
  film keeps one chapter per side; the split episodes carry none.
- PAL colour tags are checked as BT.470BG in the episode report.
