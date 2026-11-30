"""A picture of how well the retimed 5.1 lines up with the LaserDisc audio, so the check can be *looked at*.

Top: how far the retimed sound is from the LD sound (ms) along the episode, every measured 10 s stretch one dot.
The green band is what passes (±20 ms); the dashed line is the median. Each edit (a place where the retime inserted
or cut sound) is a vertical line, green if the sound on both sides of it matched and red if it did not, with the
stretches measured just before and after it drawn larger. Dots beyond the scale sit on the frame edge with their
value. Bottom: how alike the two sounds were in each stretch (low = the measurement is not trusted and the stretch
is left out). Pure Pillow, no plotting library.
"""

from __future__ import annotations

from pathlib import Path

GREEN, RED, AMBER, GREY = (80, 190, 110), (230, 80, 80), (240, 180, 60), (120, 120, 120)
BG, PANEL, INK, DIM = (24, 24, 24), (34, 34, 34), (235, 235, 235), (160, 160, 160)
W, H = 1400, 760
LEFT, RIGHT = 92, 28


def clock(seconds: float) -> str:
    s = round(seconds)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def headline(rep: dict) -> tuple[str, str]:
    """(tone, one plain sentence) for the report's summary and the picture's title."""
    th = rep.get("thresholds") or {}
    bad = [g for g in rep.get("gaps", []) if g.get("status") != "PASS"]
    median, within = float(rep.get("median_offset_ms", 0.0)), float(rep.get("within_fraction", 0.0))
    limit = float(th.get("within_ms", 20.0))
    if rep.get("status") == "PASS":
        return "good", (f"The retimed 5.1 follows the LD audio: median {median:+.1f} ms, {within:.0%} of the stretches "
                        f"within {limit:.0f} ms, all {len(rep.get('gaps', []))} edit(s) line up.")
    parts = []
    if abs(median) > float(th.get("max_median_ms", 10.0)):
        parts.append(f"the median is {median:+.1f} ms off")
    if within < float(th.get("min_within_fraction", 0.9)):
        parts.append(f"only {within:.0%} of the stretches are within {limit:.0f} ms")
    if bad:
        where = ", ".join(clock(float(g.get("expected_start_s", 0))) for g in bad[:4])
        parts.append(f"{len(bad)} edit(s) do not line up (at {where})")
    text = "The retimed 5.1 does not match the LD audio: " + "; ".join(parts or ["see the chart"]) + "."
    if bad and abs(median) <= float(th.get("max_median_ms", 10.0)) and within >= float(th.get("min_within_fraction", 0.9)):
        text += (" Everywhere else the two line up, so this is local to the edit(s): listen to the seconds around "
                 "them, in the 5.1 and the LD stereo, before deciding.")
    return "bad", text


def _span(rep: dict) -> float:
    ts = [float(r["t_s"]) + float((rep.get("thresholds") or {}).get("chunk_s", 10.0)) for r in rep.get("chunks", [])]
    for g in rep.get("gaps", []):
        ts += [float(g.get("expected_end_s", 0)) + 12.0]
    return max(ts or [60.0])


