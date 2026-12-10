"""Create episode workspaces from a catalog selection or a local capture folder.

A workspace is a manifest (plus its journal) under ``data_root/episodes/<SERIES>/<CODE>``. Creation
records *where the captures come from*; nothing is downloaded or measured here. Titles taken from
capture filenames are recorded with their source and stay hints until confirmed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fstk.catalog.index import CatalogEntry
from fstk.core.errors import FstkError
from fstk.core.identity import FILM, SERIES, EpisodeId
from fstk.manifest.model import Manifest
from fstk.manifest.store import ManifestStore
from fstk.workspace.local_source import inspect_local_source


class NeedsName(FstkError):
    """The capture folder's names do not say what is on it: the person names the project (ADR 0015)."""


@dataclass(frozen=True)
class ProjectName:
    """What a project is, as the person (or a folder that says so) named it (ADR 0015)."""
    episode: EpisodeId
    title: str = ""
    series_name: str = ""          # display name of a series ("Twin Peaks"); "" for a film or a known Trek series
    year: int | None = None        # a film's year
    side: int = 0                  # a film on several sides: which side this project is (ADR 0017), else 0
    sides: int = 0                 # and how many sides the film has
    episodes: int = 0              # a series side with several episodes on it (ADR 0018), else 0

    @classmethod
    def film(cls, title: str, year: int | None = None, *, side: int = 0, sides: int = 0) -> ProjectName:
        title = " ".join(str(title or "").split())
        if not title:
            raise FstkError("a film needs a title")
        if sides > 1:
            if not 1 <= side <= sides:
                raise FstkError(f"side {side} of {sides}: choose a side between 1 and {sides}")
            return cls(EpisodeId.film_side(title, year, side), title=title, year=int(year) if year else None,
                       side=int(side), sides=int(sides))
        return cls(EpisodeId.film(title, year), title=title, year=int(year) if year else None)

    @classmethod
    def series_episode(cls, series: str, season: int, number: int, *, title: str = "",
                       series_name: str = "", episodes: int = 0) -> ProjectName:
        ep = EpisodeId.episode(series, season, number)
        if ep.series == FILM:
            raise FstkError("FILM is the films' series; name the series something else")
        name = " ".join(str(series_name or "").split())
        known = (SERIES.get(ep.series) or {}).get("title")
        if known and name and name.casefold() != str(known).casefold() and ep.series in ("DS9", "VOY", "TNG"):
            raise FstkError(f"{ep.series} is {known}; choose another code for {name!r}")
        if episodes > 1 and number + episodes - 1 > 999:
            raise FstkError("the episode numbers go past 999")
        return cls(ep, title="" if episodes > 1 else " ".join(str(title or "").split()), series_name=name,
                   episodes=int(episodes) if episodes > 1 else 0)

    def sources_identity(self) -> dict[str, Any]:
        kind = "film" if self.episode.is_film else "series"
        out: dict[str, Any] = {"kind": kind}
        if self.series_name:
            out["series_name"] = self.series_name
        if self.title:
            out["title"] = self.title
        if self.year:
            out["year"] = self.year
        if self.episodes > 1:
            out["episodes"] = self.episodes
        if self.sides > 1:
            out.update(side=self.side, sides=self.sides,
                       programme=str(EpisodeId.film(self.title, self.year)))
        return out


def identity_from_scan(scan: dict) -> ProjectName | None:
    """The project a capture folder names by itself (a known series prefix and exactly one SxxEyy), else None."""
    if not scan.get("identified", bool(scan.get("series") and scan.get("episode"))):
        return None
    return ProjectName(EpisodeId.parse(f"{scan['series']}:{scan['episode']}"))


def store_for(profile, episode: EpisodeId) -> ManifestStore:
    return ManifestStore(profile.episode_state_dir(episode) / "manifest")


#: an episode whose project is kept but whose entry was removed from the app's list (Remove episode…)
HIDDEN_MARKER = "removed-from-list.json"


def is_hidden(profile, episode: EpisodeId) -> bool:
    return (profile.episode_state_dir(episode) / HIDDEN_MARKER).is_file()


def hide(profile, episode: EpisodeId, *, actor: str) -> Path:
    from fstk.core.fsio import atomic_write_json
    from fstk.core.timeutil import utc_now_iso

    path = profile.episode_state_dir(episode) / HIDDEN_MARKER
    atomic_write_json(path, {"schema": "fstk-removed-from-list-v1", "by": actor, "utc": utc_now_iso(),
                             "note": "the project is kept; adding the episode again brings it back"})
    return path


