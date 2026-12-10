"""Frame rates from the project, and PAL (ADR 0016, CP178).

Deliberate change: before CP178 every stage assumed an NTSC 30000/1001 master inverse-telecined to 24000/1001. A PAL
project now delivers 25p at the disc's own speed (owner 2026-12-10: "Keep the original framerates"). With
``video.system`` and ``mode.picture`` unset, every number is the NTSC film one Star Trek has always had.
"""
from __future__ import annotations

import json
import re
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from fstk.config.profile import SCHEMA, Profile
from fstk.core.errors import ArtifactError, GateError
from fstk.core.identity import EpisodeId
from fstk.manifest.model import Manifest
from fstk.media.cadence_map import ivtc_vpy_script, picture_chain
from fstk.media.encode import final_encode_args
from fstk.media.rates import NTSC_FILM, project_rates, rates_for, system_from_json
from fstk.media.remux import video_title
from fstk.media.trim import decide
from fstk.qc.dvdfree import expected_skip, target_samples
from fstk.stages.intake import capture_system
from fstk.stages.programme_start import second_frame
from fstk.tools.orc_project import bundled_template
from fstk.workflow.engine import PLAN_SCHEMA, Engine, EpisodeWorkspace
from fstk.workflow.plans import delivery_plan

FILM = EpisodeId.film("Volcanoes", 1986)


# ------------------------------------------------------------------------------ the table
@pytest.mark.parametrize("system, picture, master, output, label", [
    ("NTSC", "film", Fraction(30000, 1001), Fraction(24000, 1001), "23.976p"),
    ("NTSC", "video", Fraction(30000, 1001), Fraction(60000, 1001), "59.94p"),
    ("NTSC", "interlaced", Fraction(30000, 1001), Fraction(30000, 1001), "29.97i"),
    ("PAL", "film", Fraction(25), Fraction(25), "25p"),
    ("PAL", "video", Fraction(25), Fraction(50), "50p"),
    ("PAL", "interlaced", Fraction(25), Fraction(25), "25i"),
    ("PAL-M", "film", Fraction(30000, 1001), Fraction(24000, 1001), "23.976p"),
])
def test_every_system_and_picture_has_its_rates(system, picture, master, output, label):
    r = rates_for(system, picture)
    assert (r.master, r.output, r.label) == (master, output, label)
    assert r.ivtc == (system != "PAL" and picture == "film")


def test_unset_is_ntsc_film_exactly():
    m = Manifest.new(EpisodeId.parse("DS9:S01E20"), title="t")
    r = project_rates(m)
    assert r == NTSC_FILM and r.output_text == "24000/1001" and r.per_master == Fraction(4, 5)
    assert r.output_seconds(1000) == 1000 * 1001 / 24000
    with pytest.raises(ValueError):
        rates_for("SECAM")


def test_the_system_is_read_from_either_end_of_a_large_json(tmp_path):
    new = tmp_path / "a.tbc.json"
    new.write_text('{"fields": [' + ",".join(['{"seqNo": 1}'] * 200000) + '], "videoParameters": '
                   '{"system": "PAL", "numberOfSequentialFields": 2}}')
    old = tmp_path / "b.tbc.json"
    old.write_text('{"videoParameters": {"isSourcePal": false}, "fields": []}')
    none = tmp_path / "c.tbc.json"
    none.write_text('{"fields": []}')
    assert (system_from_json(new), system_from_json(old), system_from_json(none)) == ("PAL", "NTSC", None)


def test_captures_of_different_systems_are_refused(tmp_path):
    (tmp_path / "a.tbc.json").write_text('{"videoParameters": {"system": "PAL"}}')
    (tmp_path / "b.tbc.json").write_text('{"videoParameters": {"system": "NTSC"}}')
    scan = {"captures": [{"label": "C1", "json_file": "a.tbc.json"}, {"label": "C2", "json_file": "b.tbc.json"}]}
    with pytest.raises(GateError, match="not all the same video system"):
        capture_system(tmp_path, scan)
    scan["captures"].pop()
    assert capture_system(tmp_path, scan) == "PAL"


# ------------------------------------------------------------------------------ Orc
def test_the_orc_template_for_pal_changes_only_the_format_and_decoder():
    ntsc, pal = bundled_template(), bundled_template("PAL")
    assert bundled_template("NTSC") == ntsc
    changed = [(a, b) for a, b in zip(ntsc.splitlines(), pal.splitlines(), strict=True) if a != b]
    assert changed == [("  video_format: NTSC", "  video_format: PAL"),
                       ("          value: ntsc3d", "          value: transform3d"),
                       ("          value: true", "          value: false")]


