"""Stack stages against a fake Orc that behaves like the real CLI (incl. non-zero exits on success)."""
from __future__ import annotations

import json
from collections import namedtuple
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.tools.orc import RefreshResult, project_source_labels
from fstk.tools.process import ProcessResult
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workspace.space import GIB, SpaceLedger

EP = EpisodeId.parse("DS9:S01E20")
LABELS = ["L1", "M1", "P1", "P6"]
FRAMES = 1000


def _orc_rewrites(project, order, frames, maps=True):
    """What Orc's refresh writes back into the project: a measured range list on every frame map and the
    alignment map it measured (these captures lose nothing, so there are no PADs)."""
    import re

    text = Path(project).read_text(encoding="utf-8")
    out = []
    for block in re.split(r"(?m)^(?=    - id: )", text):
        if maps and re.search(r"(?m)^      stage: frame_map\s*$", block):
            block = block.replace(
                "      tool_refresh:\n        tool: field_mapping\n",
                "      tool_refresh:\n        tool: field_mapping\n      parameters:\n        ranges:\n"
                f"          type: string\n          value: 0-{frames - 1}\n", 1)
        elif re.search(r"(?m)^      stage: source_align\s*$", block):
            block = block.replace(
                "        alignmentMap:\n          type: string\n          value:\n",
                "        alignmentMap:\n          type: string\n          value: "
                + ", ".join(f"{i + 1}+{i * 3}" for i in range(len(order))) + "\n", 1)
        out.append(block)
    Path(project).write_text("".join(out), encoding="utf-8")


class FakeOrc:
    def __init__(self, preferred="P6", coverage=(10, 90, 900), flip_flop=False, render_frames=FRAMES):
        self.preferred, self.coverage, self.flip_flop, self.render_frames = preferred, coverage, flip_flop, render_frames
        self.refreshes = 0
        self.only: list = []
        self.projects: list[str] = []

    def refresh(self, project, *, log_name="", cancel=None, on_progress=None, only=None):
        self.refreshes += 1
        self.only.append(only)
        self.projects.append(Path(project).read_text(encoding="utf-8"))
        order = project_source_labels(project)
        if on_progress is not None:                # Orc's own lines: one task per frame map, then the alignment
            from fstk.tools.orc import parse_refresh_progress

            tasks = len(order) + 1
            for k, label in enumerate(order, start=1):
                for line in (f"[{k}/{tasks}] field_mapping on 'Frame Map {label}':   0% Initializing disc mapper...",
                             f"[{k}/{tasks}] field_mapping on 'Frame Map {label}':  20% Running disc mapper...",
                             f"[{k}/{tasks}] field_mapping on 'Frame Map {label}':   0% Initializing disc mapper "
                             "analysis...",
                             f"[{k}/{tasks}] field_mapping on 'Frame Map {label}':  58% Extracting VBI and signal "
                             "quality data... - Frame 48256 / 83115"):
                    on_progress(parse_refresh_progress(line))
            on_progress(parse_refresh_progress(f"[{tasks}/{tasks}] source_alignment on 'Align':  100% done"))
        # --only source_alignment leaves the frame maps as they are and writes the alignment map
        _orc_rewrites(project, order, sum(self.coverage), maps=only is None)
        pref = order[1] if self.flip_flop else self.preferred
        stats = {"sourceCount": len(order), "suggestedReference": order.index(pref) + 1,
                 "referenceRunnerUp": 1 if order[0] != pref else 2, "stackSigma": 1.2, "bestSingleSigma": 2.0,
                 "fitTrusted": True, "fellBackToMean": False, "framesWith1Source": self.coverage[0],
                 "framesWith2Sources": self.coverage[1], "framesWith3PlusSources": self.coverage[2]}
        report = {"completed": True, "saved": True, "nodes": [{
            "stage": "source_align", "tool": "source_alignment", "status": "success", "statistics": stats,
            "parameter_changes": {"alignmentMap": ", ".join(f"{i + 1}+{i * 3}" for i in range(len(order)))},
            "sources": [{"label": f"TBC Source {x}"} for x in order]}]}
        return RefreshResult(report, ProcessResult(["orc"], 1, 0.1, b"", [], None))  # non-zero exit, real success

    def process_project(self, project, *, log_name="", cancel=None, on_line=None):
        labels = project_source_labels(project)
        sink = next(line.split("value: ", 1)[1] for line in Path(project).read_text().splitlines()
                    if line.strip().startswith("value:") and line.strip().endswith(".mkv"))
        Path(sink).write_bytes(b"\0" * 1024)
        n = len(labels)
        text = "\n".join([*(f"tbc_source: Loaded TBC Source {x}" for x in labels),
                          'StackerStage: {"inputs": [' + ",".join(str(i + 1) for i in range(n)) + f'], "pairs": {n * (n - 1) // 2}}}',
                          "unrecoverable samples: 0", f"Successfully wrote {self.render_frames} frames"])
        return ProcessResult(["orc"], 0, 1.0, None, [], None), text


