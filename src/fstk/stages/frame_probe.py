"""Master frames → output frames through the encode's own chain (ADR 0016/0018).

``video-trim`` records how the encode script was made (``script_args`` in its report). Without pulldown removal the
map is arithmetic; with it (NTSC film) the same chain is built again with a probe at the frames around each estimate,
so the answer is the exact frame the encode shows. Used by ``episode-splits`` and ``disc-chapters``.
"""
from __future__ import annotations

from fractions import Fraction
from pathlib import Path

from fstk.core.errors import ArtifactError, GateError
from fstk.core.fsio import atomic_write_bytes, read_json

PROBE_REACH = 12               # output frames probed either side of each estimate


def trim_report(ctx, manifest) -> dict:
    """The ``video-trim`` report of the current encode script (with ``script_args``)."""
    script = ctx.artifact_path("encode_script", manifest)
    reports = ctx.root("reports")
    for p in sorted(reports.glob("video-trim-*.json"), reverse=True):
        doc = read_json(p)
        if doc.get("script") == str(script) and "script_args" in doc:
            return doc
    raise GateError("the trim report of the current encode script is missing: run video-trim again")


def first_output_at(master_frame: int, probe_map: dict[int, int]) -> int | None:
    """The first output frame showing ``master_frame`` or a later one (None: the probe does not reach it)."""
    after = [k for k, m in probe_map.items() if m >= master_frame]
    if not after:
        return None
    k = min(after)
    if k > 0 and k - 1 not in probe_map:
        return None
    return k


def output_frames(ctx, trim: dict, masters: list[int], *, master_rate: Fraction, output_rate: Fraction,
                  name: str) -> list[int | None]:
    """Each master frame's first output frame: -1 for one before the encode's first frame, None after its last."""
    from fstk.media.cadence_map import ivtc_vpy_script

    args = dict(trim["script_args"])
    pad, head, total = int(args["pad"]), int(args["trim_start"]), int(args["expected_frames"])
    picture = args.get("picture", "ivtc")
    per = Fraction(output_rate) / Fraction(master_rate)

    def inside(k: int) -> int | None:
        return -1 if k < 0 else k if k < total else None

    if picture != "ivtc":                          # no decimation: arithmetic
        return [inside((mf - pad) * int(per) - head) for mf in masters]
    estimates = [int((mf - pad) * per) - head for mf in masters]
    indices = sorted({i for e in estimates for i in range(e - PROBE_REACH, e + PROBE_REACH + 1) if 0 <= i < total})
    if not indices:
        return [-1 if e < 0 else None for e in estimates]
    probe_json = ctx.root("probe") / f"{name}-probe.json"
    probe_script = ctx.root("scripts") / f"{name}-probe.vpy"
    script = ivtc_vpy_script(args["source"], pad, head, int(args["trim_end"]), [tuple(r) for r in args["ranges"]],
                             args["repair"], expected_frames=total, probe_json=str(probe_json), chroma=args["chroma"],
                             video_cycles={int(k): v for k, v in (args.get("video_cycles") or {}).items()},
                             picture=picture, probe_indices=indices)
    probe_script.parent.mkdir(parents=True, exist_ok=True)
    probe_json.parent.mkdir(parents=True, exist_ok=True)
    probe_json.unlink(missing_ok=True)
    atomic_write_bytes(probe_script, script.encode())
    ctx.tool("vapoursynth").info(Path(probe_script))
    if not probe_json.is_file():
        raise ArtifactError("the probe did not write its frame map")
    probe = {int(k): int(v) for k, v in read_json(probe_json)["map"].items()}
    out: list[int | None] = []
    for mf in masters:
        if mf <= probe.get(0, -1):
            out.append(0 if mf == probe[0] else -1)        # at or before the first delivered frame
            continue
        out.append(first_output_at(mf, probe))
    return out
