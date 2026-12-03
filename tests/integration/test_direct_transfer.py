"""Media sent directly from one app to the other over the network (ADR 0014): a real server on this machine,
the receiver downloading through it, resuming, checking, and placing files in its own folders."""
from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.manifest.store import ManifestStore
from fstk.workflow.engine import Engine, EpisodeWorkspace
from fstk.workflow.plans import intake_plan
from fstk.workspace import direct
from fstk.workspace import media_transfer as mtx
from fstk.workspace.episodes import create_from_local
from fstk.workspace.shared import SharedTree, still_missing
from tests.integration.test_intake_flow import _local_folder
from tests.integration.test_shared_workspace import EP


def _machine(tmp_path, name, shared, downloads=None):
    base = tmp_path / name
    (base / "cfg").mkdir(parents=True)
    return Profile.from_dict({"schema": SCHEMA, "machine": name, "os": "linux", "data_root": str(base / "data"),
                              "media_root": str(base / "media"), "shared_root": str(shared),
                              "sources": {"downloads_root": str(downloads)} if downloads else {},
                              "limits": {"min_free_gb": 0.001}}, path=base / "cfg" / "machine.json")


@pytest.fixture
def setup(tmp_path):
    """A PC with an episode whose captures are on its own disk, and a Mac with its own download folder: no disk is
    shared between them, only the small shared folder."""
    shared = tmp_path / "share"
    shared.mkdir()
    pc = _machine(tmp_path, "PC", shared)
    mac = _machine(tmp_path, "MAC", shared, downloads=tmp_path / "mac-downloads")
    folder = _local_folder(tmp_path / "pc-disk")
    create_from_local(pc, folder, actor="a")
    Engine(pc, intake_plan(EP, download=False, job="inv", include_stack_reference=False, include_efm=False),
           actor="a").run()
    return pc, mac, folder


def _apart(monkeypatch, mac):
    """The test machines share one disk; real ones do not. The Mac sees the PC's capture folder as another
    machine's path (as a Windows path is on a Mac), so it cannot use the PC's copies in place."""
    real = type(mac).episode_downloads

    def foreign(self, episode, sources):
        if self is mac and (sources or {}).get("downloads_override"):
            return Path("E:/captures/of/the/pc")
        return real(self, episode, sources)

    monkeypatch.setattr(type(mac), "episode_downloads", foreign)


@pytest.fixture
def serving(setup):
    pc, mac, folder = setup
    tree = SharedTree(pc)
    server = direct.MediaServer(tree.serve_lookup, device=tree.device, port=0, bind="127.0.0.1")
    server.start()
    doc = direct.publish_address(tree.own_device_dir(), device=tree.device, port=server.port)
    doc["hosts"] = ["127.0.0.1"]                      # the test machine's own address only
    (tree.own_device_dir() / direct.ADDRESS_FILE).write_text(json.dumps(doc))
    yield pc, mac, folder, tree, server
    server.stop()


