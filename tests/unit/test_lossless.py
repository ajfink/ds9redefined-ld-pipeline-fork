from __future__ import annotations

from types import SimpleNamespace

from fstk.media.finish import finish_script
from fstk.media.frame_replace import base_sha
from fstk.stages.encode import lossless_finish_matches
from fstk.tools import lossless as ll

CHAIN = "import vapoursynth as vs\ncore = vs.core\nout = core.std.BlankClip(length=10)\nout.set_output()\n"


def _ctx(tmp_path, source_text, *, present=True):
    (tmp_path / "src.vpy").write_text(source_text)
    if present:
        (tmp_path / "l.mkv").write_bytes(b"x")
    paths = {"lossless_script": tmp_path / "src.vpy", "lossless_intermediate": tmp_path / "l.mkv"}
    m = SimpleNamespace(artifact=lambda k: {"name": k} if k in paths else None)
    return SimpleNamespace(artifact_path=lambda k, _m=None: paths[k]), m


def test_the_encode_accepts_a_finish_built_on_the_lossless_file_of_the_current_chain(tmp_path):
    source = ll.source_script(tmp_path / "l.mkv", base_sha(CHAIN))
    assert ll.chain_sha_of(source) == base_sha(CHAIN)
    finish = finish_script(source, expected_frames=10, crop={"left": 2, "top": 2, "right": 2, "bottom": 2})
    ctx, m = _ctx(tmp_path, source)
    assert lossless_finish_matches(ctx, m, finish, CHAIN)
    assert not lossless_finish_matches(ctx, m, finish, CHAIN.replace("10", "11"))       # the chain changed since


def test_a_missing_intermediate_is_refused(tmp_path):
    source = ll.source_script(tmp_path / "l.mkv", base_sha(CHAIN))
    finish = finish_script(source, expected_frames=10)
    ctx, m = _ctx(tmp_path, source, present=False)
    assert not lossless_finish_matches(ctx, m, finish, CHAIN)


def test_the_setting_is_taken_when_intake_starts_and_kept_after(tmp_path):
    from tests.unit.test_ui import services as make_services

    s = make_services.__wrapped__(tmp_path)
    s.save_app_prefs({"lossless_intermediate": True})
    assert s.record_lossless_choice("DS9:S01E20") is True
    s.save_app_prefs({"lossless_intermediate": False})
    m = s.workspace("DS9:S01E20").store.load()
    assert m.get("mode.lossless_intermediate") is True          # changing the setting does not touch the episode
    assert s.record_lossless_choice("DS9:S01E20") is False      # the next intake takes the setting as it is then


class _CountingFF:
    """count_packets reads the container; count_frames decodes (on one thread). CP166: only confirm by decoding."""

    def __init__(self, packets, frames):
        self.packets, self.frames, self.decoded = packets, frames, 0

    def count_packets(self, path, stream="v:0", *, cancel=None):
        return self.packets

    def count_frames(self, path, stream="v:0"):
        self.decoded += 1
        return self.frames


def test_the_intermediate_is_counted_by_packets_and_decoded_only_on_a_mismatch():
    """Mac 2026-12-08: ffprobe -count_frames decoded the 61k-frame FFV1 intermediate on one thread for 21 min."""
    from pathlib import Path

    from fstk.tools.lossless import frame_count

    ff = _CountingFF(packets=61612, frames=61612)
    assert frame_count(ff, Path("x.mkv"), expected=61612) == 61612 and ff.decoded == 0
    ff = _CountingFF(packets=61611, frames=61612)              # the container says otherwise: decode decides
    assert frame_count(ff, Path("x.mkv"), expected=61612) == 61612 and ff.decoded == 1
    ff = _CountingFF(packets=61611, frames=61611)
    assert frame_count(ff, Path("x.mkv"), expected=61612) == 61611                # and a short file stays short
