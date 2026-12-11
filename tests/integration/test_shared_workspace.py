"""Two simulated machines (a Windows PC and a Mac) sharing one shared_root: presence, handoff, adoption."""
from __future__ import annotations

import json
import shutil

import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import ConfigError, WorkflowError
from fstk.core.identity import EpisodeId
from fstk.evidence.approvals import ApprovalBook
from fstk.workflow.engine import Engine, EpisodeWorkspace
from fstk.workflow.plans import intake_plan
from fstk.workspace.device import claim_folder, load_or_create
from fstk.workspace.episodes import create_from_local
from fstk.workspace.portable import PathMap, decode, encode
from fstk.workspace.shared import SharedError, SharedTree
from tests.integration.test_intake_flow import _local_folder

EP = EpisodeId.parse("VOY:S01E01")


def machine(tmp_path, name, shared, volume_mount):
    base = tmp_path / name
    (base / "cfg").mkdir(parents=True)
    prof = Profile.from_dict({"schema": SCHEMA, "machine": name, "os": "linux", "data_root": str(base / "data"),
                              "media_root": str(base / "media"), "shared_root": str(shared),
                              "volumes": {"media-hdd": str(volume_mount)}, "limits": {"min_free_gb": 0.001}},
                             path=base / "cfg" / "machine.json")
    return prof


@pytest.fixture
def pair(tmp_path):
    shared = tmp_path / "share"
    shared.mkdir()
    media_disk = tmp_path / "media-hdd"          # the same disk, mounted differently on each machine
    media_disk.mkdir()
    (tmp_path / "mac-mounts").mkdir()
    (tmp_path / "mac-mounts" / "media").symlink_to(media_disk)
    pc_a = machine(tmp_path, "PC-A", shared, media_disk)
    mac = machine(tmp_path, "MAC", shared, tmp_path / "mac-mounts" / "media")
    folder = _local_folder(media_disk)
    return pc_a, mac, folder


def test_device_identity_is_stable_and_never_shared(tmp_path, pair):
    pc_a, mac, _ = pair
    a, b = load_or_create(pc_a), load_or_create(pc_a)
    assert a == b and a.name.startswith("PC-A-") and len(a.instance_id) == 8
    shutil.copy(pc_a.path.with_name("device.json"), mac.path.with_name("device.json"))
    with pytest.raises(ConfigError, match="belongs to machine"):
        load_or_create(mac)
    pinned = Profile.from_dict({**pc_a.to_dict(), "instance_id": "0BADF00D"}, path=pc_a.path)
    with pytest.raises(ConfigError, match="conflicts"):
        load_or_create(pinned)


def test_a_host_name_matches_whatever_case_it_is_spelled_in(tmp_path, pair):
    """Windows and macOS host names are case-insensitive; the same PC may report either spelling."""
    pc_a, _, _ = pair
    ident = load_or_create(pc_a)
    devices = tmp_path / "devices"
    folder = claim_folder(devices, ident, os_name="linux")
    for spelling in ("pc-a", "Pc-A", " PC-A "):
        renamed = Profile.from_dict({**pc_a.to_dict(), "machine": spelling}, path=pc_a.path)
        same = load_or_create(renamed)
        assert same.instance_id == ident.instance_id and same.name == ident.name
        assert claim_folder(devices, same, os_name="linux") == folder


def test_portable_paths_round_trip_across_os_spellings():
    win = PathMap(True, {"data_root": r"C:\Users\user\fstk", "volume:media-hdd": r"\\FILESERVER\media",
                         "media_root": r"D:\media", "root:stack": r"E:\stack"})
    mac = PathMap(False, {"data_root": "/Users/user/fstk", "volume:media-hdd": "/Volumes/media",
                          "media_root": "/Volumes/fast/media"})
    doc = {"a": r"\\FILESERVER\media\DS9-S01E20-LaserDisc-Copies\x-L1.tbc", "b": r"D:\media\ds9-s01e20\audio\L1.wav",
           "c": r"E:\stack\DS9\S01E20\master.mov", "d": "plain words C:\\not a whole path? no", "e": [r"C:\elsewhere\x"]}
    left: set[str] = set()
    enc = encode(doc, win, leftovers=left)
    assert enc["a"] == "{volume:media-hdd}/DS9-S01E20-LaserDisc-Copies/x-L1.tbc"
    assert enc["c"] == "{root:stack}/DS9/S01E20/master.mov" and left == {r"C:\elsewhere\x"}
    out = decode(enc, mac)
    assert out["a"] == "/Volumes/media/DS9-S01E20-LaserDisc-Copies/x-L1.tbc"
    assert out["b"] == "/Volumes/fast/media/ds9-s01e20/audio/L1.wav"
    assert out["c"] == "{root:stack}/DS9/S01E20/master.mov" and mac.unmapped == {"root:stack"}
    assert out["d"] == doc["d"]