class DiesAfterFirstPass(FakeOrc):
    """The app is closed between the two refresh passes."""

    def refresh(self, project, **kw):
        from fstk.core.errors import ToolError

        if self.refreshes >= 1:
            raise ToolError("killed")
        return super().refresh(project, **kw)


class FakeFF:
    def __init__(self, codec="ffv1"):
        self.codec = codec

    def count_frames(self, path, stream="v:0"):
        raise AssertionError("the master's frames are counted by the threaded full decode, not by ffprobe's count")

    def null_decode(self, path, *, map_spec="0:v:0", cancel=None, progress=None):
        from fstk.tools.ffmpeg import DecodeResult
        self.decoded = getattr(self, "decoded", 0) + 1
        return DecodeResult(FRAMES, list(getattr(self, "decode_errors", [])), getattr(self, "decode_rc", 0))

    def packet_index(self, path, cancel=None):
        return {"pts": list(range(FRAMES)), "size": [1000] * FRAMES, "key": [True] * FRAMES, "time_base": "1/1000"}

    def probe(self, path):
        from types import SimpleNamespace
        stream = SimpleNamespace(raw={"codec_name": self.codec})
        return SimpleNamespace(only=lambda kind: stream)


Usage = namedtuple("Usage", "total used free")


@pytest.fixture
def env(tmp_path):
    dl = tmp_path / "dl"
    folder = dl / "DS9-S01E20-LaserDisc-Copies"
    folder.mkdir(parents=True)
    for x in LABELS:
        (folder / f"DS9-S01E20-In the Hands of the Prophets-{x}.tbc").write_bytes(x.encode() * 100)
        (folder / f"DS9-S01E20-In the Hands of the Prophets-{x}.tbc.json").write_text("{}")
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "data"),
                              "media_root": str(tmp_path / "media"), "sources": {"downloads_root": str(dl)},
                              "limits": {"min_free_gb": 1}})
    (tmp_path / "media").mkdir()
    m = Manifest.new(EP, title="t")
    m.set_sources({"captures": [{"label": x, "files": {}} for x in LABELS]})
    ws = EpisodeWorkspace(prof, EP)
    ws.store.create(m, by="t", reason="setup")
    ledger = SpaceLedger(tmp_path / "ledger.json", reserve_gib=1, disk_usage=lambda p: Usage(0, 0, 100 * GIB))
    return prof, ws, ledger


def run(env, steps, job, **tools):
    prof, ws, ledger = env
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": job, "steps": steps}
    return Engine(prof, plan, actor="op", ledger=ledger, tool_overrides=tools).run()


REF = {"id": "ref", "stage": "stack-reference", "params": {}, "after": []}
RENDER = {"id": "render", "stage": "stack-render", "after": ["ref"],
          "params": {"planned_gib": 2.0, "estimate_basis": "test: frames × measured ProRes bytes/frame"}}


def test_reference_loop_converges_and_records_measurements(env):
    prof, ws, _ = env
    orc = FakeOrc(preferred="P6")
    state = run(env, [REF], "ref1", orc=orc)
    assert state["steps"]["ref"]["status"] == "passed", state["steps"]["ref"]
    m = ws.store.load()
    assert m.get("stack.reference") == "P6" and m.get("stack.frames") == 1000
    assert m.get("stack.alignment_map").startswith("1+0, 2+3")
    assert m.get("stack.fit_trusted") is True and m.get("stack.stack_sigma") == 1.2
    assert orc.refreshes == 2           # provisional L1 first → Orc says P6 → confirm with P6 first
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    assert project_source_labels(project)[0] == "P6"
    report = json.loads((prof.root("reports", EP) / "stack-reference.json").read_text())
    assert [p["decision"]["suggested_label"] for p in report["passes"]] == ["P6", "P6"]


def test_a_second_pass_keeps_the_frame_maps_and_only_aligns(env):
    """2026-12-03: pass 2 re-measured all five frame maps (~25 min on Legion) though only the reference changed;
    a capture's frame map does not depend on which capture is the reference."""
    from fstk.tools.orc_project import frame_map_ranges

    prof, ws, _ = env
    orc = FakeOrc(preferred="P6")
    state = run(env, [REF], "keep1", orc=orc)
    assert state["steps"]["ref"]["status"] == "passed", state["steps"]["ref"]
    assert orc.only == [None, ["source_alignment"]]
    assert frame_map_ranges(orc.projects[0]) == {}                          # pass 1: Orc measures them
    assert frame_map_ranges(orc.projects[1]) == {x: "0-999" for x in LABELS}  # pass 2: given, by capture
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    assert frame_map_ranges(project.read_text()) == {x: "0-999" for x in LABELS}
    assert project_source_labels(project)[0] == "P6"
    report = json.loads((prof.root("reports", EP) / "stack-reference.json").read_text())
    assert [p["frame_maps"] for p in report["passes"]] == ["measured", "kept from the previous pass"]


