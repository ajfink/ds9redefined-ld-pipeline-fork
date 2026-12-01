"""Comb-filter test: which NTSC 3D comb settings give the cleanest stack master (owner, 2026-12-01).

The stack template's ``adapt_threshold`` 0.1 / ``chroma_weight`` 2 came over from the earlier runbook's "sink
baseline" unmeasured; Orc's defaults are 1.0 / 1.0. They decide how much cross-colour (false colour on fine detail)
and dot crawl the master carries, before any later step can touch it (claude/FINDING-CHROMA-DENOISE-AND-TOPAZ.md).

For one episode whose captures are on disk, the episode's own stack project is rendered once per setting, limited
to a few short windows by a Frame Map between the Stacker and the Video Sink (Orc builds only the frames asked for).
Each result is measured with the video-quality metrics (chroma noise, cross-colour ratio, dot crawl in luma and
chroma, luma grain) and a still of each window's middle frame is written, with a Cb/Cr view. The report suggests a
setting; the person confirms it by eye before the template changes.
"""
from __future__ import annotations

import html
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from fstk.core.errors import ArtifactError, FstkError
from fstk.core.fsio import atomic_write_bytes, atomic_write_json
from fstk.core.timeutil import utc_now_iso, utc_stamp
from fstk.tools.orc_project import set_sink_path, split_nodes, strip_timecode_pads


@dataclass(frozen=True)
class Variant:
    name: str
    adapt_threshold: float
    chroma_weight: float
    note: str = ""


#: The template's values first (the reference every other one is compared with), then Orc's defaults, then the
#: other corners and one setting further towards the 3D result.
VARIANTS = (
    Variant("template", 0.1, 2.0, "current stack template (earlier runbook baseline)"),
    Variant("orc-default", 1.0, 1.0, "Decode-Orc's defaults"),
    Variant("t0.1-w1", 0.1, 1.0, ""),
    Variant("t1-w2", 1.0, 2.0, ""),
    Variant("t3-w1", 3.0, 1.0, "more of the 3D result"),
)
WINDOW = 120            # frames per window
EDGE = 4                # frames at each window edge not measured (the 3D comb's neighbours there are another window)
EVERY = 3               # measure every 3rd frame inside a window
FRACTIONS = (0.2, 0.5, 0.8)
GRAIN_LOSS_LIMIT = 0.03  # a setting that lowers luma grain by more than 3 % is never suggested
METRICS = ("cross_colour_ratio", "dot_crawl_luma", "dot_crawl_chroma", "cb_std", "cr_std")
Progress = Callable[[float, str], None]


