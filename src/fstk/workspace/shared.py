"""Shared multi-machine workspace: publication, presence, handoff and adoption (ADR 0002).

Layout under ``profile.shared_root``::

    devices/<DEVICE>-<ID>/device.json, heartbeat.json
    devices/<DEVICE>-<ID>/episodes/<SERIES>/<CODE>/status.json
    devices/<DEVICE>-<ID>/episodes/<SERIES>/<CODE>/snapshots/<snapshot-id>/
        files.json                  sha256 + size of every file below (the snapshot id is its hash)
        manifest/manifest.json, manifest/journal.jsonl
        approvals/*.json, reports/**, references/**

A device writes only inside its own ``devices/<DEVICE>-<ID>`` folder; everything of a peer is
read-only here. Snapshots are content-addressed, written to a temporary name and renamed into
place, and never changed afterwards. The manifest, journal and approvals travel with portable
paths (``portable.py``); reports and references travel byte for byte, so approvals bound to them
stay verifiable on the receiving device (the shared root is private to the owner's machines).
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fstk import __version__
from fstk.build import RUNNING
from fstk.core.errors import FstkError, ManifestError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json, canonical_json, read_json
from fstk.core.hashing import SCOPE_HEAD_TAIL, Fingerprint, sha256_bytes
from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_now_iso, utc_stamp
from fstk.manifest.model import Manifest
from fstk.manifest.store import MANIFEST_NAME, ManifestStore

from . import portable
from .device import DeviceIdentity, claim_folder, load_or_create

#: shared folders whose machine list failed and has not listed since (the warning is said once)
_UNLISTED: set[str] = set()
STATUS_SCHEMA = "fstk-shared-episode-status-v1"
SNAPSHOT_SCHEMA = "fstk-shared-snapshot-v1"
HANDOFF_MARKER = "handoff.json"
ADOPTED_MARKER = "adopted.json"
DOWNLOAD_CHOICES = ("downloads_base", "downloads_override")   # per-episode capture-folder choices of one machine
TRAVELLING_DIRS = ("approvals", "reports", "references")
MAX_TRAVEL_FILE = 32 * 1024 * 1024        # reports/references larger than this stay local
#: "removed": the episode was removed from this machine (or only its entry, its project kept) and nothing works on
#: it here; peers no longer see it as active (Mac 2026-12-02 saw a Flex episode removed a day earlier as active)
STATES = ("active", "handed-off", "released", "removed")


class SharedError(FstkError):
    pass


def frozen_marker(profile, episode: EpisodeId) -> Path:
    return profile.episode_state_dir(episode) / HANDOFF_MARKER


def frozen_reason(profile, episode: EpisodeId) -> str | None:
    """Why this device must not run the episode (it was handed off), or None."""
    marker = frozen_marker(profile, episode)
    if not marker.is_file():
        return None
    doc = read_json(marker)
    return (f"{episode} was handed off to {doc.get('to')} at {doc.get('utc')} (snapshot {doc.get('snapshot')}); "
            "this device no longer runs it. `fstk share reclaim` takes it back if the other device has "
            "not adopted it.")


@dataclass
class Presence:
    device: str
    state: str
    updated_utc: str
    title: str
    snapshot: str | None
    detail: dict[str, Any]
    mine: bool

    def describe(self) -> str:
        bits = [f"{self.device}: {self.state}"]
        if self.detail.get("handoff"):
            bits.append(f"→ {self.detail['handoff'].get('to')}")
        if self.detail.get("adopted_from"):
            bits.append(f"(adopted from {self.detail['adopted_from'].get('device')})")
        if self.detail.get("awaiting_reviews"):
            bits.append(f"awaiting review: {', '.join(self.detail['awaiting_reviews'])}")
        bits.append(f"updated {self.updated_utc}")
        return " ".join(bits)


class SharedTree:
    """This device's view of the shared root."""

    def __init__(self, profile):
        if not profile.shared_root:
            raise SharedError("this machine profile has no shared_root; the shared workspace is off")
        self.profile = profile
        self.root = Path(profile.shared_root)
        if not self.root.is_dir():
            raise SharedError(f"shared_root {self.root} is not reachable (offline share?); local work is unaffected")
        if any((self.root / name).exists() for name in ("WORKFLOW_VERSION", "ldcommon.py", "scripts")):
            raise SharedError(f"{self.root} looks like a v38 release tree; give fstk its own shared folder "
                              "(e.g. W:\\fstk-shared) so v38's devices/ folders are never touched")
        self.devices = self.root / "devices"
        self.ident: DeviceIdentity = load_or_create(profile)
        self.folder = claim_folder(self.devices, self.ident, os_name=profile.os)
        self.pmap = portable.PathMap.for_profile(profile)

    @property
    def device(self) -> str:
        return self.ident.name

    # ------------------------------------------------------------------ paths
    def episode_dir(self, device: str, episode: EpisodeId) -> Path:
        return self.devices / device / "episodes" / episode.series / episode.code

    def _own(self, episode: EpisodeId) -> Path:
        return self.episode_dir(self.device, episode)

    def peers(self) -> list[str]:
        """The other machines in the shared folder. A folder on a network share can fail to list for a moment
        (the Mac, 2026-12-07: ``OSError: [Errno 22] Invalid argument`` listing ``FSTK Shared/devices`` on SMB while
        the app updated, and opening the episode list crashed the window): then none are listed this time."""
        log = logging.getLogger("fstk.shared")
        try:
            if not self.devices.is_dir():
                return []
            found = sorted(p.name for p in self.devices.iterdir()
                           if p.is_dir() and p.name != self.device and (p / "device.json").is_file())
        except OSError as exc:
            # said once until it lists again (the Mac 2026-12-10: 4,250 lines in two hours while the share was gone)
            key = str(self.devices)
            if key not in _UNLISTED:
                _UNLISTED.add(key)
                log.warning("could not list the other machines in %s: %s (said once until it lists again)",
                            self.devices, exc)
            return []
        if str(self.devices) in _UNLISTED:
            _UNLISTED.discard(str(self.devices))
            log.info("the other machines in %s are listed again", self.devices)
        return found

    # ------------------------------------------------------------------ presence
    def presence(self, episode: EpisodeId) -> list[Presence]:
        out = []
        for device in [self.device, *self.peers()]:
            path = self.episode_dir(device, episode) / "status.json"
            if not path.is_file():
                continue
            try:
                doc = read_json(path)
            except FstkError as exc:
                out.append(Presence(device, "unreadable", "", "", None, {"error": str(exc)}, device == self.device))
                continue
            out.append(Presence(device, doc.get("state", "?"), doc.get("updated_utc", ""), doc.get("title", ""),
                                doc.get("snapshot"), doc, device == self.device))
        return out

    def all_presence(self) -> dict[str, list[Presence]]:
        """Every episode any device has published: canonical id → presence rows."""
        found: dict[str, list[Presence]] = {}
        for device in [self.device, *self.peers()]:
            base = self.devices / device / "episodes"
            try:
                statuses = list(base.glob("*/*/status.json")) if base.is_dir() else []
            except OSError as exc:                  # a network share that cannot be listed this moment (see peers)
                logging.getLogger("fstk.shared").warning("could not list %s: %s", base, exc)
                continue
            for status in statuses:
                try:
                    ep = EpisodeId.parse(f"{status.parent.parent.name}:{status.parent.name}")
                except FstkError:
                    continue
                found.setdefault(ep.canonical, [])
        for canonical in found:
            found[canonical] = self.presence(EpisodeId.parse(canonical))
        return found

    # ------------------------------------------------------------------ incoming hand-offs (owner 2026-12-01)
    def incoming_handoffs(self) -> list[dict]:
        """Hand-offs other machines addressed to this one that it has not taken over or declined. Each:
        ``episode``, ``from``, ``handoff`` (the record: utc, note, snapshot, media, transfer/direct), ``title``,
        ``blocked`` (why it cannot be taken over here as things stand, else "")."""
        out = []
        for canonical, rows in self.all_presence().items():
            ep = EpisodeId.parse(canonical)
            for p in rows:
                h = p.detail.get("handoff") or {}
                if p.mine or p.state != "handed-off" or h.get("to") != self.device:
                    continue
                if self.declined(ep, p.device, h):
                    continue
                state = self.profile.episode_state_dir(ep)
                blocked = ""
                if (state / "manifest").is_dir() or ManifestStore(state / "manifest").exists():
                    adopted = state / ADOPTED_MARKER
                    with contextlib.suppress(OSError, ValueError, FstkError):
                        frm = read_json(adopted).get("from") or {} if adopted.is_file() else {}
                        if frm.get("device") == p.device and frm.get("snapshot") == h.get("snapshot"):
                            continue                         # already taken over
                    blocked = (f"this machine already has a project for {canonical}; remove it first (Episode › "
                               "Remove episode…, just the entry and project) to take this one over")
                out.append({"episode": canonical, "from": p.device, "handoff": h, "title": p.title,
                            "blocked": blocked})
        return out

    # ------------------------------------------------------------------ doorbell (owner 2026-12-09)
    # A hand-off used to reach its target only at the target's next 60 s status beat (0-60 s, often 20 s or more).
    # The sender now also rings: it rewrites a tiny ``doorbell-<target>.json`` in its OWN folder (machines write only
    # their own folders), and every app looks at the doorbells addressed to it every couple of seconds - one small
    # stat per other machine - and reads the shared folder at once when one changes.
    def _doorbell(self, sender: str, target: str) -> Path:
        return self.devices / sender / f"doorbell-{target}.json"

    def ring(self, target: str, *, why: str, episode: EpisodeId | None = None) -> None:
        """Tell ``target`` to look at the shared folder now. Best effort: the 60 s beat still finds everything."""
        if not target or target == self.device:
            return
        with contextlib.suppress(OSError, ValueError):
            atomic_write_json(self._doorbell(self.device, target), {
                "schema": "fstk-doorbell-v1", "from": self.device, "to": target, "why": why,
                "episode": episode.canonical if episode else None, "utc": utc_now_iso()})

    def doorbells(self) -> dict[str, int]:
        """{other machine: when it last rang this one (ns), 0 if never}. Cheap: one stat per machine."""
        out: dict[str, int] = {}
        for peer in self.peers():
            try:
                out[peer] = self._doorbell(peer, self.device).stat().st_mtime_ns
            except OSError:
                out[peer] = 0
        return out

    def _declined_path(self, episode: EpisodeId) -> Path:
        return self._own(episode) / "handoff-declined.json"

    def decline(self, episode: EpisodeId, *, source: str, handoff: dict, actor: str, why: str = "") -> None:
        """Say no to a hand-off addressed to this machine; written in this machine's own folder, where the sender
        sees it (``declined_handoffs``)."""
        self._own(episode).mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._declined_path(episode), {
            "schema": "fstk-handoff-declined-v1", "episode": episode.canonical, "from": source,
            "handoff_utc": handoff.get("utc"), "snapshot": handoff.get("snapshot"), "by": actor, "why": why,
            "utc": utc_now_iso()})
        self.ring(source, why="handoff-declined", episode=episode)

    def declined(self, episode: EpisodeId, source: str, handoff: dict, *, by: str | None = None) -> dict | None:
        """The decline of this very hand-off by ``by`` (default: this machine), if any."""
        path = (self.episode_dir(by, episode) if by else self._own(episode)) / "handoff-declined.json"
        with contextlib.suppress(OSError, ValueError, FstkError):
            doc = read_json(path) if path.is_file() else None
            if doc and doc.get("from") == source and doc.get("handoff_utc") == handoff.get("utc"):
                return doc
        return None

    def declined_handoffs(self) -> list[dict]:
        """This machine's standing hand-offs that their target declined: ``episode``, ``to``, ``by``, ``why``."""
        out = []
        for marker in sorted((self.profile.data_root / "episodes").glob(f"*/*/{HANDOFF_MARKER}")):
            with contextlib.suppress(OSError, ValueError, FstkError):
                ep = EpisodeId.parse(f"{marker.parent.parent.name}:{marker.parent.name}")
                doc = read_json(marker)
                if frozen_marker(self.profile, ep) != marker or not doc.get("to"):
                    continue
                d = self.declined(ep, self.device, doc, by=str(doc["to"]))
                if d:
                    out.append({"episode": ep.canonical, "to": doc["to"], "by": d.get("by"), "why": d.get("why", ""),
                                "utc": d.get("utc")})
        return out

    # ------------------------------------------------------------------ a finished hand-off (owner 2026-12-01)
    def _received_path(self, episode: EpisodeId, device: str | None = None) -> Path:
        return (self.episode_dir(device, episode) if device else self._own(episode)) / RECEIVED_FILE

    def _volume_path(self, path: str) -> str | None:
        """``path`` as a shared-volume token path ({volume:…}/…), or None when it is on this machine only."""
        vols = {k: v for k, v in self.pmap.table.items() if k.startswith("volume:")}
        return portable.PathMap(self.pmap.windows, vols).encode_path(path) if vols and path else None

    def confirm_received(self, episode: EpisodeId, *, step: str, actor: str) -> tuple[dict | None, str]:
        """Receiver, once its own run of a taken-over episode has passed a step: tell the sender the hand-off is
        complete (every file the sender had is here and checked, and the work goes on here), so the sender frees
        its copy (``completed_handoffs``). Written once per hand-off in this machine's own folder. Returns (the
        receipt when written now, why not when the media are not all here and checked; else "")."""
        state = self.profile.episode_state_dir(episode)
        adopted_path = state / ADOPTED_MARKER
        if not adopted_path.is_file():
            return None, ""
        adopted = read_json(adopted_path)
        frm = adopted.get("from") or {}
        source = frm.get("device")
        if not source or frm.get("fork"):
            return None, ""
        mine = self._received_path(episode)
        with contextlib.suppress(OSError, ValueError, FstkError):
            old = read_json(mine) if mine.is_file() else {}
            if old.get("from") == source and old.get("snapshot") == frm.get("snapshot"):
                return None, ""                          # already told
        status_path = self.episode_dir(str(source), episode) / "status.json"
        if not status_path.is_file():
            return None, ""
        status = read_json(status_path)
        h = status.get("handoff") or {}
        if status.get("state") != "handed-off" or h.get("to") != self.device or h.get("snapshot") != frm.get("snapshot"):
            return None, ""                              # that hand-off no longer stands there
        latest = state / "media.json"
        rows = (read_json(latest).get("media") if latest.is_file() else None) or adopted.get("media") or []
        unchecked = [r for r in rows if r.get("sender_had_it") and r.get("needed") is not False
                     and r.get("status") not in ("present", NOT_NEEDED)]   # what the work left needs, checked
        if unchecked:
            return None, ("not every file the sender had is here and checked ("
                          + "; ".join(f"{r['artifact']}: {r.get('status')}" for r in unchecked[:4]) + ")")
        media = []
        for r in rows:
            if r.get("status") != "present":
                continue
            row = {"artifact": r["artifact"], "bytes": r.get("bytes"), "sha256": r.get("sha256"), "how": r.get("how", "")}
            shared = self._volume_path(str(r.get("local_path") or ""))
            if shared:
                row["shared_path"] = shared              # the sender must not delete what this machine reads there
            media.append(row)
        doc = {"schema": "fstk-handoff-received-v1", "episode": episode.canonical, "from": source,
               "handoff_utc": h.get("utc"), "snapshot": h.get("snapshot"), "device": self.device,
               "machine": self.profile.machine, "running": step, "media": media, "by": actor, "utc": utc_now_iso()}
        self._own(episode).mkdir(parents=True, exist_ok=True)
        atomic_write_json(mine, doc)
        self.ring(str(source), why="handoff-complete", episode=episode)
        return doc, ""

    def received(self, episode: EpisodeId, handoff: dict) -> dict | None:
        """The target's receipt for this very hand-off of this machine, if it wrote one."""
        to = str(handoff.get("to") or "")
        if not to:
            return None
        with contextlib.suppress(OSError, ValueError, FstkError):
            path = self._received_path(episode, to)
            doc = read_json(path) if path.is_file() else None
            if doc and doc.get("from") == self.device and doc.get("handoff_utc") == handoff.get("utc") \
                    and doc.get("snapshot") == handoff.get("snapshot"):
                return doc
        return None

    def completed_handoffs(self) -> list[dict]:
        """This machine's standing hand-offs that the target confirmed: ``episode``, ``to``, ``receipt``."""
        out = []
        for marker in sorted((self.profile.data_root / "episodes").glob(f"*/*/{HANDOFF_MARKER}")):
            with contextlib.suppress(OSError, ValueError, FstkError):
                ep = EpisodeId.parse(f"{marker.parent.parent.name}:{marker.parent.name}")
                doc = read_json(marker)
                if frozen_marker(self.profile, ep) != marker:
                    continue
                receipt = self.received(ep, doc)
                if receipt:
                    out.append({"episode": ep.canonical, "to": doc["to"], "receipt": receipt})
        return out

    def mark_released(self, episode: EpisodeId, receipt: dict) -> None:
        """After the sender removed its copy: its shared status says the episode lives on the receiver now (never
        offered again as a hand-off)."""
        own = self._own(episode) / "status.json"
        previous = {}
        with contextlib.suppress(OSError, ValueError, FstkError):
            previous = read_json(own) if own.is_file() else {}
        own.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(own, {**previous, "schema": previous.get("schema") or STATUS_SCHEMA, "device": self.device,
                                "machine": self.profile.machine, "episode": episode.canonical, "state": "released",
                                "updated_utc": utc_now_iso(), "released_to": receipt.get("device"),
                                "released_utc": utc_now_iso()})

    def mark_removed(self, episode: EpisodeId) -> bool:
        """The episode was removed here, not handed off: its shared status says so, and it is no longer active here.
        Nothing to do when it was never shared or is already released or removed. True if the status changed."""
        own = self._own(episode) / "status.json"
        try:
            previous = read_json(own) if own.is_file() else {}
        except FstkError:
            previous = {}
        if not previous or previous.get("state") in ("released", "removed"):
            return False
        atomic_write_json(own, {**previous, "state": "removed", "updated_utc": utc_now_iso(),
                                "removed_utc": utc_now_iso(), "handoff": None})
        return True

    def tidy_removed(self) -> list[str]:
        """This device's shared statuses still "active" for episodes removed here (their project gone, or only their
        entry hidden) by an older app that did not say so: marked removed now. Returns the episodes changed."""
        from .episodes import is_hidden

        base = self.devices / self.device / "episodes"
        changed = []
        for status in sorted(base.glob("*/*/status.json")) if base.is_dir() else []:
            with contextlib.suppress(OSError, ValueError, FstkError):
                ep = EpisodeId.parse(f"{status.parent.parent.name}:{status.parent.name}")
                if read_json(status).get("state") != "active":
                    continue
                gone = not (self.profile.episode_state_dir(ep) / "manifest").is_dir()
                if (gone or is_hidden(self.profile, ep)) and self.mark_removed(ep):
                    changed.append(ep.canonical)
        return changed

    def active_elsewhere(self, episode: EpisodeId) -> list[Presence]:
        return [p for p in self.presence(episode) if not p.mine and p.state == "active"]

    def check_new_episode(self, episode: EpisodeId, *, allow_parallel: bool = False) -> None:
        """Refuse to start an episode a peer is actively working on (unless the operator says so)."""
        busy = self.active_elsewhere(episode)
        if busy and not allow_parallel:
            raise SharedError(f"{episode} is active on {', '.join(p.device for p in busy)}; adopt it after a "
                              "handoff, fork it, or start a separate parallel workspace deliberately")

    # ------------------------------------------------------------------ snapshot
    def _local_state(self, episode: EpisodeId) -> Path:
        state = self.profile.episode_state_dir(episode)
        if not (state / "manifest" / MANIFEST_NAME).is_file():
            raise SharedError(f"{episode} has no local workspace on this device")
        return state

    def _snapshot_files(self, state: Path) -> dict[str, bytes]:
        """Relative path → portable bytes of everything that travels."""
        files: dict[str, bytes] = {}
        store = ManifestStore(state / "manifest")
        files["manifest/manifest.json"] = canonical_json(portable.encode(read_json(store.path), self.pmap))
        if store.journal_path.is_file():
            lines = [json.dumps(portable.encode(row, self.pmap), sort_keys=True, ensure_ascii=False)
                     for row in store.journal()]
            files["manifest/journal.jsonl"] = ("\n".join(lines) + "\n").encode("utf-8")
        for name in TRAVELLING_DIRS:
            base = state / name
            if not base.is_dir():
                continue
            for path in sorted(p for p in base.rglob("*") if p.is_file() and not p.name.startswith(".")):
                if path.stat().st_size > MAX_TRAVEL_FILE:
                    continue
                rel = f"{name}/{path.relative_to(base).as_posix()}"
                raw = path.read_bytes()
                if name == "approvals" and path.suffix == ".json":
                    # approvals are re-pointed at the receiving device's copies of their evidence
                    with contextlib.suppress(UnicodeDecodeError, ValueError):
                        raw = canonical_json(portable.encode(json.loads(raw.decode("utf-8")), self.pmap))
                # reports/references travel byte for byte: approvals bound to them stay verifiable
                files[rel] = raw
        return files

    def _write_snapshot(self, episode: EpisodeId, files: dict[str, bytes]) -> str:
        index = {rel: {"sha256": sha256_bytes(b), "bytes": len(b)} for rel, b in sorted(files.items())}
        index_doc = {"schema": SNAPSHOT_SCHEMA, "episode": episode.canonical, "files": index}
        snap_id = sha256_bytes(canonical_json(index_doc))[:16]
        snaps = self._own(episode) / "snapshots"
        final = snaps / snap_id
        if final.is_dir() and (final / "files.json").is_file():
            return snap_id                                     # identical content already published
        temp = snaps / f".tmp-{snap_id}-{secrets.token_hex(4)}"
        for rel, payload in files.items():
            atomic_write_bytes(temp / rel, payload)
        atomic_write_json(temp / "files.json", index_doc)
        try:
            os.replace(temp, final)
        except OSError:
            if not (final / "files.json").is_file():
                raise
            shutil.rmtree(temp, ignore_errors=True)           # a concurrent publish of the same content won
        return snap_id

    def _jobs_summary(self, state: Path) -> tuple[list[dict], list[str]]:
        jobs, awaiting = [], []
        plans = state / "plans"
        if plans.is_dir():
            for st in sorted(plans.glob("*/state.json")):
                try:
                    doc = read_json(st)
                except FstkError:
                    continue
                steps = {sid: s.get("status") for sid, s in (doc.get("steps") or {}).items()}
                jobs.append({"job": st.parent.name, "steps": steps})
                awaiting += [f"{st.parent.name}/{sid}" for sid, s in steps.items() if s == "awaiting-review"]
        return jobs, awaiting

    def publish(self, episode: EpisodeId, *, state: str | None = None, extra: dict | None = None) -> dict:
        """Publish this device's snapshot + status for one episode. Returns the status document."""
        local = self._local_state(episode)
        snap_id = self._write_snapshot(episode, self._snapshot_files(local))
        store = ManifestStore(local / "manifest")
        snapshot = store.read()
        own_status = self._own(episode) / "status.json"
        previous = read_json(own_status) if own_status.is_file() else {}
        if state is None:
            state = "handed-off" if frozen_marker(self.profile, episode).is_file() else "active"
        if state not in STATES:
            raise SharedError(f"unknown shared state {state!r}")
        jobs, awaiting = self._jobs_summary(local)
        m = snapshot.manifest
        adopted = local / ADOPTED_MARKER
        doc = {"schema": STATUS_SCHEMA, "device": self.device, "machine": self.profile.machine,
               "episode": episode.canonical, "title": m.title, "state": state, "updated_utc": utc_now_iso(),
               "snapshot": snap_id, "manifest_sha256": snapshot.sha256, "journal_entries": len(store.journal()),
               "values_set": len(m.doc["values"]), "artifacts": sorted(m.doc["artifacts"]), "jobs": jobs,
               "awaiting_reviews": awaiting, "fstk_version": __version__,
               "fstk_build": RUNNING.to_dict(),
               "adopted_from": read_json(adopted).get("from") if adopted.is_file() else None,
               "handoff": previous.get("handoff") if state == "handed-off" else None,
               **(extra or {})}
        atomic_write_json(own_status, doc)
        return doc

    # ------------------------------------------------------------------ handoff
    def media_inventory(self, episode: EpisodeId) -> list[dict]:
        """Each manifest artifact and each capture file: logical location, size + head/tail hash if present here,
        and (on a shared volume) the path another machine can reach it by."""
        from . import media_transfer as mt
        from .capture_release import captures_needed, master_present

        m = ManifestStore(self._local_state(episode) / "manifest").load()
        rows = []
        for key, spec in sorted(m.doc["artifacts"].items()):
            path, logical = self._artifact_path(episode, spec)
            if key in mt.FULL_CHECK:
                logical["verify"] = mt.VERIFY_FULL
            rows.append(mt.file_row(key, path, self.pmap, **logical))
        sources = m.doc.get("sources") or {}
        why = captures_needed(m, master_present=master_present(self.profile, episode, m))
        if why is None:                     # stacked, EFM chosen: the work left does not read the captures
            rows += mt.capture_rows(self.profile, episode, sources, self.pmap, needed=False)
        else:
            rows += mt.capture_rows(self.profile, episode, sources, self.pmap)
        return rows

    def _artifact_path(self, episode: EpisodeId, spec: dict) -> tuple[Path, dict]:
        if "path" in spec:
            path = Path(spec["path"])
            return path, {"path": self.pmap.encode_path(str(path)) or str(path)}
        return self.profile.root(spec["root"], episode) / spec["name"], {"root": spec["root"], "name": spec["name"]}

    def local_media_paths(self, episode: EpisodeId) -> dict[str, Path]:
        """artifact key (or capture:<label>:<kind>) → this machine's file, for staging a transfer."""
        from . import media_transfer as mt

        m = ManifestStore(self._local_state(episode) / "manifest").load()
        out = {key: self._artifact_path(episode, spec)[0] for key, spec in m.doc["artifacts"].items()}
        for key, _name, path in mt.capture_files(self.profile, episode, m.doc.get("sources") or {}):
            out[key] = path
        return out

    def stage_media(self, episode: EpisodeId, *, progress=None, cancel=None) -> dict:
        """Sender: copy the handed-off episode's media into the transfer folder named in its hand-off record."""
        from . import media_transfer as mt

        marker = frozen_marker(self.profile, episode)
        if not marker.is_file():
            raise SharedError(f"{episode} is not handed off on this device")
        doc = read_json(marker)
        if not doc.get("transfer"):
            raise SharedError(f"the hand-off of {episode} did not ask to send the media")
        return mt.stage(doc.get("media") or [], self.local_media_paths(episode), self.root / doc["transfer"],
                        progress=progress, cancel=cancel, receiver_volumes=self.volumes_of(str(doc.get("to"))))

    def volumes_of(self, device: str) -> set[str] | None:
        """The shared volumes another machine declares (its ``machine.json``); None when it has not said."""
        from . import machines

        path = machines.status_path(self.devices, device)
        try:
            vols = read_json(path).get("volumes")
        except (OSError, FstkError, ValueError):
            return None
        return set(vols) if isinstance(vols, list) else None

    def handoff(self, episode: EpisodeId, *, to: str, actor: str, note: str = "", send_media: bool = False,
                via: str = "share") -> dict:
        """``send_media`` with ``via``: "share" (copied into the shared folder, ADR 0010) or "direct" (the receiver
        downloads them from this app over the network, ADR 0014; the record carries the random token it needs)."""
        if via not in ("share", "direct"):
            raise SharedError(f"unknown way to send the media: {via!r}")
        if to == self.device:
            raise SharedError("an episode cannot be handed off to the same device")
        if to not in self.peers():
            raise SharedError(f"no device {to!r} in the shared tree (known: {', '.join(self.peers()) or 'none'})")
        marker = frozen_marker(self.profile, episode)
        if marker.is_file():
            raise SharedError(frozen_reason(self.profile, episode))
        self._local_state(episode)
        inventory = self.media_inventory(episode)
        status = self.publish(episode, state="active")
        handoff = {"to": to, "by": actor, "utc": utc_now_iso(), "note": note, "snapshot": status["snapshot"],
                   "manifest_sha256": status["manifest_sha256"], "media": inventory}
        if send_media and via == "direct":
            handoff["direct"] = {"token": secrets.token_hex(32)}
        elif send_media:
            from . import media_transfer as mt

            handoff["transfer"] = mt.transfer_folder(Path(""), episode, handoff["utc"]).as_posix()
        atomic_write_json(marker, {"schema": "fstk-handoff-v1", "from": self.device, **handoff}, exclusive=True)
        atomic_write_json(self._own(episode) / "status.json", {**status, "state": "handed-off",
                                                               "updated_utc": utc_now_iso(), "handoff": handoff})
        self.ring(to, why="handoff", episode=episode)
        return handoff

    def adopted_by(self, episode: EpisodeId) -> list[str]:
        """Peers whose workspace for this episode was adopted from this device."""
        return [p.device for p in self.presence(episode)
                if not p.mine and (p.detail.get("adopted_from") or {}).get("device") == self.device]

    def reclaim(self, episode: EpisodeId, *, actor: str) -> None:
        marker = frozen_marker(self.profile, episode)
        if not marker.is_file():
            raise SharedError(f"{episode} is not handed off on this device")
        taken = self.adopted_by(episode)
        if taken:
            raise SharedError(f"{episode} was already adopted by {', '.join(taken)}; it continues there "
                              "(hand it back from that device instead)")
        doc = read_json(marker)
        atomic_write_json(marker.with_name(f"handoff-reclaimed-{utc_stamp()}.json"),
                          {**doc, "reclaimed_by": actor, "reclaimed_utc": utc_now_iso()}, exclusive=True)
        os.replace(marker, marker.with_name(f".handoff-superseded-{utc_stamp()}.json"))
        self._drop_transfer(doc)
        self.publish(episode, state="active")

    def _drop_transfer(self, handoff: dict) -> None:
        """A taken-back hand-off's copies in the shared folder go (nobody adopted it, so nobody brings them): a
        retry starts with that room free (Flex 2026-12-01: the send stopped on space, the share kept the part)."""
        rel = str(handoff.get("transfer") or "")
        if not rel:
            return
        folder = (self.root / rel).resolve(strict=False)
        transfers = (self.root / "transfer").resolve(strict=False)
        if transfers not in folder.parents or not folder.is_dir():
            return
        shutil.rmtree(folder, ignore_errors=True)

    def own_device_dir(self) -> Path:
        from . import machines

        return machines.status_path(self.devices, self.device).parent

    def serve_lookup(self, episode: EpisodeId, key: str, token: str) -> Path | None:
        """The file the sending app may give for (episode, key, token): only a file the standing direct hand-off of
        this machine lists (and the work left needs), and only with that hand-off's token. Else None."""
        import hmac

        doc = self.handoff_record(episode)
        direct = (doc or {}).get("direct") or {}
        if not direct.get("token") or not token or not hmac.compare_digest(str(token), str(direct["token"])):
            return None
        row = next((r for r in doc.get("media") or [] if r.get("artifact") == key), None)
        if row is None or row.get("needed") is False or not row.get("present"):
            return None
        return self.local_media_paths(episode).get(key)

    def standing_direct(self) -> list[EpisodeId]:
        """Episodes this machine handed off to be fetched directly, while the hand-off stands."""
        out = []
        for marker in sorted((self.profile.data_root / "episodes").glob(f"*/*/{HANDOFF_MARKER}")):
            with contextlib.suppress(OSError, ValueError, FstkError):
                if ((read_json(marker).get("direct") or {}).get("token")
                        and frozen_marker(self.profile, EpisodeId.parse(f"{marker.parent.parent.name}:"
                                                                        f"{marker.parent.name}")) == marker):
                    out.append(EpisodeId.parse(f"{marker.parent.parent.name}:{marker.parent.name}"))
        return out

    def handoff_record(self, episode: EpisodeId) -> dict | None:
        """This device's hand-off of the episode, while it stands (None when not handed off from here)."""
        marker = frozen_marker(self.profile, episode)
        return read_json(marker) if marker.is_file() else None

    # ------------------------------------------------------------------ adopt
    def adopt(self, episode: EpisodeId, *, source: str, actor: str, fork: bool = False) -> dict:
        """Create this device's workspace from a peer's snapshot. Returns an adoption report."""
        if source == self.device:
            raise SharedError("cannot adopt from this device itself")
        status_path = self.episode_dir(source, episode) / "status.json"
        if not status_path.is_file():
            raise SharedError(f"{source} has not published {episode}")
        status = read_json(status_path)
        handoff = status.get("handoff") or {}
        if not fork and (status.get("state") != "handed-off" or handoff.get("to") != self.device):
            raise SharedError(f"{source} has not handed {episode} off to {self.device} (state "
                              f"{status.get('state')!r}); ask for a handoff, or adopt with fork=True to make "
                              "a deliberate parallel copy")
        snap_id = handoff.get("snapshot") if not fork else status.get("snapshot")
        snap = self.episode_dir(source, episode) / "snapshots" / str(snap_id)
        files = self._verified_snapshot(snap)
        state = self.profile.episode_state_dir(episode)
        store = ManifestStore(state / "manifest")
        if store.exists():
            raise SharedError(f"{episode} already has a workspace on this device ({store.path}); it is never "
                              "overwritten by an adoption")
        self.pmap.unmapped.clear()
        doc = portable.decode(json.loads(files["manifest/manifest.json"]), self.pmap)
        dropped = self._drop_foreign_download_choices(doc, files["manifest/manifest.json"])
        try:
            manifest = Manifest(doc)
        except ManifestError as exc:
            raise SharedError(f"snapshot manifest is not valid here: {exc}") from None
        if manifest.episode != episode:
            raise SharedError(f"snapshot is for {manifest.episode}, not {episode}")
        source_sha = status.get("manifest_sha256") if fork else handoff.get("manifest_sha256")
        reason = (f"{'forked' if fork else 'adopted'} from {source} snapshot {snap_id} "
                  f"(source manifest sha256 {source_sha})")
        store.create(manifest, by=actor, reason=reason, origin="shared-adopt")
        if "manifest/journal.jsonl" in files:
            atomic_write_bytes(state / "manifest" / f"journal.source-{source}.jsonl",
                               files["manifest/journal.jsonl"], exclusive=True)
        for rel, payload in files.items():
            top = rel.split("/", 1)[0]
            if top not in TRAVELLING_DIRS:
                continue
            if top == "approvals" and rel.endswith(".json"):
                with contextlib.suppress(ValueError):
                    payload = canonical_json(portable.decode(json.loads(payload), self.pmap))
            target = state / rel
            if target.exists():
                continue
            atomic_write_bytes(target, payload, exclusive=True)
        media = self._check_media(episode, handoff.get("media") or [], manifest)
        self._repoint(episode, media)                    # a file of the sender's own path already brought here
        report = {"schema": "fstk-adoption-v1", "episode": episode.canonical, "from": {
                      "device": source, "snapshot": snap_id, "manifest_sha256": source_sha, "fork": fork},
                  "by": actor, "utc": utc_now_iso(), "media": media,
                  "unmapped_tokens": sorted(self.pmap.unmapped),
                  "downloads_localized": utc_now_iso(), "downloads_choices_dropped": dropped,
                  "note": "job state does not travel; plan the remaining stages on this device"}
        atomic_write_json(state / ADOPTED_MARKER, report, exclusive=True)
        self.publish(episode, state="active")
        if not fork:
            self.ring(source, why="handoff-taken", episode=episode)
        return report

    def _verified_snapshot(self, snap: Path) -> dict[str, bytes]:
        index_path = snap / "files.json"
        if not index_path.is_file():
            raise SharedError(f"snapshot {snap} is incomplete (no files.json)")
        index = read_json(index_path)
        if sha256_bytes(canonical_json(index))[:16] != snap.name:
            raise SharedError(f"snapshot {snap.name} does not match its own index (altered after publication)")
        files = {}
        for rel, meta in index["files"].items():
            path = snap / rel
            raw = path.read_bytes() if path.is_file() else None
            if raw is None or len(raw) != meta["bytes"] or sha256_bytes(raw) != meta["sha256"]:
                raise SharedError(f"snapshot file {rel} is missing or changed since publication")
            files[rel] = raw
        if "manifest/manifest.json" not in files:
            raise SharedError("snapshot has no manifest")
        return files

    def capture_folder(self, episode: EpisodeId, manifest: Manifest) -> Path:
        """Where this machine keeps the episode's captures: the recorded folder when it is a folder of this machine
        that already holds them (a shared disk both reach), else this machine's default LaserDisc download folder
        (owner 2026-12-01: received captures go to the receiving app's default download location)."""
        from .capture_release import capture_names

        with contextlib.suppress(Exception):
            folder = Path(self.profile.episode_downloads(episode, manifest.doc.get("sources") or {}))
            names = [n for n in capture_names(manifest) if n.lower().endswith(".tbc")]
            if folder.is_absolute() and names and all((folder / n).is_file() for n in names):
                return folder
        try:
            return Path(self.profile.downloads_dir(episode))
        except FstkError as exc:
            raise SharedError(f"this machine has no downloads folder for the captures: {exc}") from None

    def _check_media(self, episode: EpisodeId, inventory: list[dict], manifest: Manifest) -> list[dict]:
        """Compare the sender's media inventory (artifacts and captures) with what exists at this device's paths."""
        from . import media_transfer as mt

        rows = []
        listed = {row["artifact"]: row for row in inventory}
        places = {key: (Path(spec["path"]) if "path" in spec else self.profile.root(spec["root"], episode) / spec["name"])
                  for key, spec in manifest.doc["artifacts"].items()}
        sent_captures = [(k, r) for k, r in listed.items() if r.get("capture") and r.get("name")]
        no_folder = ""
        if sent_captures:                       # only an episode with captures needs this machine's capture folder
            try:
                captures = self.capture_folder(episode, manifest)
                for key, sent in sent_captures:
                    places.setdefault(key, captures / sent["name"])
            except SharedError as exc:          # adoption still works; the captures wait for a downloads folder
                no_folder = str(exc)
                for key, _sent in sent_captures:
                    places.setdefault(key, None)
        for key in sorted(places):
            sent = listed.get(key, {})
            path = places[key]
            row = {"artifact": key, "local_path": str(path) if path else "", "sender_had_it": bool(sent.get("present"))}
            for k in ("bytes", "sha256", "scope", "reachable", "capture", "name", "needed", "verify"):
                if sent.get(k) is not None:
                    row[k] = sent[k]
            spec = manifest.doc["artifacts"].get(key) or {}
            if "path" in spec and path is not None and not (path.is_absolute() and path.is_file()):
                # recorded by the sender's own path (the DVD the person chose there, Flex 2026-11-30): it comes into
                # this machine's working folder for the episode, and the episode is pointed at it once it is here
                path = self.profile.episode_media_dir(episode) / mt.BROUGHT_DIR / mt.own_name(spec["path"])
                row["local_path"], row["repoint"] = str(path), True
            if sent.get("needed") is False and (path is None or not path.is_file()):
                row["status"], row["how"] = NOT_NEEDED, "the episode is stacked: the work left does not read it"
            elif path is None:
                row["status"], row["how"] = "missing", no_folder
            elif not path.is_file():
                row["status"] = "missing"
            elif sent.get("sha256"):
                fp = Fingerprint.of(path, scope=sent.get("scope", SCOPE_HEAD_TAIL))
                same = fp.size_bytes == sent.get("bytes") and fp.sha256 == sent["sha256"]
                row["status"] = "present" if same else "different"
            else:
                row["status"] = "present (not compared)"
            rows.append(row)
        return rows

    def bring_media(self, episode: EpisodeId, *, progress=None, cancel=None) -> dict:
        """Receiver: bring the adopted episode's missing media (through the shared folder, or directly from a
        shared volume), verify each file, and record the outcome in ``media.json`` beside the adoption record."""
        from . import media_transfer as mt

        state = self.profile.episode_state_dir(episode)
        adopted_path = state / ADOPTED_MARKER
        if not adopted_path.is_file():
            raise SharedError(f"{episode} was not adopted on this device: there is no media to bring")
        adopted = read_json(adopted_path)
        source = (adopted.get("from") or {}).get("device")
        latest = state / "media.json"
        rows = (read_json(latest).get("media") if latest.is_file() else None) or adopted.get("media") or []
        transfer, handoff = None, {}
        status_path = self.episode_dir(str(source), episode) / "status.json"
        with contextlib.suppress(OSError, FstkError):
            handoff = (read_json(status_path).get("handoff") or {}) if status_path.is_file() else {}
            if handoff.get("transfer"):
                transfer = self.root / handoff["transfer"]
        remote = None
        direct = handoff.get("direct") or {}
        if direct.get("token") and source:
            from . import machines
            from .direct import Remote

            remote = Remote(machines.status_path(self.devices, str(source)).parent, device=str(source),
                            episode=episode, token=str(direct["token"]))
        archive_md5 = {}
        with contextlib.suppress(OSError, ValueError, FstkError):
            m = ManifestStore(self._local_state(episode) / "manifest").load()
            for cap in (m.doc.get("sources") or {}).get("captures") or []:
                for kind, rec in (cap.get("files") or {}).items():
                    if rec.get("md5"):
                        archive_md5[f"capture:{cap.get('label')}:{kind}"] = str(rec["md5"])
        rows = mt.bring(rows, transfer=transfer, decode=self.pmap.decode_path, progress=progress, cancel=cancel,
                        remote=remote, archive_md5=archive_md5)
        self._repoint(episode, rows)
        removed = mt.finish_transfer(transfer, rows)
        self._point_at_captures(episode, rows)
        doc = {"schema": "fstk-media-brought-v1", "utc": utc_now_iso(), "from": source, "media": rows,
               "transfer_removed": removed}
        atomic_write_json(latest, doc)
        return doc

    def _repoint(self, episode: EpisodeId, rows: list[dict]) -> None:
        """Files recorded by the sender's own path (the DVD) and now brought here: the episode reads them here."""
        moved = {r["artifact"]: r["local_path"] for r in rows if r.get("repoint") and r.get("status") == "present"}
        if not moved:
            return
        store = ManifestStore(self.profile.episode_state_dir(episode) / "manifest")
        m = store.load()
        moved = {k: v for k, v in moved.items() if (m.artifact(k) or {}).get("path") != v}
        if not moved:
            return
        with store.transaction(by="fstk", reason="brought over with the hand-off: " + ", ".join(sorted(moved))) as w:
            for key, path in moved.items():
                w.set_artifact(key, path=path)

    def _drop_foreign_download_choices(self, doc: dict, raw_manifest: bytes) -> dict[str, str]:
        """The sender's own capture-folder choices (``sources.downloads_base`` / ``downloads_override``) are paths of
        that machine (D:\\ there, say), so the received episode must not keep them: it downloads to this machine's
        default LaserDisc folder (owner 2026-12-01). A choice stored as a token of a folder both machines have (a
        named volume) was decoded for this machine and stays. Returns {key: the sender's value} that were dropped."""
        sources = doc.get("sources")
        if not isinstance(sources, dict):
            return {}
        try:
            raw = (json.loads(raw_manifest).get("sources") or {})
        except (ValueError, AttributeError):
            raw = {}
        dropped = {}
        for key in DOWNLOAD_CHOICES:
            value = sources.get(key)
            if not value:
                continue
            was_token = bool(portable.TOKEN_RE.match(str(raw.get(key) or "")))
            if not was_token or portable.TOKEN_RE.match(str(value)):     # a raw path of the sender, or an unknown token
                dropped[key] = str(raw.get(key) or value)
                del sources[key]
        return dropped

    def localize_downloads(self, episode: EpisodeId) -> dict[str, str]:
        """An episode adopted before this rule kept the sender's capture-folder choice (Legion 2026-12-01: the
        download step planned for ``D:\\`` of the machine that handed it off, and failed its space check). Once per
        adopted episode: drop ``downloads_base``, and ``downloads_override`` unless this machine's folder holds the
        captures. Returns what was dropped ({} when nothing changed or this episode was not adopted)."""
        from .capture_release import capture_names

        state = self.profile.episode_state_dir(episode)
        marker = state / ADOPTED_MARKER
        if not marker.is_file():
            return {}
        report = read_json(marker)
        if report.get("downloads_localized"):
            return {}
        store = ManifestStore(state / "manifest")
        if not store.exists():
            return {}
        m = store.load()
        sources = dict(m.doc.get("sources") or {})
        dropped = {}
        if sources.get("downloads_base"):
            dropped["downloads_base"] = str(sources.pop("downloads_base"))
        override = sources.get("downloads_override")
        if override:
            names = [n for n in capture_names(m) if n.lower().endswith(".tbc")]
            folder = Path(str(override))
            try:        # holds the inventoried captures, or (before the inventory) any capture files at all
                holds = folder.is_absolute() and (all((folder / n).is_file() for n in names) if names
                                                  else folder.is_dir() and any(folder.glob("*.tbc")))
            except OSError:
                holds = False
            if not holds:
                dropped["downloads_override"] = str(sources.pop("downloads_override"))
        if dropped:
            with store.transaction(by="fstk", reason="adopted episode: captures download to this machine's default "
                                   "folder, not the sender's " + ", ".join(sorted(dropped))) as w:
                w.set_sources(sources)
        atomic_write_json(marker, {**report, "downloads_localized": utc_now_iso(),
                                   "downloads_choices_dropped": dropped})
        return dropped

    def _point_at_captures(self, episode: EpisodeId, rows: list[dict]) -> None:
        """Captures brought into this machine's folder: the episode reads them there."""
        brought = [Path(r["local_path"]).parent for r in rows if r.get("capture") and r.get("status") == "present"]
        if not brought:
            return
        folder = brought[0]
        store = ManifestStore(self.profile.episode_state_dir(episode) / "manifest")
        m = store.load()
        if self.profile.episode_downloads(episode, m.doc.get("sources") or {}) == folder:
            return
        with store.transaction(by="fstk", reason=f"captures brought over from the hand-off are in {folder}") as w:
            src = dict(w.doc.get("sources") or {})
            src["downloads_override"] = str(folder)
            w.set_sources(src)


def try_publish(profile, episode: EpisodeId) -> str:
    """Best-effort publication after local work; never raises. Returns a one-line outcome."""
    if not profile.shared_root:
        return "shared workspace off"
    try:
        doc = SharedTree(profile).publish(episode)
        return f"published {episode} snapshot {doc['snapshot']} ({doc['state']})"
    except (FstkError, OSError) as exc:
        return f"not published: {exc}"


NOT_NEEDED = "not needed"
RECEIVED_FILE = "handoff-received.json"   # the target's "here, checked and running" (a finished hand-off)


def still_missing(rows: list[dict]) -> list[dict]:
    """Rows the sender had that are not here yet (a capture the work left does not need is not missing)."""
    return [r for r in rows if not str(r.get("status") or "").startswith("present") and r.get("status") != NOT_NEEDED
            and r.get("sender_had_it")]


def media_line(row: dict) -> str:
    size = f" {row['bytes'] / 1024 ** 3:.2f} GiB" if row.get("bytes") else ""
    return f"{row['artifact']}: {row['status']}{size} — {row['local_path']}"

