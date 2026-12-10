"""A film on several sides (ADR 0017): each side is its own project, ``FILM:<CODE>-SIDE-<n>``, delivered and approved
on its own; the last side's delivery ends by joining every side into one file (``side-join``).

A side knows its film from ``sources.identity`` (``side``, ``sides``, ``programme``, ``title``, ``year``), so the
projects need no other link: side ``k`` of the film is ``FILM:<CODE>-SIDE-<k>``.
"""
from __future__ import annotations

from fstk.core.identity import FILM, EpisodeId


def side_info(manifest) -> dict | None:
    """``{"side", "sides", "programme", "title", "year"}`` for one side of a film on several sides, else None."""
    ident = (manifest.doc.get("sources") or {}).get("identity") or {}
    try:
        side, sides = int(ident.get("side") or 0), int(ident.get("sides") or 0)
    except (TypeError, ValueError):
        return None
    if sides < 2 or not 1 <= side <= sides or not manifest.episode.is_film:
        return None
    return {"side": side, "sides": sides, "programme": str(ident.get("programme") or ""),
            "title": str(ident.get("title") or manifest.title or ""), "year": ident.get("year")}


def side_episode(episode: EpisodeId, side: int) -> EpisodeId:
    """Side ``side`` of the film whose side ``episode`` is."""
    code = episode.code
    base = code.rsplit("-SIDE-", 1)[0]
    return EpisodeId(FILM, f"{base}-SIDE-{int(side)}")


def all_sides(manifest) -> list[EpisodeId]:
    info = side_info(manifest)
    if info is None:
        return []
    return [side_episode(manifest.episode, k) for k in range(1, info["sides"] + 1)]


def ends_at_a_side_change(manifest) -> bool:
    """Another side follows this one: where it ends is chosen (programme-end)."""
    info = side_info(manifest)
    return bool(info and info["side"] < info["sides"])


def starts_at_a_side_change(manifest) -> bool:
    info = side_info(manifest)
    return bool(info and info["side"] > 1)


def joins_the_sides(manifest) -> bool:
    """The last side's delivery ends with ``side-join``."""
    info = side_info(manifest)
    return bool(info and info["side"] == info["sides"])