def test_presence_handoff_adopt_and_freeze(pair):
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="op@pc-a")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    (p,) = mt.presence(EP)
    assert p.device == lt.device and p.state == "active" and not p.mine
    with pytest.raises(SharedError, match="is active on"):
        create_from_local(mac, folder, actor="op@mac")
    # pc_a runs intake; the engine publishes after the run
    events = []
    state = Engine(pc_a, intake_plan(EP, download=False, job="inv", include_stack_reference=False,
                                       include_efm=False), actor="op@pc-a", events=events.append).run()
    assert state["steps"]["inventory"]["status"] == "passed"
    assert any(e["kind"] == "shared-publish" and "published" in e["outcome"] for e in events)
    ws = EpisodeWorkspace(pc_a, EP)
    report = pc_a.root("reports", EP) / "capture-inventory.json"
    ApprovalBook(ws.state_dir / "approvals").record(review="inventory", decision="APPROVED", actor="op",
                                                    note="captures look right", evidence=[report])
    status = lt.publish(EP)
    assert status["jobs"][0]["steps"]["inventory"] == "passed"
    # hand off to the Mac: pc_a is frozen
    with pytest.raises(SharedError, match="no device"):
        lt.handoff(EP, to="NOT-A-DEVICE-00000000", actor="op")
    handoff = lt.handoff(EP, to=mt.device, actor="op", note="Mac finishes the audio")
    assert handoff["to"] == mt.device and handoff["snapshot"]
    with pytest.raises(WorkflowError, match="handed off"):
        Engine(pc_a, intake_plan(EP, download=False, job="again", include_stack_reference=False,
                                   include_efm=False), actor="op").run()
    with pytest.raises(SharedError, match="has not published"):
        mt.adopt(EpisodeId.parse("DS9:S01E20"), source=lt.device, actor="op")
    # the Mac adopts: paths re-rooted onto its own mounts, approval still valid there
    rep = mt.adopt(EP, source=lt.device, actor="op@mac")
    assert rep["from"]["device"] == lt.device and rep["unmapped_tokens"] == []
    m = EpisodeWorkspace(mac, EP).store.load()
    assert m.doc["sources"]["downloads_override"] == str(mac.volumes["media-hdd"] + "/" + folder.name)
    assert m.capture_labels == ["L1", "P2"]
    mws = EpisodeWorkspace(mac, EP)
    assert mws.store.journal()[0]["origin"] == "shared-adopt"
    assert (mws.state_dir / "manifest" / f"journal.source-{lt.device}.jsonl").is_file()
    st = mws.approvals.status("inventory", manifest=m)
    assert st.state == "approved", st.reasons
    assert st.record["bindings"]["evidence"][0]["path"].startswith(str(mac.data_root))
    # the Mac can run work; PC-A cannot take it back now
    state = Engine(mac, intake_plan(EP, download=False, job="mac-inv", include_stack_reference=False,
                                    include_efm=False), actor="op@mac").run()
    assert state["steps"]["inventory"]["status"] == "passed"
    assert lt.adopted_by(EP) == [mt.device]
    with pytest.raises(SharedError, match="already adopted"):
        lt.reclaim(EP, actor="op")
    states = {p.device: p.state for p in lt.presence(EP)}
    assert states == {lt.device: "handed-off", mt.device: "active"}


def test_reclaim_before_adoption_and_fork(pair):
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a")
    lt.reclaim(EP, actor="a")
    assert {p.device: p.state for p in lt.presence(EP)}[lt.device] == "active"
    with pytest.raises(SharedError, match="has not handed"):
        mt.adopt(EP, source=lt.device, actor="b")
    rep = mt.adopt(EP, source=lt.device, actor="b", fork=True)
    assert rep["from"]["fork"] is True
    assert sorted(p.state for p in mt.presence(EP)) == ["active", "active"]


def test_tampered_snapshot_and_existing_workspace_are_refused(pair):
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    handoff = lt.handoff(EP, to=mt.device, actor="a")
    manifest = lt.episode_dir(lt.device, EP) / "snapshots" / handoff["snapshot"] / "manifest" / "manifest.json"
    original = manifest.read_bytes()
    manifest.write_bytes(original.replace(b"Caretaker", b"Caretaken"))
    with pytest.raises(SharedError, match="changed since publication"):
        mt.adopt(EP, source=lt.device, actor="b")
    manifest.write_bytes(original)
    create_from_local(mac, folder, actor="b", allow_parallel=True)
    with pytest.raises(SharedError, match="never overwritten"):
        mt.adopt(EP, source=lt.device, actor="b")


def test_media_inventory_reports_missing_and_different(pair):
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    ws = EpisodeWorkspace(pc_a, EP)
    wav = pc_a.root("audio", EP) / "P2-efm.wav"
    wav.parent.mkdir(parents=True)
    wav.write_bytes(b"RIFF" + b"x" * 5000)
    master = pc_a.root("prores", EP) / "master.mov"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"m" * 3000)
    with ws.store.transaction(by="t", reason="media") as m:
        m.set_artifact("ld_native", root="audio", name="P2-efm.wav")
        m.set_artifact("stack_master", root="prores", name="master.mov")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a")
    copied = mac.root("audio", EP) / "P2-efm.wav"          # the operator copied the WAV, not the master
    copied.parent.mkdir(parents=True)
    copied.write_bytes(wav.read_bytes())
    rep = mt.adopt(EP, source=lt.device, actor="b")
    status = {r["artifact"]: r["status"] for r in rep["media"] if not r.get("capture")}
    assert status == {"ld_native": "present", "stack_master": "missing"}

    assert json.loads((mac.episode_state_dir(EP) / "adopted.json").read_text())["media"] == rep["media"]