def test_frame_maps_can_still_be_measured_again_on_every_pass(env):
    orc = FakeOrc(preferred="P6")
    ref = dict(REF, params={"reuse_frame_maps": False})
    state = run(env, [ref], "keep2", orc=orc)
    assert state["steps"]["ref"]["status"] == "passed" and orc.only == [None, None]


def test_a_kept_frame_map_that_orc_changes_fails_the_step(env):
    class Changes(FakeOrc):
        def refresh(self, project, **kw):
            res = super().refresh(project, **kw)
            if kw.get("only"):
                p = Path(project)
                p.write_text(p.read_text().replace("value: 0-999", "value: 0-998", 1))
            return res

    state = run(env, [REF], "keep3", orc=Changes(preferred="P6"))
    st = state["steps"]["ref"]
    assert st["status"] == "failed" and any("frame maps kept from the previous pass changed" in i for i in st["issues"])


def test_set_frame_map_replaces_or_adds_the_ranges():
    from fstk.tools.orc_project import build_stack_project, bundled_template, frame_map_ranges

    paths = {"A": Path("a.tbc"), "B": Path("b.tbc")}
    text = build_stack_project(bundled_template(), ["B", "A"], paths, Path("m.mkv"), "x",
                               frame_maps={"A": "0-10,PAD_1,11-20", "B": "0-20"})
    assert frame_map_ranges(text) == {"A": "0-10,PAD_1,11-20", "B": "0-20"}
    again = build_stack_project(bundled_template(), ["A", "B"], paths, Path("m.mkv"), "x",
                                frame_maps={"A": "0-5", "B": "0-6"})
    assert frame_map_ranges(again) == {"A": "0-5", "B": "0-6"} and again.count("ranges:") == 2
    measured = (Path(__file__).parents[1] / "fixtures" / "orc" / "s01e20-stack-with-timecode-pads.orcprj").read_text()
    labels = list(frame_map_ranges(measured))
    over = build_stack_project(measured, labels, {x: Path(f"{x}.tbc") for x in labels}, Path("m.mkv"), "x",
                               frame_maps={x: "0-7" for x in labels})        # a template that had ranges already
    assert frame_map_ranges(over) == {x: "0-7" for x in labels} and over.count("ranges:") == len(labels)
    with pytest.raises(Exception, match="frame maps given"):
        build_stack_project(bundled_template(), ["A", "B"], paths, Path("m.mkv"), "x", frame_maps={"A": "0-5"})


def test_unstable_recommendation_fails_without_writing(env):
    prof, ws, _ = env
    state = run(env, [REF], "ref2", orc=FakeOrc(flip_flop=True))
    assert state["steps"]["ref"]["status"] == "failed" and "did not stabilise" in state["steps"]["ref"]["issues"][0]
    assert not ws.store.load().is_set("stack.reference")


def test_render_requires_an_estimate_but_no_review(env):
    prof, ws, _ = env
    orc = FakeOrc()
    bad = dict(RENDER, params={})
    state = run(env, [REF, bad], "r0", orc=orc, ffmpeg=FakeFF())
    assert state["steps"]["render"]["status"] == "blocked" and "planned_gib" in state["steps"]["render"]["issues"][0]
    state = run(env, [REF, RENDER], "r1", orc=orc, ffmpeg=FakeFF())
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")   # owner: no review
    report = prof.root("reports", EP) / "stack-render.json"
    assert json.loads(report.read_text())["status"] == "PASS"


def test_render_rejects_a_lossy_master(env):
    state = run(env, [REF, RENDER], "r3", orc=FakeOrc(), ffmpeg=FakeFF(codec="prores"))
    st = state["steps"]["render"]
    assert st["status"] == "failed" and any("not lossless" in i for i in st["issues"])


def test_generated_project_forces_lossless_sink():
    from fstk.tools.orc_project import build_stack_project, bundled_template
    tpl = bundled_template().replace("mkv-ffv1", "mov-prores")     # an old ProRes template is corrected
    text = build_stack_project(tpl, ["A", "B"], {"A": Path("a.tbc"), "B": Path("b.tbc")}, Path("m.mkv"), "x")
    assert "mkv-ffv1" in text and "mov-prores" not in text and "prores_profile" not in text
    assert "value: m.mkv" in text


def test_render_frame_mismatch_fails_even_with_clean_exit(env):
    state = run(env, [REF, RENDER], "r2", orc=FakeOrc(render_frames=999), ffmpeg=FakeFF())
    issues = state["steps"]["render"]["issues"]
    assert state["steps"]["render"]["status"] == "failed" and any("999" in i for i in issues)


