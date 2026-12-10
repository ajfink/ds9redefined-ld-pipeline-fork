# ADR 0015 — Projects for any LaserDisc: films and user-named series

Date: 2026-12-09 · Status: accepted (owner, 2026-12-09)

## Context
Owner: "I want to make the app usable for anyone who has ripped laserdiscs to take them and turn them into
processed files." Every project so far is `SERIES:SxxExx` with SERIES one of DS9, VOY, TNG (`core/identity.py`).
"Add from folder…" (`workspace/local_source.py`) needs exactly one SxxExx in the capture file or folder names and takes
the series from a `DS9-`/`VOY-`/`TNG-` prefix, silently defaulting to **DS9** without one. A film, a concert or a
series the app has never heard of cannot be added, or is added as a DS9 episode. Analysis:
`FINDING-NON-TREK-LD-ONLY.md` and `PLAN-ANY-LASERDISC.md` (project docs), item A1.

Owner's choice (2026-12-09): keep today's identity shape; films get the series `FILM`, TV discs a series the person
names.

## Decision
1. **Two kinds of project, one identity shape** `SERIES:CODE`:
   - **series episode**: `SERIES:SxxEyy` (episode may have three digits: `S01E104`), SERIES any code of 2–8
     letters/digits starting with a letter;
   - **film** (or any one-off programme): `FILM:<CODE>`, CODE made from the title and year, upper case letters,
     digits and single hyphens, at most 48 characters (`FILM:ALIENS-1986`, slug `film-aliens-1986`).
   Everything that keys on the identity (paths, the queue, the shared tree, hand-offs) is unchanged.
2. **The series registry names series; it no longer gates them.** `EpisodeId.parse` accepts any well-formed series
   code, so a project of a series one machine invented is readable on every other machine (a hand-off, the shared
   status, a queue item) without that machine knowing the series. DS9, VOY and TNG stay registered (titles, DS9's
   legacy paths); `FILM` is registered as the film kind. A bare `SxxExx` still means DS9 (v38 behaviour, CLI).
3. **The name travels with the project**, not with the machine: `sources.identity` in the manifest records the kind
   (`series` / `film`), the series' display name (e.g. "Twin Peaks") and, for a film, its title and year. Delivered
   file names are made from it: `<Series name> - S01E03 - <Title> - LD.mkv` and `<Title> (<Year>) - LD.mkv`. Trek
   names keep their existing table (`Deep Space 9`, `Voyager`, `The Next Generation`).
4. **No silent default.** "Add from folder…" reads an identity from the folder only when the names carry one (a
   series prefix it knows, and exactly one SxxEyy). Otherwise the person is asked: series episode (series name, code,
   season, episode, title) or film (title, year). A suggested series code is made from the name (initials, else its
   first letters); DS9/VOY/TNG/FILM are offered as themselves, never re-used for another name.
5. **The capture inventory checks only what the folder says.** A folder whose names carry an identity must agree
   with the project; a folder whose names carry none is the person's to name (they did, when adding it). A film
   ignores any SxxEyy in its file names.
6. A film has no season or episode number: asking for them is an error, never 0.

## Consequences
- Star Trek projects are unchanged: same ids, paths, names; the catalog and its rules are untouched.
- `XYZ:S01E01` parses now (it was "unsupported series"); a mistyped series on the command line is caught where the
  project is looked up ("no project for XYZ:S01E01") instead of at parsing.
- Later phases (multi-side films, several episodes on one side) build on the film kind and `sources.identity`.