def test_media_travels_through_the_shared_folder_and_is_verified(pair, tmp_path):
    """M1 (ADR 0010): the sender copies the media into the shared folder; the receiver brings it over, checks each
    file against the sender's inventory, and removes the transfer folder once everything is in place."""
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    Engine(pc_a, intake_plan(EP, download=False, job="inv", include_stack_reference=False, include_efm=False),
           actor="a").run()
    ws = EpisodeWorkspace(pc_a, EP)
    master = pc_a.root("prores", EP) / "master.mov"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"m" * 300_000)
    with ws.store.transaction(by="t", reason="media") as m:
        m.set_artifact("stack_master", root="prores", name="master.mov")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    handoff = lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    assert handoff["transfer"].startswith("transfer/")
    rep = mt.adopt(EP, source=lt.device, actor="b")
    assert {r["artifact"]: r["status"] for r in rep["media"]}["stack_master"] == "missing"
    early = mt.bring_media(EP)                              # nothing sent yet: said, nothing copied
    row = next(r for r in early["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "missing" and "not in the shared folder yet" in row["how"]
    from fstk.workspace import machines

    machines.publish(mt.devices, device=mt.device, machine="MAC", os_name="linux", running=[], queued=[], medians={},
                     volumes=list(mac.volumes))              # the Mac says it reaches the media disk itself
    seen = []
    staged = lt.stage_media(EP, progress=lambda done, total, name: seen.append((done, total)))
    assert "stack_master" in staged["files"] and seen[-1][0] == seen[-1][1]
    # captures on the shared volume are not copied into the shared folder: the Mac reaches them directly
    caps = [r for r in rep["media"] if r.get("capture")]
    assert caps and all(r["status"] == "present" for r in caps)
    assert not any(k.startswith("capture:") for k in staged["files"])
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "present" and row["how"] == "through the shared folder (every byte checked)"
    assert (mac.root("prores", EP) / "master.mov").read_bytes() == master.read_bytes()
    assert done["transfer_removed"] and not (pc_a.shared_root / handoff["transfer"]).exists()


def test_captures_go_through_the_share_when_the_receiver_does_not_reach_their_volume(pair):
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    Engine(pc_a, intake_plan(EP, download=False, job="inv", include_stack_reference=False, include_efm=False),
           actor="a").run()
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    staged = lt.stage_media(EP)                              # the Mac has not said which volumes it reaches
    assert any(k.startswith("capture:") for k in staged["files"])


def _stacked(pc_a, folder, *, master_bytes: bytes):
    create_from_local(pc_a, folder, actor="a")
    Engine(pc_a, intake_plan(EP, download=False, job="inv", include_stack_reference=False, include_efm=False),
           actor="a").run()
    ws = EpisodeWorkspace(pc_a, EP)
    master = pc_a.root("prores", EP) / "master.mkv"
    master.parent.mkdir(parents=True)
    master.write_bytes(master_bytes)
    with ws.store.transaction(by="t", reason="stacked") as m:
        m.set_artifact("stack_master", root="prores", name="master.mkv")
        m.set("stack.frames", 100, by="t")
    return master


def test_a_stacked_episode_hands_off_without_its_captures(pair):
    """Once the master is rendered (and the EFM audio chosen), nothing left reads the captures: they are listed as
    not needed, not sent through the share, not brought, and not reported missing."""
    pc_a, mac, folder = pair
    master = _stacked(pc_a, folder, master_bytes=b"m" * 300_000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    inventory = lt.media_inventory(EP)
    caps = [r for r in inventory if r.get("capture")]
    assert caps and all(r["needed"] is False and "sha256" not in r for r in caps)
    from fstk.ui.services import Services

    assert Services(pc_a).media_gib(EP) == pytest.approx(len(master.read_bytes()) / 2**30)
    lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    staged = lt.stage_media(EP)
    assert list(staged["files"]) == ["stack_master"]
    for p in folder.iterdir():                   # the Mac would not reach the sender's captures either
        p.rename(p.with_name(p.name + ".away"))
    rep = mt.adopt(EP, source=lt.device, actor="b")
    status = {r["artifact"]: r["status"] for r in rep["media"]}
    assert {s for k, s in status.items() if k.startswith("capture:")} == {"not needed"}
    done = mt.bring_media(EP)
    from fstk.workspace.shared import still_missing

    assert still_missing(done["media"]) == [] and done["transfer_removed"]
    assert (mac.root("prores", EP) / "master.mkv").read_bytes() == master.read_bytes()


def test_the_master_is_checked_on_every_byte_not_just_head_and_tail(pair):
    """The final encode comes from a lossless source: a master whose middle changed on the way (same size, same
    first and last MiB) is caught and removed, not kept."""
    pc_a, mac, folder = pair
    size = 24 * 2**20
    master = _stacked(pc_a, folder, master_bytes=bytes(size))
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    handoff = lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    staged = lt.stage_media(EP)
    assert set(staged["sha256_full"]) == {"stack_master"}
    sent = pc_a.shared_root / handoff["transfer"] / staged["files"]["stack_master"]
    with sent.open("r+b") as fh:                 # one flipped byte in the middle, on the share
        fh.seek(size // 2)
        fh.write(b"\x01")
    mt.adopt(EP, source=lt.device, actor="b")
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "missing" and "differs from the sender's file" in row["how"]
    assert not (mac.root("prores", EP) / "master.mkv").exists() and not done["transfer_removed"]
    with sent.open("r+b") as fh:                 # put right: it comes over and every byte is checked
        fh.seek(size // 2)
        fh.write(b"\x00")
    done = mt.bring_media(EP)
    row = next(r for r in done["media"] if r["artifact"] == "stack_master")
    assert row["status"] == "present" and "every byte checked" in row["how"]
    assert (mac.root("prores", EP) / "master.mkv").read_bytes() == master.read_bytes()


def test_the_dvd_travels_with_the_hand_off_and_the_episode_points_at_it(pair, tmp_path):
    """Flex 2026-11-30: the DVD is recorded by the path the person chose (``{"path": …}``) and the inventory crashed
    ("file_row() got multiple values for argument 'path'"). Owner: DVD files are small, send them too. The receiver
    has no use for the sender's path: the file comes into its own working folder and the episode points there."""
    from fstk.manifest.store import ManifestStore
    from fstk.ui.services import Services
    from fstk.workspace import media_transfer as mtx

    pc_a, mac, folder = pair
    master = _stacked(pc_a, folder, master_bytes=b"m" * 300_000)
    dvd = tmp_path / "My DVDs" / "Deep Space 9 - S02E11 - Rivals.mkv"
    dvd.parent.mkdir()
    dvd.write_bytes(b"d" * 50_000)
    ws = EpisodeWorkspace(pc_a, EP)
    with ws.store.transaction(by="t", reason="dvd") as m:
        m.set_artifact("dvd", path=str(dvd))
        m.set("mode.dvd_reference_available", True, by="t", note="test")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    row = next(r for r in lt.media_inventory(EP) if r["artifact"] == "dvd")
    assert row["present"] and row["path"] == str(dvd)
    assert Services(pc_a).media_gib(EP) == pytest.approx((len(master.read_bytes()) + 50_000) / 2**30)
    lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    assert sorted(lt.stage_media(EP)["files"]) == ["dvd", "stack_master"]
    dvd.rename(dvd.with_name("elsewhere.mkv"))              # the Mac cannot see the PC's DVD folder
    rep = mt.adopt(EP, source=lt.device, actor="b")
    row = next(r for r in rep["media"] if r["artifact"] == "dvd")
    here = mac.episode_media_dir(EP) / mtx.BROUGHT_DIR / dvd.name
    assert row["status"] == "missing" and row["local_path"] == str(here) and row["repoint"]
    done = mt.bring_media(EP)
    assert next(r for r in done["media"] if r["artifact"] == "dvd")["status"] == "present"
    assert here.read_bytes() == b"d" * 50_000
    m = ManifestStore(mac.episode_state_dir(EP) / "manifest").load()
    assert m.artifact("dvd") == {"path": str(here)} and m.get("mode.dvd_reference_available") is True


def test_a_windows_path_names_its_file_on_any_machine():
    from fstk.workspace import media_transfer as mtx

    assert mtx.own_name(r"C:\Swap Folder\Deep Space 9 - S02E11 - Rivals.mkv") == "Deep Space 9 - S02E11 - Rivals.mkv"
    assert mtx.own_name("/Volumes/DVDs/x.mkv") == "x.mkv"


def test_every_byte_check_from_a_shared_disk_without_a_sender_hash(tmp_path):
    from fstk.workspace import media_transfer as mtx

    src = tmp_path / "master.mkv"
    src.write_bytes(b"a" * 50_000)
    row = {**mtx.file_row("stack_master", src, None), "verify": mtx.VERIFY_FULL}
    out = mtx.bring([{**row, "status": "missing", "sender_had_it": True, "local_path": str(tmp_path / "here.mkv"),
                      "reachable": "{volume:v}/master.mkv"}], transfer=None, decode=lambda token: str(src))
    assert out[0]["status"] == "present" and out[0]["how"].endswith("(every byte checked)")


def test_a_copy_that_does_not_match_the_inventory_is_removed(tmp_path):
    from fstk.workspace import media_transfer as mtx

    src = tmp_path / "a.bin"
    src.write_bytes(b"a" * 1000)
    row = mtx.file_row("x", src, None)
    src.write_bytes(b"b" * 1000)                            # changed after the inventory was taken
    out = mtx.bring([{**row, "status": "missing", "sender_had_it": True, "local_path": str(tmp_path / "dst.bin"),
                      "reachable": "{volume:v}/a.bin"}], transfer=None, decode=lambda token: str(src))
    assert out[0]["status"] == "missing" and "removed again" in out[0]["how"]
    assert not (tmp_path / "dst.bin").exists()


def test_unreachable_share_never_blocks_local_work(tmp_path):
    prof = machine(tmp_path, "PC-B", tmp_path / "offline-share", tmp_path)
    folder = _local_folder(tmp_path / "caps")
    store = create_from_local(prof, folder, actor="a")         # share offline: created anyway
    assert store.exists()
    with pytest.raises(SharedError, match="not reachable"):
        SharedTree(prof)


def test_never_writes_into_a_v38_release_tree_or_device_folder(tmp_path):
    release = tmp_path / "ld-pipeline"
    (release / "devices").mkdir(parents=True)
    (release / "WORKFLOW_VERSION").write_text("38\n")
    prof = machine(tmp_path, "PC-A", release, tmp_path)
    with pytest.raises(SharedError, match="v38 release tree"):
        SharedTree(prof)
    share = tmp_path / "share"
    pinned = Profile.from_dict({**machine(tmp_path, "PC2", share, tmp_path).to_dict(), "shared_root": str(share),
                                "instance_id": "0A1B2C3D"}, path=tmp_path / "PC2" / "cfg" / "machine.json")
    v38_folder = share / "devices" / "PC2-0A1B2C3D"
    (v38_folder / "episodes" / "S01E20").mkdir(parents=True)
    with pytest.raises(ConfigError, match="without an fstk device marker"):
        SharedTree(pinned)
    assert sorted(p.name for p in v38_folder.iterdir()) == ["episodes"]


def test_doctor_reports_shared_state_read_only(pair):
    from fstk.tools.doctor import run_doctor

    pc_a, mac, _ = pair
    SharedTree(mac)
    checks = {c["name"]: c for c in run_doctor(pc_a)["checks"]}
    assert "not joined yet" in checks["shared"]["detail"] and "MAC-" in checks["shared"]["detail"]
    assert not pc_a.path.with_name("device.json").exists()          # doctor created nothing
    assert checks["volume:media-hdd"]["status"] == "PASS"


def test_cli_share_commands(pair, capsys):
    from fstk.cli.main import main

    pc_a, mac, folder = pair
    pc_a.save()
    mac.save()
    create_from_local(pc_a, folder, actor="a")
    assert main(["--profile", str(mac.path), "share", "device"]) == 0
    mac_device = SharedTree(mac).device
    assert main(["--profile", str(pc_a.path), "share", "handoff", "VOY:S01E01", "--to", mac_device,
                 "--note", "over to the Mac"]) == 0
    assert main(["--profile", str(mac.path), "share", "status"]) == 0
    out = capsys.readouterr().out
    assert "VOY:S01E01" in out and "handed-off" in out and f"→ {mac_device}" in out
    assert main(["--profile", str(mac.path), "share", "adopt", "VOY:S01E01", "--from",
                 SharedTree(pc_a).device]) == 0
    assert "adopted VOY:S01E01" in capsys.readouterr().out
    assert main(["--profile", str(pc_a.path), "share", "reclaim", "VOY:S01E01"]) == 2
    assert "already adopted" in capsys.readouterr().err


def test_a_send_that_ran_out_of_room_can_be_taken_back_and_handed_off_again(pair, monkeypatch):
    """Flex 2026-12-01: the send stopped for lack of space in the shared folder and Hand off stayed greyed out.
    Taking the hand-off back removes its partial copies from the shared folder, so a retry starts with that room."""
    from fstk.workspace import media_transfer as mtx

    pc_a, mac, folder = pair
    _stacked(pc_a, folder, master_bytes=b"m" * 5000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    handoff = lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    transfer = pc_a.shared_root / handoff["transfer"]
    transfer.mkdir(parents=True)
    (transfer / "partial-left-over.bin").write_bytes(b"p" * 100)
    monkeypatch.setattr(mtx.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    with pytest.raises(mtx.TransferError, match="free"):
        lt.stage_media(EP)
    assert lt.handoff_record(EP)["to"] == mt.device
    lt.reclaim(EP, actor="a")
    assert lt.handoff_record(EP) is None and not transfer.exists()
    assert (pc_a.shared_root / "transfer").is_dir()                 # only that hand-off's folder went
    again = lt.handoff(EP, to=mt.device, actor="a", send_media=False)
    assert again["to"] == mt.device and "transfer" not in again


def test_an_episode_running_here_is_not_handed_off_and_its_waiting_items_leave_the_queue(pair, monkeypatch):
    """Flex 2026-12-01: S02E11 was handed off while its delivery ran here, and kept running here."""
    from fstk.core.errors import FstkError
    from fstk.ui.services import Services
    from fstk.workflow.queue import RUNNING

    pc_a, mac, folder = pair
    _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    mt = SharedTree(mac)
    svc = Services(pc_a)
    store = svc.queue_store()
    run = store.add(EP.canonical, "delivery")
    run.status = RUNNING
    store.save()
    with pytest.raises(FstkError, match="running on this machine"):
        svc.handoff(EP, to=mt.device, actor="a")
    run.status = "stopped"
    store.add(EP.canonical, "intake")
    store.save()
    out = svc.handoff(EP, to=mt.device, actor="a")
    assert out["queue_items_removed"] == 2 and not [i for i in store.items if i.episode == EP.canonical]


def test_a_hand_off_to_this_machine_is_listed_until_taken_over_or_declined(pair):
    """Owner 2026-12-01: the target machine asks whether to accept a hand-off. It is listed once addressed here,
    gone once taken over; a decline is written where the sender sees it."""
    pc_a, mac, folder = pair
    _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    assert mt.incoming_handoffs() == []
    h = lt.handoff(EP, to=mt.device, actor="a", note="encode is next")
    (item,) = mt.incoming_handoffs()
    assert item["episode"] == EP.canonical and item["from"] == lt.device and item["handoff"]["note"] == "encode is next"
    assert item["blocked"] == "" and lt.incoming_handoffs() == []          # only the target is asked
    mt.decline(EP, source=lt.device, handoff=item["handoff"], actor="b", why="no room")
    assert mt.incoming_handoffs() == []
    (d,) = lt.declined_handoffs()
    assert d["episode"] == EP.canonical and d["to"] == mt.device and d["why"] == "no room"
    lt.reclaim(EP, actor="a")                                            # taken back: nothing stands
    assert lt.declined_handoffs() == []
    h = lt.handoff(EP, to=mt.device, actor="a")                          # a new hand-off is asked again
    assert [i["handoff"]["utc"] for i in mt.incoming_handoffs()] == [h["utc"]]
    mt.adopt(EP, source=lt.device, actor="b")
    assert mt.incoming_handoffs() == []                                  # taken over


def test_a_hand_off_to_a_machine_that_already_has_the_episode_says_why_it_waits(pair):
    pc_a, mac, folder = pair
    _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    from fstk.manifest.model import Manifest

    EpisodeWorkspace(mac, EP).store.create(Manifest.new(EP, title="t"), by="b", reason="its own project of it")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a")
    (item,) = mt.incoming_handoffs()
    assert "already has a project" in item["blocked"]


def _confirmed(pair):
    """PC-A hands off a stacked episode with its media; the Mac takes it over, brings the master and runs a step."""
    pc_a, mac, folder = pair
    master = _stacked(pc_a, folder, master_bytes=b"m" * 300_000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    lt.stage_media(EP)
    mt.adopt(EP, source=lt.device, actor="b")
    doc, why = mt.confirm_received(EP, step="video-quality", actor="b")
    assert doc is None and "stack_master: missing" in why              # not before the media are here and checked
    assert lt.completed_handoffs() == []
    mt.bring_media(EP)
    doc, why = mt.confirm_received(EP, step="video-quality", actor="b")
    assert why == "" and doc["from"] == lt.device and doc["running"] == "video-quality"
    assert [m["artifact"] for m in doc["media"]] == ["stack_master"]
    assert mt.confirm_received(EP, step="encode", actor="b") == (None, "")   # told once
    return lt, mt, master, folder


def test_a_confirmed_hand_off_removes_the_episode_and_its_files_on_the_sender(pair):
    """Owner 2026-12-01: once the hand-off is complete, the files checked and the receiving machine working on
    the episode, the sending machine is told, removes the episode and deletes its files to free the room."""
    from fstk.ui.services import Services

    pc_a, mac, _ = pair
    lt, mt, master, folder = _confirmed(pair)
    (it,) = lt.completed_handoffs()
    assert it["episode"] == EP.canonical and it["to"] == mt.device
    result = Services(pc_a).finish_handoff(EP, actor="a")
    assert result["to"] == "MAC" and result["bytes"] >= 300_000
    assert not master.exists() and not pc_a.episode_state_dir(EP).exists()
    assert folder.is_dir() and any("a folder you chose" in k for k in result["kept"])   # never deleted unasked
    status = json.loads((lt._own(EP) / "status.json").read_text())
    assert status["state"] == "released" and status["released_to"] == mt.device
    assert lt.completed_handoffs() == [] and mt.incoming_handoffs() == []         # never offered again
    assert (mac.root("prores", EP) / "master.mkv").is_file()                     # the receiver's copy is untouched


def test_the_sender_keeps_what_the_receiver_reads_on_a_shared_volume(pair, monkeypatch):
    from fstk.ui.services import Services
    from fstk.workspace import portable

    pc_a, _, _ = pair
    lt, mt, master, _ = _confirmed(pair)
    path = mt._received_path(EP)
    receipt = json.loads(path.read_text())
    receipt["media"][0]["shared_path"] = "{volume:media-hdd}/the-master"
    path.write_text(json.dumps(receipt))
    real = portable.PathMap.decode_path
    monkeypatch.setattr(portable.PathMap, "decode_path",
                        lambda self, v: str(master) if v == "{volume:media-hdd}/the-master" else real(self, v))
    result = Services(pc_a).finish_handoff(EP, actor="a")
    assert master.is_file() and any("MAC reads files there" in k for k in result["kept"])
    assert not pc_a.episode_state_dir(EP).exists()


def test_without_a_receipt_nothing_is_removed(pair):
    from fstk.core.errors import FstkError
    from fstk.ui.services import Services

    pc_a, mac, folder = pair
    master = _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    SharedTree(pc_a).handoff(EP, to=SharedTree(mac).device, actor="a")
    with pytest.raises(FstkError, match="no confirmed hand-off"):
        Services(pc_a).finish_handoff(EP, actor="a")
    assert master.is_file() and pc_a.episode_state_dir(EP).is_dir()


def test_an_episode_taken_over_without_its_media_is_remembered_until_they_come(pair):
    from fstk.ui.services import Services

    pc_a, mac, folder = pair
    _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    mt.adopt(EP, source=lt.device, actor="b")                   # the master is not in the shared folder yet
    svc = Services(mac)
    assert svc.awaiting_media() == [EP.canonical]
    mt.bring_media(EP)
    assert svc.awaiting_media() == [EP.canonical]               # still not sent
    lt.stage_media(EP)
    mt.bring_media(EP)
    assert svc.awaiting_media() == []


def test_queued_work_of_a_taken_over_episode_waits_for_its_media_and_the_bring_resumes(pair):
    """Legion 2026-12-02 (S02E15): intake was queued while the media still came over; it planned an Archive download
    of the same captures, stopped for disk space, and after a restart the bring never resumed (a queued job hid the
    episode from the awaiting list). Queued or stopped-before-any-step work does not count as having run here, and
    the queue holds the episode's items until its media are here."""
    from fstk.ui.services import Services
    from fstk.workflow.queue import BLOCKED, QUEUED

    pc_a, mac, folder = pair
    _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a", send_media=True)
    mt.adopt(EP, source=lt.device, actor="b")
    svc = Services(mac)
    store = svc.queue_store()
    item = store.add(EP.canonical, "intake")
    item.job, item.status, item.detail = "intake-x", BLOCKED, "download: SPACE FAIL | planned=303.1 GiB"
    store.save()
    plans = svc.workspace(EP).state_dir / "plans" / "intake-x"
    plans.mkdir(parents=True)
    (plans / "state.json").write_text(json.dumps({"steps": {"download": {"status": "blocked"}}}))
    assert not svc.ran_here(EP)
    assert svc.awaiting_media() == [EP.canonical]                # still brought over after a restart
    assert svc.media_coming(EP).startswith("waiting for its media to come over from ")
    assert lt.device.rsplit("-", 1)[0] in svc.media_coming(EP)
    lt.stage_media(EP)
    mt.bring_media(EP)
    assert svc.awaiting_media() == [] and svc.media_coming(EP) == ""
    assert svc.requeue_after_space(EP) and store.get(item.id).status == QUEUED
    (plans / "state.json").write_text(json.dumps({"steps": {"download": {"status": "passed"}}}))
    assert svc.ran_here(EP)


def test_an_episode_removed_here_is_no_longer_active_for_the_other_machines(pair):
    """Mac 2026-12-02: the episode picker said S02E16 was active on the Flex, which had removed it a day earlier, and
    refused to start it. Removing an episode (or only its entry) now says so in the shared status."""
    from fstk.ui.services import Services

    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.publish(EP)
    with pytest.raises(SharedError, match="is active on"):
        mt.check_new_episode(EP)
    Services(pc_a).remove_episode(EP, {"entry"}, actor="a")           # its project kept
    assert [p.state for p in mt.presence(EP) if not p.mine] == ["removed"]
    mt.check_new_episode(EP)                                           # free to start on the Mac now
    lt.publish(EP)                                                     # worked on again here: active again
    assert [p.state for p in mt.presence(EP) if not p.mine] == ["active"]


def test_statuses_left_active_by_an_older_app_are_tidied(pair):
    from fstk.ui.services import Services
    from fstk.workspace.episodes import hide

    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="a")
    lt = SharedTree(pc_a)
    lt.publish(EP)
    hide(pc_a, EP, actor="a")                                          # removed by an app that left it "active"
    assert Services(pc_a).tidy_shared_statuses() == [EP.canonical]
    assert [p.state for p in SharedTree(mac).presence(EP)] == ["removed"]
    assert Services(pc_a).tidy_shared_statuses() == []


def test_a_hand_off_the_target_took_over_can_be_removed_by_hand_on_the_sender(pair):
    """Flex 2026-12-01: Remove refused a handed-off episode ("this device no longer runs it") even after the
    Legion had taken it over, so its 382 GB of captures could not be freed."""
    from fstk.core.errors import FstkError
    from fstk.ui.services import Services

    pc_a, mac, folder = pair
    master = _stacked(pc_a, folder, master_bytes=b"m" * 1000)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.handoff(EP, to=mt.device, actor="a")
    svc = Services(pc_a)
    assert svc.taken_over_by(EP) == ""
    with pytest.raises(FstkError, match="handed off"):          # not taken over yet: it would lose what it needs
        svc.remove_episode(EP, {"project", "files"})
    mt.adopt(EP, source=lt.device, actor="b")
    assert svc.taken_over_by(EP) == mt.device
    svc.remove_episode(EP, {"project", "files"})
    assert not master.exists() and not pc_a.episode_state_dir(EP).exists()
    assert json.loads((lt._own(EP) / "status.json").read_text())["state"] == "released"


def _handed_to_mac(pair, *, base=r"D:\LaserDisc"):
    """pc_a's episode carries its own capture-folder choice (D:\\ there); the Mac adopts it."""
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="op@pc-a")
    store = EpisodeWorkspace(pc_a, EP).store
    with store.transaction(by="t", reason="the sender chose a download folder of its own") as w:
        src = dict(w.doc["sources"])
        src["downloads_base"] = base
        w.set_sources(src)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    lt.publish(EP)
    lt.handoff(EP, to=mt.device, actor="op")
    return lt, mt, mac, folder


def test_an_adopted_episode_downloads_to_this_machines_default_not_the_senders_drive(pair, tmp_path):
    """Owner 2026-12-01: after a hand-off the episode kept the sender's D:\\ and not the receiver's default
    download location (Z:\\), so the download step failed its space check on a drive that is not there."""
    lt, mt, mac, folder = _handed_to_mac(pair)
    rep = mt.adopt(EP, source=lt.device, actor="op@mac")
    sources = EpisodeWorkspace(mac, EP).store.load().doc["sources"]
    assert "downloads_base" not in sources
    assert rep["downloads_choices_dropped"] == {"downloads_base": r"D:\LaserDisc"} and rep["downloads_localized"]
    # a folder both machines reach (a named volume) is the same folder here: that choice stays
    assert sources["downloads_override"] == str(mac.volumes["media-hdd"] + "/" + folder.name)
    receiver = Profile.from_dict({**mac.to_dict(), "sources": {"downloads_root": str(tmp_path / "mac-downloads")}},
                                 path=mac.path)
    ep_sources = {k: v for k, v in sources.items() if k != "downloads_override"}
    assert receiver.episode_downloads(EP, ep_sources) == receiver.downloads_dir(EP)
    assert str(receiver.episode_downloads(EP, ep_sources)).startswith(str(tmp_path / "mac-downloads"))


def test_an_episode_adopted_before_the_rule_is_repaired_once(pair):
    lt, mt, mac, folder = _handed_to_mac(pair)
    mt.adopt(EP, source=lt.device, actor="op@mac")
    store = EpisodeWorkspace(mac, EP).store
    marker = mac.episode_state_dir(EP) / "adopted.json"
    old = json.loads(marker.read_text())
    old.pop("downloads_localized"), old.pop("downloads_choices_dropped")
    marker.write_text(json.dumps(old))                             # as an earlier version left it
    with store.transaction(by="t", reason="an older adoption kept the sender's choices") as w:
        src = dict(w.doc["sources"])
        src["downloads_base"] = r"D:\LaserDisc"
        w.set_sources(src)
    assert mt.localize_downloads(EP) == {"downloads_base": r"D:\LaserDisc"}
    sources = store.load().doc["sources"]
    assert "downloads_base" not in sources and "downloads_override" in sources     # the folder holding the captures stays
    assert json.loads(marker.read_text())["downloads_localized"]
    with store.transaction(by="t", reason="the person chooses a folder on this machine afterwards") as w:
        src = dict(w.doc["sources"])
        src["downloads_base"] = str(mac.data_root / "mine")
        w.set_sources(src)
    assert mt.localize_downloads(EP) == {}                          # once: a later choice of this machine is kept
    assert store.load().doc["sources"]["downloads_base"] == str(mac.data_root / "mine")


def test_an_override_that_does_not_hold_the_captures_here_is_dropped_by_the_repair(pair, tmp_path):
    lt, mt, mac, folder = _handed_to_mac(pair)
    mt.adopt(EP, source=lt.device, actor="op@mac")
    store = EpisodeWorkspace(mac, EP).store
    marker = mac.episode_state_dir(EP) / "adopted.json"
    old = json.loads(marker.read_text())
    old.pop("downloads_localized")
    marker.write_text(json.dumps(old))
    with store.transaction(by="t", reason="the sender's folder, which this machine does not have") as w:
        src = dict(w.doc["sources"])
        src["downloads_override"] = r"D:\LaserDisc\VOY-S01E01"
        w.set_sources(src)
    assert mt.localize_downloads(EP) == {"downloads_override": r"D:\LaserDisc\VOY-S01E01"}
    assert "downloads_override" not in store.load().doc["sources"]


def test_an_episode_that_was_never_adopted_is_left_alone(pair):
    pc_a, mac, folder = pair
    create_from_local(pc_a, folder, actor="op@pc-a")
    assert SharedTree(pc_a).localize_downloads(EP) == {}


def test_a_hand_off_during_the_download_brings_what_is_downloaded_and_the_download_carries_on(tmp_path):
    """Owner 2026-12-11: a hand-off while the captures were still downloading must take the files already on disk,
    part-downloaded ones included, so the receiving machine carries the download on instead of fetching it all again.
    Before the inventory there are no inventoried captures, so the hand-off listed none of them."""
    from fstk.catalog.index import CatalogIndex
    from fstk.workspace.episodes import create_from_catalog
    from tests.integration.test_archive_http import FILES, Server

    ep = EpisodeId.parse("DS9:S02E18")
    shared = tmp_path / "share"
    shared.mkdir()
    profs = []
    for name in ("PC-A", "MAC"):
        base = tmp_path / name
        (base / "cfg").mkdir(parents=True)
        (base / "dl").mkdir()
        profs.append(Profile.from_dict({"schema": SCHEMA, "machine": name, "os": "linux",
                                        "data_root": str(base / "data"), "media_root": str(base / "media"),
                                        "shared_root": str(shared), "sources": {"downloads_root": str(base / "dl")},
                                        "limits": {"min_free_gb": 0.001}}, path=base / "cfg" / "machine.json"))
    pc_a, mac = profs
    index = CatalogIndex.load()
    create_from_catalog(pc_a, index.find("DS9", 2, 18), actor="a", catalog_summary=index.summary())
    # the download stopped part-way on PC-A: L1's JSON and EFM complete, its TBC half there, P1 not started
    dl = pc_a.downloads_dir(ep)
    dl.mkdir(parents=True)
    names = sorted(FILES)
    l1_tbc = next(n for n in names if n.endswith("L1.tbc"))
    for n in names:
        if "-L1" in n:
            data = FILES[n]
            (dl / n).write_bytes(data[: len(data) // 2] if n == l1_tbc else data)
    lt, mt = SharedTree(pc_a), SharedTree(mac)
    handoff = lt.handoff(ep, to=mt.device, actor="a", send_media=True)
    caps = {r["name"]: r for r in handoff["media"] if r.get("capture")}
    assert sorted(caps) == sorted(n for n in names if "-L1" in n) and all(r["present"] for r in caps.values())
    assert caps[l1_tbc]["bytes"] == len(FILES[l1_tbc]) // 2
    lt.stage_media(ep)
    mt.adopt(ep, source=lt.device, actor="b")
    from fstk.ui.services import Services

    assert Services(mac).awaiting_media() == [ep.canonical]        # the download waits for what is coming over
    brought = mt.bring_media(ep)
    assert all(r["status"] == "present" for r in brought["media"] if r.get("capture"))
    assert Services(mac).awaiting_media() == []
    store = EpisodeWorkspace(mac, ep).store
    here = mac.episode_downloads(ep, store.load().doc["sources"])
    assert (here / l1_tbc).read_bytes() == FILES[l1_tbc][: len(FILES[l1_tbc]) // 2]
    server = Server()
    try:
        plan = intake_plan(ep, download=True, job="intake-mac", include_stack_reference=False)
        plan["steps"] = [s for s in plan["steps"] if s["stage"] == "archive-download"]
        for s in plan["steps"]:
            s["after"] = []
        st = Engine(mac, plan, actor="b", tool_overrides={"archive": server.client()}).run()
        assert all(s["status"] == "passed" for s in st["steps"].values()), st
    finally:
        server.close()
    fetched = {p.rsplit("/", 1)[-1].replace("%20", " "): rng for p, rng in server.requests
               if not p.startswith("/metadata/")}
    assert fetched[l1_tbc] == f"bytes={len(FILES[l1_tbc]) // 2}-"        # carried on from the half brought over
    assert not any(n in fetched for n in names if "-L1" in n and n != l1_tbc)   # complete ones not fetched again
    assert all(fetched.get(n) is None and n in fetched for n in names if "-P1" in n)
    for n in names:
        assert (here / n).read_bytes() == FILES[n]