def _reopen_hidden(profile, store: ManifestStore, ep: EpisodeId) -> bool:
    """Adding an episode whose entry was only removed from the list brings the kept project back."""
    marker = profile.episode_state_dir(ep) / HIDDEN_MARKER
    if store.exists() and marker.is_file():
        marker.unlink()
        return True
    return False


def _shared_guard(profile, episode: EpisodeId, allow_parallel: bool) -> None:
    """In shared mode, refuse an episode a peer is actively working on (ADR 0002 §5).
    An unreachable share never blocks local work."""
    if not profile.shared_root:
        return
    from fstk.workspace.shared import SharedError, SharedTree

    try:
        tree = SharedTree(profile)
    except SharedError:
        return
    tree.check_new_episode(episode, allow_parallel=allow_parallel)


def _publish(profile, episode: EpisodeId) -> None:
    if profile.shared_root:
        from fstk.workspace.shared import try_publish

        try_publish(profile, episode)


def existing_for_catalog(profile, entry: CatalogEntry) -> EpisodeId | None:
    """The catalog entry's episode if this machine already has a listed project for it, else None."""
    ep = entry.episode_id
    return ep if store_for(profile, ep).exists() and not is_hidden(profile, ep) else None


def create_from_catalog(profile, entry: CatalogEntry, *, actor: str, catalog_summary: dict | None = None,
                        allow_parallel: bool = False, existing: str = "error",
                        downloads_base: str | Path | None = None, as_pair_part: bool = False) -> ManifestStore:
    """Add the catalog episode. ``existing`` as for ``create_from_local``: ``inherit`` keeps the project and points
    it at this Archive item; ``replace`` deletes the project record (never media) and starts a new one.

    ``downloads_base`` is a folder this episode's captures download into (a folder named like every other capture
    folder is made inside it), so one episode can go to a roomy drive without changing the app's downloads folder."""
    if not entry.selectable and not (as_pair_part and entry.pair_only):
        raise FstkError(f"{entry.series}:{entry.code} cannot be started from the catalog: {entry.reason}")
    if existing not in ("error", "inherit", "replace"):
        raise FstkError(f"unknown choice for an existing project: {existing!r}")
    ep = entry.episode_id
    store = store_for(profile, ep)
    sources = {"captures": [], "archive_item": entry.identifier, "archive_url": entry.url,
               "title_source": "catalog capture filenames (unconfirmed)",
               **({"downloads_base": str(downloads_base)} if downloads_base else {}),
               "catalog": {"identifier": entry.identifier, "capture_labels": list(entry.capture_labels),
                           "raw_efm_count": entry.raw_efm_count, "selected_bytes": entry.selected_bytes,
                           "warnings": list(entry.warnings),
                           "snapshot_generated_at_utc": (catalog_summary or {}).get("generated_at_utc")}}
    if store.exists() and existing == "inherit":
        _reopen_hidden(profile, store, ep)
        with store.transaction(by=actor, reason=f"Archive item set to {entry.identifier} (existing project kept)",
                               stage="intake") as m:
            kept = dict(m.doc.get("sources") or {})
            kept.update({k: sources[k] for k in ("archive_item", "archive_url", "catalog")})
            kept.pop("downloads_override", None)           # the Archive item, not an older local folder
            kept.pop("downloads_base", None)
            if downloads_base:
                kept["downloads_base"] = str(downloads_base)
            m.set_sources(kept)
        return store
    if store.exists() and existing == "replace":
        from fstk.workspace.removal import remove_episode

        remove_episode(profile, ep, {"project"}, actor=actor)
    elif _reopen_hidden(profile, store, ep):
        return store
    if store.exists():
        raise FstkError(f"{ep} already has a workspace ({store.path})")
    _shared_guard(profile, ep, allow_parallel)
    m = Manifest.new(ep, title=entry.title)
    m.set_sources(sources)
    store.create(m, by=actor, reason=f"created from catalog item {entry.identifier}")
    _publish(profile, ep)
    return store


def rf_folder(folder: str | Path) -> bool:
    """A folder of raw RF captures and no decoded TBC (ADR 0019): fstk decodes it."""
    from fstk.stages.rfdecode import rf_files

    p = Path(folder)
    return p.is_dir() and bool(rf_files(p)) and not any(x.suffix.casefold() == ".tbc" for x in p.iterdir())


def folder_identity(folder: str | Path) -> ProjectName | None:
    """What ``folder``'s names say is on it, or None when the person must name it (always for raw RF captures)."""
    if rf_folder(folder):
        return None
    return identity_from_scan(inspect_local_source(Path(folder)))


def existing_for_local(profile, folder: str | Path, name: ProjectName | None = None) -> EpisodeId | None:
    """The episode in ``folder`` (or as ``name`` says) if this machine already has a listed project for it, else
    None (a project only removed from the list comes back by itself when the episode is added again)."""
    name = name or folder_identity(folder)
    if name is None:
        return None
    ep = name.episode
    return ep if store_for(profile, ep).exists() and not is_hidden(profile, ep) else None