def test_the_render_counts_the_master_by_a_full_threaded_decode(env):
    """ffprobe's decode-count is one thread (46-48 minutes per episode on Legion, 2026-12-03); ffmpeg's decode is
    every core, and it also reports pictures that don't decode."""
    ff = FakeFF()
    state = run(env, [REF, RENDER], "d1", orc=FakeOrc(), ffmpeg=ff)
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    assert ff.decoded == 1


@pytest.mark.parametrize("what", [{"decode_errors": ["[ffv1] slice CRC mismatch"]}, {"decode_rc": 1}])
def test_a_master_that_does_not_decode_cleanly_stops_the_render(env, what):
    ff = FakeFF()
    for k, v in what.items():
        setattr(ff, k, v)
    state = run(env, [REF, RENDER], "d2", orc=FakeOrc(), ffmpeg=ff)
    assert state["steps"]["render"]["status"] == "failed"


def test_imported_prores_master_is_left_alone_and_a_lossless_one_rendered(env):
    prof, ws, _ = env
    run(env, [REF], "p0", orc=FakeOrc())
    old = prof.root("prores", EP) / "S01E20-stack-master.mov"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_bytes(b"v38 prores")
    with ws.store.transaction(by="t", reason="v38 import") as m:
        m.set_artifact("stack_master", root="prores", name=old.name)
    state = run(env, [REF, RENDER], "p1", orc=FakeOrc(), ffmpeg=FakeFF())
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    assert old.read_bytes() == b"v38 prores"                                   # never touched
    m = ws.store.load()
    assert m.artifact("stack_master")["name"] == "S01E20-stack-master.mkv"
    render = prof.root("stack", EP) / "stack-full-ds9-s01e20-lossless.orcprj"
    assert "mkv-ffv1" in render.read_text() and "S01E20-stack-master.mkv" in render.read_text()


def test_existing_lossless_master_is_reused_and_a_lossy_one_refused(env):
    prof, ws, _ = env
    run(env, [REF], "q0", orc=FakeOrc())
    master = prof.root("prores", EP) / "S01E20-stack-master.mkv"
    master.parent.mkdir(parents=True, exist_ok=True)
    master.write_bytes(b"ffv1")
    orc = FakeOrc()
    state = run(env, [REF, RENDER], "q1", orc=orc, ffmpeg=FakeFF())
    assert state["steps"]["render"]["status"] == "passed"
    rep = json.loads((prof.root("reports", EP) / "stack-render.json").read_text())
    assert rep["evidence"]["reused"] is True and rep["orc_exit_code"] is None
    state = run(env, [REF, RENDER], "q2", orc=FakeOrc(), ffmpeg=FakeFF(codec="prores"))
    assert state["steps"]["render"]["status"] == "failed"
    assert any("not lossless" in i for i in state["steps"]["render"]["issues"])


def test_finished_refresh_passes_are_reused_after_a_stop(env):
    first = DiesAfterFirstPass(preferred="P6")
    assert run(env, [REF], "ref-a", orc=first)["steps"]["ref"]["status"] == "failed"
    again = FakeOrc(preferred="P6")
    prof, _ws, ledger = env
    events = []
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": "ref-b", "steps": [REF]}
    state = Engine(prof, plan, actor="op", ledger=ledger, events=events.append, tool_overrides={"orc": again}).run()
    assert state["steps"]["ref"]["status"] == "passed", state["steps"]["ref"]
    assert again.refreshes == 1                     # pass 1 came from the saved result; only pass 2 ran
    kept = [e for e in events if e.get("kind") == "progress" and "kept from the interrupted run" in e["message"]]
    assert kept and kept[0].get("start_fraction") == kept[0]["fraction"] > 0       # U6: says so, bar starts there


def test_a_reused_refresh_keeps_the_project_orc_measured(env):
    """CP84 2026-11-25: the pass cache kept only Orc's decision, so a reuse rewrote the project from the template
    with an empty alignmentMap and Orc rejected it ("Invalid alignment map: null"). The refreshed project is kept
    beside the decision and saved with it."""
    prof, ws, _ = env
    assert run(env, [REF], "cp84-a", orc=DiesAfterFirstPass(preferred="P6"))["steps"]["ref"]["status"] == "failed"
    assert (prof.root("stack", EP) / "scratch" / "pass1.refreshed.orcprj").is_file()

    again = FakeOrc(preferred="P6")
    state = run(env, [REF], "cp84-b", orc=again)
    assert state["steps"]["ref"]["status"] == "passed", state["steps"]["ref"]
    assert again.refreshes == 1                     # pass 1 reused from the cache, pass 2 ran
    saved = (prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj").read_text()
    assert "value: 0-999" in saved                  # Orc's measured maps, not the cleared template
    assert "value: 1+0, 2+3" in saved               # and its alignment map


def test_a_saved_decision_without_its_refreshed_project_is_run_again(env):
    """A cache from before CP84 has the decision but no refreshed project: the pass must run, not guess."""
    prof, ws, _ = env
    assert run(env, [REF], "cp84-c", orc=DiesAfterFirstPass(preferred="P6"))["steps"]["ref"]["status"] == "failed"
    (prof.root("stack", EP) / "scratch" / "pass1.refreshed.orcprj").unlink()

    again = FakeOrc(preferred="P6")
    state = run(env, [REF], "cp84-d", orc=again)
    assert state["steps"]["ref"]["status"] == "passed", state["steps"]["ref"]
    assert again.refreshes == 2                     # pass 1 re-ran, then pass 2
    assert "value: 0-999" in (prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj").read_text()


def _master_with_zero_frames(path, frames=2000, zero=(900, 1800)):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    cond = "+".join(f"eq(N\\,{z})" for z in zero)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x48:r=30000/1001",
                    "-frames:v", str(frames), "-vf",
                    f"format=yuv422p10le,geq=lum='if({cond},0,lum(X,Y))':cb='if({cond},0,cb(X,Y))'"
                    f":cr='if({cond},0,cr(X,Y))'",
                    "-c:v", "ffv1", "-g", "1", str(path)], check=True)


