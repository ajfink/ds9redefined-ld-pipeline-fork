"""EFM decode + selection through the engine, against a fake Orc that writes real WAVs, reports
and Orc logs (and, like the real CLI, may exit non-zero on success)."""
from __future__ import annotations

import hashlib
import json
import re
import struct
import wave
from collections import namedtuple
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.tools.process import ProcessResult
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workspace.space import GIB, SpaceLedger

EP = EpisodeId.parse("DS9:S01E20")
TITLE = "In the Hands of the Prophets"
LABELS = ["L1", "P1", "P6"]
REPORT = """Overall assessment : {assessment}
Disc duration : 46:08:21 (207,542 sections)
Audio integrity (programme area)
Concealed (interp) : {concealed:,} (0.10 %)
Silenced (muted) : {muted:,} (0.00 %)
Data loss (post-C2) : {loss} %
C1 uncorrectable : 45 (0.01 %)
C2 uncorrectable : 0 (0.00 %)
Missing (interpolated) : {missing}
Sections out-of-order / uncorrectable : 0 / 0
"""
GOOD = dict(assessment="GOOD", concealed=10, muted=0, loss="0.0010", missing=0)


def _value(text: str, key: str) -> str:
    m = re.search(rf"(?m)^        {key}:\n          type: \w+\n          value: (.+)$", text)
    return json.loads(m.group(1))


class FakeOrc:
    def __init__(self, quality=None, exit_code=1, wrong_tbc_in_log=False, mono=False, fail=()):
        self.quality = quality or {}
        self.exit_code, self.wrong_tbc_in_log, self.mono = exit_code, wrong_tbc_in_log, mono
        self.fail = set(fail)
        self.calls = []

    def version(self):
        return "orc-cli 2.11.1 (fake)"

    def decode_efm(self, project, orc_log, *, log_name="", cancel=None, on_line=None):
        text = Path(project).read_text(encoding="utf-8")
        tbc, efm, wav = _value(text, "input_path"), _value(text, "efm_path"), _value(text, "output_path")
        label = re.search(r'user_label: "TBC Source (.+)"', text).group(1)
        self.calls.append((label, efm))
        if label in self.fail:
            Path(orc_log).write_text("EFMSink: fatal: corrupt EFM stream", encoding="utf-8")
            return ProcessResult(["orc"], 1, 0.1, None, [], None)
        with wave.open(wav, "wb") as w:
            w.setnchannels(1 if self.mono else 2)
            w.setsampwidth(2)
            w.setframerate(44100)
            w.writeframes(struct.pack("<h", hash(label) % 1000) * 4410 * (1 if self.mono else 2))
        report = wav + ".txt"
        Path(report).write_text(REPORT.format(**{**GOOD, **self.quality.get(label, {})}), encoding="utf-8")
        logged_tbc = str(Path(tbc).with_name("other.tbc")) if self.wrong_tbc_in_log else tbc
        Path(orc_log).write_text("\n".join((
            f"tbc_source: using legacy JSON metadata: {tbc}.json",
            f"tbc_source: Loaded '{logged_tbc}' — NTSC TBC Composite (100 frames)",
            f"EFMSink: mode=audio, output={wav}",
            f"Writing decoding report to: {report}",
            f"EFMSink: Success: EFM decoded to {wav}")), encoding="utf-8")
        return ProcessResult(["orc"], self.exit_code, 0.1, None, [], None)


class FakeSevenZip:
    def __init__(self, payloads: dict[str, bytes]):
        self.payloads = payloads

    def list_slt(self, archive):
        name = Path(archive).name[:-3]
        return f"----------\nPath = {name}\nSize = {len(self.payloads[name])}\nFolder = -\n"

    def extract_member(self, archive, member, size, output):
        assert not Path(output).exists()
        Path(output).write_bytes(self.payloads[member])


Usage = namedtuple("Usage", "total used free")


