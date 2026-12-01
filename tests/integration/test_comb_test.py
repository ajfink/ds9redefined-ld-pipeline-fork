"""Comb-filter test (claude/FINDING-CHROMA-DENOISE-AND-TOPAZ.md, A1b): the test project, the windows, the
measurements, the suggestion and the report — with a stand-in Orc that renders synthetic test pictures."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from fstk.core.errors import FstkError
from fstk.quality import comb_test as ct
from fstk.quality.frames import Planes
from fstk.tools.ffmpeg import FFmpeg
from fstk.tools.orc_project import split_nodes

FIX = Path(__file__).parents[1] / "fixtures" / "orc" / "s01e20-stack-with-timecode-pads.orcprj"
HAVE = shutil.which("ffmpeg") and shutil.which("ffprobe")


def test_the_test_project_renders_only_the_windows_with_the_setting(tmp_path):
    out = tmp_path / "t3-w1.mkv"
    text = ct.test_project(FIX.read_text(encoding="utf-8"), "100-219,500-619", ct.VARIANTS[4], out)
    head, blocks, tail = split_nodes(text)
    stages = {i: re.search(r"stage: (\S+)", "\n".join(b)).group(1) for i, b in blocks.items()}
    sink = next(i for i, s in stages.items() if s == "video_sink")
    stacker = next(i for i, s in stages.items() if s == "stacker")
    fm = max(blocks)
    assert stages[fm] == "frame_map" and "value: 100-219,500-619" in "\n".join(blocks[fm])
    sink_text = "\n".join(blocks[sink])
    for name, value in (("adapt_threshold", "3.0"), ("chroma_weight", "1.0"), ("noise_reduction", "0"),
                        ("decoder_type", "ntsc3d"), ("ffmpeg_format", "mkv-ffv1")):
        assert re.search(rf"{name}:\n\s+type: \w+\n\s+value: {re.escape(value)}\n", sink_text + "\n"), name
    assert f"value: {out}" in sink_text
    edges = "\n".join(tail)
    assert f"- from: {stacker}\n      to: {fm}" in edges and f"- from: {fm}\n      to: {sink}" in edges
    assert f"- from: {stacker}\n      to: {sink}" not in edges
    from fstk.tools.orc_project import strip_timecode_pads

    master_text = strip_timecode_pads(FIX.read_text(encoding="utf-8")).text   # the master's project: PADs out
    assert text.count("PAD_1") == master_text.count("PAD_1") < FIX.read_text(encoding="utf-8").count("PAD_1")


def test_windows_default_spread_clamped_and_never_overlapping():
    assert ct.windows(10_000) == [(1940, 2059), (4940, 5059), (7940, 8059)]
    assert ct.windows(10_000, [-50, 9990]) == [(0, 119), (9880, 9999)]
    with pytest.raises(FstkError, match="overlap"):
        ct.windows(10_000, [100, 150])
    with pytest.raises(FstkError, match="too few"):
        ct.windows(100)


def _frame(rng, *, chroma_noise: float, grain: float = 3.0, h=96, w=128) -> Planes:
    y = 110 + rng.normal(0, grain, (h, w))
    u = 128 + rng.normal(0, chroma_noise, (h, w // 2))
    v = 128 + rng.normal(0, chroma_noise, (h, w // 2))
    return Planes(y.astype(np.float32), u.astype(np.float32), v.astype(np.float32))


def test_the_suggestion_is_the_cleanest_setting_that_keeps_the_grain():
    rng = np.random.default_rng(1)
    noisy = {i: _frame(rng, chroma_noise=4) for i in range(6)}
    clean = {i: _frame(rng, chroma_noise=1.5) for i in range(6)}
    cleanest_but_smoothed = {i: _frame(rng, chroma_noise=0.5, grain=1.5) for i in range(6)}
    results = {"template": ct.measure(noisy), "orc-default": ct.measure(clean, noisy),
               "t3-w1": ct.measure(cleanest_but_smoothed, noisy)}
    best, scores = ct.suggest(results)
    assert best == "orc-default" and "t3-w1" not in scores and scores["orc-default"] < scores["template"] == 1.0
    assert results["orc-default"]["luma_change"] > 0


@pytest.mark.skipif(not HAVE, reason="ffmpeg/ffprobe not on PATH")
def test_a_run_renders_measures_and_reports_each_setting(tmp_path):
    """A stand-in Orc writes, for each test project, a 4:2:2 10-bit FFV1 file whose colour noise falls as
    adapt_threshold rises; the run measures them, suggests the cleanest and writes the report and stills."""
    calls = []

    class FakeOrc:
        def process_project(self, project, *, log_name="", cancel=None, on_line=None):
            text = Path(project).read_text(encoding="utf-8")
            out = re.search(r"value: (\S+\.mkv)\n", text).group(1)
            thr = float(re.search(r"adapt_threshold:\n\s+type: double\n\s+value: (\S+)", text).group(1))
            ranges = re.search(r"user_label: Comb test windows[\s\S]*?value: (\S+)", text).group(1)
            frames = sum(int(b) - int(a) + 1 for a, b in (r.split("-") for r in ranges.split(",")))
            calls.append((thr, frames))
            noise = max(2, int(40 / (1 + thr)))
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=c=0x707070:s=192x128:r=30000/1001,format=yuv422p10le",
                            "-vf", f"noise=c0s=6:c0f=t,noise=c1s={noise}:c2s={noise}:c1f=t:c2f=t",
                            "-frames:v", str(frames), "-c:v", "ffv1", "-pix_fmt", "yuv422p10le", "-y", out], check=True)
            return SimpleNamespace(describe=lambda: "ok", returncode=0), ""

    manifest = SimpleNamespace(require=lambda key: 1000)
    project = tmp_path / "stack.orcprj"
    project.write_text(FIX.read_text(encoding="utf-8"), encoding="utf-8")
    out = tmp_path / "comb-test"
    steps = []
    rep = ct.run(None, "DS9:S01E20", manifest, project, orc=FakeOrc(), ff=FFmpeg("ffmpeg", "ffprobe"), out_dir=out,
                 progress=lambda k, what: steps.append(what))
    assert [c[1] for c in calls] == [3 * ct.WINDOW] * len(ct.VARIANTS)
    assert rep["suggested"] == "t3-w1"                      # the least colour noise, grain unchanged
    assert set(rep["results"]) == {v.name for v in ct.VARIANTS}
    assert rep["results"]["template"]["cb_std"] > rep["results"]["t3-w1"]["cb_std"]
    saved = json.loads((out / "report.json").read_text())
    assert saved["suggested"] == "t3-w1" and len(saved["stills"]["template"]) == 3
    page = (out / "report.html").read_text(encoding="utf-8")
    assert "Suggested: <b>t3-w1</b>" in page and "template-w1-chroma.png" in page
    assert all((out / s["picture"]).is_file() and (out / s["chroma"]).is_file()
               for stills in saved["stills"].values() for s in stills)
    assert steps[-1] == "done: suggested t3-w1"


def test_ready_needs_the_captures_but_not_an_active_episode(tmp_path, monkeypatch):
    """Owner 2026-12-01: not possible on S02E09 (captures deleted after the stack); a handed-off episode whose
    captures are still here is fine — the test only reads them."""
    from fstk.ui.services import Services
    from tests.unit.test_capture_release import EP, _episode

    prof, ws, folder = _episode(tmp_path)
    with ws.store.transaction(by="t", reason="project") as m:
        project = prof.root("stack", EP) / "stack.orcprj"
        project.parent.mkdir(parents=True, exist_ok=True)
        project.write_text(FIX.read_text(encoding="utf-8"), encoding="utf-8")
        m.set_artifact("stack_project", root="stack", name=project.name)
    svc = Services(prof)
    assert svc.comb_test_ready(EP) == ""
    monkeypatch.setattr(svc, "frozen_reason", lambda ep: "handed off to mac-1")
    assert svc.comb_test_ready(EP) == ""
    svc.release_captures(EP, actor="op")
    assert "deleted after the stack" in svc.comb_test_ready(EP)