# ------------------------------------------------------------------------------ the encode script
def test_ivtc_is_the_default_chain_and_unchanged():
    args = ("m.mkv", 3, 5, 2, [(1, 4)], "qtgmc")
    kw = dict(expected_frames=9, probe_json="p.json", probe_head=4, probe_tail=4, video_cycles={3: "NI"})
    assert ivtc_vpy_script(*args, **kw) == ivtc_vpy_script(*args, **kw, picture="ivtc")
    assert "TDecimate" in ivtc_vpy_script(*args, **kw)
    assert picture_chain(NTSC_FILM) == "ivtc"


@pytest.mark.parametrize("picture, needs, never", [
    ("match", ["TFM(src, order=-1, PP=6", "PER_MASTER = 1"], ["TDecimate", "QTempGaussMC"]),
    ("bob", ["QTempGaussMC", "out = di", "PER_MASTER = 2"], ["TDecimate", "TFM"]),
    ("interlaced", ["out = src", "PER_MASTER = 1"], ["TDecimate", "TFM", "QTempGaussMC"]),
])
def test_chains_without_pulldown_removal(picture, needs, never):
    text = ivtc_vpy_script("m.mkv", 3, 10, 2, [], "none", expected_frames=50, probe_json="p.json",
                           probe_head=5, probe_tail=5, picture=picture)
    for s in needs:
        assert s in text, s
    for s in never:
        assert s not in text, s
    assert "_map = {str(_i): SOURCE_PAD + (TRIM_START + _i) // PER_MASTER" in text
    assert "assert out.num_frames == 50" in text
    with pytest.raises(ArtifactError, match="IVTC chain"):
        ivtc_vpy_script("m.mkv", 3, 0, 0, [(1, 2)], "qtgmc", picture=picture)


def test_pal_film_chain_is_match():
    assert picture_chain(rates_for("PAL")) == "match"
    assert picture_chain(rates_for("NTSC", "video")) == "bob"
    assert picture_chain(rates_for("PAL", "interlaced")) == "interlaced"


def test_trim_delta_uses_the_masters_rate():
    pal = {"frames": 100, "map": {str(k): 7 + k for k in range(100)}}
    dec = decide(pal, flat=np.zeros(200, bool), origin=57, tail_cut=None, exact=True, master_fps=25.0)
    assert dec.head_trim == 50 and dec.delta_s == 57 / 25 and dec.frames == 50


# ------------------------------------------------------------------------------ sound, encode, remux
def test_sound_budget_and_skip_follow_the_rates():
    assert [target_samples(n) for n in (1, 7, 65000)] == [target_samples(n, NTSC_FILM) for n in (1, 7, 65000)]
    assert target_samples(25, rates_for("PAL")) == 44100
    assert target_samples(60000, rates_for("NTSC", "video")) == round(60000 * 1001 * 44100 / 60000)
    assert expected_skip(10.0, 25, 25.0) == 9.0
    assert expected_skip(10.0, 30) == 10.0 - 30 / (30000 / 1001)


def test_encode_and_remux_say_what_the_picture_is():
    base = dict(aspect="4:3", frames=10, duration_s=1.0, capture="C1", out="o.mkv")
    assert final_encode_args(**base) == final_encode_args(**base, rates=NTSC_FILM)
    pal = final_encode_args(**base, rates=rates_for("PAL"))
    assert "title=LaserDisc C1, fields matched, original speed, 25p" in pal
    assert pal[pal.index("-color_primaries") + 1] == "bt470bg" and "colorprim=bt470bg" in " ".join(pal)
    assert "-field_order" not in pal
    inter = final_encode_args(**base, rates=rates_for("NTSC", "interlaced"))
    assert inter[inter.index("-field_order") + 1] == "tt"
    assert video_title("C1") == video_title("C1", NTSC_FILM) == "title=LaserDisc C1, 3:2 pulldown removed, 23.976p"
    assert video_title("C1", rates_for("NTSC", "video")) == "title=LaserDisc C1, every field a frame, 59.94p"


def test_programme_start_seconds_use_the_masters_rate():
    assert second_frame(3) == 90 and second_frame(3, Fraction(25)) == 75


# ------------------------------------------------------------------------------ stages
def _profile(tmp_path):
    return Profile.from_dict({"schema": SCHEMA, "machine": "T", "os": "linux", "data_root": str(tmp_path / "d"),
                              "media_root": str(tmp_path / "m"), "limits": {"min_free_gb": 0.001}})


