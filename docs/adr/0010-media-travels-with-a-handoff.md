# ADR 0010 — Media travels with a hand-off

Date: 2026-12-01 · Status: accepted (owner asked for it in the review of 2026-12-01, item M1)

## Context
ADR 0002 moves only the small state between machines. Adoption reported media as present, missing or different
and copied nothing, so handing an episode over after intake meant downloading 300–600 GiB of captures again (or
copying by hand). That blocked the other multi-machine ideas (splitting work, roles per machine).

## Decision
1. The hand-off inventory lists every manifest artifact **and every capture file** (`capture:<label>:<kind>`), with
   size, head/tail SHA-256 and, when the file is on a declared shared volume, its `{volume:<name>}` path.
2. The receiver brings a missing file in one of two ways, always checking size and hash against the inventory, never
   overwriting a file in place, and removing a copy that does not verify:
   * **directly** from the shared volume, expanded with its own `profile.volumes`;
   * **through the shared folder**: when the person ticks it in the hand-off window, the sender copies the files into
     `<shared>/transfer/<episode>-<handoff time>/` in the background and writes `complete.json` last. Files on a
     volume the receiver declares (its `machine.json` lists its volume names) are not copied there.
3. The receiver removes the transfer folder once every file it carried is in place. This is the one place a machine
   deletes something outside its own device folder; the folder belongs to the hand-off, not to a device.
4. Captures brought into the receiver's download folder are recorded as the episode's capture folder
   (`sources.downloads_override`), so intake and stacking read them there.
5. The outcome is written to `media.json` beside the adoption record; "Episode › Bring the media over" retries.

## Consequences
* A hand-off after intake no longer costs a re-download; a hand-off after the render no longer costs a re-render.
* The share needs room for the media while a transfer is in flight; the sender checks the free space first.
* Not measured yet: copy speed over the owner's network; Windows ↔ macOS file names in the transfer folder.

## Amended by ADR 0013 (2026-12-01)
Once the episode is stacked, its captures are listed as not needed and do not travel; the stack master and the
lossless intermediate are checked on every byte, not by head/tail hash.
A file recorded by the sender's own path (the DVD) travels too and is placed in the receiver's working folder for
the episode (`brought/`), which the episode then points at (CP104).