def _md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def make_env(tmp_path):
    dl = tmp_path / "dl" / "DS9-S01E20-LaserDisc-Copies"
    dl.mkdir(parents=True)
    captures = []
    for x in LABELS:
        base = f"DS9-S01E20-{TITLE}-{x}"
        tbc, meta, efm = (dl / f"{base}.tbc", dl / f"{base}.tbc.json", dl / f"{base}.efm")
        tbc.write_bytes(x.encode() * 1000)
        meta.write_text(json.dumps({"videoParameters": {"numberOfSequentialFields": 600, "system": "NTSC"}}))
        efm.write_bytes(b"EFM" + x.encode() * 500)
        captures.append({"label": x, "files": {
            k: {"name": p.name, "bytes": p.stat().st_size, "md5": _md5(p.read_bytes())}
            for k, p in (("tbc", tbc), ("json", meta), ("efm", efm))}})
    prof = Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "data"),
                              "media_root": str(tmp_path / "media"),
                              "sources": {"downloads_root": str(tmp_path / "dl")}, "limits": {"min_free_gb": 1}})
    m = Manifest.new(EP, title=TITLE)
    m.set_sources({"captures": captures})
    ws = EpisodeWorkspace(prof, EP)
    ws.store.create(m, by="t", reason="setup")
    ledger = SpaceLedger(tmp_path / "ledger.json", reserve_gib=1, disk_usage=lambda p: Usage(0, 0, 100 * GIB))
    return prof, ws, ledger, dl


def _stack(env, order=("P6", "L1", "P1"), amap="1+0, 2+3, 3+12"):
    prof, ws, _, _ = env
    project = prof.root("stack", EP) / "stack.orcprj"
    project.parent.mkdir(parents=True, exist_ok=True)
    nodes = "".join(f"    - id: {i + 1}\n      stage: tbc_source\n      user_label: TBC Source {x}\n"
                    for i, x in enumerate(order))
    project.write_text("project:\n  video_format: NTSC\n  source_format: Composite\n  amplitude_unit: 10bit\n"
                       f"dag:\n  nodes:\n{nodes}", encoding="utf-8")
    with ws.store.transaction(by="test", reason="stack measured") as m:
        m.set("stack.reference", order[0], by="test", note="fixture")
        m.set("stack.alignment_map", amap, by="test")
        m.set_artifact("stack_project", root="stack", name="stack.orcprj")


def run(env, steps, job, **tools):
    prof, ws, ledger, _ = env
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": job, "steps": steps}
    return Engine(prof, plan, actor="op", ledger=ledger, tool_overrides=tools).run()


DECODE = {"id": "efm", "stage": "efm-decode", "params": {}, "after": []}
SELECT = {"id": "select", "stage": "efm-select", "params": {}, "after": ["efm"]}


def test_decode_all_then_auto_select_unique_pareto(env):
    prof, ws, _, _ = env
    _stack(env)
    orc = FakeOrc(quality={"L1": dict(concealed=50), "P1": dict(muted=3)})   # P6 dominates both
    state = run(env, [DECODE, SELECT], "j1", orc=orc)
    assert state["steps"]["efm"]["status"] == "passed", state["steps"]["efm"]
    assert state["steps"]["select"]["status"] == "passed", state["steps"]["select"]
    m = ws.store.load()
    prov = m.get("audio.efm_provenance")
    assert sorted(prov) == LABELS and all(len(v) == 1 for v in prov.values())
    assert m.get("audio.efm_provenance_required") is True
    assert m.get("audio.capture") == "P6" and m.get("audio.pad_frames") == 0
    sel = m.get("audio.capture_selection")
    assert sel["method"] == "unique-pareto" and sel["selected_by"] == "op"
    wav = prof.root("audio", EP) / m.artifact("ld_native")["name"]
    assert wav.name == "P6-efm.wav" and wav.is_file()
    report = json.loads((ws.state_dir / prov["P6"][0]["report_path"]).read_text())
    assert report["status"] == "VERIFIED" and report["sources"]["efm"]["md5_matches_archive"] is True
    assert report["quality"]["missing_sections"] == 0 and report["wav"]["channels"] == 2
    assert all(report["path_checks"].values())
    # a second run keeps verified decodes instead of decoding again
    state = run(env, [DECODE], "j2", orc=orc)
    assert state["steps"]["efm"]["status"] == "passed" and len(orc.calls) == 3
    assert "keeping verified" in state["steps"]["efm"]["plan_summary"]