def test_pal_cadence_step_records_no_pulldown_without_tfm(tmp_path):
    prof = _profile(tmp_path)
    master = prof.root("prores", FILM) / "master.mkv"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"m")
    m = Manifest.new(FILM, title="Volcanoes")
    for k, v in (("stack.frames", 3000), ("audio.pad_frames", 0), ("video.system", "PAL")):
        m.set(k, v, by="t")
    m.set_artifact("stack_master", root="prores", name=master.name)
    ws = EpisodeWorkspace(prof, FILM)
    ws.store.create(m, by="t", reason="setup")

    class NoVS:
        def __getattr__(self, name):
            raise AssertionError(f"PAL must not run TFM ({name})")

    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": "c",
            "steps": [{"id": "cad", "stage": "cadence-evidence", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": NoVS()}).run()["steps"]["cad"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert m.get("video.repair_frames") == 0 and m.get("video.hybrid_seconds") == 0.0
    assert not m.is_set("video.tfm_period5_pct")
    from fstk.media.cadence_map import parse_ranges

    assert parse_ranges((prof.root("probe", FILM) / m.artifact("di_map")["name"]).read_text()) == []


class PalVS:
    """25p, nothing decimated: the probe map is arithmetic, as the real plain script writes it."""

    def __init__(self, stack, pad):
        self.n, self.pad, self.scripts = stack - pad, pad, []

    def info(self, script):
        text = Path(script).read_text()
        self.scripts.append(text)
        ts = int(re.search(r"TRIM_START = (\d+)", text).group(1))
        te = int(re.search(r"TRIM_END = (\d+)", text).group(1))
        n = self.n - ts - te
        hit = re.search(r"open\('([^']+)', 'w'", text)
        if hit:
            head = int(re.search(r"range\(min\((\d+), _n\)\)", text).group(1))
            tail = int(re.search(r"range\(max\(_n - (\d+), 0\)", text).group(1))
            idx = sorted(set(range(min(head, n))) | set(range(max(n - tail, 0), n)))
            Path(hit.group(1)).write_text(json.dumps({"frames": n, "map": {str(i): self.pad + ts + i for i in idx}}))
        return {"frames": n, "fps_num": 25, "fps_den": 1, "width": 928, "height": 576}


class GreyFF:
    def gray_thumbnails(self, path, w, h, *, cancel=None, max_frames=None, **_):
        return np.random.default_rng(0).integers(0, 255, (max_frames, h * w), np.uint8)


def test_pal_trim_writes_a_25p_script_with_exact_delta(tmp_path):
    prof = _profile(tmp_path)
    stack, pad = 6000, 4
    master = prof.root("prores", FILM) / "master.mkv"
    master.parent.mkdir(parents=True)
    master.write_bytes(b"m")
    probe = prof.root("probe", FILM)
    probe.mkdir(parents=True)
    (probe / "di.txt").write_text("# PAL: no 3:2 pulldown, nothing to repair\n")
    reports = prof.root("reports", FILM)
    reports.mkdir(parents=True)
    (reports / "programme-start-choice.json").write_text(json.dumps({"start": 10, "master_frame": 250}))
    (reports / "picture-choice.json").write_text(json.dumps({"choice": "film", "by": "measured"}))
    m = Manifest.new(FILM, title="Volcanoes")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("mode.no_dvd_proceed_approved", True, by="op")
    m.set("video.programme_start", {"start": 10, "master_frame": 250, "seconds": 10.0, "by": "op",
                                    "chosen_utc": "2026-12-10T00:00:00Z"}, by="op")
    for k, v in (("audio.pad_frames", pad), ("stack.frames", stack), ("video.repair_frames", 0),
                 ("video.system", "PAL"), ("mode.picture", "film")):
        m.set(k, v, by="t")
    m.set_artifact("stack_master", root="prores", name=master.name)
    m.set_artifact("di_map", root="probe", name="di.txt")
    ws = EpisodeWorkspace(prof, FILM)
    ws.store.create(m, by="t", reason="setup")
    vs = PalVS(stack, pad)
    plan = {"schema": PLAN_SCHEMA, "episode": str(FILM), "job": "t",
            "steps": [{"id": "trim", "stage": "video-trim", "params": {}, "after": []}]}
    st = Engine(prof, plan, actor="op", tool_overrides={"vapoursynth": vs, "ffmpeg": GreyFF()}).run()["steps"]["trim"]
    assert st["status"] == "passed", st.get("issues")
    m = ws.store.load()
    assert m.get("video.head_trim") == 250 - pad and m.get("video.delta_s") == 250 / 25
    assert m.get("video.frames") == stack - 250 and m.get("video.duration_s") == (stack - 250) / 25
    assert all("TDecimate" not in s and "TFM(src, order=-1, PP=6" in s for s in vs.scripts)


def test_the_dvd_route_is_for_ntsc_film_only(tmp_path):
    from fstk.stages.trim import _route

    m = Manifest.new(FILM, title="Volcanoes")
    m.set("mode.dvd_reference_available", True, by="op")
    m.set("video.system", "PAL", by="t")
    ok, why = _route(None, m)
    assert not ok and "NTSC film only" in why


def test_delivery_plan_estimates_output_frames_from_the_rates(tmp_path):
    m = Manifest.new(FILM, title="Volcanoes")
    m.set("mode.dvd_reference_available", False, by="op")
    m.set("stack.frames", 54000, by="t")
    m.set("video.system", "PAL", by="t")
    enc = next(s for s in delivery_plan(m)["steps"] if s["id"] == "encode")
    assert enc["params"]["estimate_basis"].startswith("54000 output frames")