class _Ctx:
    def __init__(self):
        import threading

        self.cancel = threading.Event()
        self.messages = []

    def report(self, fraction, message):
        self.messages.append(message)

    def check_cancel(self):
        pass


def test_a_master_rendered_with_timecode_pads_loses_them_by_a_lossless_copy(tmp_path):
    import numpy as np

    from fstk.stages.stack import StackRender
    from fstk.tools.ffmpeg import FFmpeg

    master = tmp_path / "S01E20-stack-master.mkv"
    _master_with_zero_frames(master)
    ff = FFmpeg("ffmpeg", "ffprobe", log_dir=tmp_path)
    before = ff.gray_thumbnails(master, 16, 12)
    index = ff.packet_index(master)
    got = StackRender()._drop_timecode_pads(_Ctx(), ff, master, index, [900, 1800])
    assert got["frames"] == 1998 and got["original_kept_as"] == "S01E20-stack-master-with-timecode-pads.mkv"
    after = ff.gray_thumbnails(master, 16, 12)
    keep = np.ones(len(before), bool)
    keep[[900, 1800]] = False
    assert np.array_equal(after, before[keep]) and (tmp_path / got["original_kept_as"]).is_file()
    assert ff.count_frames(master) == 1998


def test_a_master_is_not_touched_unless_every_predicted_frame_is_blank(tmp_path):
    from fstk.core.errors import ArtifactError
    from fstk.stages.stack import StackRender
    from fstk.tools.ffmpeg import FFmpeg

    master = tmp_path / "m.mkv"
    _master_with_zero_frames(master, zero=(900,))
    ff = FFmpeg("ffmpeg", "ffprobe", log_dir=tmp_path)
    size = master.stat().st_size
    with pytest.raises(ArtifactError, match=r"not blank|not all-zero"):
        StackRender()._drop_timecode_pads(_Ctx(), ff, master, ff.packet_index(master), [900, 1800])
    assert master.stat().st_size == size and not list(tmp_path.glob("*timecode*"))


def test_a_read_error_is_reported_as_one_and_retried_never_as_picture_content(tmp_path, monkeypatch):
    """PC-A 2026-11-24: a drive read error at frame 70,200 made ffmpeg stop; the app said the PAD frame was
    "not all-zero". A failed read is now retried, then reported as a read problem; the master is untouched."""
    from fstk.core.errors import ToolError
    from fstk.stages.stack import StackRender
    from fstk.tools import process
    from fstk.tools.ffmpeg import FFmpeg

    master = tmp_path / "m.mkv"
    _master_with_zero_frames(master, zero=(900, 1800))
    ff = FFmpeg("ffmpeg", "ffprobe", log_dir=tmp_path)
    index = ff.packet_index(master)
    real_run, calls = process.run, []

    def flaky(args, **kw):                         # the first read of frame 1800 fails like PC-A's did
        if "-ss" in args and float(args[args.index("-ss") + 1]) > 50 and not calls:
            calls.append(1)
            return process.ProcessResult(list(args), 3221225786, 1.2, b"", ["Read error at pos. 14831058996"], None)
        return real_run(args, **kw)

    monkeypatch.setattr(process, "run", flaky)
    monkeypatch.setattr("time.sleep", lambda s: None)
    got = StackRender()._drop_timecode_pads(_Ctx(), ff, master, index, [900, 1800])
    assert calls == [1] and got["frames"] == 1998   # retried and went through

    monkeypatch.setattr(process, "run", lambda args, **kw: process.ProcessResult(
        list(args), 3221225786, 1.2, b"", ["Read error at pos. 14831058996"], None))
    other = tmp_path / "other.mkv"
    _master_with_zero_frames(other, zero=(900,))
    size = other.stat().st_size
    with pytest.raises(ToolError, match=r"could not read frame 900.*read error") as e:
        StackRender()._drop_timecode_pads(_Ctx(), ff, other, index, [900])
    assert "not all-zero" not in str(e.value) and "Read error at pos" in str(e.value)
    assert other.stat().st_size == size and not list(tmp_path.glob("other*timecode*"))