def test_one_failed_capture_does_not_stop_the_others_or_the_choice(env):
    prof, ws, _, _ = env
    _stack(env)
    orc = FakeOrc(fail={"L1"})
    state = run(env, [DECODE, SELECT], "f1", orc=orc)
    assert state["steps"]["efm"]["status"] == "passed", state["steps"]["efm"]
    assert len(orc.calls) == 3                                             # every capture was attempted
    m = ws.store.load()
    assert sorted(m.get("audio.efm_provenance")) == ["P1", "P6"]
    fail = m.get("audio.efm_decode_failures")["L1"]
    assert "L1-efm.wav" in fail["reason"] and fail["efm_bytes"]
    assert state["steps"]["select"]["status"] == "passed"                  # chosen among P1/P6
    assert m.get("audio.capture") in ("P1", "P6")
    report = json.loads((ws.state_dir / m.get("audio.efm_provenance")["P6"][0]["report_path"]).read_text())
    assert report["orc_version"]["version"] == "orc-cli 2.11.1 (fake)"
    # a later decode run retries only the failed capture; success clears the failure
    state = run(env, [DECODE], "f2", orc=FakeOrc())
    assert state["steps"]["efm"]["status"] == "passed"
    assert sorted(ws.store.load().get("audio.efm_provenance")) == LABELS
    assert ws.store.load().get("audio.efm_decode_failures") == {}


def test_nothing_decoding_fails_the_step(env):
    state = run(env, [DECODE], "f3", orc=FakeOrc(fail=set(LABELS)))
    assert state["steps"]["efm"]["status"] == "failed" and "no capture decoded" in state["steps"]["efm"]["issues"][0]


def test_ambiguous_quality_picks_least_bad_and_operator_can_override(env):
    _, ws, _, _ = env
    _stack(env)
    orc = FakeOrc(quality={"L1": dict(concealed=5, muted=9), "P1": dict(concealed=99), "P6": dict(muted=4)})
    state = run(env, [DECODE, SELECT], "a1", orc=orc)
    sel = state["steps"]["select"]
    assert sel["status"] == "passed", sel                                   # no human needed
    m = ws.store.load()
    assert m.get("audio.capture") == "P1"                                   # zero silenced samples
    assert m.get("audio.capture_selection")["method"] == "least-audible-damage-v1"
    short = dict(SELECT, params={"capture": "P1", "note": "ok"})
    state = run(env, [DECODE, short], "a2", orc=orc)
    assert state["steps"]["select"]["status"] == "blocked" and "note" in state["steps"]["select"]["issues"][0]
    chosen = dict(SELECT, params={"capture": "P1", "note": "listened: L1 has audible dropouts at 12:40"})
    state = run(env, [DECODE, chosen], "a3", orc=orc)
    assert state["steps"]["select"]["status"] == "passed", state["steps"]["select"]
    m = ws.store.load()
    assert m.get("audio.capture") == "P1" and m.get("audio.pad_frames") == 12
    assert m.get("audio.capture_selection")["method"] == "operator"
    assert len(orc.calls) == 3                                              # decodes reused across jobs
    # re-selecting keeps history
    again = dict(SELECT, params={"capture": "L1", "note": "second opinion after QC listen"})
    run(env, [DECODE, again], "a4", orc=orc)
    m = ws.store.load()
    assert m.get("audio.capture") == "L1" and m.get("audio.capture_selection_history")[0]["capture"] == "P1"


