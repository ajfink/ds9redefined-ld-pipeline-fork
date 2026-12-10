# ADR 0017 — A film on several sides: one project per side, joined by the last side

Date: 2026-12-10 · Status: accepted (owner, 2026-12-10)

## Context
Most collectors' films fill two to four LaserDisc sides. PLAN-ANY-LASERDISC phase 2 (project doc): "order the sides;
choose the cut at each side change from thumbnails; chapters per side". Owner (2026-12-10): if the person skips the
thumbnails, "join the sides end to end and cut only detected black or blank frames at the change". A two-part story
already works this way for Star Trek (ADR 0008): two ordinary projects, each delivered and approved, joined by
stream copy in the second part's delivery (`pair-join`).

## Decision
1. **One project per side.** Naming a folder as a film (Episode › Add captures from a folder…) now asks how many
   sides the film fills and which side the folder is ("side B" in the folder name suggests it). Side *n* is
   `FILM:<CODE>-SIDE-<n>`; `sources.identity` adds `side`, `sides` and `programme` (`FILM:<CODE>`). Its own file is
   "<Title> (<Year>) - Side <n> - LD.mkv". The sides find each other by name (`workspace/sides.py`); there is no
   other link to keep.
2. **The cut at each side change.** Every side but the last gets `programme-end` (new stage): 120 thumbnails, one per
   second of the side's last two minutes; picking one ends the side just before that picture. Every side gets
   `programme-start` as before (its first two minutes); a later side also offers "Cut black at the side change".
   The default for both, "Cut black at the side change" (`auto`), keeps every picture and cuts the black or blank
   run at the change (`video-trim`: `side_change_start` / `side_change_end` on the flat mask; the end reads the
   whole side at thumbnail size).
3. **The join.** The last side's delivery ends with `side-join`: once every side's delivery is approved, the sides
   are put end to end by stream copy as "<Title> (<Year>) - LD.mkv", a chapter "Side <n>" at each. It shares
   `pair-join`'s code (`_Join`): matching streams and parameter sets, frame count, duration, chapters, every picture's
   time, a full decode. Episode › Join the sides runs it alone again.

## Consequences
- The pair join became the two-part case of an N-part join; its messages and files are unchanged.
- Each side is delivered at its own settings; sides delivered with different audio tracks or encodes are refused
  with what differs, as for a pair (nothing is re-encoded).
- Not yet: running the sides in order in the queue (a pair's parts run together), and a picker view that shows a
  film's sides together.
