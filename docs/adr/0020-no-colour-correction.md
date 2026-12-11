# ADR 0020 — No colour, brightness or saturation correction of the LD picture

Date: 2026-12-11 · Status: accepted (owner, 2026-12-11)

## Context

The owner asked whether the LD picture should be graded to match the DVDs, including a borrowed grade for episodes
without a DVD and a "correct to standard video ranges" option. A measurement-only study was run. Its write-ups are in
the claude.ai project: `FINDING-LD-DVD-GRADE.md`, `FINDING-LD-HUE-LITERATURE.md` and `FINDING-LD-VIRS-PHASE.md`. The
scripts and data are outside the code tree, in `W:\FSTK Shared\grade-study\`.

What was compared:
- 35 DS9 season 1–2 episodes, using older LD outputs (v38 and earlier);
- the Orc stack masters of S03E06 and S03E08, and S03E08's delivered LD.

Each was matched frame by frame to its DVD (DVD field-matched and decimated, picture registered) and compared by
held-out CIEDE2000 on flat areas.

Findings that bear on the pipeline:

1. **fstk's NTSC decode already matches the DVD's hue.** That decode is Orc ntsc3d with `ntsc_phase_comp: true` in
   `templates/stack_template.orcprj`. The hue sits −0.9° (S03E06) and −4.3° (S03E08) from the DVD.
   - The older outputs sat about −7° away, steadily. That came from the older workflows, not from the discs.
2. **The discs' line 19 VIRS colour reference is not a hue correction.**
   - The reference is recorded 11–16° from the burst: S03E06 +14.2° to +16.0° on five captures from different
     players; S03E09 +15.3°; S01E20 +11.2°.
   - Turning fstk's decode by that amount made the match to the DVD worse (S03E06: 1.18 → 1.52).
3. **Brightness: fstk's LD and the DVD agree in the midtones.**
   - LD 128 maps to DVD about 128.
   - The DVD is about 1–2.5 levels darker in the blacks and about 5 levels brighter near white.
   - Several episodes go below 16 on both the LD and the DVD.
   - A range rule driven by the episode's own extremes made 18 of 35 episodes worse.
4. **The DVD is about 20% more saturated than fstk's LD** (median pixel ratio 1.18–1.21). That is a property of the
   DVD transfer, not an error in the LD.

## Decision

1. **No colour, brightness or saturation correction is applied** to the LD picture, with or without a DVD. There is
   no DVD-grade matching, no borrowed season grade and no "standard video ranges" option (owner: "ditch all the
   conversations and plans around color corrections and adjusting brightness or saturation").
2. **The NTSC decoder settings stay as they are:** Orc ntsc3d with burst phase compensation on. Changing them needs
   a measured reason against a DVD, using a fresh fstk decode, never an older output.
3. **The VIRS colour reference is not used to turn the hue.** It may be measured for diagnostics only.
4. **Levels compared with the DVD are information, not defects.** This covers video-quality's "Levels vs DVD" row
   and any future range check. A difference in white point, black level or saturation against the DVD does not by
   itself mean the LD is wrong. Content below 16 that the DVD also has must not be lifted.

## Consequences

- Nothing changes in the code. This record exists so the work is not repeated and the decoder settings are not
  "fixed" by mistake.
- Comparisons between pipeline versions must use fresh fstk decodes. The older LD outputs on `V:\DS9 LD to Upscale`
  differ in hue and vary more in brightness from episode to episode.
- Re-running S01E20 through the current pipeline (proposed, not decided) would confirm finding 1 on a season 1
  disc: its older output showed the largest hue difference (about −10°).