def test_tampered_wav_blocks_selection_and_is_redecoded(env):
    prof, ws, _, _ = env
    _stack(env)
    orc = FakeOrc(quality={"L1": dict(concealed=50), "P1": dict(muted=3)})
    run(env, [DECODE], "t1", orc=orc)
    prov = ws.store.load().get("audio.efm_provenance")
    report = json.loads((ws.state_dir / prov["P6"][0]["report_path"]).read_text())
    wav = prof.root("audio", EP) / report["wav"]["relative_path"]
    data = bytearray(wav.read_bytes())
    data[-1] ^= 0xFF
    wav.write_bytes(bytes(data))
    state = run(env, [{**SELECT, "after": []}], "t2", orc=orc)
    assert state["steps"]["select"]["status"] == "blocked"
    assert "WAV changed" in state["steps"]["select"]["issues"][0]
    state = run(env, [DECODE, SELECT], "t3", orc=orc)
    assert state["steps"]["select"]["status"] == "passed"
    assert len(orc.calls) == 4                                              # only P6 decoded again
    assert len(ws.store.load().get("audio.efm_provenance")["P6"]) == 2
    assert wav.is_file()                                                    # tampered file kept, not deleted


def test_log_bound_to_another_tbc_fails_and_records_nothing(env):
    _, ws, _, _ = env
    state = run(env, [DECODE], "x1", orc=FakeOrc(wrong_tbc_in_log=True))
    st = state["steps"]["efm"]
    assert st["status"] == "failed" and "loaded_tbc" in st["issues"][0]      # every capture failed this way
    assert not ws.store.load().is_set("audio.efm_provenance")


def test_non_native_wav_fails(env):
    state = run(env, [DECODE], "x2", orc=FakeOrc(mono=True))
    assert state["steps"]["efm"]["status"] == "failed" and "44.1 kHz" in state["steps"]["efm"]["issues"][0]


def test_md5_mismatch_excludes_that_capture_before_orc(env):
    _, ws, _, dl = env
    orc = FakeOrc()
    efm = next(dl.glob("*-L1.efm"))
    efm.write_bytes(b"X" + efm.read_bytes()[1:])                            # same size, different bytes
    state = run(env, [DECODE], "x3", orc=orc)
    assert state["steps"]["efm"]["status"] == "passed"
    assert "L1" not in [c[0] for c in orc.calls]                           # never reached Orc
    assert "MD5" in ws.store.load().get("audio.efm_decode_failures")["L1"]["reason"]


def test_compressed_efm_is_extracted_into_work_and_decoded(env):
    prof, ws, _, dl = env
    payload = b"EFMRAW" * 100
    with ws.store.transaction(by="test", reason="P1 ships as .efm.7z") as m:
        caps = m.captures
        for cap in caps:
            if cap["label"] == "P1":
                old = dl / cap["files"]["efm"]["name"]
                archive = old.with_name(old.name + ".7z")
                archive.write_bytes(b"7z" + payload[:10])
                cap["files"]["efm"] = {"name": archive.name, "bytes": archive.stat().st_size}
        m.set_sources({**m.doc["sources"], "captures": caps})
    member = next(c for c in ws.store.load().captures if c["label"] == "P1")["files"]["efm"]["name"][:-3]
    orc = FakeOrc()
    state = run(env, [{**DECODE, "params": {"captures": ["P1"]}}], "z1", orc=orc,
                sevenzip=FakeSevenZip({member: payload}))
    assert state["steps"]["efm"]["status"] == "passed", state["steps"]["efm"]
    (label, efm_used), = orc.calls
    assert label == "P1" and Path(efm_used).is_relative_to(prof.root("work", EP)) and efm_used.endswith(".efm")
    prov = ws.store.load().get("audio.efm_provenance")["P1"][-1]
    report = json.loads((ws.state_dir / prov["report_path"]).read_text())
    assert report["decoded_efm"]["root"] == "work"
    assert report["decoded_efm"]["sha256"] == hashlib.sha256(payload).hexdigest()


