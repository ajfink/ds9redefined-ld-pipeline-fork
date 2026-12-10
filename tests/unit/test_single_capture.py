"""One capture is enough (owner, 2026-12-10, any LaserDisc): nothing to align or stack. Orc measures the capture's frame
map (its CLV time-code PADs are taken out as for a stack) and decodes it to the lossless master."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.tools.orc import RefreshResult, project_source_labels, validate_render_evidence
from fstk.tools.orc_project import (
    build_single_project,
    bundled_template,
    frame_map_ranges,
    map_frame_count,
    strip_timecode_pads,
)
from fstk.tools.process import ProcessResult
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workspace.space import GIB, SpaceLedger
from tests.unit.test_stack_stages import FakeFF, Usage

FILM = EpisodeId.film("Aliens", 1986)
FRAMES = 1000
#: a CLV capture: the time code skips a number every 900 frames, Orc pads it
CLV_MAP = "0-899,PAD_1,900-1798,PAD_1,1799-2697,PAD_1,2698-2999"


class SingleOrc:
    def __init__(self, ranges=f"0-{FRAMES - 1}", render_frames=FRAMES):
        self.ranges, self.render_frames = ranges, render_frames
        self.refreshes, self.renders = [], []

    def refresh(self, project, *, log_name="", cancel=None, on_progress=None, only=None):
        text = Path(project).read_text(encoding="utf-8")
        self.refreshes.append(text)
        text = text.replace("      tool_refresh:\n        tool: field_mapping\n",
                            "      tool_refresh:\n        tool: field_mapping\n      parameters:\n        ranges:\n"
                            f"          type: string\n          value: {self.ranges}\n", 1)
        Path(project).write_text(text, encoding="utf-8")
        report = {"completed": True, "saved": True,
                  "nodes": [{"stage": "frame_map", "tool": "field_mapping", "status": "success"}]}
        return RefreshResult(report, ProcessResult(["orc"], 0, 0.1, b"", [], None))

    def process_project(self, project, *, log_name="", cancel=None, on_line=None):
        text = Path(project).read_text(encoding="utf-8")
        self.renders.append(text)
        sink = next(line.split("value: ", 1)[1] for line in text.splitlines()
                    if line.strip().startswith("value:") and line.strip().endswith(".mkv"))
        Path(sink).write_bytes(b"\0" * 1024)
        label = project_source_labels(project)[0]
        out = "\n".join([f"tbc_source: Loaded '{label}.tbc' — NTSC", "unrecoverable samples: 0",
                         f"Successfully wrote {self.render_frames} frames"])
        return ProcessResult(["orc"], 0, 1.0, None, [], None), out


@pytest.fixture
def env(tmp_path):
    folder = tmp_path / "dl" / "aliens side A"
    folder.mkdir(parents=True)
    (folder / "ALIENS_A.tbc").write_bytes(b"x" * 100)
    (folder / "ALIENS_A.tbc.json").write_text("{}")
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "data"),
                              "media_root": str(tmp_path / "media"),
                              "sources": {"downloads_root": str(tmp_path / "dl")}, "limits": {"min_free_gb": 1}})
    (tmp_path / "media").mkdir()
    m = Manifest.new(FILM, title="Aliens")
    m.set_sources({"downloads_override": str(folder),
                   "captures": [{"label": "C1", "files": {"tbc": {"name": "ALIENS_A.tbc", "bytes": 100}}}]})
    ws = EpisodeWorkspace(prof, FILM)
    ws.store.create(m, by="t", reason="setup")
    ledger = SpaceLedger(tmp_path / "ledger.json", reserve_gib=1, disk_usage=lambda p: Usage(0, 0, 100 * GIB))
    return prof, ws, ledger


def run(env, steps, job, **tools):
    prof, ws, ledger = env
    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": job, "steps": steps}
    return Engine(prof, plan, actor="op", ledger=ledger, tool_overrides=tools).run()["steps"]


REF = {"id": "ref", "stage": "stack-reference", "params": {}, "after": []}
RENDER = {"id": "render", "stage": "stack-render", "after": ["ref"],
          "params": {"planned_gib": 2.0, "estimate_basis": "test"}}


def test_the_one_capture_project_has_no_alignment_and_no_stacker():
    text = build_single_project(bundled_template(), "C1", Path("/x/ALIENS_A.tbc"), Path("/m/master.mkv"), "t")
    stages = re.findall(r"(?m)^      stage: (\S+)", text)
    assert stages == ["tbc_source", "frame_map", "video_sink"]
    assert "from: 1\n      to: 2" in text and "from: 2\n      to: 3" in text and "/m/master.mkv" in text
    assert "mkv-ffv1" in text and "TBC Source C1" in text and "Frame Map C1" in text


def test_its_clv_timecode_pads_are_taken_out_like_a_stacks():
    text = build_single_project(bundled_template(), "C1", Path("/x/a.tbc"), Path("/m/m.mkv"), "t")
    text = text.replace("      tool_refresh:\n        tool: field_mapping\n",
                        "      tool_refresh:\n        tool: field_mapping\n      parameters:\n        ranges:\n"
                        f"          type: string\n          value: {CLV_MAP}\n", 1)
    pads = strip_timecode_pads(text)
    assert pads.count == 3 and frame_map_ranges(pads.text)["C1"] == "0-2999"
    assert map_frame_count(CLV_MAP) == 3003 and map_frame_count("0-2999") == 3000


def test_the_reference_step_measures_the_one_capture(env):
    prof, ws, _ = env
    orc = SingleOrc(ranges=CLV_MAP)
    st = run(env, [REF], "s1", orc=orc)
    assert st["ref"]["status"] == "passed", st["ref"].get("issues")
    m = ws.store.load()
    assert (m.get("stack.reference"), m.get("stack.alignment_map"), m.get("stack.frames")) == ("C1", "1+0", 3000)
    assert "ALIENS_A.tbc" in orc.refreshes[0] and "stacker" not in orc.refreshes[0]
    report = json.loads((prof.root("reports", FILM) / "stack-reference.json").read_text())
    assert report["selector"] == "1 capture: no stacking" and report["timecode_pads_removed"]["count"] == 3


def test_the_render_decodes_it_without_a_stacker_and_checks_the_master(env):
    prof, ws, _ = env
    orc = SingleOrc()
    st = run(env, [REF, RENDER], "s2", orc=orc, ffmpeg=FakeFF())
    assert st["render"]["status"] == "passed", st["render"].get("issues")
    assert "stacker" not in orc.renders[0]
    ev = json.loads((prof.root("reports", FILM) / "stack-render.json").read_text())["evidence"]
    assert ev["ok"] and ev["pair_count_check"] == "single capture: no pairs"


def test_a_single_capture_render_still_fails_on_a_wrong_frame_count():
    ev = validate_render_evidence("tbc_source: Loaded TBC Source C1\nSuccessfully wrote 999 frames", ["C1"], 1000,
                                  1000, None)
    assert not ev["ok"] and any("999" in i for i in ev["issues"])
    stacked = validate_render_evidence('tbc_source: Loaded TBC Source C1\nStackerStage: {"inputs": [1]}\n'
                                       "Successfully wrote 1000 frames", ["C1"], 1000, 1000, None)
    assert any("single-capture render reported a StackerStage" in i for i in stacked["issues"])


def test_a_folder_with_one_capture_is_accepted(tmp_path):
    from fstk.workspace.local_source import LocalSourceError, inspect_local_source

    folder = tmp_path / "one"
    folder.mkdir()
    (folder / "side1.tbc").write_bytes(b"x")
    (folder / "side1.tbc.json").write_text("{}")
    scan = inspect_local_source(folder)
    assert [c["label"] for c in scan["captures"]] == ["C1"]
    (tmp_path / "none").mkdir()
    with pytest.raises(LocalSourceError, match="no TBC capture found"):
        inspect_local_source(tmp_path / "none")


def test_star_treks_single_capture_episodes_take_the_same_route():
    """Owner 2026-12-10: some DS9 Season 4-5 (and VOY Season 5) items have one capture; they are startable and their
    picker note no longer says the stack needs two."""
    from fstk.catalog.index import SINGLE_CAPTURE_NOTE, CatalogIndex
    from fstk.stages.base import get_stage

    ix = CatalogIndex.load()
    for series, season, number in (("DS9", 4, 3), ("DS9", 5, 26), ("VOY", 5, 1)):
        e = ix.find(series, season, number)
        assert e.selectable and len(e.capture_labels) == 1 and SINGLE_CAPTURE_NOTE in e.warnings
        assert not any("needs at least two" in w for w in e.warnings)
    req = [r for r in get_stage("stack-reference").requires if r.name.startswith("captures>=")]
    assert [r.name for r in req] == ["captures>=1"]
