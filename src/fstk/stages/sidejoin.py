"""``side-join``: every side of a film on several sides, approved one by one, joined into one file (ADR 0017).

Owner, 2026-12-10 (PLAN-ANY-LASERDISC phase 2): "order the sides; choose the cut at each side change from thumbnails;
chapters per side". Each side is its own project (``FILM:<CODE>-SIDE-<n>``), made, checked and approved on its own,
its start and end at the side changes already cut (``programme-start``, ``programme-end``). This step runs last in
the last side's delivery and puts the approved sides end to end, stream copy only, with a chapter at the start of
each side, as ``pair-join`` does for a two-part story (the same checks: matching streams and parameter sets, frame
count, duration, chapters, every picture's time, a full decode). The side files stay.
"""
from __future__ import annotations

from fstk.core.errors import FstkError, GateError

from .base import register
from .pairjoin import _Join
from .remux import final_stem


def joined_film_stem(info: dict, episode) -> str:
    """"Aliens (1986) - LD": the film's own name, without the side."""
    from fstk.core.identity import EpisodeId

    programme = info.get("programme") or str(episode)
    try:
        ep = EpisodeId.parse(programme)
    except FstkError:
        ep = episode
    return final_stem(ep, info.get("title"), {"title": info.get("title"), "year": info.get("year")})


@register
class SideJoin(_Join):
    id = "side-join"
    title = "Join the sides"
    description = ("Put the approved sides of a film on several sides end to end in one file (stream copy, a chapter "
                   "per side), and check it.")
    writes_artifacts = ("sides_joined",)
    report_schema = "fstk-side-join-v1"
    artifact = "sides_joined"

    def _members(self, ctx) -> dict:
        from fstk.workflow.engine import EpisodeWorkspace
        from fstk.workspace.sides import all_sides, side_info

        m = ctx.manifest
        info = side_info(m)
        if info is None or info["side"] != info["sides"]:
            raise GateError("only the last side of a film on several sides joins the sides")
        parts = []
        for k, ep in enumerate(all_sides(m), start=1):
            if ep == ctx.episode:
                parts.append((ep, m))
                continue
            try:
                parts.append((ep, EpisodeWorkspace(ctx.profile, ep).store.load()))
            except FstkError as exc:
                raise GateError(f"side {k} ({ep}) cannot be read here: {exc}. Add its captures and deliver it "
                                "first") from None
        names = [f"Side {k}" for k in range(1, len(parts) + 1)]
        return {"parts": parts, "names": names, "stem": joined_film_stem(info, ctx.episode), "report": "side-join",
                "title": info["title"]}