def test_plan_estimates_space_from_field_count(env):
    from fstk.stages.efm import estimate_wav_bytes

    _, _, _, dl = env
    size, basis = estimate_wav_bytes(next(dl.glob("*-L1.tbc.json")), "NTSC")
    assert basis.startswith("600 fields") and size == int(600 / (60000 / 1001) * 176400 * 1.02)


def test_stopped_run_keeps_finished_decodes_and_resumes_with_the_rest(env):
    """Closing the app mid-run: captures already decoded are kept, the one in progress is cleaned up and
    not recorded as a failure, and the next run decodes only what is left."""
    from fstk.core.errors import ToolError

    prof, ws, ledger, _ = env
    _stack(env)
    holder = {}

    class StoppingOrc(FakeOrc):
        def decode_efm(self, project, orc_log, **kw):
            label = re.search(r'user_label: "TBC Source (.+)"', Path(project).read_text(encoding="utf-8")).group(1)
            if label == "P1":
                Path(_value(Path(project).read_text(encoding="utf-8"), "output_path")).write_bytes(b"partial")
                holder["engine"].cancel.set()
                raise ToolError("killed")
            return super().decode_efm(project, orc_log, **kw)

    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": "stop1", "steps": [DECODE]}
    holder["engine"] = Engine(prof, plan, actor="op", ledger=ledger, tool_overrides={"orc": StoppingOrc()})
    state = holder["engine"].run()
    assert state["steps"]["efm"]["status"] == "cancelled", state["steps"]["efm"]
    m = ws.store.load()
    assert not m.get("audio.efm_provenance") and not m.get("audio.efm_decode_failures")
    assert not list((prof.root("audio", EP) / "efm").rglob("P1-efm.wav*"))      # the partial file is gone
    assert not list(prof.root("references", EP).glob("*.partial"))
    assert not list(prof.root("reports", EP).glob("efm-provenance-P1-*"))        # not recorded as FAILED

    orc = FakeOrc()
    events = []
    plan = {"schema": PLAN_SCHEMA, "episode": str(EP), "job": "stop2", "steps": [DECODE]}
    state = Engine(prof, plan, actor="op", ledger=ledger, events=events.append, tool_overrides={"orc": orc}).run()
    assert state["steps"]["efm"]["status"] == "passed", state["steps"]["efm"]
    progress = [e for e in events if e.get("kind") == "progress"]
    # U6: the bar starts at the kept share (1 of 3) and says so; later reports carry that start for the time left
    assert "kept 1 finished decode(s)" in progress[0]["message"] and progress[0]["fraction"] == pytest.approx(1 / 3)
    assert all(e.get("start_fraction") == pytest.approx(1 / 3) for e in progress)
    assert any("[2 of 3]" in e["message"] for e in progress)
    assert [c[0] for c in orc.calls] == ["P1", "P6"]                              # L1 was not decoded again
    assert "resuming finished decode(s) ['L1']" in state["steps"]["efm"]["plan_summary"]
    assert sorted(ws.store.load().get("audio.efm_provenance")) == LABELS


def test_field_count_is_read_from_the_end_of_a_huge_capture_json_without_parsing_it(tmp_path, monkeypatch):
    """An ld-decode JSON is hundreds of MB with videoParameters last; parsing it whole froze the window."""
    from fstk.stages import efm

    path = tmp_path / "x-L1.tbc.json"
    filler = ('{"seqNo":1,"isFirstField":true}, ' * 200_000)             # ~6 MB before the parameters
    path.write_text('{"fields":[' + filler + '{"seqNo":2}],"pcmAudioParameters":{"sampleRate":44100},'
                    '"videoParameters":{"numberOfSequentialFields": 1234,"system":"NTSC"}}')
    monkeypatch.setattr(efm.json, "loads", lambda *a, **k: (_ for _ in ()).throw(AssertionError("parsed whole")))
    size, basis = efm.estimate_wav_bytes(path, "NTSC")
    assert basis.startswith("1234 fields")


