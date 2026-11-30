# ADR 0008 — A two-part story (Emissary) is a linked pair of ordinary projects

Date: 2026-11-30 · Status: accepted (owner: "Let's go with option B. In the episode picker, have a checkbox for
'Special extended episode' that enables functionality to select two episodes that are next to each other in the list.
The DVD episode for this 1-2 combo is already both episodes combined")

## Context
DS9 S01E01 and S01E02 (Emissary, Part I and Part II) are two Archive items with their own captures, about 486 and
421 GB. The DVD carries the story as one feature. v38 had a dedicated two-part workflow that was never ported, so the
catalog marked both parts not startable. Options weighed (claude/PROPOSAL-SCHEDULING-AND-EMISSARY.md): (A) two plain
projects, (B) a linked pair, (C) a linked pair joined into one delivered file.

## Decision
1. **Picker:** a "Special extended episode" checkbox switches the catalog tree to multi-selection; "Create linked
   pair" is enabled for exactly two consecutive episodes of one season (`episodes.adjacent_pair`). A part that is
   startable only as a pair is marked `CatalogEntry.pair_only` (`PAIR_ONLY_REASON`); its details carry `PAIR_NOTE`.
2. **Two projects, one link:** `episodes.create_pair` creates each part as an ordinary project and records
   `sources.pair = {"parts": [first, second], "part": 1|2, "title": ...}` and `mode.format = two_part` on both.
   Each part keeps its own captures, steps, reviews and delivered file.
3. **One DVD choice:** recording the DVD for one part records it for the other when that part has none yet.
4. **Run in order:** the queue item of one part brings the other with it (`QueueStore.pair_resolver`); both carry
   a `group` and run one after the other, Part I first. A part whose partner was removed runs on its own.
5. **Part II starts where Part I ends on the DVD:** when both parts use the same DVD file, Part II's `dvd-alignment`
   requires Part I's accepted alignment and searches `dvd[end of Part I's last act:]` (`alignment.measure(...,
   dvd_start=)`), reporting every offset in whole-DVD frames, so the downstream stages (trim, LD audio clock, retime,
   QC) need no change. Its search reaches 300 s back (`PART_TWO_MIN_OFFSET`) for Part II's own recap and title card.

## Consequences
* Two delivered files, "Part I" and "Part II". A single joined file (option C) would be a later stage on top.
* Part II's LD-only front (recap, its own main title) is trimmed like any episode's LD-only front matter, because
  the DVD continues straight on from Part I.
* Tested on synthetic descriptors only: Part II lines up from where Part I ends, and Part I's alignment is
  unaffected by the DVD going on with Part II (both auto-accept). Not yet checked: Part I's LD audio clock and
  retime also see that extra DVD material after the LD ends. The first real Part I run will show whether its DVD
  range needs narrowing for those steps.
