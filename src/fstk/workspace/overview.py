"""One board for every episode on every machine: where each stands, by stage group.

Rows come from this machine's own job states and from each peer's published ``status.json`` (the shared workspace
already carries every job's step statuses and the reviews waiting). Each cell sums up the steps of one stage group
in the newest job that ran them: done, running, needs you, failed, partly done, or not started.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

#: Stage groups, in pipeline order, by plan step id (intake, delivery and re-encode plans share these ids).
GROUPS: list[tuple[str, frozenset[str]]] = [
    ("Download", frozenset({"download", "rf-decode"})),
    ("Stack", frozenset({"inventory", "stack-reference", "stack-render"})),
    ("Align", frozenset({"dvd-probe", "dvd-alignment", "cadence", "picture", "programme-start", "programme-end", "video-trim", "episode-splits", "disc-chapters"})),
    ("Audio", frozenset({"efm-decode", "efm-select", "sound", "ld-audio", "ac3", "retime", "audio-quality"})),
    ("Video", frozenset({"stretch-preview", "frame-fixes", "video-quality"})),
    ("Encode", frozenset({"encode"})),
    ("QC", frozenset({"remux", "qc", "episode-report", "pair-join", "side-join", "episode-split"})),
]
GROUP_NAMES = [g for g, _ in GROUPS] + ["Delivered"]

DONE, RUNNING, NEEDS, FAILED, PARTLY, NOT_STARTED = "done", "running", "needs you", "failed", "partly", ""
_BAD = {"failed", "blocked", "stale", "interrupted"}


@dataclass
class Row:
    episode: str
    title: str
    machine: str
    mine: bool
    cells: dict[str, str] = field(default_factory=dict)
    waiting: list[str] = field(default_factory=list)       # reviews waiting for a person
    state: str = ""                                          # "active" | "handed-off" | "adopted" …


def _stamp(job: str) -> str:
    """The time part of a job id ("delivery-ds9-s01e20-20261124t213700" → "20261124t213700")."""
    m = re.search(r"(\d{8}t\d{4,6})", job)
    return m.group(1) if m else job


def newest_steps(jobs: list[dict]) -> dict[str, str]:
    """{step id: status} taking each step from the newest job that has it run (a never-run step does not hide an
    older job's result)."""
    out: dict[str, tuple[str, str]] = {}
    for job in jobs:
        when = _stamp(str(job.get("job") or ""))
        for sid, status in (job.get("steps") or {}).items():
            status = str(status or "pending")
            if status in ("pending", "cancelled") and sid in out:
                continue
            if sid not in out or when >= out[sid][0] or out[sid][1] in ("pending", "cancelled"):
                out[sid] = (when, status)
    return {k: v[1] for k, v in out.items()}


def cell(statuses: list[str]) -> str:
    if not statuses:
        return NOT_STARTED
    if "awaiting-review" in statuses:
        return NEEDS
    if "running" in statuses:
        return RUNNING
    if any(s in _BAD for s in statuses):
        return FAILED
    if all(s == "passed" for s in statuses):
        return DONE
    return PARTLY if any(s == "passed" for s in statuses) else NOT_STARTED


def cells(steps: dict[str, str]) -> dict[str, str]:
    out = {}
    for name, ids in GROUPS:
        out[name] = cell([s for sid, s in steps.items() if sid in ids])
    qc = steps.get("qc")
    out["Delivered"] = DONE if qc == "passed" else NOT_STARTED
    return out


def row(episode: str, title: str, machine: str, jobs: list[dict], *, mine: bool, waiting: list[str] | None = None,
        state: str = "") -> Row:
    return Row(episode, title, machine, mine, cells(newest_steps(jobs)), list(waiting or []), state)