def _local_name(scan: dict, name: ProjectName | None) -> ProjectName:
    found = identity_from_scan(scan)
    if name is None:
        if found is None:
            codes = scan.get("episode_codes") or []
            why = ("its names carry no series and episode (like DS9-S01E05)" if not codes and not scan.get("series")
                   else f"its names do not say one episode of a known series (found {scan.get('series') or 'no series'}"
                        f", {', '.join(codes) or 'no SxxEyy'})")
            raise NeedsName(f"{Path(scan.get('source_dir') or '.').name}: {why}; name it: a series episode or a film")
        return found
    if found is not None and found.episode != name.episode:
        raise FstkError(f"the folder's names say {found.episode}, not {name.episode}")
    return name


def create_from_local(profile, folder: str | Path, *, actor: str, allow_parallel: bool = False,
                      existing: str = "error", name: ProjectName | None = None) -> ManifestStore:
    """Add the episode in ``folder``, as its names say or as ``name`` says (required when the names say nothing:
    ``NeedsName``). If the episode already has a project here, ``existing`` says what to do: ``"error"`` refuses;
    ``"inherit"`` keeps the project (its work, approvals and settings) and points it at this folder; ``"replace"``
    deletes that project's record (never its media) and starts a new one."""
    if existing not in ("error", "inherit", "replace"):
        raise FstkError(f"unknown choice for an existing project: {existing!r}")
    if rf_folder(folder):
        return _create_from_rf(profile, Path(folder), actor=actor, existing=existing, name=name,
                               allow_parallel=allow_parallel)
    scan = inspect_local_source(Path(folder))
    name = _local_name(scan, name)
    ep = name.episode
    store = store_for(profile, ep)
    if store.exists() and existing == "inherit":
        _reopen_hidden(profile, store, ep)
        with store.transaction(by=actor, reason=f"capture folder set to {scan['source_dir']} (existing project kept)",
                               stage="intake") as m:
            sources = dict(m.doc.get("sources") or {})
            sources["downloads_override"] = scan["source_dir"]
            if scan.get("archive_id_hint") and not sources.get("archive_item"):
                sources["archive_item"] = scan["archive_id_hint"]
            m.set_sources(sources)
        return store
    if store.exists() and existing == "replace":
        from fstk.workspace.removal import remove_episode

        remove_episode(profile, ep, {"project"}, actor=actor)   # refuses while a job runs; keeps the media
    elif _reopen_hidden(profile, store, ep):
        return store
    if store.exists():
        raise FstkError(f"{ep} already has a workspace ({store.path})")
    _shared_guard(profile, ep, allow_parallel)
    tbc = next((c["tbc_file"] for c in scan["captures"] if c.get("tbc_file")), "")
    stem = Path(tbc).stem
    prefix = f"{ep.series}-{ep.code}-"
    title, title_source = name.title, "named when added" if name.title else "none"
    if not title and stem.upper().startswith(prefix.upper()):
        title = stem[len(prefix):].rsplit("-", 1)[0].strip(" -_")
        title_source = "local capture filenames (unconfirmed)" if title else "none"
    m = Manifest.new(ep, title=title)
    sources = {"captures": [], "downloads_override": scan["source_dir"], "title_source": title_source}
    if name.sources_identity() != {"kind": "series"}:          # a folder that named itself adds nothing here
        sources["identity"] = name.sources_identity()
    if scan.get("archive_id_hint"):
        sources["archive_item"] = scan["archive_id_hint"]
    m.set_sources(sources)
    store.create(m, by=actor, reason=f"created from local folder {scan['source_dir']}")
    _publish(profile, ep)
    return store