class _PadMasterFF:
    """A master of ``n`` FFV1 frames with blank PAD packets at ``positions``; drop_frames really writes the copy."""

    def __init__(self, n, positions):
        self.n, self.positions, self.copies = n, set(positions), {}

    def probe(self, path):
        from types import SimpleNamespace
        stream = SimpleNamespace(raw={"codec_name": "ffv1"})
        return SimpleNamespace(only=lambda kind: stream)

    def packet_index(self, path, cancel=None):
        n = self.copies.get(Path(path).name, self.n)
        sizes = [500 if (n == self.n and i in self.positions) else 400_000 for i in range(n)]
        return {"pts": list(range(n)), "size": sizes, "key": [True] * n, "time_base": "1001/30000"}

    def frame_at(self, path, at_s, w, h, **kw):
        import numpy as np
        return np.zeros((h, w), np.uint8)

    def drop_frames(self, src, dst, indices, **kw):
        Path(dst).write_bytes(b"copy")
        self.copies[Path(dst).name] = self.n - len(indices)
        self.copies[Path(src).name] = self.n                  # the original keeps its frames
        return None


def _pc_a_cp53_state(env):
    """What CP53 left on PC-A: stack project already stripped, the master and its render project with PADs,
    stack.frames = the master's padded count, and a passed stack-render."""
    from fstk.tools.orc_project import lossless_render_project, strip_timecode_pads

    prof, ws, _ = env
    fixture = (Path(__file__).parents[1] / "fixtures" / "orc" / "s01e20-stack-with-timecode-pads.orcprj").read_text()
    pads = strip_timecode_pads(fixture)
    stack = prof.root("stack", EP)
    stack.mkdir(parents=True, exist_ok=True)
    project = stack / "stack-full-ds9-s01e20.orcprj"
    project.write_text(pads.text)
    master = prof.root("prores", EP) / "S01E20-stack-master.mkv"
    master.parent.mkdir(parents=True, exist_ok=True)
    master.write_bytes(b"ffv1 with pads")
    (stack / "stack-full-ds9-s01e20-lossless.orcprj").write_text(lossless_render_project(fixture, master))
    with ws.store.transaction(by="t", reason="CP53 state") as m:
        m.set("stack.reference", "P6", by="t", note="fixture")
        m.set("stack.alignment_map", "1+0", by="t", note="fixture")
        m.set("stack.frames", 83335, by="t", note="CP53 re-measured the unmigrated master")
        m.set_artifact("stack_project", root="stack", name=project.name)
    return prof, pads, master


def test_a_master_cp53_passed_with_its_pads_is_stale_and_then_migrated(env):
    """PC-A 2026-11-24 13:28: CP53 stripped the stack project before checking the master; the next run saw no
    PADs and passed the master with all 83 still in it. The render project records what the master holds."""
    from fstk.stages.stack import StackRender

    prof, pads, master = _pc_a_cp53_state(env)
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    held = {"inputs": [{"path": str(project)}], "outputs": [{"path": str(master)}]}
    assert "still has Orc's time-code PAD frames" in StackRender().still_current(held)

    ff = _PadMasterFF(83335, pads.master_positions)
    render = {**RENDER, "after": []}
    state = run(env, [render], "pc-a-1", ffmpeg=ff, orc=FakeOrc())
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    rep = json.loads((prof.root("reports", EP) / "stack-render.json").read_text())
    assert rep["evidence"]["timecode_pads_removed"]["count"] == 83
    assert env[1].store.load().get("stack.frames") == 83335 - 83
    assert (master.parent / "S01E20-stack-master-with-timecode-pads.mkv").is_file()
    assert StackRender().still_current(held) is None           # the render project now matches the master
    assert (prof.root("stack", EP) / "stack-full-ds9-s01e20-lossless-with-timecode-pads.orcprj").is_file()


def test_a_render_project_for_another_project_is_refused(env):
    prof, pads, master = _pc_a_cp53_state(env)
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    project.write_text(project.read_text().replace("0-83251", "0-83250", 1))
    state = run(env, [{**RENDER, "after": []}], "pc-a-2", ffmpeg=_PadMasterFF(83335, pads.master_positions),
                orc=FakeOrc())
    assert state["steps"]["render"]["status"] in ("failed", "blocked")
    assert any("not the current" in i for i in state["steps"]["render"]["issues"]), state["steps"]["render"]
    assert master.read_bytes() == b"ffv1 with pads"