def render_chart(rep: dict, path) -> Path:
    from PIL import Image, ImageDraw

    th = rep.get("thresholds") or {}
    limit, med_limit = float(th.get("within_ms", 20.0)), float(th.get("max_median_ms", 10.0))
    min_corr = float(th.get("min_corr", 0.6))
    chunks, gaps = rep.get("chunks", []), rep.get("gaps", [])
    skipped = rep.get("skipped_chunks", [])
    span = _span(rep)
    img = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(img)
    tone, text = headline(rep)
    d.text((LEFT, 12), f"Retimed 5.1 against the LD audio: {rep.get('episode', '')}   {rep.get('status', '')}",
           fill=GREEN if tone == "good" else RED)
    d.text((LEFT, 30), text[:200], fill=INK)
    d.text((LEFT, 48), "Dots are 10 s stretches; the green band passes. Vertical lines are edits (red = the sound next "
                       "to it does not line up). Big dots are the stretches just before and after an edit.", fill=DIM)

    shown = [float(r["offset_ms"]) for r in chunks]
    for g in gaps:
        shown += [float(r["offset_ms"]) for r in g.get("before", []) + g.get("after", []) if r["corr"] >= min_corr]
    reach = max([limit * 2.0] + [min(abs(v), limit * 6) for v in shown]) * 1.1
    top = (LEFT, 80, W - RIGHT, 470)
    bot = (LEFT, 520, W - RIGHT, 700)

    def x(t):
        return LEFT + (W - LEFT - RIGHT) * min(max(t / span, 0.0), 1.0)

    def y_off(v):
        v = max(-reach, min(reach, v))
        return top[1] + (top[3] - top[1]) * (0.5 - v / (2 * reach))

    def y_cor(c):
        return bot[3] - (bot[3] - bot[1]) * max(0.0, min(1.0, c))

    for box in (top, bot):
        d.rectangle(box, fill=PANEL, outline=(70, 70, 70))
    d.rectangle((top[0], y_off(limit), top[2], y_off(-limit)), fill=(32, 54, 38))
    for v in (-limit, 0.0, limit):
        d.line((top[0], y_off(v), top[2], y_off(v)), fill=(70, 120, 80) if v else (90, 90, 90))
        d.text((8, y_off(v) - 6), f"{v:+.0f} ms", fill=DIM)
    for v in (-med_limit, med_limit):
        d.line((top[0], y_off(v), top[2], y_off(v)), fill=(60, 90, 66))
    step = 60 if span <= 900 else 300 if span <= 3600 else 600
    for t in range(0, int(span) + 1, step):
        for box in (top, bot):
            d.line((x(t), box[1], x(t), box[3]), fill=(46, 46, 46))
        d.text((x(t) - 12, bot[3] + 6), clock(t), fill=DIM)
    d.text((8, top[1] - 14), "offset (ms)", fill=DIM)
    d.text((8, bot[1] - 14), "alike (0-1)", fill=DIM)
    for c, label in ((min_corr, f"trusted from {min_corr:.1f}"), (1.0, "1.0"), (0.0, "0")):
        d.line((bot[0], y_cor(c), bot[2], y_cor(c)), fill=(90, 90, 90) if c == min_corr else (50, 50, 50))
        d.text((8, y_cor(c) - 6), label if c == min_corr else f"{c:.1f}", fill=DIM)

    med = float(rep.get("median_offset_ms", 0.0))
    d.line((top[0], y_off(med), top[2], y_off(med)), fill=AMBER, width=1)
    d.text((top[2] - 160, y_off(med) - 14), f"median {med:+.1f} ms", fill=AMBER)

    def dot(t, off, corr, big=False, bad=False):
        cx, cy = x(t + float(th.get("chunk_s", 10.0)) / 2), y_off(off)
        clipped = abs(off) > reach
        r = 6 if big else 3
        col = RED if bad or abs(off) > limit else GREEN
        d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=col, outline=INK if big else None)
        if clipped:
            d.text((cx + 8, cy - 6), f"{off:+.0f}", fill=RED)
        cy2 = y_cor(corr)
        d.ellipse((cx - r, cy2 - r, cx + r, cy2 + r), fill=GREEN if corr >= min_corr else GREY)

    for g in gaps:
        ok = g.get("status") == "PASS"
        gx = x(float(g.get("expected_start_s", 0)))
        d.line((gx, top[1], gx, bot[3]), fill=GREEN if ok else RED, width=1 if ok else 2)
        if abs(float(g.get("expected_end_s", 0)) - float(g.get("expected_start_s", 0))) > 0.05:
            d.rectangle((gx, top[1], x(float(g.get("expected_end_s", 0))) + 1, top[1] + 5), fill=GREEN if ok else RED)
        d.text((gx + 3, top[1] + 8), g.get("label", "edit").replace("edit@", ""), fill=GREEN if ok else RED)
    for r in chunks:
        dot(float(r["t_s"]), float(r["offset_ms"]), float(r["corr"]))
    for g in gaps:
        for r in g.get("before", []) + g.get("after", []):
            dot(float(r["t_s"]), float(r["offset_ms"]), float(r["corr"]), big=True,
                bad=g.get("status") != "PASS" and abs(float(r["offset_ms"])) > limit and r["corr"] >= min_corr)
    for t in skipped:                                         # not trusted: marked on the lower panel only
        cx = x(float(t) + float(th.get("chunk_s", 10.0)) / 2)
        d.line((cx - 3, bot[3] - 3, cx + 3, bot[3] + 0), fill=GREY)
    d.text((LEFT, H - 22), f"{len(chunks)} stretches measured"
           + (f", {len(skipped)} left out (sound too unlike to trust)" if skipped else "")
           + f"; {sum(g.get('status') == 'PASS' for g in gaps)} of {len(gaps)} edits line up.", fill=DIM)
    path = Path(path)
    tmp = path.with_name(path.name + ".part")
    img.save(tmp, format="PNG")
    tmp.replace(path)
    return path
