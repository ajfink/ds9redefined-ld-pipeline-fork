from fstk.tools.requirements import Requirement, compare_versions, judge, parse_version, record_versions


def test_parse_version():
    assert parse_version("ffmpeg version n7.1-3-gabc") == (7, 1)
    assert parse_version("4.4.2-0ubuntu") == (4, 4, 2)
    assert parse_version("nothing") is None


def test_range_policy():
    r = Requirement("vsjetpack", "2.2", "2")
    assert judge(r, "2.2.7")[0] == "PASS"
    assert judge(r, "2.1.9")[0] == "FAIL"          # below the floor
    assert judge(r, "3.0.0")[0] == "WARN"          # newer than tested: warn, never fail
    assert judge(Requirement("ffmpeg", "4.4"), "8.0")[0] == "PASS"   # no ceiling known
    assert judge(Requirement("x", "1"), None)[0] == "FAIL"
    assert judge(Requirement("orc", pinned=True), None)[0] == "PASS"


def test_drift_and_history(tmp_path):
    prev = {"tools": {"orc": "a", "x265": "3.6"}, "packages": {"numpy": "2.0"}}
    cur = {"tools": {"orc": "b", "x265": "3.6"}, "packages": {"numpy": "2.0"}}
    assert compare_versions(prev, cur) == ["tool orc: 'a' -> 'b'"]
    assert compare_versions(None, cur) == []

    class P:
        def tool(self, name):
            raise KeyError(name)

    assert record_versions(P(), tmp_path) == []
    assert record_versions(P(), tmp_path) == []      # unchanged -> history not extended
    import json
    assert len(json.loads((tmp_path / "tool-versions.json").read_text())["history"]) == 1


def test_versions_are_looked_up_one_at_a_time_and_kept_until_a_program_changes(tmp_path, monkeypatch):
    """Two queue items starting together looked the versions up at the same moment, and one never got past it
    (Legion 2026-12-03): the lookups are serialized, packages read once, and a program asked again only when its
    file changed."""
    import os
    import threading
    import time

    from fstk.tools import requirements as rq

    exes = {n: tmp_path / f"{n}.exe" for n in ("ffmpeg", "ffprobe", "vspipe")}
    for e in exes.values():
        e.write_bytes(b"x")
    exe = exes["ffmpeg"]
    calls, inside, overlap = [], [0], []

    def fake_exe_version(path, args=None):
        inside[0] += 1
        overlap.append(inside[0])
        time.sleep(0.05)
        calls.append(path)
        inside[0] -= 1
        return f"v{os.stat(path).st_size}"

    class P:
        def tool(self, name):
            return exes[name]

    monkeypatch.setattr(rq, "exe_version", fake_exe_version)
    monkeypatch.setattr(rq, "_PACKAGES", None)
    monkeypatch.setattr(rq, "_EXE_SEEN", {})
    pkg_calls = []
    monkeypatch.setattr(rq, "package_version", lambda d: pkg_calls.append(d) or "1")
    ts = [threading.Thread(target=rq.resolve_versions, args=(P(),)) for _ in range(2)]
    [t.start() for t in ts]
    [t.join(10) for t in ts]
    assert max(overlap) == 1                                    # never two at once
    assert len(calls) == 3                                      # ffmpeg, ffprobe, vspipe once each
    assert len(pkg_calls) == len(rq.PACKAGES)                   # packages read once per process
    exe.write_bytes(b"xy")                                      # an update
    os.utime(exe, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
    assert rq.resolve_versions(P())["tools"]["ffmpeg"] == "v2"