def test_a_master_an_earlier_run_already_migrated_is_recognised_not_migrated_twice(env):
    """PC-B 2026-11-24 14:23 (S02E02): CP53 removed the 83 PADs at 13:46 but left the render project listing them;
    CP55 then tried to remove them again and stopped ("not blank packets"). Nothing was touched, rightly; now the
    finished migration is recognised and the render project brought up to date."""
    from fstk.stages.stack import StackRender

    prof, pads, master = _pc_a_cp53_state(env)
    with env[1].store.transaction(by="t", reason="CP53 migrated") as m:
        m.set("stack.frames", 83335 - 83, by="t", note="measured after the migration")
    (master.parent / "S01E20-stack-master-with-timecode-pads.mkv").write_bytes(b"original")
    ff = _PadMasterFF(83335 - 83, [])                       # no blank packets left anywhere
    state = run(env, [{**RENDER, "after": []}], "pc-b-1", ffmpeg=ff, orc=FakeOrc())
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    rep = json.loads((prof.root("reports", EP) / "stack-render.json").read_text())
    assert rep["evidence"]["timecode_pads_removed"]["method"].startswith("already removed")
    assert master.read_bytes() == b"ffv1 with pads" and not ff.copies    # no second copy
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    assert StackRender().still_current({"inputs": [{"path": str(project)}]}) is None


def test_some_blank_and_some_not_is_refused(env):
    prof, pads, master = _pc_a_cp53_state(env)
    ff = _PadMasterFF(83335, list(pads.master_positions)[:40])   # only 40 of the 83 positions are blank
    state = run(env, [{**RENDER, "after": []}], "mixed", ffmpeg=ff, orc=FakeOrc())
    assert state["steps"]["render"]["status"] == "failed"
    assert any("40 of the 83" in i for i in state["steps"]["render"]["issues"])
    assert not ff.copies


def test_stripping_its_own_project_does_not_make_the_step_stale(env):
    """PC-B 14:20: the step that stripped the project saw its own write as an input change and ran again."""
    from fstk.tools.orc_project import lossless_render_project

    prof, pads, master = _pc_a_cp53_state(env)
    fixture = (Path(__file__).parents[1] / "fixtures" / "orc" / "s01e20-stack-with-timecode-pads.orcprj").read_text()
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    project.write_text(fixture)                              # a project from before ADR 0004, PADs and all
    (prof.root("stack", EP) / "stack-full-ds9-s01e20-lossless.orcprj").write_text(
        lossless_render_project(fixture, master))
    ff = _PadMasterFF(83335, pads.master_positions)
    step = {**RENDER, "after": []}
    first = run(env, [step], "own-1", ffmpeg=ff, orc=FakeOrc())["steps"]["render"]
    assert first["status"] == "passed"
    assert "PAD_1" not in project.read_text().split("0-899", 1)[-1][:20]
    state = run(env, [step], "own-1", ffmpeg=ff, orc=FakeOrc())   # same job again: reused, not stale
    again = state["steps"]["render"]
    assert again["status"] == "passed" and again["finished_utc"] == first["finished_utc"], again


class ShortMasterFF(FakeFF):
    """The master on disk is the file of a render stopped part way (Flex S02E07: 7,685 of 83,132 frames)."""

    def packet_index(self, path, cancel=None):
        n = FRAMES // 10 if Path(path).name.endswith("stack-master.mkv") and not getattr(self, "rendered", False) \
            else FRAMES
        return {"pts": list(range(n)), "size": [1000] * n, "key": [True] * n, "time_base": "1/1000"}


def test_a_failed_render_never_leaves_a_file_under_the_masters_name(env):
    prof, ws, _ = env
    state = run(env, [REF, RENDER], "f1", orc=FakeOrc(render_frames=999), ffmpeg=FakeFF())
    assert state["steps"]["render"]["status"] == "failed"
    master = prof.root("prores", EP) / "S01E20-stack-master.mkv"
    assert not master.exists() and master.with_name("S01E20-stack-master.partial.mkv").exists()
    state = run(env, [REF, RENDER], "f2", orc=FakeOrc(), ffmpeg=FakeFF())            # the next run renders afresh
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    assert master.exists() and not master.with_name("S01E20-stack-master.partial.mkv").exists()
    render = prof.root("stack", EP) / "stack-full-ds9-s01e20-lossless.orcprj"
    assert "S01E20-stack-master.mkv" in render.read_text() and ".partial" not in render.read_text()
    assert not render.with_name(render.stem + ".partial.orcprj").exists()


def test_an_unfinished_master_from_a_stopped_render_is_moved_aside_and_rendered_again(env):
    prof, ws, _ = env
    run(env, [REF], "s0", orc=FakeOrc())
    master = prof.root("prores", EP) / "S01E20-stack-master.mkv"
    master.parent.mkdir(parents=True, exist_ok=True)
    master.write_bytes(b"cut off")
    state = run(env, [REF, RENDER], "s1", orc=FakeOrc(), ffmpeg=ShortMasterFF())
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    aside = master.with_name("S01E20-stack-master.previous-attempt.mkv")
    assert aside.read_bytes() == b"cut off" and master.read_bytes() != b"cut off"
    assert ws.store.load().artifact("stack_master")["name"] == master.name


