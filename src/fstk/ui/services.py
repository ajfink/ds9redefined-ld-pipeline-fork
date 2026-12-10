"""UI-agnostic service API used by the desktop app (and usable by any other front end).

The UI never touches manifests, approvals, or tools directly; it calls these functions,
which go through the same store/engine/approval code paths as the CLI. Everything here is
safe to call from a worker thread except where noted.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from fstk.config.profile import Profile
from fstk.core.errors import FstkError
from fstk.core.fsio import LockHeldError, read_json
from fstk.core.identity import EpisodeId
from fstk.manifest.registry import FIELDS, field_def
from fstk.stages.base import get_stage
from fstk.tools import process
from fstk.workflow.engine import Engine, EpisodeWorkspace, load_plan

LOG_SETTINGS = logging.getLogger("fstk.ui")


def apply_app_prefs(profile) -> None:
    """Apply the machine-wide app preferences that take effect immediately (log level, tool priority)."""
    from fstk.tools.process import set_priority

    prefs = profile.ui or {}
    with contextlib.suppress(ValueError):
        set_priority(str(prefs.get("priority") or "below_normal"))
    if prefs.get("log_level") and not os.environ.get("FSTK_LOG_LEVEL"):
        logging.getLogger("fstk").setLevel(getattr(logging, str(prefs["log_level"]), logging.INFO))


def _rates(manifest):
    from fstk.media.rates import project_rates

    return project_rates(manifest)


def _output_fps(manifest) -> float:
    return _rates(manifest).output_fps


@dataclass(frozen=True)
class ValueRow:
    key: str
    kind: str
    value: str
    unit: str
    origin: str
    by: str
    set: bool
    utc: str = ""
    note: str = ""


@dataclass(frozen=True)
class PendingReview:
    job: str
    step: str
    stage: str
    review: str
    evidence: tuple[str, ...]
    detail: str


def _pair_join_step(manifest) -> list[tuple[str, str]]:
    """Part II of a two-part story: a redelivery ends by joining the parts again (ADR 0008 option C); the last side
    of a film on several sides likewise joins the sides (ADR 0017)."""
    link = (manifest.doc.get("sources") or {}).get("pair")
    if isinstance(link, dict) and int(link.get("part") or 0) == 2:
        return [("pair-join", "pair-join")]
    from fstk.workspace.sides import joins_the_sides

    return [("side-join", "side-join")] if joins_the_sides(manifest) else []


class Services:
    def __init__(self, profile: Profile):
        self.profile = profile
        self._catalog = None

    # ---------------------------------------------------------------- catalog / intake
    def catalog(self):
        from fstk.catalog.index import CatalogIndex

        if self._catalog is None:
            from fstk.catalog.build import resolve_path

            self._catalog = CatalogIndex.load(resolve_path(self.profile))
        return self._catalog

    def catalog_status(self) -> dict:
        from fstk.catalog.build import status

        return status(self.profile)

    def refresh_catalog(self) -> str:
        """Fetch a new dated snapshot (network; call from a worker thread) and reload the index."""
        from fstk.catalog.build import refresh

        path, _ = refresh(self.profile.data_root)
        self._catalog = None
        return str(path)

    # ---------------------------------------------------------------- shared workspace (ADR 0002)
    def shared_tree(self):
        """This device's SharedTree, or None when the profile has no shared_root or it is unreachable
        (``shared_problem`` then says why)."""
        from fstk.workspace.shared import SharedError, SharedTree

        self.shared_problem = ""
        if not self.profile.shared_root:
            self.shared_problem = "shared workspace off (no shared_root in this machine profile)"
            return None
        try:
            return SharedTree(self.profile)
        except (SharedError, FstkError, OSError) as exc:
            self.shared_problem = str(exc)
            return None

    def all_presence(self) -> dict[str, list]:
        tree = self.shared_tree()
        return tree.all_presence() if tree else {}

    def presence(self, episode: str | EpisodeId) -> list:
        tree = self.shared_tree()
        return tree.presence(EpisodeId.parse(str(episode))) if tree else []

    def handed_to_me(self, episode: str | EpisodeId):
        """The peer Presence that handed this episode to this device, if any."""
        tree = self.shared_tree()
        if not tree:
            return None
        for p in tree.presence(EpisodeId.parse(str(episode))):
            if not p.mine and p.state == "handed-off" and (p.detail.get("handoff") or {}).get("to") == tree.device:
                return p
        return None

    def incoming_handoffs(self) -> list[dict]:
        """Hand-offs addressed to this machine, not yet taken over or declined (``SharedTree.incoming_handoffs``)."""
        tree = self.shared_tree()
        return tree.incoming_handoffs() if tree else []

    def confirm_handoff_received(self, episode: str | EpisodeId, *, step: str, actor: str) -> tuple[dict | None, str]:
        """Receiver: a step of a taken-over episode passed here; tell the sender once its media are all here and
        checked (``SharedTree.confirm_received``)."""
        tree = self.shared_tree()
        if tree is None:
            return None, ""
        return tree.confirm_received(EpisodeId.parse(str(episode)), step=step, actor=actor)

    def tidy_shared_statuses(self) -> list[str]:
        """Episodes removed here that the shared folder still showed as active here (``SharedTree.tidy_removed``)."""
        tree = self.shared_tree()
        if tree is None:
            return []
        try:
            return tree.tidy_removed()
        except (OSError, FstkError):
            LOG_SETTINGS.exception("could not tidy this machine's shared statuses")
            return []

    def awaiting_media(self) -> list[str]:
        """Episodes taken over here whose media are not all here yet and that have not run here: their work joins
        the queue once the media are brought (kept across a restart: read from the adoption and media records)."""
        out = []
        for ep in self.episodes():
            out += self._awaiting(ep)
        return out

    def ran_here(self, episode: str | EpisodeId) -> bool:
        """A step of one of the episode's jobs passed on this machine. A job that is only queued, or that stopped
        before any step passed (blocked by disk space, say), has not run here: a taken-over episode's media are
        still brought over for it (Legion 2026-12-02: a queued intake kept the interrupted bring from resuming)."""
        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(str(episode))
        plans = self.workspace(ep).state_dir / "plans"
        for job in self.jobs(ep):
            with contextlib.suppress(OSError, ValueError):
                steps = (read_json(plans / job / "state.json").get("steps") or {}).values()
                if any(st.get("status") == "passed" for st in steps):
                    return True
        return False

    def media_coming(self, episode: str | EpisodeId) -> str:
        """Why the episode's queued work waits ('' when it need not): it was taken over from another machine whose
        media are not all here yet and nothing has run here. Without this, its intake planned an Archive download of
        captures that were on their way over (Legion 2026-12-02: a 303 GiB download blocked by disk space)."""
        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(str(episode))
        return f"waiting for its media to come over from {self._adopted_from(ep)}" \
            if ep.canonical in self._awaiting(ep) else ""

    def _awaiting(self, ep: EpisodeId) -> list[str]:
        from fstk.workspace.shared import ADOPTED_MARKER, still_missing

        with contextlib.suppress(OSError, ValueError, FstkError):
            state = self.profile.episode_state_dir(ep)
            adopted = state / ADOPTED_MARKER
            if not adopted.is_file() or self.ran_here(ep):
                return []
            doc = read_json(adopted)
            if (doc.get("from") or {}).get("fork"):
                return []
            latest = state / "media.json"
            rows = (read_json(latest).get("media") if latest.is_file() else None) or doc.get("media") or []
            return [ep.canonical] if still_missing(rows) else []
        return []

    def _adopted_from(self, ep: EpisodeId) -> str:
        from fstk.workspace.shared import ADOPTED_MARKER

        with contextlib.suppress(OSError, ValueError, FstkError):
            doc = read_json(self.profile.episode_state_dir(ep) / ADOPTED_MARKER)
            src = doc.get("from") or {}
            name = src.get("device") if isinstance(src, dict) else src
            if name:
                return str(name).rsplit("-", 1)[0]
        return "the other machine"

    def completed_handoffs(self) -> list[dict]:
        """This machine's hand-offs whose target confirmed it has everything, checked, and works on it."""
        tree = self.shared_tree()
        return tree.completed_handoffs() if tree else []

    def finish_handoff(self, episode: str | EpisodeId, *, actor: str) -> dict:
        """Sender, once the target confirmed the hand-off (owner 2026-12-01): remove the episode here and delete
        its files to free the room. Kept: a capture folder the person chose (fstk never deletes one unasked) and
        any folder the target itself reads on a shared volume. Then the shared status says it lives there now.
        Returns {"episode", "to", "removed", "kept", "bytes"}."""
        from fstk.workspace.removal import _inside

        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        ep = EpisodeId.parse(str(episode))
        record = tree.handoff_record(ep)
        receipt = tree.received(ep, record or {}) if record else None
        if receipt is None:
            raise FstkError(f"{ep} has no confirmed hand-off from this machine")
        theirs = []
        for row in receipt.get("media") or []:
            local = tree.pmap.decode_path(str(row.get("shared_path") or "")) if row.get("shared_path") else None
            if local:
                theirs.append(Path(local))

        def overlaps(folder: Path) -> bool:
            f = folder.resolve(strict=False)
            return any(p.resolve(strict=False) == f or _inside(p, folder) for p in theirs)

        to = receipt.get("machine") or receipt.get("device") or record.get("to")
        plan = self.removal_plan(ep)
        parts, kept = {"project", "files", "captures"}, []
        if any(overlaps(i.path) for i in plan.project):
            raise FstkError(f"{ep}: {to} reads files inside this machine's project folder; nothing was deleted")
        for part, items in (("files", plan.files), ("captures", plan.captures)):
            for item in items:
                if item.chosen:
                    kept.append(f"{item.label} ({item.path}): a folder you chose; delete it yourself if you no "
                                "longer need it")
                    parts.discard(part)
                elif item.exists and overlaps(item.path):
                    kept.append(f"{item.label} ({item.path}): {to} reads files there")
                    parts.discard(part)
        freed = plan.total_bytes(parts)
        removed = self.remove_episode(ep, parts, actor=actor, handed_over=True)
        with contextlib.suppress(OSError, FstkError):
            tree._drop_transfer(record)
        tree.mark_released(ep, receipt)
        LOG_SETTINGS.info("hand-off finished episode=%s to=%s freed=%d kept=%d", ep, to, freed, len(kept))
        return {"episode": ep.canonical, "to": to, "removed": removed, "kept": kept, "bytes": freed}

    def doorbells(self) -> dict[str, int]:
        """When each other machine last rang this one (``SharedTree.doorbells``); {} without a shared folder."""
        # kept between calls: making a SharedTree writes this machine's heartbeat, not for every 2 s look
        tree = getattr(self, "_bell_tree", None)
        if tree is None:
            tree = self._bell_tree = self.shared_tree()
            if tree is None:
                return {}
        try:
            return tree.doorbells()
        except OSError:
            self._bell_tree = None                   # the share went away: make it again next time
            return {}

    def decline_handoff(self, episode: str | EpisodeId, *, source: str, handoff: dict, actor: str,
                        why: str = "") -> None:
        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        tree.decline(EpisodeId.parse(str(episode)), source=source, handoff=handoff, actor=actor, why=why)

    def declined_handoffs(self) -> list[dict]:
        """This machine's hand-offs that their target declined."""
        tree = self.shared_tree()
        return tree.declined_handoffs() if tree else []

    def adopt(self, episode: str | EpisodeId, *, source: str, actor: str, fork: bool = False) -> dict:
        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        return tree.adopt(EpisodeId.parse(str(episode)), source=source, actor=actor, fork=fork)

    def handoff(self, episode: str | EpisodeId, *, to: str, actor: str, note: str = "",
                send_media: bool = False, via: str = "share") -> dict:
        from fstk.workflow.queue import RUNNING
        from fstk.workspace.removal import running_jobs

        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        ep = EpisodeId.parse(str(episode))
        store = self.queue_store()
        with contextlib.suppress(Exception):
            store.sync()
        running = [i for i in store.items if i.episode == ep.canonical and i.status == RUNNING]
        busy = running_jobs(self.profile, ep)
        if running or busy:
            # Flex 2026-12-01: S02E11 was handed off while its delivery ran here, and kept running here
            what = f"its {running[0].kind}" if running else busy[0]
            raise FstkError(f"{ep} is running on this machine ({what}). Stop it on the Queue tab first; it carries "
                            "on from where it stopped on the machine that takes it over.")
        out = tree.handoff(ep, to=to, actor=actor, note=note, send_media=send_media, via=via)
        if send_media and via == "direct":
            out["serving"] = self.start_media_server()
        dropped = store.drop_episode(ep.canonical)          # its waiting items would only stop at "handed off"
        if dropped:
            LOG_SETTINGS.info("handoff %s: %d waiting queue item(s) removed", ep, dropped)
        return {**out, "queue_items_removed": dropped}

    # ---------------------------------------------------------------- media sent directly (ADR 0014)
    def start_media_server(self) -> dict:
        """Offer this machine's direct hand-offs over the network (idempotent). Returns the published address."""
        from fstk.workspace.direct import MediaServer, publish_address

        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        server = getattr(self, "_media_server", None)
        if server is None:
            server = MediaServer(tree.serve_lookup, device=tree.device)
            server.start()
            self._media_server = server
            LOG_SETTINGS.info("media server listening on port %d", server.port)
        return publish_address(tree.own_device_dir(), device=tree.device, port=server.port)

    def media_server_sending(self) -> list[dict]:
        """Files another machine is fetching from this one right now (a direct hand-off)."""
        server = getattr(self, "_media_server", None)
        return server.sending() if server is not None else []

    def stop_media_server(self) -> None:
        from fstk.workspace.direct import withdraw_address

        server = getattr(self, "_media_server", None)
        if server is None:
            return
        server.stop()
        self._media_server = None
        tree = self.shared_tree()
        if tree is not None:
            withdraw_address(tree.own_device_dir())

    def standing_direct_handoffs(self) -> list[EpisodeId]:
        tree = self.shared_tree()
        return tree.standing_direct() if tree is not None else []

    def handoff_record(self, episode: str | EpisodeId) -> dict | None:
        """This machine's standing hand-off of the episode, with ``taken_by`` (machines that adopted it)."""
        tree = self.shared_tree()
        if tree is None:
            return None
        ep = EpisodeId.parse(str(episode))
        doc = tree.handoff_record(ep)
        return None if doc is None else {**doc, "taken_by": tree.adopted_by(ep)}

    def reclaim(self, episode: str | EpisodeId, *, actor: str) -> None:
        """Take back a hand-off nobody has adopted yet: the episode runs here again, its transfer copies go."""
        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        tree.reclaim(EpisodeId.parse(str(episode)), actor=actor)

    def media_gib(self, episode: str | EpisodeId) -> float:
        """GiB of the episode's media present on this machine that the work left needs (artifacts, and the captures
        until the episode is stacked): what a hand-off would send."""
        tree = self.shared_tree()
        if tree is None:
            return 0.0
        rows = tree.media_inventory(EpisodeId.parse(str(episode)))
        return sum(int(r.get("bytes") or 0) for r in rows if r.get("present") and r.get("needed", True)) / 2**30

    def stage_media(self, episode: str | EpisodeId, *, progress=None, cancel=None) -> dict:
        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        return tree.stage_media(EpisodeId.parse(str(episode)), progress=progress, cancel=cancel)

    def bring_media(self, episode: str | EpisodeId, *, progress=None, cancel=None) -> dict:
        tree = self.shared_tree()
        if tree is None:
            raise FstkError(self.shared_problem)
        return tree.bring_media(EpisodeId.parse(str(episode)), progress=progress, cancel=cancel)

    def was_adopted(self, episode: str | EpisodeId) -> bool:
        from fstk.workspace.shared import ADOPTED_MARKER

        return (self.profile.episode_state_dir(EpisodeId.parse(str(episode))) / ADOPTED_MARKER).is_file()

    def frozen_reason(self, episode: str | EpisodeId) -> str | None:
        from fstk.workspace.shared import frozen_reason

        return frozen_reason(self.profile, EpisodeId.parse(str(episode)))

    def peers(self) -> list[str]:
        tree = self.shared_tree()
        return tree.peers() if tree else []

    def local_status(self, entry):
        from fstk.catalog.index import local_status

        return local_status(entry, self.profile)

    def existing_for_catalog(self, entry) -> EpisodeId | None:
        from fstk.workspace.episodes import existing_for_catalog

        return existing_for_catalog(self.profile, entry)

    def create_from_catalog(self, entry, *, actor: str, existing: str = "error", downloads_base: str = "") -> EpisodeId:
        from fstk.workspace.episodes import create_from_catalog

        return create_from_catalog(self.profile, entry, actor=actor, catalog_summary=self.catalog().summary(),
                                   existing=existing, downloads_base=downloads_base or None).load().episode

    def create_pair(self, first, second, *, actor: str, existing: dict | None = None,
                    downloads_base: str = "") -> tuple[EpisodeId, EpisodeId]:
        from fstk.workspace.episodes import create_pair

        return create_pair(self.profile, first, second, actor=actor, catalog_summary=self.catalog().summary(),
                           existing=existing, downloads_base=downloads_base or None)

    def folder_identity(self, folder: str | Path):
        """What a capture folder's names say is on it (a ``ProjectName``), or None: the person names it (ADR 0015)."""
        from fstk.workspace.episodes import folder_identity

        return folder_identity(folder)

    def named_series(self) -> dict[str, str]:
        """Series the person named on this computer (code → name), for the naming window's list."""
        out: dict[str, str] = {}
        for ep in self.episodes():
            if ep.is_film or ep.series in ("DS9", "VOY", "TNG"):
                continue
            try:
                ident = self.workspace(ep).store.load().doc["sources"].get("identity") or {}
            except (FstkError, OSError, ValueError):
                continue
            if ident.get("series_name"):
                out.setdefault(ep.series, ident["series_name"])
        return out

    def existing_for_local(self, folder: str | Path, name=None) -> EpisodeId | None:
        from fstk.workspace.episodes import existing_for_local

        return existing_for_local(self.profile, folder, name)

    def create_from_local(self, folder: str | Path, *, actor: str, existing: str = "error", name=None) -> EpisodeId:
        from fstk.workspace.episodes import create_from_local

        return create_from_local(self.profile, folder, actor=actor, existing=existing, name=name).load().episode

    def write_intake_plan(self, episode: str | EpisodeId, *, include_stack_reference: bool = True) -> Path:
        from fstk.core.fsio import atomic_write_json
        from fstk.workflow.plans import expects_efm, intake_plan

        self.localize_adopted(episode)
        ws = self.workspace(episode)
        m = ws.store.load()
        from fstk.stages.rfdecode import decoded, is_rf_project

        plan = intake_plan(m.episode, download=bool(m.doc["sources"].get("archive_item")),
                           include_stack_reference=include_stack_reference, include_efm=expects_efm(m),
                           rf_decode=is_rf_project(m) and not decoded(m))
        resume = self.resumable_job(episode, plan)
        if resume is not None:
            return resume
        self.record_lossless_choice(episode)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def record_lossless_choice(self, episode: str | EpisodeId, *, actor: str = "app") -> bool:
        """A new intake starts: the episode takes the app's lossless-intermediate setting as it is now, and keeps it
        whatever the setting becomes later, until its next intake starts."""
        want = bool(self.app_prefs().get("lossless_intermediate"))
        ws = self.workspace(episode)
        if ws.store.load().get("mode.lossless_intermediate") is want:
            return want
        with ws.store.transaction(by=actor, reason="intake started: lossless intermediate "
                                                   + ("on" if want else "off") + " (the app's setting now)") as m:
            m.set("mode.lossless_intermediate", want, by=actor, note="taken from the app setting when intake started")
        return want

    def write_delivery_plan(self, episode: str | EpisodeId) -> Path:
        """Everything after intake (``workflow.plans.delivery_plan``)."""
        from fstk.core.fsio import atomic_write_json
        from fstk.workflow.plans import delivery_plan
        from fstk.workspace.dvd import approve_no_dvd

        self.localize_adopted(episode)
        ws = self.workspace(episode)
        approve_no_dvd(ws.store, "app")      # an episode marked "no DVD" before CP185 lacked the route's approval
        plan = delivery_plan(ws.store.load())
        resume = self.resumable_job(episode, plan)
        if resume is not None:
            return resume
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def programme_start_needed(self, episode: str | EpisodeId) -> bool:
        """The person can choose where this project's programme starts (no DVD; for Star Trek it is asked only when
        the opening pack and the fade-up rule find no start)."""
        from fstk.stages.programme_start import offers_choice

        ws = self.workspace(episode)
        return offers_choice(ws.episode, ws.store.load())

    def letterbox_offered(self, episode: str | EpisodeId) -> bool:
        """The letterbox crop is offered: not Star Trek, no DVD."""
        from fstk.stages.programme_start import needs_choice

        ws = self.workspace(episode)
        return needs_choice(ws.episode, ws.store.load())

    def programme_start_view(self, episode: str | EpisodeId) -> dict[str, Any]:
        """What the "Where does the programme start?" window shows: the thumbnails (``[{second, master_frame,
        path}]``, empty until the step has made them) and the choice on record (or None)."""
        from fstk.stages.programme_start import INDEX, THUMB_DIR

        ws = self.workspace(episode)
        folder = self.profile.root("evidence", ws.episode) / THUMB_DIR
        thumbs: list[dict[str, Any]] = []
        with contextlib.suppress(OSError, ValueError):
            doc = json.loads((folder / INDEX).read_text(encoding="utf-8"))
            thumbs = [{**row, "path": str(folder / row["file"])} for row in doc.get("thumbs", [])
                      if (folder / row["file"]).is_file()]
        from fstk.workspace.sides import starts_at_a_side_change

        m = ws.store.load()
        return {"thumbs": thumbs, "chosen": m.get("video.programme_start", None),
                "later_side": starts_at_a_side_change(m)}

    def write_programme_start_plan(self, episode: str | EpisodeId, start: str | int | None) -> Path:
        """The delivery plan with the person's programme start on its ``programme-start`` step: it records the choice
        and carries on with the delivery (finished steps of earlier delivery jobs are kept). ``start`` None: no
        choice, the step runs as planned (makes the thumbnails, or for Star Trek finds the start by its own rule),
        so the person is never shown an empty window."""
        from fstk.core.fsio import atomic_write_json
        from fstk.stages.programme_start import parse_start
        from fstk.workflow.engine import validate_plan
        from fstk.workflow.plans import delivery_plan

        start = None if start is None else parse_start(start)
        self.localize_adopted(episode)
        ws = self.workspace(episode)
        plan = delivery_plan(ws.store.load())
        steps = [s for s in plan["steps"] if s["stage"] == "programme-start"]
        if not steps:
            raise FstkError(f"{ws.episode}: its programme start is not chosen by hand (Star Trek, or a DVD finds it)")
        from fstk.core.timeutil import utc_now_iso

        steps[0]["params"] = {} if start is None else {"start": start, "chosen_utc": utc_now_iso()}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def sound_choice_view(self, episode: str | EpisodeId) -> dict[str, Any]:
        """What the sound choice offers: ``available`` (digital/analogue), the analogue capture, the choice on record."""
        from fstk.stages.soundtracks import captures_with_analogue, has_digital, needs_sound_step

        m = self.workspace(episode).store.load()
        available = (["digital"] if has_digital(m) else []) + (["analogue"] if captures_with_analogue(m) else [])
        return {"offered": needs_sound_step(m.episode, m), "available": available,
                "chosen": m.get("audio.sound_tracks", None)}

    def write_sound_plan(self, episode: str | EpisodeId, choice: str) -> Path:
        """The delivery plan with the person's sound choice (digital, analogue or all) on its ``sound`` step."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_now_iso
        from fstk.stages.soundtracks import parse_choice
        from fstk.workflow.engine import validate_plan
        from fstk.workflow.plans import delivery_plan

        choice = parse_choice(choice)
        self.localize_adopted(episode)
        ws = self.workspace(episode)
        plan = delivery_plan(ws.store.load())
        steps = [s for s in plan["steps"] if s["stage"] == "sound-tracks"]
        if not steps:
            raise FstkError(f"{ws.episode}: there is no sound to choose (one kind of sound, or a DVD episode)")
        steps[0]["params"] = {"choice": choice, "chosen_utc": utc_now_iso()}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def programme_end_needed(self, episode: str | EpisodeId) -> bool:
        """A side that another side follows: the person chooses where it ends (ADR 0017)."""
        from fstk.stages.programme_end import needs_end_choice

        ws = self.workspace(episode)
        return needs_end_choice(ws.episode, ws.store.load())

    def programme_end_view(self, episode: str | EpisodeId) -> dict[str, Any]:
        """The side's last-two-minutes thumbnails (``[{second, master_frame, before_end_s, path}]``) and the choice."""
        from fstk.stages.programme_end import INDEX, THUMB_DIR

        ws = self.workspace(episode)
        folder = self.profile.root("evidence", ws.episode) / THUMB_DIR
        thumbs: list[dict[str, Any]] = []
        with contextlib.suppress(OSError, ValueError):
            doc = json.loads((folder / INDEX).read_text(encoding="utf-8"))
            thumbs = [{**row, "path": str(folder / row["file"])} for row in doc.get("thumbs", [])
                      if (folder / row["file"]).is_file()]
        return {"thumbs": thumbs, "chosen": ws.store.load().get("video.programme_end", None)}

    def write_programme_end_plan(self, episode: str | EpisodeId, end: str | int | None) -> Path:
        """The delivery plan with the person's side end on its ``programme-end`` step (None: no choice, the step makes
        its thumbnails first)."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_now_iso
        from fstk.stages.programme_end import parse_end
        from fstk.workflow.engine import validate_plan
        from fstk.workflow.plans import delivery_plan

        end = None if end is None else parse_end(end)
        self.localize_adopted(episode)
        ws = self.workspace(episode)
        plan = delivery_plan(ws.store.load())
        steps = [s for s in plan["steps"] if s["stage"] == "programme-end"]
        if not steps:
            raise FstkError(f"{ws.episode}: no other side follows this one")
        steps[0]["params"] = {} if end is None else {"end": end, "chosen_utc": utc_now_iso()}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def rf_view(self, episode: str | EpisodeId) -> dict[str, Any]:
        """A project of raw RF captures (ADR 0019): its folder, files and sizes, the video system (recorded, or what
        the names say), and whether every capture is decoded."""
        from fstk.stages.rfdecode import decoded, is_rf_project, rf_files, system_from_names

        m = self.workspace(episode).store.load()
        if not is_rf_project(m):
            return {"rf": False}
        folder = Path(m.doc["sources"]["rf_folder"])
        files = [(p.name, p.stat().st_size) for p in rf_files(folder)] if folder.is_dir() else []
        return {"rf": True, "folder": str(folder), "files": files, "bytes": sum(b for _, b in files),
                "system": m.get("mode.rf_system"), "named": system_from_names([n for n, _ in files]),
                "decoded": decoded(m), "kept": bool((m.doc["sources"].get("rf") or {}).get("kept_by")),
                "ac3": m.get("mode.rf_ac3") is True}

    def set_rf_ac3(self, episode: str | EpisodeId, on: bool, *, actor: str) -> None:
        """NTSC raw RF: decode the disc's Dolby Digital (AC-3) too, as the 5.1 track. On after a decode, the next
        intake decodes the RF again with it."""
        ws = self.workspace(episode)
        m = ws.store.load()
        if on and m.get("mode.rf_system") == "PAL":
            raise FstkError("Dolby Digital (AC-3) RF is on NTSC discs only")
        with ws.store.transaction(by=actor, reason=f"Dolby Digital (AC-3) {'on' if on else 'off'}") as m:
            m.set("mode.rf_ac3", bool(on), by=actor, note="Episode › Dolby Digital (AC-3) on this disc")

    def keep_rf_captures(self, episode: str | EpisodeId, *, actor: str) -> None:
        """The person keeps the decoded RF captures: the app stops offering to delete them (the menu item stays)."""
        ws = self.workspace(episode)
        with ws.store.transaction(by=actor, reason="decoded RF captures kept") as m:
            sources = dict(m.doc.get("sources") or {})
            sources["rf"] = {**(sources.get("rf") or {}), "kept_by": actor}
            m.set_sources(sources)

    def set_rf_system(self, episode: str | EpisodeId, system: str, *, actor: str) -> None:
        if system not in ("NTSC", "PAL"):
            raise FstkError(f"the video system is NTSC or PAL, not {system!r}")
        ws = self.workspace(episode)
        with ws.store.transaction(by=actor, reason=f"RF captures are {system}") as m:
            m.set("mode.rf_system", system, by=actor, note="the person's answer (Episode › Video system…)")

    def delete_rf_captures(self, episode: str | EpisodeId, *, actor: str) -> tuple[list[str], int]:
        """Delete the project's raw RF captures once every one is decoded (the person asked, in the app); returns the
        names and the bytes freed. Refused while any is not decoded."""
        from fstk.stages.rfdecode import decoded, rf_files

        ws = self.workspace(episode)
        m = ws.store.load()
        if not decoded(m):
            raise FstkError("the RF captures are not all decoded yet: they are kept")
        folder = Path(m.doc["sources"]["rf_folder"])
        names, freed = [], 0
        for p in rf_files(folder):
            size = p.stat().st_size
            p.unlink()
            names.append(p.name)
            freed += size
        with ws.store.transaction(by=actor, reason=f"deleted {len(names)} decoded RF capture(s)") as m:
            sources = dict(m.doc.get("sources") or {})
            sources["rf"] = {**(sources.get("rf") or {}), "deleted": names, "deleted_by": actor,
                             "deleted_bytes": freed}
            m.set_sources(sources)
        LOG_SETTINGS.info("rf-deleted episode=%s files=%d bytes=%d by=%s", ws.episode, len(names), freed, actor)
        return names, freed

    def letterbox_crop(self, episode: str | EpisodeId) -> bool:
        return self.workspace(episode).store.load().get("mode.letterbox_crop") is True

    def set_letterbox_crop(self, episode: str | EpisodeId, on: bool, *, actor: str) -> None:
        """Cut (or keep) the letterbox bars: recorded, and written to the file video-quality reads, so the next
        delivery measures the picture again (and everything after it is redone)."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_now_iso
        from fstk.stages.quality import LETTERBOX_FILE

        ws = self.workspace(episode)
        with ws.store.transaction(by=actor, reason="letterbox bars " + ("cut" if on else "kept")) as m:
            m.set("mode.letterbox_crop", bool(on), by=actor, note="Episode › Crop the letterbox bars")
        folder = self.profile.root("reports", ws.episode)
        folder.mkdir(parents=True, exist_ok=True)
        atomic_write_json(folder / LETTERBOX_FILE, {"schema": "fstk-letterbox-choice-v1", "crop": bool(on),
                                                    "by": actor, "utc": utc_now_iso()})

    def splits_needed(self, episode: str | EpisodeId) -> bool:
        """Several episodes on this side: the person keeps or picks where each starts (ADR 0018)."""
        from fstk.stages.splits import needs_splits

        ws = self.workspace(episode)
        return needs_splits(ws.episode, ws.store.load())

    def splits_view(self, episode: str | EpisodeId) -> dict[str, Any]:
        """The suggested episode starts with the thumbnails around each (``changes``: [{change, suggested,
        suggested_s, thumbs: [{master_frame, seconds, path}]}]), the episode count and the choice on record."""
        from fstk.stages.splits import INDEX, THUMB_DIR, episodes_on_side

        ws = self.workspace(episode)
        folder = self.profile.root("evidence", ws.episode) / THUMB_DIR
        changes: list[dict[str, Any]] = []
        with contextlib.suppress(OSError, ValueError):
            doc = json.loads((folder / INDEX).read_text(encoding="utf-8"))
            changes = [{**c, "thumbs": [{**t, "path": str(folder / t["file"])} for t in c["thumbs"]
                                        if (folder / t["file"]).is_file()]} for c in doc.get("changes", [])]
        m = ws.store.load()
        return {"episodes": episodes_on_side(m), "changes": changes, "chosen": m.get("video.splits", None)}

    def write_splits_plan(self, episode: str | EpisodeId, *, points: list[int] | None = None, accept: bool = False,
                          near: list[float] | None = None) -> Path:
        """The delivery plan with the person's episode starts (master frames), "keep the suggested points", or times
        to look near, on its ``episode-splits`` step."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_now_iso
        from fstk.workflow.engine import validate_plan
        from fstk.workflow.plans import delivery_plan

        self.localize_adopted(episode)
        ws = self.workspace(episode)
        plan = delivery_plan(ws.store.load())
        steps = [s for s in plan["steps"] if s["stage"] == "episode-splits"]
        if not steps:
            raise FstkError(f"{ws.episode}: one episode on this side, nothing to split")
        params: dict[str, Any] = {"chosen_utc": utc_now_iso()}
        if points is not None:
            params["points"] = [int(p) for p in points]
        elif accept:
            params["accept"] = True
        if near:
            params["near"] = [float(t) for t in near]
        steps[0]["params"] = params
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def picture_choice_view(self, episode: str | EpisodeId) -> dict[str, Any]:
        """What the picture choice offers (ADR 0016): whether the project has the step, the choice on record, the
        recommendation and why (from the cadence report, when it exists), and each choice's rate label."""
        from fstk.media.rates import PICTURES, rates_for
        from fstk.stages.picture import needs_picture_step, recommendation

        ws = self.workspace(episode)
        m = ws.store.load()
        cadence = None
        if m.artifact("cadence_summary"):
            p = self.profile.root("reports", ws.episode) / m.artifact("cadence_summary")["name"]
            with contextlib.suppress(OSError, ValueError):
                cadence = json.loads(p.read_text(encoding="utf-8"))
        system = m.get("video.system")
        recommended, ask, why = recommendation(system, cadence) if cadence else ("film", False, "")
        return {"offered": needs_picture_step(m.episode, m), "chosen": m.get("mode.picture"),
                "recommended": recommended, "ask": ask, "why": why, "system": system or "NTSC",
                "labels": {p: rates_for(system, p).label for p in PICTURES}}

    def write_picture_plan(self, episode: str | EpisodeId, choice: str) -> Path:
        """The delivery plan with the person's picture choice (film, video or interlaced) on its ``picture`` step."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_now_iso
        from fstk.stages.picture import parse_choice
        from fstk.workflow.engine import validate_plan
        from fstk.workflow.plans import delivery_plan

        choice = parse_choice(choice)
        self.localize_adopted(episode)
        ws = self.workspace(episode)
        plan = delivery_plan(ws.store.load())
        steps = [s for s in plan["steps"] if s["stage"] == "picture"]
        if not steps:
            raise FstkError(f"{ws.episode}: its picture is NTSC film (Star Trek, or the DVD route)")
        steps[0]["params"] = {"choice": choice, "chosen_utc": utc_now_iso()}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def resumable_job(self, episode: str | EpisodeId, plan: dict[str, Any]) -> Path | None:
        """The saved plan of an unfinished job with exactly these steps, to resume instead of starting over.

        PC-A 2026-11-23: after a failed delivery, Run to delivery made a new job, which re-checked the finished
        stack master (a 48-minute decode-count over the network) and redid every finished step. Resuming keeps them:
        the engine re-verifies their files by fingerprint. Of several candidates the one furthest along wins (then
        the newest); jobs that are finished, or running in another window, are never picked."""
        def shape(steps) -> str:                               # disk estimates move as measurements arrive
            return json.dumps([{**st, "params": {k: v for k, v in (st.get("params") or {}).items()
                                                 if k not in ("planned_gib", "estimate_basis")}}
                               for st in steps or []], sort_keys=True)

        want = shape(plan["steps"])
        prefix = plan["job"].rsplit("-", 1)[0]               # e.g. "delivery-ds9-s01e20"
        best: tuple[int, str, Path, set] | None = None
        finished: dict[str, int] = {}  # finished jobs of this kind and their passed steps (carry-over donors)
        for job in self.jobs(episode):
            if not job.startswith(prefix + "-"):
                continue
            try:
                steps = self.job_state(episode, job).get("steps", {})
            except (OSError, ValueError, FstkError):
                continue
            done = sum(1 for st in steps.values() if st.get("status") == "passed")
            if steps and done == len(steps):
                finished[job] = done
            saved = self.job_plan(episode, job)
            if saved is None or shape(saved.get("steps")) != want:
                continue
            if done == len(steps) or self.job_runner(episode, job):
                continue
            donors = {st.get("carried_from") for st in steps.values()} - {None}
            key = (done, job, self.job_plan_path(episode, job), donors)
            if best is None or key[:2] > best[:2]:
                best = key
        if best is not None and any(finished.get(d, 0) > best[0] for d in best[3]):
            # a finished job has more done than the unfinished one: a new job takes its steps over instead (CP161,
            # Flex 2026-12-08: a half-run job that had re-run retime was resumed, so remux, QC and the encode ran
            # again, when a new job could carry all fifteen finished steps over and only join the parts)
            return None
        return best[2] if best else None

    @classmethod
    def load(cls, path: str | Path | None = None) -> Services:
        return cls(Profile.load(path))

    def workspace(self, episode: str | EpisodeId) -> EpisodeWorkspace:
        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(episode)
        return EpisodeWorkspace(self.profile, ep)

    # ---------------------------------------------------------------- DVD reference
    def dvd_status(self, episode: str | EpisodeId) -> dict:
        """``{"state": "set"|"none"|"unset", "path": ...}`` for the episode's DVD reference."""
        from fstk.workspace.dvd import dvd_status

        return dvd_status(self.workspace(episode).store.load())

    def dvd_search(self, episode: str | EpisodeId, folder: str | Path | None = None, *,
                   any_video: bool = False) -> list[Path]:
        """Candidate DVD files: named with the episode code under ``folder`` (default: the profile's dvd_root)."""
        from fstk.workspace.dvd import find_dvd

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(episode)
        root = folder or (self.profile.sources or {}).get("dvd_root") or ""
        return find_dvd(Path(root), ep.code, any_video=any_video) if root else []

    def set_dvd_root(self, folder: str | Path | None) -> bool:
        """Remember ``folder`` as the profile's DVD rips folder (what Settings → Folders edits). True if it changed."""
        from fstk.config.profile import change_sources

        return bool(change_sources(self.profile, {"dvd_root": str(folder) if folder else None}))

    def set_dvd(self, episode: str | EpisodeId, file: str | Path | None, actor: str) -> str | None:
        """Record the DVD file for this episode, or ``None`` for "no DVD (LD-only route)". For a linked pair (a special
        extended episode) the other part gets the same choice when it has none yet: the DVD carries both parts."""
        from fstk.workspace.dvd import dvd_status, record_dvd
        from fstk.workspace.episodes import partner_of

        store = self.workspace(episode).store
        out = record_dvd(store, actor, file)
        partner = partner_of(store.load())
        if partner is not None:
            other = self.workspace(partner).store
            if other.exists() and dvd_status(other.load())["state"] == "unset":
                record_dvd(other, actor, file)
        return out

    # ---------------------------------------------------------------- DVD opening packs
    def opening_pack_target(self, episode: str | EpisodeId) -> Path:
        """Where the Save icon on dvd-probe writes this episode's opening pack (the app's packaged packs)."""
        from fstk.media import opening_pack as packs

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(episode)
        return packs.pack_path(ep.series, ep.code)

    def save_opening_pack(self, episode: str | EpisodeId, *, force: bool = False, cancel=None) -> dict[str, Any]:
        """Make this episode's DVD opening pack from its DVD (ADR 0006): reuses dvd-alignment's DVD descriptors when
        they were made from this same file, otherwise decodes the DVD's first two minutes."""
        import numpy as np

        from fstk.media import opening_pack as packs
        from fstk.stages.alignment import _reusable

        ctx = self._ctx(episode)
        m = ctx.manifest
        if not m.artifact("dvd"):
            raise FstkError("this episode has no DVD file set")
        dvd = ctx.artifact_path("dvd", m)
        if not dvd.is_file():
            raise FstkError(f"the DVD file is not reachable: {dvd}")
        reuse = _reusable(ctx, "dvd_descriptors", dvd)
        desc = np.load(reuse, mmap_mode="r") if reuse else None
        ep = ctx.episode
        res = packs.export(ctx.tool("ffmpeg"), dvd, series=ep.series, code=ep.code, title=self.title(ep) or None,
                           descriptors=desc, out=self.opening_pack_target(ep), force=force, cancel=cancel)
        res["dvd"] = dvd
        return res

    # ---------------------------------------------------------------- browse
    def episodes(self) -> list[EpisodeId]:
        root = self.profile.data_root / "episodes"
        out = []
        if root.is_dir():
            for series_dir in sorted(p for p in root.iterdir() if p.is_dir()):
                for code_dir in sorted(p for p in series_dir.iterdir() if p.is_dir()):
                    if (code_dir / "manifest" / "manifest.json").is_file() \
                            and not (code_dir / "removed-from-list.json").is_file():
                        try:
                            out.append(EpisodeId.parse(f"{series_dir.name}:{code_dir.name}"))
                        except FstkError:
                            continue
        return out

    def manifest_rows(self, episode: str | EpisodeId, *, include_unset: bool = True) -> list[ValueRow]:
        m = self.workspace(episode).store.load()
        rows = []
        for fd in FIELDS:
            entry = m.entry(fd.key)
            if entry is None and not include_unset:
                continue
            value = entry["value"] if entry else None
            text = ("—" if entry is None else
                    value if isinstance(value, str) else json.dumps(value)[:120])
            rows.append(ValueRow(fd.key, fd.kind, text, fd.unit, (entry or {}).get("origin", ""),
                                 (entry or {}).get("by", ""), entry is not None, str((entry or {}).get("utc", "")),
                                 str((entry or {}).get("note", "") or "")))
        return rows

    def location_rows(self, episode: str | EpisodeId) -> list[ValueRow]:
        """Where this episode's files are on this machine, for the Details tab's "Locations" section: the DVD, the
        LaserDisc download folder, the working, output and data folders, and every file the pipeline has recorded
        (``paths.<name>``). The value is the path; "Set by" says where the path comes from, and a path that is not
        there on this machine says so. Derived from the same settings the stages use, so it is what a run uses."""
        from fstk.workspace.dvd import dvd_status

        ws = self.workspace(episode)
        ep = ws.episode
        m = ws.store.load()
        sources = m.doc.get("sources") or {}
        rows: list[ValueRow] = []

        def add(key: str, path, origin: str, by: str = "", *, note: str = "", kind: str = "folder") -> None:
            if path is None:
                rows.append(ValueRow(f"paths.{key}", "path", note or "—", "", origin, by, bool(note), "", ""))
                return
            p = Path(str(path))
            try:
                there = p.is_dir() if kind == "folder" else p.is_file()
            except OSError:
                there = False
            text = str(p) + ("" if there else f"   (no such {kind} on this machine yet)" if kind == "folder"
                             else "   (not on this machine)")
            rows.append(ValueRow(f"paths.{key}", "path", text, "", origin, by, True, "", note))

        dvd = dvd_status(m)
        if dvd["state"] == "set":
            add("dvd", dvd["path"], "episode", "DVD reference", kind="file")
        else:
            add("dvd", None, "episode", "DVD reference",
                note={"none": "none: LaserDisc only", "unfiled": "available, but no file recorded"}.get(
                    dvd["state"], ""))
        try:
            where = ("this episode's capture folder" if sources.get("downloads_override") else
                     "this episode's download folder" if sources.get("downloads_base") else
                     "Settings → Folders (downloads)")
            add("ld_downloads", self.profile.episode_downloads(ep, sources), "settings" if
                "Settings" in where else "episode", where)
        except (FstkError, OSError, ValueError):
            add("ld_downloads", None, "settings", "Settings → Folders (downloads)",
                note="not set: no downloads folder in Settings → Folders")
        add("working_folder", self.profile.root("work", ep).parent if not self.profile.roots.get("work")
            else self.profile.root("work", ep), "settings", "Settings → Folders (working media)")
        add("output_folder", self.profile.root("out", ep), "settings",
            "Settings → Folders (output)" if self.profile.roots.get("out") else "Settings → Folders (working media)")
        add("episode_data", ws.state_dir, "settings", "Settings → Folders (data)")
        for key, spec in sorted((m.doc.get("artifacts") or {}).items()):
            if key == "dvd" or not isinstance(spec, dict):
                continue
            try:
                path = Path(spec["path"]) if spec.get("path") else self.profile.root(spec["root"], ep) / spec["name"]
            except (FstkError, KeyError, OSError, ValueError):
                continue
            add(key, path, "fstk", "recorded by the pipeline", kind="file")
        return rows

    def title(self, episode: str | EpisodeId) -> str:
        return self.workspace(episode).store.load().title

    def jobs(self, episode: str | EpisodeId) -> list[str]:
        d = self.workspace(episode).state_dir / "plans"
        return sorted(p.name for p in d.iterdir() if (p / "state.json").is_file()) if d.is_dir() else []

    def intake_done(self, episode: str | EpisodeId) -> bool:
        """Intake has produced what delivery needs (the stack reference): the main Run button offers delivery."""
        m = self.workspace(episode).store.load()
        return m.is_set("stack.reference") or bool(m.artifact("stack_master"))

    def runs(self, episode: str | EpisodeId) -> list[tuple[str, str]]:
        """The episode's jobs, newest first, as (job id, label) for the run picker:
        "Delivery · 24 Nov 21:37 · 10 of 15 done"."""
        from datetime import UTC, datetime

        from fstk.workflow.progress import describe_job_state

        out = []
        for job in self.jobs(episode):
            try:
                state = self.job_state(episode, job)
            except (OSError, ValueError):
                continue
            kind = job.split("-", 1)[0]
            stamp = job.rsplit("-", 1)[-1]
            when = ""
            try:
                when = (datetime.strptime(stamp, "%Y%m%dt%H%M%S").replace(tzinfo=UTC).astimezone()
                        .strftime("%d %b %H:%M"))
            except ValueError:
                when = str(state.get("created_utc", ""))[:16]
            done = describe_job_state(state).split(" · ")[0].replace(" steps done", " done")
            out.append((state.get("created_utc", ""), job, f"{kind.title()} · {when} · {done}"))
        out.sort(reverse=True)
        return [(job, label) for _c, job, label in out]

    def run_blocker(self, episode: str | EpisodeId) -> str:
        """Why a new run of this episode is not started now ('' if it may be): it is already in this machine's queue
        (named by its place and step, ADR 0009), or another process here runs a job of it (an older window)."""
        from fstk.workflow.queue import HELD, QUEUED, RUNNING
        from fstk.workspace.removal import running_jobs

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(str(episode))
        item = self.queue_item(ep)
        if item is not None and item.status in (RUNNING, QUEUED, HELD):
            return self.describe_queue_item(item)
        mine = os.getpid()
        others = [r for r in running_jobs(self.profile, ep) if not re.search(rf"\(pid {mine}\b", r)]  # pid 1 ≠ pid 12
        if others:
            return (f"{ep} is being run by another FromStunToKill window or program: {'; '.join(others)}. Wait for it "
                    "to finish, or stop it there first.")
        return ""

    def describe_queue_item(self, item) -> str:
        """"DS9:S02E05 is in the queue: delivery, running (step: qc), place 1 of 3. …"."""
        from fstk.workflow.queue import RUNNING

        store = self.queue_store()
        open_items = [i for i in store.items if i.status in ("queued", "running", "held")]
        place = next((n for n, i in enumerate(open_items, start=1) if i.id == item.id), None)
        what = {"intake": "intake", "delivery": "delivery", "reencode": "re-encode"}.get(item.kind, "work")
        state = ("waiting its turn" + (f" ({item.step})" if item.step else "")
                 if item.status == RUNNING and getattr(item, "waiting_turn", False)
                 else "running" + (f" ({item.step})" if item.step else "") if item.status == RUNNING else
                 "waiting for an earlier item" if item.status == "held" else "waiting its turn")
        where = f", place {place} of {len(open_items)}" if place else ""
        return (f"{item.episode} is already in the queue: {what}, {state}{where}. Its progress is on the Progress "
                "tab; pause, stop or move it on the Queue tab.")

    def queue_item(self, episode: str | EpisodeId):
        """The queue item that speaks for this episode now, or None.

        The running item first, then one that stopped and needs attention, then one still waiting. A finished
        item is left to the saved job state (that is where its result is read from)."""
        from fstk.workflow.queue import ATTENTION, DONE, QUEUED, RUNNING

        store = self.queue_store()
        store.sync()
        ep = str(EpisodeId.parse(str(episode)))
        mine = [i for i in store.items if i.episode == ep and i.status != DONE]
        for wanted in ((RUNNING,), ATTENTION, (QUEUED, "held")):
            for item in mine:
                if item.status in wanted:
                    return item
        return None

    def episode_status(self, episode: str | EpisodeId) -> tuple[str, str]:
        """(short status, tone) for the episode list: needs you · <step> failed · running (the queue's live %) ·
        delivered · N of M."""
        from fstk.ui.step_help import step_name
        from fstk.workflow.progress import STATUS_WORDS, worst_first

        if self.frozen_reason(episode):
            return "handed off", "quiet"
        if self.pending_reviews(episode):
            return "needs you", "info"
        queued = self.queue_item(episode)
        if queued is not None:
            from fstk.workflow.queue import FAILED, QUEUED, REVIEW, RUNNING, STATUS_TEXT

            if queued.status == RUNNING and queued.waiting_turn:      # started, but its next step waits its turn
                return f"{queued.kind} waiting", "quiet"
            if queued.status == RUNNING:
                # progress/step are live only in the window that runs the queue; another window knows just "running"
                pct = f" {queued.progress:.0%}" if (queued.progress > 0 or queued.step) else ""
                return f"running {queued.kind}{pct}", "busy"
            if queued.status == REVIEW:
                return "needs you", "info"
            if queued.status in (FAILED, "blocked", "stopped"):
                return f"{queued.kind} {STATUS_TEXT[queued.status].lower()}", \
                    ("bad" if queued.status == FAILED else "warn")
            if queued.status in (QUEUED, "held"):
                return "waiting in queue", "quiet"
        jobs = self.jobs(episode)
        if not jobs:
            return "not started", "quiet"
        states = []
        for job in jobs:
            with contextlib.suppress(OSError, ValueError):
                states.append((self.job_state(episode, job), job))
        if not states:
            return "not started", "quiet"
        current = self.current_job(episode)
        state, job = next(((s, j) for s, j in states if j == current), None) or \
            max(states, key=lambda x: x[0].get("created_utc", ""))
        steps = state.get("steps") or {}
        if self.job_runner(episode, job):
            return "running", "busy"
        plan = self.job_plan(episode, job) or {"steps": []}
        stage_of = {s["id"]: s["stage"] for s in plan["steps"]}
        bad = worst_first(list(steps), lambda k: steps[k].get("status"))
        if bad:
            st = steps[bad[0]]["status"]
            return f"{step_name(stage_of.get(bad[0], bad[0]), bad[0])} {STATUS_WORDS[st]}", \
                ("bad" if st == "failed" else "warn")
        done = sum(1 for st in steps.values() if st.get("status") == "passed")
        if steps and done == len(steps):
            return ("delivered" if job.startswith(("delivery", "reencode")) else "intake done"), "good"
        return f"{done} of {len(steps)} steps", "quiet"

    def job_state(self, episode: str | EpisodeId, job: str) -> dict[str, Any]:
        path = self.workspace(episode).job_dir(job) / "state.json"
        # A run replaces this file atomically while the GUI polls it; a brief sharing violation is not an error
        # (CP150: a queue event read it mid-replace and took the window down).
        return read_json(path, attempts=20, delay=0.05)

    # ---------------------------------------------------------------- reviews
    def pending_reviews(self, episode: str | EpisodeId) -> list[PendingReview]:
        """Reviews waiting for a decision: one per kind of review, the one with the newest evidence.

        Several jobs of one episode share its files, so a review only counts while the newest evidence for it is
        still waiting. When a later job has already settled that stage (passed it, or is itself waiting on it), an
        older job's waiting review is out of date and is not offered: approving it would resume a job whose work
        the newer run has replaced (seen on the Mac, 2026-11-23 and 2026-11-28)."""
        newest: dict[str, tuple[tuple[str, str], PendingReview | None]] = {}
        for when, review, p in self._review_steps(episode):
            if review not in newest or when > newest[review][0]:
                newest[review] = (when, p)
        return [p for _when, p in sorted(newest.values(), key=lambda v: v[0]) if p is not None]

    def _review_steps(
            self, episode: str | EpisodeId) -> list[tuple[tuple[str, str], str, PendingReview | None]]:
        """Every step that settled a review, as (when, review, the review to offer or None when it is settled).

        Only ``awaiting-review`` and ``passed`` steps count: a step that never ran, failed, is blocked or is stale
        has no evidence of its own and must not hide an older job's review."""
        out = []
        for job in self.jobs(episode):
            try:
                state = self.job_state(episode, job)
                steps = state.get("steps") or {}
            except (OSError, ValueError, FstkError) as exc:
                # A state file being replaced as this tick scans it must not take the window down; the next queue
                # event rebuilds the list (CP150).
                LOG_SETTINGS.warning("review scan skipped %s job %s: %s", episode, job, exc)
                continue
            for sid, st in steps.items():
                if st.get("status") not in ("awaiting-review", "passed"):
                    continue
                stage_id = st.get("stage")
                if not stage_id:
                    try:
                        stage_id = self._stage_of(episode, job, sid)
                    except (OSError, ValueError, FstkError, KeyError):
                        continue             # its plan could not be read this tick; the next one may
                try:
                    stage = get_stage(stage_id)
                except FstkError:
                    continue                 # a stage this version no longer has cannot be reviewed
                if not stage.review:
                    continue
                when = (str(st.get("finished_utc") or state.get("created_utc") or ""), job)
                review = None
                if st.get("status") == "awaiting-review" and self._decided_since(episode, stage.review, job, sid,
                                                                                 st.get("finished_utc")):
                    # a decision for this very step is on record; the run applies it when it next looks (the Mac,
                    # 2026-12-02: still listed after approval, then approved twice while retime waited unseen)
                    pass
                elif st.get("status") == "awaiting-review":
                    review = PendingReview(job, sid, stage_id, stage.review,
                                           tuple(fp["path"] for fp in st.get("outputs", [])),
                                           st.get("review_detail", ""))
                out.append((when, stage.review, review))
        return out

    def approved_not_continued(self, episode: str | EpisodeId) -> list[tuple[str, str, str]]:
        """(job, step, stage) of review steps approved but still waiting: the approval is recorded, and the run that would
        apply it has not run since (the app was closed right after, or, before CP136, the QC window's approval did
        not continue the job: S02E11 2026-12-02). The newest job only."""
        out = []
        for job in self.jobs(episode):
            try:
                state = self.job_state(episode, job)
            except (FstkError, OSError, ValueError):
                continue
            for sid, st in state["steps"].items():
                if st.get("status") != "awaiting-review":
                    continue
                try:
                    stage = get_stage(st.get("stage") or self._stage_of(episode, job, sid))
                except FstkError:
                    continue
                if stage.review and self._decided_since(episode, stage.review, job, sid, st.get("finished_utc")):
                    out.append((job, sid, stage.id))
        return out[-1:]

    def _decided_since(self, episode, review: str, job: str, sid: str, since) -> bool:
        """This job's step was approved since it was put up for review (the newest decision is an approval)."""
        from datetime import datetime

        def when(text) -> datetime | None:
            try:
                return datetime.fromisoformat(str(text))
            except ValueError:
                return None

        start = when(since) if since else None
        try:
            rows = self.workspace(episode).approvals.history(review)
        except FstkError:
            return False
        latest = None
        for doc in rows:
            extra = doc.get("extra") or {}
            if extra.get("job") != job or extra.get("step") != sid:
                continue
            at = when(doc.get("utc"))
            since_review = start is None or (at is not None and at.tzinfo and start.tzinfo and at >= start)
            newer = latest is None or (at is not None and latest[0] is not None and at >= latest[0])
            if since_review and newer:
                latest = (at, doc.get("decision"))
        # an approval settles it; a rejection left for later can still be changed to an approval
        return latest is not None and latest[1] == "APPROVED"

    def _stage_of(self, episode, job: str, sid: str) -> str:
        plan_path = self.workspace(episode).job_dir(job) / "plan.json"
        if plan_path.is_file():
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            for s in plan["steps"]:
                if s["id"] == sid:
                    return s["stage"]
        raise FstkError(f"cannot find stage for step {sid!r} of job {job!r}")

    def decide(self, episode: str | EpisodeId, review: PendingReview, *, decision: str, note: str,
               actor: str) -> Path:
        """Record APPROVED/REJECTED for exactly the evidence the reviewer was shown."""
        ws = self.workspace(episode)
        evidence = [Path(p) for p in review.evidence]
        if not evidence:
            raise FstkError("this step produced no evidence files to review")
        path = ws.approvals.record(review=review.review, decision=decision, note=note, actor=actor,
                                   evidence=evidence, manifest=ws.store.load(),
                                   extra={"job": review.job, "step": review.step})
        self.last_cleanup = None
        if review.review == "delivery" and decision == "APPROVED":
            self.last_cleanup = self.clean_leftovers(episode, actor=actor)
        return path

    def final_file(self, episode: str | EpisodeId) -> Path | None:
        """The episode's final output (the remux's deliverable), or None before it is made."""
        ctx = self._ctx(episode)
        m = ctx.manifest
        key = m.get("deliverable.key") or "padfixed"
        if not m.artifact(key):
            return None
        try:
            return ctx.artifact_path(key, m)
        except FstkError:
            return None

    def final_output_approved(self, episode: str | EpisodeId) -> bool:
        """The newest job is a delivery (or re-encode) whose every step passed, the approval included."""
        return self.episode_status(episode)[0] == "delivered"

    def leftovers(self, episode: str | EpisodeId) -> list:
        """What ``clean_leftovers`` would delete now (``fstk.workspace.leftovers.Leftover``)."""
        from fstk.workspace.leftovers import find_leftovers

        ws = self.workspace(episode)
        return find_leftovers(self.profile, ws.episode, ws.store.load())

    def clean_leftovers(self, episode: str | EpisodeId, *, actor: str) -> dict[str, Any]:
        """Once the final output is approved: delete files of attempts that cannot be used again
        (``fstk.workspace.leftovers``), and keep a report of what went. Never raises: a refusal is reported."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_now_iso, utc_stamp
        from fstk.workspace.leftovers import remove_leftovers

        ws = self.workspace(episode)
        try:
            removed = remove_leftovers(self.profile, ws.episode, ws.store.load())
        except (FstkError, OSError) as exc:
            return {"removed": [], "bytes": 0, "error": str(exc)}
        doc = {"schema": "fstk-leftovers-removed-v1", "created_utc": utc_now_iso(), "episode": ws.episode.canonical,
               "by": actor, "why": "final output approved",
               "removed": [{"path": str(x.path), "why": x.why, "bytes": x.bytes} for x in removed],
               "bytes": sum(x.bytes for x in removed)}
        if removed:
            report = self.profile.root("reports", ws.episode) / f"leftovers-removed-{utc_stamp().lower()}.json"
            atomic_write_json(report, doc)
            doc["report"] = str(report)
        return doc

    # ---------------------------------------------------------------- captures after the stack
    def _busy_stages(self, episode: EpisodeId, passed: tuple[str, str] | None = None) -> set[str]:
        """Stages of this episode running right now (jobs whose lock a live process holds).

        ``passed``: (job, step id) of a step whose "passed" event has just been announced. The engine announces it
        before it saves the state file, so the file still says "running" for a few milliseconds; that step is not
        busy (CP153: the delete prompt asked in that gap and was told "stack-render is reading them right now")."""
        from fstk.workspace.removal import running_jobs

        busy: set[str] = set()
        for desc in running_jobs(self.profile, episode):
            job = desc.split(" (", 1)[0]
            with contextlib.suppress(OSError, ValueError):
                state = self.job_state(episode, job)
                plan = json.loads((self.workspace(episode).job_dir(job) / "plan.json").read_text(encoding="utf-8"))
                stage_of = {s["id"]: s["stage"] for s in plan.get("steps", [])}
                busy |= {stage_of.get(sid, sid) for sid, st in state.get("steps", {}).items()
                         if st.get("status") == "running" and (job, sid) != passed}
        return busy

    def capture_release(self, episode: str | EpisodeId, passed: tuple[str, str] | None = None):
        """Whether the episode's captures can be deleted now (``workspace.capture_release.ReleasePlan``).

        ``passed``: the (job, step id) a queue event has just announced as passed (see ``_busy_stages``)."""
        from fstk.workflow.queue import QUEUED, RUNNING
        from fstk.workspace.capture_release import plan_release

        ws = self.workspace(episode)
        ep = ws.episode
        with contextlib.suppress(Exception):
            self.queue_store().sync()
        intake_waiting = any(i.episode == ep.canonical and i.kind == "intake" and i.status in (QUEUED, RUNNING)
                             for i in self.queue_store().items)
        return plan_release(self.profile, ep, ws.store.load(), busy_stages=self._busy_stages(ep, passed),
                            intake_queued=intake_waiting)

    def capture_release_offer(self, episode: str | EpisodeId, passed: tuple[str, str] | None = None):
        """The release plan when the "Delete / Don't delete yet" prompt should appear: ready, and the person has not
        said "Don't delete yet" for this episode. Else None (the reason is logged: a prompt that never came used
        to leave nothing to find)."""
        from fstk.workspace.capture_release import decision

        plan = self.capture_release(episode, passed)
        if not plan.ready:
            LOG_SETTINGS.info("capture release not offered episode=%s: %s", episode, plan.why_not or "nothing to delete")
            return None
        if decision(self.workspace(episode).state_dir):
            LOG_SETTINGS.info("capture release not offered episode=%s: the person chose \"Don't delete yet\"", episode)
            return None
        return plan

    def redownload_gib(self, episode: str | EpisodeId) -> float:
        """GiB an intake would download again because the captures were deleted after the stack (0: none)."""
        from fstk.workspace.capture_release import capture_names, released_info

        try:
            ws = self.workspace(episode)
            m = ws.store.load()
            rec = released_info(m)
            if not rec:
                return 0.0
            folder = self.profile.episode_downloads(ws.episode, m.doc.get("sources") or {})
        except (FstkError, OSError, ValueError):
            return 0.0
        gone = [n for n in capture_names(m) if not (folder / n).is_file()]
        return float(rec.get("bytes") or 0) / 2**30 if gone else 0.0

    def defer_capture_release(self, episode: str | EpisodeId, *, actor: str) -> None:
        from fstk.workspace.capture_release import defer

        defer(self.workspace(episode).state_dir, actor=actor)

    def release_captures(self, episode: str | EpisodeId, *, actor: str):
        """Delete the captures the plan lists (checked again now) and record it. Returns ``Released``."""
        from fstk.workspace.capture_release import record, release

        plan = self.capture_release(episode)
        if not plan.ready:
            raise FstkError(f"the captures of {episode} are not deleted: {plan.why_not or 'nothing to delete'}")
        done = release(plan)
        ws = self.workspace(episode)
        if done.files:
            record(ws.store, ws.episode, done, actor=actor)
        LOG_SETTINGS.info("captures released episode=%s files=%d bytes=%d left=%d", ws.episode, len(done.files), done.bytes,
                 len(done.left))
        return done

    # ---------------------------------------------------------------- EFM capture review
    def _ctx(self, episode: str | EpisodeId, actor: str = "ui"):
        from fstk.stages.base import StageContext

        ws = self.workspace(episode)
        return StageContext(self.profile, ws.episode, ws.store, actor)

    def efm_comparison(self, episode: str | EpisodeId) -> dict[str, Any]:
        """Everything the EFM capture review shows: metrics, problems, the automatic pick, pads."""
        from fstk.stages.efm import _comparison, efm_captures
        from fstk.tools.orc import project_source_labels
        from fstk.tools.orc_efm import PARETO_METRICS, least_bad, parse_alignment_map, unique_pareto

        ctx = self._ctx(episode)
        m = ctx.manifest
        quality, problems, provs = _comparison(ctx, m)
        pads: dict[str, int] = {}
        pad_problem = ""
        try:
            order = project_source_labels(ctx.artifact_path("stack_project", m))
            pads = parse_alignment_map(m.require("stack.alignment_map"), order)
        except FstkError as exc:
            pad_problem = str(exc)
        auto = (unique_pareto(quality) or least_bad(quality)) if not problems else None
        best = {}
        for k in PARETO_METRICS:
            vals = [q.get(k) for q in quality.values() if isinstance(q.get(k), (int, float))]
            best[k] = min(vals) if vals else None
        return {"labels": [c["label"] for c in efm_captures(m)],
                "rows": [{"capture": label, **q} for label, q in quality.items()],
                "problems": problems, "auto": auto.capture if auto else None,
                "auto_note": auto.note if auto else "", "best": best, "pads": pads, "pad_problem": pad_problem,
                "current": m.get("audio.capture"), "current_selection": m.get("audio.capture_selection"),
                "wavs": {label: str(self.profile.root("audio", ctx.episode) / p["wav"]["relative_path"])
                         for label, p in provs.items()}}

    def efm_overview(self, episode: str | EpisodeId, label: str, wav: str | Path) -> dict[str, Any]:
        """Waveform and sudden drop-outs of one decoded capture (``media.audio_overview``), cached per episode."""
        from fstk.media.audio_overview import cached_overview

        cache = self.workspace(episode).state_dir / "cache" / f"efm-overview-{label}.json"
        return cached_overview(wav, cache)

    def write_efm_select_plan(self, episode: str | EpisodeId, *, capture: str | None, note: str) -> Path:
        """Plan with one ``efm-select`` step carrying the operator's choice (or none → automatic)."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan

        ws = self.workspace(episode)
        params: dict[str, Any] = {}
        if capture:
            if len(note.strip()) < 8:
                raise FstkError("explain the choice (at least 8 characters): what you heard or measured")
            params = {"capture": capture, "note": note.strip()}
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical,
                "job": f"efm-select-{utc_stamp()[:15].lower()}",
                "steps": [{"id": "efm-select", "stage": "efm-select", "params": params, "after": []}]}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{plan['job']}.plan.json"
        atomic_write_json(path, plan)
        return path

    def write_av_rerun_plan(self, episode: str | EpisodeId, *, verdicts: list[dict[str, Any]],
                            qc_report: str | Path, track: str = "ld") -> Path:
        """Plan for an A/V-check rerun: av-correction → rebuild the LD audio (``dvd-ld-audio`` for DVD
        episodes, ``dvd-free-audio`` otherwise) → remux → QC.

        ``verdicts``: ``[{"t_s": chunk centre, "verdict": "ok"|"early"|"late"}]`` from the delivery
        review. The rebuilt deliverable is a new version; nothing is overwritten.
        """
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan

        ws = self.workspace(episode)
        if not any(v.get("verdict") in ("early", "late") for v in verdicts):
            raise FstkError("mark at least one chunk 'audio too early' or 'audio too late' to rerun")
        m = ws.store.load()
        dvd = m.get("mode.dvd_reference_available")
        if dvd is None:
            raise FstkError("choose the DVD first (Choose DVD… in the app, or `fstk episode dvd <episode> --find`, --file PATH, or --none "
            "for LD-only)")
        audio_stage = "dvd-ld-audio" if dvd else "dvd-free-audio"
        job = f"av-rerun-{utc_stamp()[:15].lower()}"
        steps = [{"id": "av-correction", "stage": "av-correction", "after": [],
                  "params": {"track": track, "verdicts": verdicts, "qc_report": Path(qc_report).name}},
                 {"id": audio_stage, "stage": audio_stage, "params": {}, "after": ["av-correction"]},
                 {"id": "remux", "stage": "remux", "params": {}, "after": [audio_stage]},
                 {"id": "qc-report", "stage": "qc-report", "params": {}, "after": ["remux"]}]
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical, "job": job, "steps": steps}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{job}.plan.json"
        atomic_write_json(path, plan)
        return path

    # ---------------------------------------------------------------- delivery QC review
    def qc_reports(self, episode: str | EpisodeId) -> list[Path]:
        d = self.profile.root("reports", self.workspace(episode).episode)
        return sorted(d.glob("qc-*.json"), reverse=True) if d.is_dir() else []

    def episode_quality(self, episode: str | EpisodeId) -> tuple[str, Path | None]:
        """Latest per-episode quality report as markdown, plus its contact-sheet image when one exists."""
        d = self.profile.root("reports", self.workspace(episode).episode)
        found = sorted(d.glob("episode-quality-*.json")) if d.is_dir() else []
        if not found:
            return "", None
        rep = json.loads(found[-1].read_text(encoding="utf-8"))
        from fstk.quality.report import render_markdown

        png = Path(rep["contact_sheet"]) if rep.get("contact_sheet") else None
        return render_markdown(rep), (png if png and png.is_file() else None)

    # ---------------------------------------------------------------- video-origin stretches
    def video_stretches(self, episode: str | EpisodeId) -> list[dict[str, Any]]:
        """Converted video-origin stretches: timing, current choice, what the latest encode script used, preview."""
        from fstk.media import hybrid

        ws = self.workspace(episode)
        m = ws.store.load()
        if not m.artifact("hybrid_plan") or not _rates(m).ivtc:
            return []
        root = self.profile.root("probe", ws.episode)
        doc = json.loads((root / m.artifact("hybrid_plan")["name"]).read_text(encoding="utf-8"))
        segs = hybrid.apply_choices([hybrid.Segment.from_dict(x) for x in doc["segments"]],
                                    m.get("video.hybrid_choices"))
        reports = self.profile.root("reports", ws.episode)
        used: dict[str, str] = {}
        trims = sorted(reports.glob("video-trim-*.json")) if reports.is_dir() else []
        if trims:
            vs_ = json.loads(trims[-1].read_text(encoding="utf-8")).get("video_stretches") or {}
            used = {str(x["first_cycle"]): x["treatment"] for x in vs_.get("segments", []) if x.get("active")}
        previews: dict[str, dict] = {}
        found = sorted(reports.glob("stretch-preview-*.json")) if reports.is_dir() else []
        if found:
            for p in json.loads(found[-1].read_text(encoding="utf-8")).get("previews", []):
                previews[str(p["first_cycle"])] = p
        head = int(m.get("video.head_trim") or 0)
        out = []
        for sg in segs:
            if not sg.active:
                continue
            key = str(sg.first_cycle)
            pv = previews.get(key, {})
            out.append({"first_cycle": sg.first_cycle, "kind": sg.kind, "seconds": round(sg.seconds, 2),
                        "start_s": round(max(0, sg.output_frames[0] - head) * 1001 / 24000, 2),
                        "treatment": sg.treatment, "encoded": used.get(key), "preview": pv.get("clip")})
        return out

    def write_stretch_plan(self, episode: str | EpisodeId, *, choices: dict[str, str], actor: str,
                           note: str) -> Path:
        """Record the per-stretch treatments and plan a fresh encode from the master with them.

        video-trim (new encode script) → frame-fixes → video-quality → encode-final → remux →
        qc-report → episode-report. Audio, trims and frame numbering are unaffected by the choice.
        """
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.media import hybrid
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan

        bad = {v for v in choices.values()} - set(hybrid.TREATMENTS)
        if bad:
            raise FstkError(f"unknown treatment(s): {sorted(bad)}")
        if len(note.strip()) < 8:
            raise FstkError("say what you saw in the previews (at least 8 characters)")
        ws = self.workspace(episode)
        with ws.store.transaction(by=actor, reason="video-origin stretch treatments chosen in the final review") as m:
            m.set("video.hybrid_choices", dict(sorted(choices.items())), by=actor, note=note.strip())
        job = f"stretches-{utc_stamp()[:15].lower()}"
        chain = [("video-trim", "video-trim"),
                 ("frame-fixes", "frame-fixes"), ("video-quality", "video-quality"), ("encode", "encode-final"), ("remux", "remux"),
                 ("qc", "qc-report"), ("episode-report", "episode-report"), *_pair_join_step(ws.store.load())]
        steps, prev = [], None
        for sid, stage in chain:
            params: dict[str, Any] = {}
            if stage == "encode-final":
                frames = int(ws.store.load().get("video.frames") or 0)
                params = {"planned_gib": round(frames * 110_000 / 2**30, 2),
                          "estimate_basis": f"{frames} output frames × 110000 B (v38 deliveries ≈ 72 KB/frame)"}
            steps.append({"id": sid, "stage": stage, "after": [prev] if prev else [], "params": params})
            prev = sid
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical, "job": job, "steps": steps}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{job}.plan.json"
        atomic_write_json(path, plan)
        return path

    # ---------------------------------------------------------------- operator frame fixes
    def fix_context(self, episode: str | EpisodeId) -> dict[str, Any]:
        """What the frame-fix tab needs: worst moments (as frames), current fixes, whether the DVD route exists."""
        ws = self.workspace(episode)
        m = ws.store.load()
        d = self.profile.root("reports", ws.episode)
        moments = []
        found = sorted(d.glob("episode-quality-*.json")) if d.is_dir() else []
        if found:
            for mo in json.loads(found[-1].read_text(encoding="utf-8")).get("moments", []):
                moments.append({**mo, "frame": round(float(mo["time_s"]) * _output_fps(m))})
        return {"moments": moments, "fixes": list(m.get("video.manual_fixes") or []),
                "frames": m.get("video.frames"),
                "dvd": bool(m.get("mode.dvd_reference_available") is True and m.get("video.dvd_alignment")
                            and m.artifact("dvd"))}

    def write_fix_preview_plan(self, episode: str | EpisodeId, fix: dict[str, Any]) -> Path:
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.media import manual_fix as mf
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan

        ws = self.workspace(episode)
        frames = int(ws.store.load().get("video.frames") or 0)
        problems = mf.validate([mf.Fix.from_dict(fix)], frames=frames)
        if problems:
            raise FstkError("; ".join(problems))
        job = f"fix-preview-{utc_stamp()[:15].lower()}"
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical, "job": job,
                "steps": [{"id": "fix-preview", "stage": "fix-preview", "after": [], "params": {"fix": fix}}]}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{job}.plan.json"
        atomic_write_json(path, plan)
        return path

    def latest_fix_preview(self, episode: str | EpisodeId) -> dict[str, Any] | None:
        d = self.profile.root("reports", self.workspace(episode).episode)
        found = sorted(d.glob("fix-preview-*.json")) if d.is_dir() else []
        return json.loads(found[-1].read_text(encoding="utf-8")) if found else None

    # ---------------------------------------------------------------- queue
    def space_forecast(self):
        """Does the waiting queue fit on its drives? (``workspace.forecast.Forecast``; measured figures only)."""
        from fstk.workflow.plans import delivery_plan
        from fstk.workflow.queue import QUEUED
        from fstk.workspace.forecast import Need, download_need, forecast
        from fstk.workspace.space import SpaceLedger

        needs, unknown = [], []
        intake_waiting: set[str] = set()
        for it in list(self.queue_store().items):
            if it.status not in (QUEUED, "held"):
                continue
            label = f"{it.episode.split(':')[-1]} {it.kind}"
            try:
                ep = EpisodeId.parse(it.episode)
                m = self.workspace(ep).store.load()
            except (FstkError, OSError, ValueError):
                unknown.append(label)
                continue
            sources = m.doc.get("sources") or {}
            if it.kind == "intake":
                intake_waiting.add(it.episode)
                size = (sources.get("catalog") or {}).get("selected_bytes")
                if not sources.get("archive_item"):
                    continue                                   # local captures: nothing to download
                if not size:
                    unknown.append(label)
                    continue
                folder = self.profile.episode_downloads(ep, sources)
                needs.append(Need(label, folder, download_need(int(size), folder)))
            elif it.kind in ("delivery", "reencode"):
                if it.episode in intake_waiting:
                    unknown.append(label)                      # its master size is measured by that intake
                    continue
                try:
                    plan = delivery_plan(m)
                except FstkError:
                    unknown.append(label)
                    continue
                for step in plan["steps"]:
                    gib = (step.get("params") or {}).get("planned_gib")
                    if not gib:
                        continue
                    if step["stage"] == "stack-render" and (it.kind == "reencode" or m.artifact("stack_master")):
                        continue                               # the master is already there
                    root = "prores" if step["stage"] == "stack-render" else "out"
                    needs.append(Need(f"{label} ({step['id']})", self.profile.root(root, ep), float(gib)))
        ledger = SpaceLedger.for_profile(self.profile)
        try:
            reservations = ledger.reservations()
        except (FstkError, OSError):
            reservations = []
        return forecast(needs, unknown, reserve_gib=self.profile.limits.min_free_gb, reservations=reservations)

    def queue_store(self):
        from fstk.workflow.queue import QueueStore

        if getattr(self, "_queue_store", None) is None:
            self._queue_store = QueueStore(self.profile.data_root / "queue.json")
            self._queue_store.pair_resolver = self.pair_parts
        return self._queue_store

    def pair_parts(self, episode: str | EpisodeId) -> list[str] | None:
        """The linked pair this episode belongs to, in story order (a special extended episode), else None."""
        from fstk.workspace.episodes import pair_of

        store = self.workspace(episode).store
        link = pair_of(store.load()) if store.exists() else None
        if not link or not all(self.workspace(p).store.exists() for p in link["parts"]):
            return None                                     # the other part was removed: run this one on its own
        return list(link["parts"])

    def localize_adopted(self, episode: str | EpisodeId) -> dict[str, str]:
        """An adopted episode downloads to this machine's default folder, not to the sender's (see
        ``SharedTree.localize_downloads``). Quiet when there is nothing to do or no shared folder."""
        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(str(episode))
        try:
            tree = self.shared_tree()
            return tree.localize_downloads(ep) if tree is not None else {}
        except (FstkError, OSError, ValueError):
            LOG_SETTINGS.exception("could not move %s's download folder to this machine's default", ep)
            return {}

    def queue_plan(self, episode: str, kind: str) -> Path:
        """The plan a queue item runs, written when it starts (so it sees what earlier work measured)."""
        if kind == "intake":
            return self.write_intake_plan(episode)
        if kind == "delivery":
            return self.write_delivery_plan(episode)
        if kind == "reencode":
            return self.write_reencode_plan(episode)
        if kind == "run":
            raise FstkError("the plan this work was started with is gone; start it again from the episode view")
        raise FstkError(f"unknown queue task {kind!r}")

    def enqueue_plan(self, plan_path: str | Path):
        """Put a written plan in the queue (every run goes through it, ADR 0009). Returns (item, new)."""
        from fstk.workflow.engine import load_plan

        plan = load_plan(plan_path)
        return self.queue_store().add_plan(str(EpisodeId.parse(plan["episode"])), plan_path, plan["job"])

    def queue_runner(self, *, actor: str):
        from fstk.workflow.queue import QueueRunner

        def factory(plan_path, events, priority):
            return Engine(self.profile, load_plan(plan_path), actor=actor, events=events, priority=priority)

        runner = QueueRunner(self.queue_store(), planner=self.queue_plan, engine_factory=factory,
                             timings=self.timings())
        runner.media_gate = self.media_coming       # a taken-over episode waits for its media to come over
        return runner

    @staticmethod
    def sleep_command(os_name: str | None = None) -> list[str]:
        import platform

        system = os_name or platform.system()
        if system == "Windows":
            return ["powershell", "-NoProfile", "-Command",
                    "Add-Type -AssemblyName System.Windows.Forms; "
                    "[System.Windows.Forms.Application]::SetSuspendState('Suspend', $false, $false)"]
        if system == "Darwin":
            return ["pmset", "sleepnow"]
        return ["systemctl", "suspend"]

    def sleep_computer(self) -> None:
        import subprocess

        LOG_SETTINGS.info("queue done: putting the computer to sleep")
        subprocess.Popen(self.sleep_command(), **process.hidden())

    # ---------------------------------------------------------------- settings
    APP_PREFS: ClassVar[dict[str, Any]] = {"operator": "", "notifications": True, "catalog_refresh_days": 30, "log_level": "INFO",
                 "priority": "below_normal", "progress_columns": {}, "pane_sizes": {},
                 "restart_when_idle": False, "lossless_intermediate": False}

    def app_prefs(self) -> dict[str, Any]:
        return {**self.APP_PREFS, **(self.profile.ui or {})}

    def save_app_prefs(self, prefs: dict[str, Any]) -> None:
        from fstk.tools.process import PRIORITIES

        merged = {**self.app_prefs(), **prefs}
        unknown = sorted(set(merged) - set(self.APP_PREFS))
        if unknown:
            raise FstkError(f"unknown app setting(s) {unknown}")
        if merged["log_level"] not in ("INFO", "DEBUG", "WARNING"):
            raise FstkError("log level must be INFO, DEBUG or WARNING")
        if merged["priority"] not in PRIORITIES:
            raise FstkError(f"process priority must be one of {PRIORITIES}")
        if not isinstance(merged["progress_columns"], dict):
            raise FstkError("progress column widths must be a mapping of column name to width")
        if not isinstance(merged["pane_sizes"], dict):
            raise FstkError("pane sizes must be a mapping of pane name to sizes")
        if not (1 <= int(merged["catalog_refresh_days"]) <= 365):
            raise FstkError("catalog check interval must be 1–365 days")
        self.profile.ui = {k: merged[k] for k in self.APP_PREFS}
        self.profile.save()
        apply_app_prefs(self.profile)

    def save_limits(self, *, min_free_gb: float) -> None:
        if not (min_free_gb > 0):
            raise FstkError("the free-space reserve must be more than 0 GiB")
        self.profile.limits.min_free_gb = float(min_free_gb)
        self.profile.save()

    def save_tools(self, tools: dict[str, str]) -> None:
        self.profile.tools = {k: v for k, v in tools.items() if v.strip()}
        self.profile.save()

    def tool_status(self) -> list[dict[str, str]]:
        from fstk.tools.requirements import check_requirements

        return check_requirements(self.profile)

    def output_defaults(self) -> dict[str, dict[str, Any]]:
        from fstk.config.output import machine_defaults

        return machine_defaults(self.profile)

    def save_output_defaults(self, group: str, values: dict[str, Any]) -> None:
        from fstk.config.output import DEFAULTS, validate_group

        problems = validate_group(group, values)
        if problems:
            raise FstkError("; ".join(problems))
        self.profile.output = {**(self.profile.output or {}), group: {**DEFAULTS[group], **values}}
        self.profile.save()

    def project_output(self, episode: str | EpisodeId) -> dict[str, dict[str, Any]]:
        """This episode's own groups only (a group missing here uses the machine defaults)."""
        return dict(self.workspace(episode).store.load().get("settings.output") or {})

    def output_override_info(self, episode: str | EpisodeId) -> dict[str, Any] | None:
        """How this episode's own output settings differ from the machine defaults, or None if it has none.

        ``{"set_utc", "by", "groups": {group: [(setting, own, default), …]}, "same": [group, …]}``. ``set_utc`` is
        when the override was last saved, so a later change to the defaults can be told apart from it.
        """
        from fstk.config.output import DEFAULTS

        m = self.workspace(episode).store.load()
        entry = m.entry("settings.output")
        own = (entry or {}).get("value") or {}
        if not own:
            return None
        defaults = self.output_defaults()
        groups: dict[str, list[tuple[str, Any, Any]]] = {}
        same: list[str] = []
        for group, values in own.items():
            full = {**DEFAULTS.get(group, {}), **values}
            diffs = [(k, v, defaults.get(group, {}).get(k)) for k, v in sorted(full.items())
                     if defaults.get(group, {}).get(k) != v]
            if diffs:
                groups[group] = diffs
            else:
                same.append(group)
        return {"set_utc": entry.get("utc", ""), "by": entry.get("by", ""), "groups": groups, "same": same,
                "defaults_changed_since": self._defaults_changed_since(entry.get("utc", ""))}

    def _defaults_changed_since(self, utc: str) -> bool:
        """Were the machine defaults saved after this moment? (The profile file's own time is the evidence.)"""
        from fstk.core.timeutil import parse_utc

        try:
            when = parse_utc(utc).timestamp()
            return bool(self.profile.path and self.profile.path.stat().st_mtime > when + 1)
        except (ValueError, OSError):
            return False

    def save_project_output(self, episode: str | EpisodeId, group: str, values: dict[str, Any] | None, *,
                            actor: str) -> None:
        """Set this episode's own settings for one group, or ``None`` to go back to the machine defaults."""
        from fstk.config.output import DEFAULTS, describe_audio, describe_video, effective, validate_group

        if values is not None:
            problems = validate_group(group, values)
            if problems:
                raise FstkError("; ".join(problems))
        ws = self.workspace(episode)
        current = dict(ws.store.load().get("settings.output") or {})
        if values is None:
            if group not in current:
                return
            current.pop(group)
        else:
            current[group] = {**DEFAULTS[group], **values}
        with ws.store.transaction(by=actor, reason=f"{group} output settings changed for this episode") as m:
            if current:
                m.set("settings.output", current, by=actor, note=f"{group}: "
                      + ("this episode's own settings" if values is not None else "back to the defaults"))
            else:
                m.unset("settings.output", by=actor, reason=f"{group}: back to the defaults")
            s = effective(self.profile, m)
        LOG_SETTINGS.info("episode=%s %s settings: %s", ws.episode, group,
                          describe_video(s) if group == "video" else describe_audio(s))

    def output_summary(self, episode: str | EpisodeId | None = None) -> dict[str, str]:
        from fstk.config.output import describe_audio, describe_video, effective

        m = self.workspace(episode).store.load() if episode else None
        s = effective(self.profile, m)
        has_51 = None
        if m is not None:
            tracks = m.get("deliverable.mux_tracks")
            has_51 = ("51" in tracks) if tracks else None
        return {"video": describe_video(s), "audio": describe_audio(s, has_51=has_51),
                "overridden": ", ".join(s.overridden)}

    def available_encoders(self) -> set[str]:
        """FFmpeg encoder names this machine's FFmpeg offers (empty if FFmpeg cannot be run)."""
        import subprocess

        if getattr(self, "_encoders", None) is None:
            try:
                exe = str(self.profile.tool("ffmpeg"))
                text = subprocess.run([exe, "-hide_banner", "-encoders"], capture_output=True, text=True,
                                      timeout=20, **process.hidden()).stdout
                self._encoders = {line.split()[1] for line in text.splitlines()
                                  if len(line.split()) > 1 and line.startswith(" ") and line.split()[0][:1] in "VA"}
            except Exception:  # missing tool, timeout: treat as unknown
                self._encoders = set()
        return self._encoders

    def has_encode(self, episode: str | EpisodeId) -> bool:
        return bool(self.workspace(episode).store.load().artifact("padfixed_video"))

    def write_reencode_plan(self, episode: str | EpisodeId) -> Path:
        """A fresh encode from the master with the current output settings: encode → remux → QC → report.
        Nothing earlier is redone; the previous files are kept (new revisions are numbered)."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan
        from fstk.workflow.plans import ENCODE_BYTES_PER_OUTPUT_FRAME

        ws = self.workspace(episode)
        m = ws.store.load()
        if not m.artifact("padfixed_video"):
            raise FstkError("this episode has not been encoded yet; its first encode will use these settings")
        frames = int(m.get("video.frames") or 0)
        job = f"reencode-{utc_stamp()[:15].lower()}"
        chain = [("encode", "encode-final"), ("remux", "remux"), ("qc", "qc-report"),
                 ("episode-report", "episode-report"), *_pair_join_step(ws.store.load())]
        steps, prev = [], None
        for sid, stage in chain:
            params: dict[str, Any] = {}
            if stage == "encode-final":
                params = {"planned_gib": round(frames * ENCODE_BYTES_PER_OUTPUT_FRAME / 2**30, 2),
                          "estimate_basis": f"{frames} output frames × {ENCODE_BYTES_PER_OUTPUT_FRAME} B "
                                            "(raised by the encoder's own estimate when larger)"}
            steps.append({"id": sid, "stage": stage, "after": [prev] if prev else [], "params": params})
            prev = sid
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical, "job": job, "steps": steps}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{job}.plan.json"
        atomic_write_json(path, plan)
        return path

    def write_join_plan(self, episode: str | EpisodeId) -> Path:
        """Only the join of a two-part story's approved parts (Part II's ``pair-join``), nothing redone. For a pair
        whose deliveries were finished before the join existed, or to make the joined file again (CP161)."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan

        ws = self.workspace(episode)
        joins = _pair_join_step(ws.store.load())
        if not joins:
            raise FstkError("only Part II of a linked two-part story, or the last side of a film on several sides, is "
                            "joined; choose that one")
        from fstk.workflow.queue import ATTENTION, HELD, QUEUED, RUNNING

        for it in reversed(self.queue_store().items):     # a join already waiting, running or stopped: that one again
            if (it.episode == ws.episode.canonical and it.job.startswith("join-") and it.plan
                    and it.status in (QUEUED, RUNNING, HELD, *ATTENTION) and Path(it.plan).is_file()):
                return Path(it.plan)
        job = f"join-{ws.episode.slug}-{utc_stamp()[:15].lower()}"
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical, "job": job,
                "steps": [{"id": joins[0][0], "stage": joins[0][1], "after": [], "params": {}}]}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{job}.plan.json"
        atomic_write_json(path, plan)
        return path

    def join_label(self, episode: str | EpisodeId) -> str:
        """"Join the two parts" or "Join the sides" for the project that joins, else ""."""
        try:
            joins = _pair_join_step(self.workspace(episode).store.load())
        except (FstkError, OSError, ValueError):
            return ""
        return {"pair-join": "Join the two parts", "side-join": "Join the sides"}.get(joins[0][0], "") if joins else ""

    def is_second_part(self, episode: str | EpisodeId) -> bool:
        try:
            return bool(_pair_join_step(self.workspace(episode).store.load()))
        except (FstkError, OSError, ValueError):
            return False

    def write_fixes_plan(self, episode: str | EpisodeId, *, fixes: list[dict[str, Any]], actor: str) -> Path:
        """Record the operator's frame fixes and plan a fresh encode from the master with them:
        frame-fixes → video-quality → encode-final → remux → qc-report → episode-report."""
        from fstk.core.fsio import atomic_write_json
        from fstk.core.timeutil import utc_stamp
        from fstk.media import manual_fix as mf
        from fstk.workflow.engine import PLAN_SCHEMA, validate_plan

        ws = self.workspace(episode)
        m = ws.store.load()
        parsed = [mf.Fix.from_dict(f) for f in fixes]
        problems = mf.validate(parsed, frames=int(m.get("video.frames") or 0))
        if problems:
            raise FstkError("; ".join(problems))
        with ws.store.transaction(by=actor, reason="frame fixes chosen in the final review") as w:
            w.set("video.manual_fixes", [f.as_dict() for f in sorted(parsed, key=lambda f: f.first)], by=actor,
                  note=f"{len(parsed)} fix(es) from the final review")
        frames = int(m.get("video.frames") or 0)
        job = f"frame-fixes-{utc_stamp()[:15].lower()}"
        chain = [("frame-fixes", "frame-fixes"), ("video-quality", "video-quality"), ("encode", "encode-final"),
                 ("remux", "remux"), ("qc", "qc-report"), ("episode-report", "episode-report"), *_pair_join_step(ws.store.load())]
        steps, prev = [], None
        for sid, stage in chain:
            params: dict[str, Any] = {}
            if stage == "encode-final":
                params = {"planned_gib": round(frames * 110_000 / 2**30, 2),
                          "estimate_basis": f"{frames} output frames × 110000 B (v38 deliveries ≈ 72 KB/frame)"}
            steps.append({"id": sid, "stage": stage, "after": [prev] if prev else [], "params": params})
            prev = sid
        plan = {"schema": PLAN_SCHEMA, "episode": ws.episode.canonical, "job": job, "steps": steps}
        validate_plan(plan)
        path = ws.state_dir / "plans" / f"{job}.plan.json"
        atomic_write_json(path, plan)
        return path

    def qc_result(self, path: str | Path) -> dict[str, Any]:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def delivery_review_for(self, episode: str | EpisodeId, report: str | Path) -> PendingReview | None:
        """The pending ``delivery`` review whose evidence includes this QC report, if any."""
        want = str(Path(report))
        for p in self.pending_reviews(episode):
            if p.review == "delivery" and want in p.evidence:
                return p
        return None

    # ---------------------------------------------------------------- run
    def run_plan(self, plan_path: str | Path, *, actor: str,
                 events: Callable[[dict], None] | None = None,
                 on_engine: Callable[[Engine], None] | None = None) -> tuple[Engine, dict[str, Any]]:
        """Run a plan synchronously (call from a worker thread). Returns the engine and state.

        ``on_engine`` is called with the engine before it starts, so the caller can pause or cancel it."""
        engine = Engine(self.profile, load_plan(plan_path), actor=actor, events=events)
        if on_engine:
            on_engine(engine)
        return engine, engine.run()

    def recheck_space(self, episode: str | EpisodeId, job: str, *, events=None, engine=None) -> dict[str, Any]:
        """Re-measure free space for the steps of ``job`` blocked by it and unblock those that now fit.

        Uses the running engine when one is passed (it launches an unblocked step at once); otherwise edits the
        saved job state under the job lock."""
        self.localize_adopted(episode)
        if engine is not None:
            return engine.recheck_space()
        plan = self.job_plan(episode, job)
        if plan is None:
            raise FstkError(f"no saved plan for job {job}")
        eng = Engine(self.profile, plan, actor="space-recheck", events=events)
        try:
            return eng.recheck_space_offline()
        except LockHeldError as exc:
            pid = self.job_runner(episode, job)
            raise FstkError(
                "This job is running in another FromStunToKill window or process"
                + (f" (pid {pid})" if pid else "") + ", so its steps cannot be changed from here. Use the Refresh icon "
                "in that window, or close it (or wait for it to finish) and try again.") from exc

    def requeue_after_space(self, episode: str | EpisodeId, job: str | None = None) -> bool:
        """The job's steps that disk space blocked now fit (re-checked on the Progress tab): its queue item, stopped
        as blocked by space, waits in the queue again, as the Queue tab's re-check does. Without this the step read
        "pending" while the item stayed blocked and nothing started (Legion 2026-12-02). ``job`` None: every such
        item of the episode (its media came over, so what it downloads shrank). True if an item was put back."""
        from fstk.workflow.queue import BLOCKED

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(str(episode))
        store = self.queue_store()
        back = False
        for it in list(store.items):
            if (it.episode == ep.canonical and (job is None or it.job == job) and it.status == BLOCKED
                    and "SPACE FAIL" in (it.detail or "")):
                store.retry(it.id)
                back = True
        return back

    def recheck_queue_space(self, runner) -> list[dict]:
        """The Refresh icon of the queue: re-measure free space for every item that stopped as blocked by it.

        An item whose saved job has steps blocked by space gets them re-checked (as the Progress tab does); the item
        goes back to waiting when they now fit, and shows the fresh numbers when they do not. An item with no saved
        job to check (it stopped before its first step) simply waits again: the run checks space before it writes
        anything. Returns [{"item", "episode", "kind", "ok", "text"}] for the items looked at."""
        from fstk.workflow.queue import BLOCKED

        out: list[dict] = []
        store = runner.store
        for it in list(store.items):
            if it.status != BLOCKED or "SPACE FAIL" not in (it.detail or ""):
                continue
            checks: dict[str, Any] | None = None
            if it.job:
                try:
                    checks = self.recheck_space(it.episode, it.job)
                except FstkError as exc:
                    out.append({"item": it.id, "episode": it.episode, "kind": it.kind, "ok": False,
                                "text": str(exc)})
                    continue
            bad = [c for c in (checks or {}).values() if not c.ok]
            if bad:
                with store.lock:
                    it.detail = bad[0].describe()
                    store.save()
                out.append({"item": it.id, "episode": it.episode, "kind": it.kind, "ok": False,
                            "text": bad[0].describe()})
                continue
            store.retry(it.id)
            out.append({"item": it.id, "episode": it.episode, "kind": it.kind, "ok": True,
                        "text": "enough space now: waiting in the queue again"})
        return out

    def current_job(self, episode: str | EpisodeId) -> str | None:
        """The job that speaks for the episode now, which the Progress tab, the run picker and the episode list all
        show: the job the queue is running; else one a live process here is running (another window); else the job a
        waiting or stopped queue item will carry on; else the newest. (Flex 2026-11-30: the tab showed a dead job
        started in the window while the queue ran another job of the same episode.)"""
        from fstk.workflow.queue import RUNNING

        jobs = self.jobs(episode)
        if not jobs:
            return None
        item = self.queue_item(episode)
        if item is not None and item.status == RUNNING and item.job in jobs:
            return item.job
        for job in jobs:
            if self.job_runner(episode, job):
                return job
        if item is not None and item.job in jobs:
            return item.job
        runs = self.runs(episode)
        return runs[0][0] if runs else jobs[-1]

    def job_runner(self, episode: str | EpisodeId, job: str) -> int | None:
        """pid of a live process on this machine that is running ``job`` (its lock is held), else None."""
        from fstk.core.fsio import read_lock

        info = read_lock(self.workspace(episode).job_dir(job) / ".job.lock")
        if info and info.pid and info.local_process_alive:
            return info.pid
        return None

    def removal_plan(self, episode: str | EpisodeId):
        from fstk.workspace.removal import plan_removal

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(episode)
        try:
            manifest = self.workspace(ep).store.load()
        except FstkError:
            manifest = None
        return plan_removal(self.profile, ep, manifest)

    def taken_over_by(self, episode: str | EpisodeId) -> str:
        """The device this machine's hand-off of the episode went to, once that device has taken it over ("" while
        not handed off, or not taken over yet). Removing the episode here is then allowed (Flex 2026-12-01)."""
        ep = EpisodeId.parse(str(episode))
        tree = self.shared_tree()
        if tree is None:
            return ""
        with contextlib.suppress(OSError, ValueError, FstkError):
            record = tree.handoff_record(ep)
            to = str((record or {}).get("to") or "")
            if to and to in tree.adopted_by(ep):
                return to
        return ""

    def remove_episode(self, episode: str | EpisodeId, scope: str | set[str] | frozenset[str],
                       actor: str = "ui", *, handed_over: bool = False) -> list[str]:
        from fstk.workspace.removal import remove_episode

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(episode)
        try:
            manifest = self.workspace(ep).store.load()
        except FstkError:
            manifest = None
        store = self.queue_store()
        if any(i.episode == str(ep) and i.status == "running" for i in store.items):
            raise FstkError(f"{ep} is running in the queue. Stop that item (Queue tab) before removing the episode. "
                            "Nothing was deleted.")
        taken = "" if handed_over else self.taken_over_by(ep)
        removed = remove_episode(self.profile, ep, scope, manifest, actor=actor,
                                 handed_over=handed_over or bool(taken))
        tree = self.shared_tree()
        with contextlib.suppress(OSError, FstkError):
            if tree is not None and taken and not self.profile.episode_state_dir(ep).is_dir():
                tree.mark_released(ep, {"device": taken})          # the project went: it lives there now
            elif tree is not None and not taken and not handed_over:
                tree.mark_removed(ep)                              # nothing works on it here: peers stop seeing it active
        store.drop_episode(str(ep))                    # its waiting queue items would only fail now
        return removed

    def job_plan_path(self, episode: str | EpisodeId, job: str) -> Path | None:
        """Where the plan a job ran is saved (what ``run_plan`` resumes from), or None."""
        for path in (self.workspace(episode).job_dir(job) / "plan.json",
                     self.workspace(episode).state_dir / "plans" / f"{job}.plan.json"):
            if path.is_file():
                return path
        return None

    def restart_from(self, episode: str | EpisodeId, job: str, step_id: str, actor: str) -> tuple[Path, list[str]]:
        """"Restart from here": ``step_id`` of ``job`` runs again and the steps after it are made stale (they are
        kept only if it gives exactly the same result). Returns the plan to run and the steps affected."""
        from fstk.core.fsio import atomic_write_json
        from fstk.workflow.engine import restart_from

        if self.job_runner(episode, job):
            raise FstkError(f"{job} is running in another window; stop it there first")
        ws = self.workspace(episode)
        plan, path = self.job_plan(episode, job), self.job_plan_path(episode, job)
        state_path = ws.job_dir(job) / "state.json"
        if plan is None or path is None or not state_path.is_file():
            raise FstkError(f"no saved job {job} for {episode}")
        from fstk.workflow.engine import retired_steps, retired_steps_message

        retired = retired_steps(plan)
        if retired:                    # an older app's plan: refuse before any state is marked to run again
            raise FstkError(retired_steps_message(job, retired))
        state = json.loads(state_path.read_text(encoding="utf-8"))
        affected = restart_from(plan, state, step_id, ws.store.load(), actor=actor)
        atomic_write_json(state_path, state)
        return path, affected

    def job_plan(self, episode: str | EpisodeId, job: str) -> dict[str, Any] | None:
        """The plan a job ran (copy saved beside its state), or None."""
        for path in (self.workspace(episode).job_dir(job) / "plan.json",
                     self.workspace(episode).state_dir / "plans" / f"{job}.plan.json"):
            if path.is_file():
                return json.loads(path.read_text(encoding="utf-8"))
        return None

    def timings(self):
        from fstk.workflow.progress import Timings

        return Timings(self.profile.data_root / "timings.json")

    # ---------------------------------------------------------------- start-up
    #: lock files the app takes while it works; each names the process that holds it
    LOCK_NAMES = (".job.lock", ".episode-run.lock", ".manifest.lock", "queue-runner.lock")

    def sweep_stale_locks(self) -> list[str]:
        """Remove the locks of this machine whose process is gone (the app was closed hard, crashed, or the PC
        restarted), so a restarted app carries on instead of refusing work nothing holds. A lock whose owner is
        alive, or cannot be judged (another computer's, unreadable), is left alone. Returns what was removed."""
        from fstk.core.fsio import read_lock

        removed: list[str] = []
        root = Path(self.profile.data_root)
        if not root.is_dir():
            return removed
        for name in self.LOCK_NAMES:
            for path in root.rglob(name):
                info = read_lock(path)
                if info is None or info.local_process_alive is not False:
                    continue
                try:
                    path.unlink()
                except OSError:
                    continue
                removed.append(f"{path} (pid {info.pid}, since {info.started_utc}, {info.purpose})")
        return removed

    # ---------------------------------------------------------------- machines (shared workspace)
    def publish_machine_status(self, running: list, queued: list) -> bool:
        """Write this machine's status (idle / running what until when, its queue, its stage medians) into the
        shared folder for the other machines. False when the shared workspace is off or unreachable."""
        from fstk.workspace import machines

        tree = self.shared_tree()
        if tree is None:
            return False
        t = self.timings()
        medians = {stage: t.median(stage) for stage in t.data if t.median(stage)}
        try:
            machines.publish(tree.devices, device=tree.device, machine=self.profile.machine, os_name=self.profile.os,
                             running=running, queued=queued, medians=medians, awaiting=self.awaiting_here(),
                             volumes=list(self.profile.volumes))
        except OSError:
            return False
        return True

    def overview_rows(self) -> list:
        """The overview board: this machine's episodes (from their own job states) and every peer's published
        episodes (``workspace.overview.Row``), sorted by episode, this machine first."""
        from fstk.ui.step_help import step_name
        from fstk.workspace.overview import row

        rows = []
        for ep in self.episodes():
            jobs = []
            with contextlib.suppress(OSError, ValueError, FstkError):
                for job in self.jobs(ep):
                    with contextlib.suppress(OSError, ValueError):
                        st = self.job_state(ep, job)
                        jobs.append({"job": job, "steps": {sid: s.get("status") for sid, s in
                                                           (st.get("steps") or {}).items()}})
            title = ""
            with contextlib.suppress(OSError, ValueError, FstkError):
                title = str(self.workspace(ep).store.load().title or "")
            waiting = []
            with contextlib.suppress(OSError, ValueError, FstkError):
                waiting = [step_name(p.stage) for p in self.pending_reviews(ep)]
            state = "handed off" if self.frozen_reason(ep) else ""
            rows.append(row(ep.canonical, title, self.profile.machine, jobs, mine=True, waiting=waiting, state=state))
        with contextlib.suppress(OSError, ValueError, FstkError):
            for canonical, presences in self.all_presence().items():
                for p in presences:
                    if p.mine:
                        continue
                    waiting = [str(w).split("/")[-1] for w in p.detail.get("awaiting_reviews") or []]
                    rows.append(row(canonical, p.title or "", str(p.detail.get("machine") or p.device),
                                    list(p.detail.get("jobs") or []), mine=False, waiting=waiting, state=p.state))
        return sorted(rows, key=lambda r: (r.episode, not r.mine, r.machine))

    def awaiting_here(self) -> list[dict]:
        """Every review on this machine that waits for a person: [{"episode", "review", "title"}]."""
        from fstk.ui.step_help import step_name

        out = []
        for ep in self.episodes():
            with contextlib.suppress(FstkError, OSError, ValueError):
                for p in self.pending_reviews(ep):
                    out.append({"episode": ep.canonical, "review": p.review, "title": step_name(p.stage)})
        return out

    def machines(self) -> list:
        """Every machine's last status, this one first (``workspace.machines.MachineStatus``)."""
        from fstk.workspace import machines

        tree = self.shared_tree()
        return machines.read_all(tree.devices, me=tree.device) if tree is not None else []

    def remaining_stages(self, episode: str | EpisodeId) -> tuple[str, list[str]]:
        """("intake" | "delivery", the stages still to run): the next run's plan minus the steps its newest job of
        that kind already passed."""
        from fstk.workflow.plans import delivery_plan, intake_plan

        ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(str(episode))
        m = self.workspace(ep).store.load()
        kind = "delivery" if self.intake_done(ep) else "intake"
        try:
            plan = (delivery_plan(m) if kind == "delivery"
                    else intake_plan(ep, download=bool((m.doc.get("sources") or {}).get("archive_item"))))
        except FstkError:
            return kind, []
        passed: set[str] = set()
        newest = [j for j in self.jobs(ep) if j.startswith(kind + "-")]
        if newest:
            with contextlib.suppress(OSError, ValueError):
                state = self.job_state(ep, sorted(newest)[-1])
                passed = {sid for sid, st in state.get("steps", {}).items() if st.get("status") == "passed"}
        return kind, [st["stage"] for st in plan["steps"] if st["id"] not in passed]

    def handoff_estimates(self, episode: str | EpisodeId) -> tuple[str, list[tuple[Any, Any]]]:
        """(kind, [(MachineStatus, Estimate)]) for every machine: how long the episode's remaining work would take
        there, from that machine's own stage medians."""
        from fstk.workspace import machines

        kind, stages = self.remaining_stages(episode)
        return kind, [(ms, machines.estimate(stages, ms.medians)) for ms in self.machines()]


def describe_field(key: str) -> str:
    fd = field_def(key)
    return f"{fd.description} ({fd.kind}{', ' + fd.unit if fd.unit else ''})"
