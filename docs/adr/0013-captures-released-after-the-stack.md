# ADR 0013 — Captures released after the stack; every-byte check for the lossless sources

Date: 2026-12-01 · Status: accepted (owner, 2026-12-01)

## Context
Most of the owner's machines hold one LaserDisc episode per drive (300–600 GiB of captures). The captures stayed
until the person removed the episode, so a machine could not start the next download while the current episode was
in video and encode, and a hand-off after the stack still listed (and could send) every capture. The final encode
must come from a lossless source, yet files moving between machines were checked by size and a hash of their first
and last 4 MiB only.

## Decision
1. **When the captures are needed.** Only intake (`archive-download`, `capture-inventory`, `stack-reference`,
   `efm-decode`) and `stack-render` read the capture folder. Once the stack master is rendered (artifact set, file on
   this disk, `stack.frames` set) and, for an episode with EFM, `audio.capture` is chosen, nothing left reads them
   (`workspace.capture_release.captures_needed`). The prompt, the menu and the hand-off use this one rule.
2. **Deleting them is the person's one-click choice.** When `stack-render` passes, the banner offers **Delete** /
   **Don't delete yet**; "Don't delete yet" is remembered for the episode, and Episode › Delete the captures… does it
   later. Offered only for captures from the Archive (they can be downloaded again), never while a capture-reading
   step runs or an intake of the episode waits in the queue. Only the inventoried files (and their `.partial`) are
   deleted; the deletion is recorded in the manifest as `sources.captures_released`.
3. **A stacked hand-off carries no captures.** The inventory lists them as `needed: false` (size only, no hash); the
   sender does not stage them, the receiver reports them as "not needed", and the hand-off window's size leaves them
   out.
4. **The encode's sources are checked on every byte.** `stack_master` and `lossless_intermediate` carry
   `verify: every-byte`: the sender hashes each as it reads it into the shared folder (`complete.json` →
   `sha256_full`), the receiver hashes what it reads and then its own copy, and all must agree, else the copy is
   removed. From a shared disk (no staging) the copy must match every byte that was read.

## Consequences
* A machine with room for one episode can download the next while the current one is in video and encode.
* Re-running intake by hand after a release downloads the captures again; Run › Run intake asks first, naming the
  size. Retrying a failed EFM decode then also needs the download (the prompt says so when a decode failed).
* The every-byte check reads each of the two files once more on the receiver (tens of GiB): minutes on an SSD,
  longer on a USB hard disk. Not measured yet.