def windows(frames: int, starts: list[int] | None = None, length: int = WINDOW) -> list[tuple[int, int]]:
    """0-based inclusive (first, last) windows inside a master of ``frames`` frames."""
    if frames < length + 2 * EDGE:
        raise FstkError(f"the stack has only {frames} frames; too few for a {length}-frame test window")
    starts = starts if starts else [int(frames * f) - length // 2 for f in FRACTIONS]
    out = []
    for s in starts:
        s = max(0, min(int(s), frames - length))
        if out and s <= out[-1][1]:
            raise FstkError(f"test windows overlap at frame {s}")
        out.append((s, s + length - 1))
    return out


def _set_param(block: list[str], name: str, kind: str, value) -> None:
    """Set (or add) one parameter of a node block."""
    for i, line in enumerate(block):
        if re.match(rf"^\s+{re.escape(name)}:\s*$", line) and i + 2 < len(block):
            m = re.match(r"^(\s+value:).*$", block[i + 2])
            if m:
                block[i + 2] = f"{m.group(1)} {value}"
                return
    try:
        at = next(i for i, line in enumerate(block) if re.match(r"^      parameters:\s*$", line)) + 1
    except StopIteration:
        block.append("      parameters:")
        at = len(block)
    block[at:at] = [f"        {name}:", f"          type: {kind}", f"          value: {value}"]


def test_project(text: str, ranges: str, variant: Variant, out: Path) -> str:
    """The episode's stack project, rendering only ``ranges`` (0-based, as Orc stores them) of the stacked stream
    to ``out`` (lossless FFV1) with ``variant``'s comb settings. Sources, frame maps and alignment are kept."""
    head, blocks, tail = split_nodes(strip_timecode_pads(text).text)

    def ids(stage: str) -> list[int]:
        return [i for i, b in blocks.items() if re.search(rf"(?m)^      stage: {stage}\s*$", "\n".join(b))]

    sinks, stackers = ids("video_sink"), ids("stacker")
    if len(sinks) != 1 or len(stackers) != 1:
        raise ArtifactError(f"stack project must have one stacker and one video_sink (found {len(stackers)} and "
                            f"{len(sinks)})")
    sink, stacker = sinks[0], stackers[0]
    block = list(blocks[sink])
    set_sink_path(block, str(out))
    _set_param(block, "decoder_type", "string", "ntsc3d")
    _set_param(block, "adapt_threshold", "double", variant.adapt_threshold)
    _set_param(block, "chroma_weight", "double", variant.chroma_weight)
    _set_param(block, "noise_reduction", "double", 0)
    blocks[sink] = block
    new = max(blocks) + 1
    blocks[new] = [f"    - id: {new}", "      stage: frame_map", "      node_type: TRANSFORM",
                   "      display_name: Frame Map", "      user_label: Comb test windows", "      x: 2700", "      y: 200",
                   "      parameters:", "        ranges:", "          type: string", f"          value: {ranges}"]
    edges = list(tail)
    hits = [i for i in range(len(edges) - 1) if edges[i].strip() == f"- from: {stacker}"
            and edges[i + 1].strip() == f"to: {sink}"]
    if len(hits) != 1:
        raise ArtifactError("stack project has no single Stacker → Video Sink edge to put the test window on")
    i = hits[0]
    edges[i:i + 2] = [f"    - from: {stacker}", f"      to: {new}", f"    - from: {new}", f"      to: {sink}"]
    lines = [*head, "  nodes:"]
    for k in sorted(blocks):
        lines.extend(blocks[k])
    lines.append("  edges:")
    lines.extend(edges)
    return "\n".join(lines) + "\n"


def measured_positions(wins: list[tuple[int, int]]) -> list[list[int]]:
    """Positions in the rendered (windows joined) file that are measured, per window."""
    out, at = [], 0
    for first, last in wins:
        n = last - first + 1
        out.append(list(range(at + EDGE, at + n - EDGE, EVERY)))
        at += n
    return out


def measure(frames: dict, reference: dict | None = None) -> dict:
    """Medians over the measured frames; ``reference``: the same positions of the reference setting (luma change)."""
    from fstk.quality import measure as qm

    rows: dict[str, list[float]] = {k: [] for k in (*METRICS, "grain_std", "luma_change")}
    for pos, p in frames.items():
        cn = qm.chroma_noise(p)
        if cn:
            for k in ("cb_std", "cr_std", "dot_crawl_luma", "dot_crawl_chroma"):
                rows[k].append(cn[k])
        cc = qm.cross_colour_ratio(p)
        if cc is not None:
            rows["cross_colour_ratio"].append(cc)
        g = qm.grain_power(p.y)
        if g:
            rows["grain_std"].append(g["std"])
        if reference is not None and pos in reference:
            rows["luma_change"].append(float(np.abs(p.y - reference[pos].y).mean()))
    return {k: (round(statistics.median(v), 4) if v else None) for k, v in rows.items()} | {"frames": len(frames)}


def suggest(results: dict[str, dict]) -> tuple[str, dict[str, float]]:
    """The setting with the lowest summed metrics relative to the template's, among those that keep luma grain
    (within GRAIN_LOSS_LIMIT). Lower is cleaner for every metric used."""
    ref = results[VARIANTS[0].name]
    scores: dict[str, float] = {}
    for name, r in results.items():
        if r.get("grain_std") and ref.get("grain_std") and r["grain_std"] < ref["grain_std"] * (1 - GRAIN_LOSS_LIMIT):
            continue
        parts = [r[m] / ref[m] for m in METRICS if r.get(m) is not None and ref.get(m)]
        if parts:
            scores[name] = round(sum(parts) / len(parts), 4)
    if not scores:
        raise FstkError("no setting could be measured (too little flat picture in the test windows?)")
    return min(scores, key=scores.get), scores


# ------------------------------------------------------------------------------ stills
def to_rgb(p) -> np.ndarray:
    """BT.601 limited range → 8-bit RGB, for looking at only."""
    import cv2

    h, w = p.y.shape
    u = cv2.resize(p.u, (w, h), interpolation=cv2.INTER_LINEAR) - 128.0
    v = cv2.resize(p.v, (w, h), interpolation=cv2.INTER_LINEAR) - 128.0
    y = 1.164 * (p.y - 16.0)
    r = y + 1.596 * v
    g = y - 0.392 * u - 0.813 * v
    b = y + 2.017 * u
    return np.clip(np.dstack([r, g, b]), 0, 255).astype(np.uint8)


def chroma_view(p, gain: float = 4.0) -> np.ndarray:
    """Cb beside Cr, around mid-grey, amplified: cross-colour and colour noise show as texture."""
    cb = np.clip(128 + (p.u - 128) * gain, 0, 255)
    cr = np.clip(128 + (p.v - 128) * gain, 0, 255)
    return np.hstack([cb, np.full((cb.shape[0], 4), 255.0), cr]).astype(np.uint8)


def write_png(path: Path, image: np.ndarray) -> None:
    import cv2

    ok, buf = cv2.imencode(".png", image[:, :, ::-1] if image.ndim == 3 else image)
    if not ok:
        raise ArtifactError(f"could not encode {path.name}")
    atomic_write_bytes(path, buf.tobytes())


# ------------------------------------------------------------------------------ the run
def run(profile, episode, manifest, project: Path, *, orc, ff, out_dir: Path, starts: list[int] | None = None,
        variants=VARIANTS, progress: Progress | None = None, cancel=None) -> dict:
    """Render, measure and report. Returns the report (also written as ``report.json`` and ``report.html``)."""
    frames = int(manifest.require("stack.frames"))
    wins = windows(frames, starts)
    ranges = ",".join(f"{a}-{b}" for a, b in wins)
    out_dir.mkdir(parents=True, exist_ok=True)
    text = project.read_text(encoding="utf-8")
    positions = measured_positions(wins)
    flat = [p for group in positions for p in group]
    middles = [group[len(group) // 2] for group in positions]
    total = len(variants)
    results: dict[str, dict] = {}
    reference: dict | None = None
    report = {"schema": "fstk-comb-test-v1", "episode": str(episode), "utc": utc_now_iso(), "project": str(project),
              "windows": [{"first": a, "last": b} for a, b in wins], "frames_per_window": WINDOW,
              "variants": [vars(v) for v in variants], "results": results, "stills": {}}

    def say(k: float, what: str) -> None:
        from fstk.tools.process import PAUSE

        if progress:      # Pause freezes every tool the app runs, this one's too (Flex 2026-12-01: it sat at 0 %)
            progress(k, what + (" — held: the app is paused (Resume on the Progress tab)" if PAUSE.is_paused else ""))

    for n, v in enumerate(variants):
        if cancel is not None and cancel.is_set():
            raise FstkError("stopped by the person")
        video = out_dir / f"{v.name}.mkv"
        proj = out_dir / f"{v.name}.orcprj"
        atomic_write_bytes(proj, test_project(text, ranges, v, video).encode("utf-8"))
        video.unlink(missing_ok=True)
        say(n / total, f"rendering {v.name} (adapt_threshold {v.adapt_threshold}, chroma_weight {v.chroma_weight})")
        def orc_line(_stream: str, line: str, _n=n, _v=v) -> None:   # Orc's own words, so a stall shows
            line = line.strip()
            if line:
                say(_n / total, f"{_v.name}: Orc: {line[:140]}")

        res, _log = orc.process_project(proj, log_name=f"comb-test-{v.name}", cancel=cancel, on_line=orc_line)
        if not video.is_file() or video.stat().st_size == 0:
            raise ArtifactError(f"Orc made no test render for {v.name} ({res.describe()})")
        say((n + 0.6) / total, f"counting {v.name}'s frames")
        count = ff.count_frames(video, cancel=cancel)
        if count != len(wins) * WINDOW:
            raise ArtifactError(f"{v.name}: {count} frames rendered, expected {len(wins) * WINDOW}")
        info = ff.probe(video).only("video").raw
        w, h = int(info["width"]), int(info["height"])
        say((n + 0.7) / total, f"measuring {v.name}")
        planes = ff.planes(video, flat, w, h, cancel=cancel)
        results[v.name] = measure(planes, reference)
        if reference is None:
            reference = planes
        stills = []
        for k, pos in enumerate(middles):
            pic, chroma = out_dir / f"{v.name}-w{k + 1}.png", out_dir / f"{v.name}-w{k + 1}-chroma.png"
            write_png(pic, to_rgb(planes[pos]))
            write_png(chroma, chroma_view(planes[pos]))
            stills.append({"window": k + 1, "picture": pic.name, "chroma": chroma.name})
        report["stills"][v.name] = stills
        atomic_write_json(out_dir / "report.json", report)
    best, scores = suggest(results)
    report["scores"], report["suggested"] = scores, best
    atomic_write_json(out_dir / "report.json", report)
    atomic_write_bytes(out_dir / "report.html", html_report(report).encode("utf-8"))
    say(1.0, f"done: suggested {best}")
    return report


def html_report(r: dict) -> str:
    esc = html.escape
    names = [v["name"] for v in r["variants"]]
    best = r.get("suggested")
    head = "".join(f"<th>{esc(m)}</th>" for m in (*METRICS, "grain_std", "luma_change", "score"))
    rows = []
    for v in r["variants"]:
        res, n = r["results"].get(v["name"], {}), v["name"]
        cells = "".join(f"<td>{'' if res.get(m) is None else res[m]}</td>"
                        for m in (*METRICS, "grain_std", "luma_change"))
        score = r.get("scores", {}).get(n, "excluded (grain)")
        mark = " style='background:#e6f4ea;font-weight:bold'" if n == best else ""
        rows.append(f"<tr{mark}><td>{esc(n)}</td><td>{v['adapt_threshold']}</td><td>{v['chroma_weight']}</td>"
                    f"{cells}<td>{score}</td></tr>")
    gallery = []
    for k, win in enumerate(r["windows"]):
        figs = "".join(
            f"<figure><figcaption>{esc(n)}</figcaption><img src='{esc(s['picture'])}'><img src='{esc(s['chroma'])}'>"
            f"</figure>" for n in names for s in r["stills"].get(n, []) if s["window"] == k + 1)
        gallery.append(f"<h3>Window {k + 1}: frames {win['first']}–{win['last']} (middle frame)</h3>"
                       f"<div class='row'>{figs}</div>")
    return f"""<!doctype html><html><head><meta charset='utf-8'><title>Comb-filter test {esc(r['episode'])}</title>
<style>body{{font-family:system-ui,sans-serif;margin:20px}}table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;
padding:4px 8px;text-align:right}}td:first-child{{text-align:left}}.row{{display:flex;flex-wrap:wrap;gap:12px}}
figure{{margin:0}}figure img{{display:block;max-width:760px;border:1px solid #ccc;margin-bottom:4px}}</style></head><body>
<h1>Comb-filter test — {esc(r['episode'])}</h1>
<p>Each setting renders the same {len(r['windows'])} windows of {r['frames_per_window']} frames from the episode's own
stack project. Lower is cleaner for every column but <b>grain_std</b> (luma grain: should stay the same) and
<b>luma_change</b> (how much the luma differs from the template's setting). The score is the average of the five
cleanliness columns relative to the template's (1.0 = same; lower = cleaner); a setting that loses more than
{int(GRAIN_LOSS_LIMIT * 100)} % of the grain is not scored. Suggested: <b>{esc(str(best))}</b> — confirm by eye below.</p>
<table><tr><th>setting</th><th>adapt_threshold</th><th>chroma_weight</th>{head}</tr>{''.join(rows)}</table>
<p>Under each picture, Cb (left) and Cr (right) ×4 around mid-grey: false colour and colour noise show as texture
there; a cleaner setting looks smoother on flat areas and fine detail.</p>
{''.join(gallery)}
<p style='color:#666'>Generated {esc(r['utc'])} · {esc(r['project'])}</p></body></html>"""


def report_dir(profile, episode) -> Path:
    return profile.root("reports", episode) / f"comb-test-{utc_stamp()}"