def _create_from_rf(profile, folder: Path, *, actor: str, existing: str, name: ProjectName | None,
                    allow_parallel: bool) -> ManifestStore:
    """A project for a folder of raw RF captures (ADR 0019): named by the person (RF file names are not read for an
    identity), decoded by its intake into its own ``work/decoded`` folder, which then is its capture folder."""
    from fstk.stages.rfdecode import rf_files, system_from_names

    if name is None:
        raise NeedsName(f"{folder.name}: raw RF captures; name it: a series episode or a film")
    ep = name.episode
    store = store_for(profile, ep)
    decoded = profile.root("work", ep) / "decoded"
    if store.exists() and existing == "inherit":
        _reopen_hidden(profile, store, ep)
        with store.transaction(by=actor, reason=f"RF capture folder set to {folder} (existing project kept)",
                               stage="intake") as m:
            sources = dict(m.doc.get("sources") or {})
            sources.update(rf_folder=str(folder), downloads_override=str(decoded))
            m.set_sources(sources)
        return store
    if store.exists() and existing == "replace":
        from fstk.workspace.removal import remove_episode

        remove_episode(profile, ep, {"project"}, actor=actor)
    elif _reopen_hidden(profile, store, ep):
        return store
    if store.exists():
        raise FstkError(f"{ep} already has a workspace ({store.path})")
    _shared_guard(profile, ep, allow_parallel)
    m = Manifest.new(ep, title=name.title)
    names = [p.name for p in rf_files(folder)]
    sources = {"captures": [], "rf_folder": str(folder), "downloads_override": str(decoded),
               "title_source": "named when added" if name.title else "none",
               "rf": {"files": names, "system_from_names": system_from_names(names)}}
    if name.sources_identity() != {"kind": "series"}:
        sources["identity"] = name.sources_identity()
    m.set_sources(sources)
    store.create(m, by=actor, reason=f"created from raw RF captures in {folder}")
    _publish(profile, ep)
    return store


# ------------------------------------------------------------------------ linked pairs
def adjacent_pair(first: CatalogEntry, second: CatalogEntry) -> tuple[CatalogEntry, CatalogEntry]:
    """The two entries in story order if they are next to each other (same series and season, consecutive
    episodes) and each can be started as part of a pair; raises FstkError saying why not."""
    a, b = sorted((first, second), key=lambda e: (e.series, e.season, e.episode))
    if a.series != b.series or a.season != b.season or b.episode != a.episode + 1:
        raise FstkError(f"a special extended episode is two episodes next to each other in the same season; "
                        f"{a.series}:{a.code} and {b.series}:{b.code} are not")
    for e in (a, b):
        if not (e.selectable or e.pair_only):
            raise FstkError(f"{e.series}:{e.code} cannot be started from the catalog: {e.reason}")
    return a, b


def pair_title(a: CatalogEntry, b: CatalogEntry) -> str:
    """"Emissary" from "Emissary, Part I" and "Emissary, Part II"; else both titles."""
    import re

    ta, tb = (re.sub(r",?\s*Part\s+[IVX\d]+$", "", t.strip(), flags=re.IGNORECASE) for t in (a.title, b.title))
    return ta if ta and ta == tb else f"{a.title} / {b.title}"


def create_pair(profile, first: CatalogEntry, second: CatalogEntry, *, actor: str, catalog_summary: dict | None = None,
                existing: dict | None = None, downloads_base: str | Path | None = None) -> tuple[EpisodeId, EpisodeId]:
    """Add two consecutive episodes as one linked story (a "special extended episode", e.g. Emissary S01E01+E02).

    Each part stays an ordinary project with its own captures and its own steps. The link (``sources.pair``) makes
    the DVD choice of one part apply to the other, the queue run Part II after Part I, and Part II's DVD alignment
    start on the DVD where Part I's ends (the DVD carries the story as one feature). ``existing`` maps an episode
    that already has a project here to "inherit" or "replace" (see ``create_from_catalog``)."""
    a, b = adjacent_pair(first, second)
    existing = existing or {}
    parts = [str(a.episode_id), str(b.episode_id)]
    title = pair_title(a, b)
    for entry in (a, b):
        if existing_for_catalog(profile, entry) is not None and str(entry.episode_id) not in existing:
            raise FstkError(f"{entry.episode_id} already has a workspace; choose to keep or replace it")
    for n, entry in enumerate((a, b), start=1):
        store = create_from_catalog(profile, entry, actor=actor, catalog_summary=catalog_summary,
                                    existing=existing.get(str(entry.episode_id), "error"),
                                    downloads_base=downloads_base, as_pair_part=True)
        link = {"parts": parts, "part": n, "title": title}
        with store.transaction(by=actor, reason=f"linked with {parts[2 - n]} as {title} (part {n} of 2)",
                               stage="intake") as m:
            src = dict(m.doc.get("sources") or {})
            src["pair"] = link
            m.set_sources(src)
            m.set("mode.format", "two_part", by=actor, note=f"special extended episode {title}, part {n} of 2")
        _publish(profile, entry.episode_id)
    return a.episode_id, b.episode_id


def pair_of(manifest) -> dict | None:
    """The episode's link (``{"parts": [first, second], "part": 1|2, "title": ...}``), or None."""
    link = ((manifest.doc.get("sources") if manifest is not None else None) or {}).get("pair")
    return link if isinstance(link, dict) and len(link.get("parts") or []) == 2 else None


def partner_of(manifest) -> EpisodeId | None:
    link = pair_of(manifest)
    return EpisodeId.parse(link["parts"][2 - int(link["part"])]) if link else None