def test_a_saved_project_whose_captures_moved_is_rebound_before_the_render(env):
    """CP151: S02E18's saved project still named ``D:\\...`` after its captures moved to ``Z:``."""
    import re as _re

    prof, _ws, _ledger = env
    run(env, [REF], "mv0", orc=FakeOrc())
    project = prof.root("stack", EP) / "stack-full-ds9-s01e20.orcprj"
    stale = r"D:\moved-away\DS9-S01E20-In the Hands of the Prophets-L1.tbc"
    text = _re.sub(r"(?m)^(\s+value: ).*DS9-S01E20-In the Hands of the Prophets-L1\.tbc\s*$",
                   lambda m: m.group(1) + stale, project.read_text(encoding="utf-8"))
    project.write_text(text, encoding="utf-8")
    state = run(env, [{**RENDER, "after": []}], "mv1", orc=FakeOrc(), ffmpeg=FakeFF())
    assert state["steps"]["render"]["status"] == "passed", state["steps"]["render"].get("issues")
    live = prof.episode_downloads(EP, {}) / "DS9-S01E20-In the Hands of the Prophets-L1.tbc"
    saved = (prof.root("stack", EP) / "stack-full-ds9-s01e20-lossless.orcprj").read_text(encoding="utf-8")
    assert f"value: {live}" in saved and stale not in saved
    report = json.loads((prof.root("reports", EP) / "stack-render.json").read_text(encoding="utf-8"))
    assert report["path_rewrites"] == {stale: str(live)}
    # the saved project was rebound too, so a later run reuses the master instead of refusing it as "not current"
    assert stale not in project.read_text(encoding="utf-8")
    again = run(env, [{**RENDER, "after": []}], "mv2", orc=FakeOrc(), ffmpeg=FakeFF())
    assert again["steps"]["render"]["status"] == "passed", again["steps"]["render"].get("issues")


def test_a_missing_capture_stops_the_render_before_orc_runs(env):
    prof, _ws, _ledger = env
    run(env, [REF], "miss0", orc=FakeOrc())
    folder = prof.episode_downloads(EP, {})
    (folder / "DS9-S01E20-In the Hands of the Prophets-P6.tbc").unlink()
    state = run(env, [{**RENDER, "after": []}], "miss1", orc=FakeOrc(), ffmpeg=FakeFF())
    step = state["steps"]["render"]
    assert step["status"] == "blocked", step
    assert any("P6" in issue for issue in step.get("issues") or []), step
    assert not (prof.root("prores", EP) / "S01E20-stack-master.mkv").exists()


def test_orc_refresh_progress_lines_are_read():
    from fstk.tools.orc import parse_refresh_progress

    p = parse_refresh_progress("[orc-cli] [4/6] field_mapping on 'Frame Map P1':  58% Extracting VBI and signal "
                               "quality data... - Frame 48256 / 83115")
    assert (p.task, p.tasks, p.node, p.percent, p.frame, p.frames) == (4, 6, "Frame Map P1", 58, 48256, 83115)
    assert p.message == "Extracting VBI and signal quality data..." and abs(p.fraction - (3.58 / 6)) < 1e-9
    assert parse_refresh_progress("[orc-cli] [2026-12-01 12:26:14.780] [core] [info] tbc_source: …") is None


def test_the_reference_bar_follows_orcs_own_progress_through_both_passes(env):
    """Owner 2026-12-01: the Stack reference bar sat at 0% for the whole first refresh (half an hour). It now
    follows Orc's progress lines: pass 1 fills the first half (a second pass usually confirms Orc's pick), pass 2
    the rest; never back within a pass; frame numbers in the message."""
    prof, _ws, ledger = env
    events = []
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": "ref-progress", "steps": [REF]}
    state = Engine(prof, plan, actor="op", ledger=ledger, events=events.append,
                   tool_overrides={"orc": FakeOrc(preferred="P6")}).run()
    assert state["steps"]["ref"]["status"] == "passed"
    seen = [(e["fraction"], e["message"]) for e in events if e.get("kind") == "progress" and e.get("step") == "ref"
            and "Frame Map" in e.get("message", "")]
    p1 = [f for f, m in seen if m.startswith("refresh pass 1 of 2")]
    p2 = [f for f, m in seen if m.startswith("refresh pass 2 of 2")]
    assert p1 and p2 and p1 == sorted(p1) and p2 == sorted(p2)
    assert 0 < max(p1) <= 0.5 <= min(p2) < max(p2) <= 1.0
    assert any("frame 48,256 of 83,115" in m for _f, m in seen)