# ---- 2026-12-03: decodes several at a time; a TBC already checked against the Archive's MD5 is not read again
class SlowOrc(FakeOrc):
    """Records how many decodes run at once."""

    def __init__(self, **kw):
        super().__init__(**kw)
        import threading

        self.lock, self.now, self.most = threading.Lock(), 0, 0

    def decode_efm(self, project, orc_log, **kw):
        import time

        with self.lock:
            self.now += 1
            self.most = max(self.most, self.now)
        time.sleep(0.3)
        try:
            return super().decode_efm(project, orc_log, **kw)
        finally:
            with self.lock:
                self.now -= 1


def _tbc_reads(monkeypatch):
    """Which TBCs were hashed in full."""
    import fstk.stages.efm as efm

    seen, real = [], efm._hash_md5_sha256

    def spy(path, on_chunk=None):
        if path.name.endswith(".tbc"):
            seen.append(path.name)
        return real(path, on_chunk)

    monkeypatch.setattr(efm, "_hash_md5_sha256", spy)
    return seen


def test_captures_decode_several_at_a_time(env):
    orc = SlowOrc()
    state = run(env, [dict(DECODE, params={"parallel": 3})], "par1", orc=orc)
    assert state["steps"]["efm"]["status"] == "passed", state["steps"]["efm"]
    assert orc.most == 3 and len(orc.calls) == 3


def test_a_tbc_the_download_verified_is_not_read_again(env, monkeypatch):
    import csv
    import os
    import time

    prof, ws, _, dl = env
    seen = _tbc_reads(monkeypatch)
    caps = {c["label"]: c for c in ws.store.load().captures}
    manifest = dl / "download-manifest.csv"
    with manifest.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=["Name", "Bytes", "MD5", "ArchiveId", "Status"])
        w.writeheader()
        for c in caps.values():
            f = c["files"]["tbc"]
            w.writerow({"Name": f["name"], "Bytes": f["bytes"], "MD5": f["md5"], "ArchiveId": "x", "Status": "verified"})
    later = time.time() + 5
    os.utime(manifest, (later, later))
    tbc_l1 = dl / caps["L1"]["files"]["tbc"]["name"]
    os.utime(tbc_l1, (later + 5, later + 5))                # L1 changed after the download checked it
    state = run(env, [DECODE], "skip1", orc=FakeOrc())
    assert state["steps"]["efm"]["status"] == "passed", state["steps"]["efm"]
    assert seen == [tbc_l1.name]                             # only the changed one is read
    prov = {p: json.loads(p.read_text()) for p in prof.root("reports", EP).glob("efm-provenance-*.json")}
    by = {v["capture"]: v["sources"]["tbc"] for v in prov.values()}
    assert by["P1"]["md5_checked"] == "MD5 checked by the download, unchanged since"
    assert by["P1"]["md5_matches_archive"] is True and by["L1"]["hash_scope"] == "full"


def test_a_tbc_checked_once_is_remembered_and_one_that_differs_fails_its_capture(env, monkeypatch):
    prof, ws, _, dl = env
    seen = _tbc_reads(monkeypatch)
    assert run(env, [DECODE], "rem1", orc=FakeOrc())["steps"]["efm"]["status"] == "passed"
    assert len(seen) == 3                                    # nothing known yet: all three checked
    record = json.loads((dl / "fstk-verified.json").read_text())
    assert {c["files"]["tbc"]["name"] for c in ws.store.load().captures} <= set(record["files"])
    seen.clear()
    state = run(env, [dict(DECODE, params={"redecode": True})], "rem2", orc=FakeOrc())
    assert state["steps"]["efm"]["status"] == "passed" and seen == []      # remembered: not read again
    p1 = dl / f"DS9-S01E20-{TITLE}-P1.tbc"
    p1.write_bytes(b"X" * p1.stat().st_size)                 # same size, different bytes, new modified time
    state = run(env, [dict(DECODE, params={"redecode": True})], "rem3", orc=FakeOrc())
    assert seen == [p1.name]
    failures = ws.store.load().get("audio.efm_decode_failures") or {}
    assert "MD5 differs from the Archive metadata" in failures["P1"]["reason"]
