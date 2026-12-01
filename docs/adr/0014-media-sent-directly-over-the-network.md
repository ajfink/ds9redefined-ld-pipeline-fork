# ADR 0014 — Media sent directly from one app to the other over the network

Date: 2026-12-01 · Status: accepted (owner, 2026-12-01)

## Context
ADR 0010 moves an episode's media with a hand-off through the shared folder, which has little room: a hand-off
before the stack carries 300–600 GiB of captures. The machines are on 2.5 Gb Ethernet. Owner: "Send directly from
one app to the other over your network … if full laserdisc rips are sent, the default location should be the
receiving app's default laserdisc download location; for the lossless masters and any other files, the working
folder should be the default."

## Decision
1. **The hand-off chooses how** (Hand off… window): *directly over the network* (default) or *through the shared
   folder* (ADR 0010). A direct hand-off records a random 256-bit token in its record; nothing is copied into the
   shared folder.
2. **The sending app serves** (`workspace/direct.py`, `MediaServer`, Python's own HTTP server, no new dependency)
   while it is open: on port 47820 (or the next free of ten), started when a direct hand-off is made and again at
   start-up while one stands; its address (port, IPv4 addresses, host name) is written to `direct.json` in its own
   device folder of the shared tree and removed when the app closes.
3. **Only a standing hand-off's files, only with its token**: requests name an episode and an artifact key, never
   a path; the key must be in the hand-off's inventory (and needed: a stacked episode's captures are not served);
   the token is compared in constant time. Anything else is 404. Taking the hand-off back ends it.
4. **The receiver downloads** (Episode › Bring the media over, as before): a file on a disk both machines reach is
   still read there; otherwise it is fetched from the sender into `<file>.partial`, which is kept when the download
   stops and resumed with an HTTP Range request next time; never through a proxy.
5. **Checks as for every copy** (ADR 0010/0013): size and head/tail hash; for the stack master and the lossless
   intermediate, every byte — the receiver hashes what it receives, asks the sender for its whole-file SHA-256
   (computed while streaming, or on request), and hashes its own copy; all must agree or the copy is removed.
6. **Places on the receiver**: captures go to its **default LaserDisc download folder** (`downloads_dir`), unless
   the recorded folder is one of its own that already holds them (a disk both reach); artifacts go to its own roots
   (the working folder); a file recorded by the sender's own path (the DVD) to `<working folder>/<episode>/brought/`.
   The episode is pointed at them.

## Consequences
* No shared-folder space is needed; speed is the network's and the disks'.
* Both apps must be open during the transfer; the sender's banner says so.
* Each machine's firewall asks once to let the app accept connections: allow it on **Private** networks (Windows
  marks a home network Private; a network marked Public blocks it).
* The server listens on all interfaces of the machine; requests without the token learn nothing but the device
  name (`/ping`).