def _stack(pc, size=300_000):
    ws = EpisodeWorkspace(pc, EP)
    master = pc.root("prores", EP) / "master.mkv"
    master.parent.mkdir(parents=True)
    master.write_bytes(bytes(range(256)) * (size // 256))
    with ws.store.transaction(by="t", reason="stacked") as m:
        m.set_artifact("stack_master", root="prores", name="master.mkv")
        m.set("stack.frames", 100, by="t")
    return master


def test_a_stacked_episode_comes_over_the_network_into_the_working_folder(serving):
    pc, mac, folder, tree, server = serving
    master = _stack(pc)
    h = tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    assert "transfer" not in h and len(h["direct"]["token"]) == 64
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "present"
    assert row["how"] == f"directly from {tree.device} over the network (every byte checked)"
    assert (mac.root("prores", EP) / "master.mkv").read_bytes() == master.read_bytes()
    assert still_missing(done["media"]) == []
    assert not (pc.shared_root / "transfer").exists()            # nothing went through the shared folder


def test_captures_sent_before_the_stack_go_to_the_receivers_download_folder(serving, monkeypatch):
    pc, mac, folder, tree, server = serving
    _apart(monkeypatch, mac)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    done = mt.bring_media(EP)
    caps = [r for r in done["media"] if r.get("capture")]
    assert caps and all(r["status"] == "present" for r in caps)
    home = mac.downloads_dir(EP)
    assert sorted(p.name for p in home.iterdir()) == sorted(p.name for p in folder.iterdir())
    m = ManifestStore(mac.episode_state_dir(EP) / "manifest").load()
    assert mac.episode_downloads(EP, m.doc["sources"]) == home          # the episode now reads them there


def test_an_interrupted_download_resumes_from_its_partial(serving, monkeypatch):
    pc, mac, folder, tree, server = serving
    master = _stack(pc, size=600_000)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    dst = mac.root("prores", EP) / "master.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.with_name("master.mkv.partial").write_bytes(master.read_bytes()[:250_000])    # the earlier attempt's part
    asked = []
    real = urllib.request.OpenerDirector.open

    def spy(self, req, *a, **k):
        if hasattr(req, "headers"):
            asked.append(dict(req.header_items()).get("Range"))
        return real(self, req, *a, **k)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", spy)
    done = mt.bring_media(EP)
    assert "bytes=250000-" in asked
    assert next(r for r in done["media"] if r["artifact"] == "stack_master")["status"] == "present"
    assert dst.read_bytes() == master.read_bytes() and not dst.with_name("master.mkv.partial").exists()


def test_a_stream_cut_off_early_is_kept_as_a_part_never_renamed_into_place(serving, monkeypatch):
    """Legion 2026-12-02 (S02E15): http.client's read(n) returns b"" when the connection drops before the length it
    announced, so a cut-off L2.tbc looked complete and a 60 GiB part was renamed to the capture's own name."""
    import http.client

    pc, mac, folder, tree, server = serving
    master = _stack(pc, size=600_000)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    real = http.client.HTTPResponse.read
    sent = {"n": 0}

    def cut(self, amt=None):
        if amt is None:                                  # small answers (ping, hashes) read whole
            return real(self, amt)
        if sent["n"]:
            return b""                                   # the sender went away mid-file
        block = real(self, min(amt, 200_000))
        sent["n"] += len(block)
        return block

    monkeypatch.setattr(http.client.HTTPResponse, "read", cut)
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    dst = mac.root("prores", EP) / "master.mkv"
    assert row["status"] == "missing" and "stopped sending" in row["how"]
    assert not dst.exists() and dst.with_name("master.mkv.partial").stat().st_size < 600_000
    monkeypatch.setattr(http.client.HTTPResponse, "read", real)
    done = mt.bring_media(EP)                             # the next try resumes the part and finishes
    assert next(r for r in done["media"] if r["artifact"] == "stack_master")["status"] == "present"
    assert dst.read_bytes() == master.read_bytes()


def test_a_file_already_complete_here_is_checked_and_counted_not_refused(serving):
    """Legion 2026-12-03 (S02E15): a bring stopped after L2.tbc was complete but before that was recorded; every
    retry then said "already exists; it is never overwritten" and the episode waited for its media for good."""
    pc, mac, folder, tree, server = serving
    master = _stack(pc)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    dst = mac.root("prores", EP) / "master.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(master.read_bytes())                          # the earlier bring finished it
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "present" and row["how"] == "already here (checked against the sender's)"
    assert still_missing(done["media"]) == []


def test_a_different_file_in_the_way_is_set_aside_never_overwritten(serving):
    pc, mac, folder, tree, server = serving
    master = _stack(pc)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    dst = mac.root("prores", EP) / "master.mkv"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_bytes(b"x" * 1000)                                   # a cut-off copy of something
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "present" and "was kept as master.mkv.set-aside-" in row["how"]
    assert dst.read_bytes() == master.read_bytes()
    kept = [p for p in dst.parent.iterdir() if p.name.startswith("master.mkv.set-aside-")]
    assert len(kept) == 1 and kept[0].read_bytes() == b"x" * 1000


def test_a_byte_damaged_on_arrival_is_caught_by_the_every_byte_check(serving, monkeypatch):
    pc, mac, folder, tree, server = serving
    _stack(pc, size=24 * 2**20)                      # larger than the head and tail the inventory hashes
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    real = direct.Remote.fetch

    def damaged(self, key, part, **kw):
        real(self, key, part, **kw)
        if key == "stack_master":
            with part.open("r+b") as fh:
                fh.seek(12 * 2**20)
                fh.write(b"\x99")

    monkeypatch.setattr(direct.Remote, "fetch", damaged)
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "missing" and "differs from what was read" in row["how"]
    assert not (mac.root("prores", EP) / "master.mkv").exists()


def test_the_server_gives_only_a_standing_hand_offs_files_with_its_token(serving):
    pc, mac, folder, tree, server = serving
    _stack(pc)
    h = tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    base = f"http://127.0.0.1:{server.port}{direct.API}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def status(path, token=None):
        req = urllib.request.Request(base + path, headers={direct.TOKEN_HEADER: token} if token else {})
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            return exc.code

    ep = urllib.parse.quote(EP.canonical, safe="")
    token = h["direct"]["token"]
    assert status("/ping") == 200
    assert status(f"/media/{ep}/stack_master", token) == 200
    assert status(f"/media/{ep}/stack_master") == 404                       # no token
    assert status(f"/media/{ep}/stack_master", "0" * 64) == 404             # wrong token
    assert status(f"/media/{ep}/..%2F..%2Fcfg%2Fmachine.json", token) == 404  # never a path
    assert status(f"/media/{urllib.parse.quote('VOY:S01E02', safe='')}/stack_master", token) == 404
    tree.reclaim(EP, actor="a")
    assert status(f"/media/{ep}/stack_master", token) == 404                # taken back: no longer offered


def test_an_unreachable_sender_is_explained(setup, monkeypatch):
    pc, mac, folder = setup
    _apart(monkeypatch, mac)
    tree = SharedTree(pc)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    rep = mt.adopt(EP, source=tree.device, actor="b")
    assert rep
    done = mt.bring_media(EP)
    caps = [r for r in done["media"] if r.get("capture")]
    assert caps and all(r["status"] == "missing" and "is not offering its media right now" in r["how"] for r in caps)


def test_mtx_bring_prefers_a_shared_disk_over_the_network(tmp_path):
    """A file on a disk both machines reach is read there, never downloaded."""
    src = tmp_path / "disk" / "a.bin"
    src.parent.mkdir()
    src.write_bytes(b"x" * 1000)
    row = {**mtx.file_row("a", src, None), "status": "missing", "sender_had_it": True,
           "local_path": str(tmp_path / "here" / "a.bin"), "reachable": "{volume:d}/a.bin"}

    class NoNetwork:
        device = "pc"

        def fetch(self, *a, **k):
            raise AssertionError("must not download what a shared disk holds")

    out = mtx.bring([row], transfer=None, decode=lambda t: str(src), remote=NoNetwork())
    assert out[0]["status"] == "present" and out[0]["how"].startswith("directly from ")


def test_the_server_says_which_files_it_is_sending_while_it_sends_them(serving, monkeypatch):
    """The close warning and "Restart when idle" need to know a peer is fetching from this machine."""
    pc, mac, folder, tree, server = serving
    monkeypatch.setattr(direct, "CHUNK", 64 * 1024)
    _stack(pc, size=32 * 2**20)                  # more than the socket buffers hold: the server is mid-send
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    seen = []

    def progress(done, total, name):
        seen.extend(server.sending())

    mt.bring_media(EP, progress=progress)
    assert any(s["name"] == "master.mkv" and s["what"] == "sending" and s["peer"] == "127.0.0.1" for s in seen)
    assert server.sending() == []                                # nothing left once done


def test_captures_brought_over_are_checked_against_the_archive_md5(serving, monkeypatch):
    """2026-12-03: a hand-off checked a capture's size and first/last 4 MiB only; its middle was never compared with
    anything on the receiver. The Archive's MD5 is now computed as the bytes arrive, and a matching file is
    remembered as checked so the EFM decode need not read it again."""
    import copy
    import hashlib

    from fstk.workspace.verified import verified_before

    pc, mac, folder, tree, server = serving
    _apart(monkeypatch, mac)
    tree.handoff(EP, to=SharedTree(mac).device, actor="a", send_media=True, via="direct")
    mt = SharedTree(mac)
    mt.adopt(EP, source=tree.device, actor="b")
    store = ManifestStore(mac.episode_state_dir(EP) / "manifest")
    sources = copy.deepcopy(store.load().doc["sources"])
    wrong = None
    for cap in sources["captures"]:
        for rec in cap["files"].values():
            rec["md5"] = hashlib.md5((folder / rec["name"]).read_bytes()).hexdigest()
            if wrong is None and rec["name"].endswith(".tbc"):
                wrong, rec["md5"] = rec["name"], "0" * 32            # the Archive says otherwise
    with store.transaction(by="t", reason="Archive MD5s") as m:
        m.set_sources(sources)
    done = mt.bring_media(EP)
    caps = {r["name"]: r for r in done["media"] if r.get("capture")}
    assert caps[wrong]["status"] == "missing" and "differs from the Archive's MD5" in caps[wrong]["how"]
    good = [r for n, r in caps.items() if n != wrong]
    assert good and all(r["status"] == "present" and "against the Archive's MD5" in r["how"] for r in good)
    home = mac.downloads_dir(EP)
    md5s = {rec["name"]: rec["md5"] for cap in sources["captures"] for rec in cap["files"].values()}
    assert all(verified_before(home / n, md5s[n]) for n in caps if n != wrong)
    assert not (home / wrong).exists()
