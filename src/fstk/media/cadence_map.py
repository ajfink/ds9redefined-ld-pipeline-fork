"""Cadence repair map and the VapourSynth IVTC chain.

* ``repair_mask`` / ``repair_ranges`` / ``di_map_text`` port v38 ``build_map.ps1``'s measurement
  rules (the PowerShell was the Windows authority): a frame is repaired when its TFM mic exceeds
  ``REPAIR_MI`` (65), it is unmatched (``u``), or it lies inside an interlaced insert found by
  density (≥ 40 of 90 frames with mic > 80, window step 15). ``fstk.media.cadence`` computes the
  same mask; ``tests/unit/test_cadence_map.py`` cross-checks both.
* ``ivtc_vpy_script`` is v38 ``build_map_vpy.render`` (VapourSynth port of the generated .avs),
  now the only chain on every platform, with an optional in-script assertion against a *measured*
  output frame count (``video.frames``); no decimation arithmetic is assumed here.
"""
from __future__ import annotations

import re

from fstk.core.errors import ArtifactError as PipelineError

from .cadence import INSERT_COMBED_FRAMES, INSERT_WINDOW_FRAMES, INSERT_WINDOW_STEP, REPAIR_MI, TFM_MI

RANGE_RE = re.compile(r"\[(\d+)\s+(\d+)\]")
REPAIR_CHOICES = ("none", "qtgmc", "pp2")
#: How the picture is made (ADR 0016): see ``ivtc_vpy_script``.
PICTURE_CHAINS = ("ivtc", "match", "bob", "interlaced")


def picture_chain(rates) -> str:
    """The chain for a project's ``fstk.media.rates.Rates``."""
    if rates.ivtc:
        return "ivtc"
    return {"film": "match", "video": "bob", "interlaced": "interlaced"}[rates.picture]

#: The QTempGaussMC call every generated script makes (``src`` in, ``di`` out, 59.94p). Kept in one place so the
#: start-of-run check (``fstk.tools.requirements.probe_qtgmc``) runs exactly what the scripts run.
QTGMC_LINES = (
    "from vsdeinterlace import QTempGaussMC",
    "# vsdeinterlace changed its option spelling between releases (source_match iterations ->",
    "# SourceMatchMode, 'x__y' -> 'x_y' kwargs). The settings methods exist in the current API;",
    "# older releases only take the double-underscore kwargs.",
    "if hasattr(QTempGaussMC, 'SourceMatchMode'):",
    "    di = (QTempGaussMC()",
    "          .source_match(mode=QTempGaussMC.SourceMatchMode.TWICE_REFINED)   # QTGMC SourceMatch=3",
    "          .lossless(mode=QTempGaussMC.LosslessMode.PRESHARPEN)",
    "          .final(tr=2)",
    "          .sharpen(strength=0.2)",
    "          .deinterlace(src))                # tff inferred from _FieldBased",
    "else:",
    "    di = QTempGaussMC(source_match__iterations=3, lossless__mode=QTempGaussMC.LosslessMode.PRESHARPEN,",
    "                      final__tr=2, sharpen__strength=0.2).deinterlace(src)",
)


def repair_mask(codes: list[str], mics: list[int]) -> list[bool]:
    """v38 build_map.ps1 repair set, ported line for line."""
    n = len(codes)
    if n != len(mics):
        raise PipelineError("codes and mics differ in length")
    win_flags = []
    s = 0
    while s + INSERT_WINDOW_FRAMES <= n:
        c = sum(1 for i in range(s, s + INSERT_WINDOW_FRAMES) if mics[i] > TFM_MI)
        if c >= INSERT_COMBED_FRAMES:
            win_flags.append([s, s + INSERT_WINDOW_FRAMES - 1])
        s += INSERT_WINDOW_STEP
    regions: list[list[int]] = []
    for a, b in win_flags:
        if regions and a <= regions[-1][1] + 1:
            regions[-1][1] = max(regions[-1][1], b)
        else:
            regions.append([a, b])
    in_region = [False] * n
    for a, b in regions:
        for i in range(a, b + 1):
            in_region[i] = True
    return [(mics[i] > REPAIR_MI) or in_region[i] or (codes[i] == "u") for i in range(n)]


def repair_ranges(mask: list[bool]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    start, prev = -1, -2
    for i, flagged in enumerate(mask):
        if flagged:
            if start < 0:
                start = i
            elif i != prev + 1:
                ranges.append((start, prev))
                start = i
            prev = i
    if start >= 0:
        ranges.append((start, prev))
    return ranges


def di_map_text(ranges: list[tuple[int, int]]) -> str:
    """The v38 ``di-map`` file format: ``[a b] [c d] ...``."""
    return " ".join(f"[{a} {b}]" for a, b in ranges)


def parse_ranges(text: str) -> list[tuple[int, int]]:
    return [(int(a), int(b)) for a, b in RANGE_RE.findall(text)]


def ivtc_vpy_script(source: str, pad: int, trim_start: int, trim_end: int,
                    ranges: list[tuple[int, int]], repair: str,
                    expected_frames: int | None = None, *, probe_json: str | None = None,
                    probe_head: int = 0, probe_tail: int = 0, chroma: str = "422",
                    video_cycles: dict[int, str] | None = None, picture: str = "ivtc",
                    probe_indices: list[int] | None = None) -> str:
    """The IVTC encode script (v38 ``build_map_vpy.py``).

    With ``probe_json`` the script also tags every source frame with its index (frame property
    ``FstkN``) before field matching, and when evaluated (``vspipe --info``) writes the exact
    master frame of the first ``probe_head`` and last ``probe_tail`` decimated output frames to
    that JSON. ``video-trim`` uses it to place the trims and ``video.delta_s`` exactly, rather
    than inferring TDecimate's choices.

    ``video_cycles`` (from ``fstk.media.hybrid.cycle_treatments``) maps telecine cycles of video-origin stretches
    to their treatment; those output frames are replaced after decimation by the nearest-moment or interpolated
    frames (4 per cycle, so the frame count and every frame number are unchanged).

    ``picture`` (ADR 0016) is how the picture is made: ``ivtc`` (NTSC film, everything above), ``match`` (PAL film:
    fields matched, nothing decimated), ``bob`` (every field a frame, double rate) or ``interlaced`` (the fields as
    they are). Only ``ivtc`` takes repair ranges and video cycles; the others map output frames to master frames
    by arithmetic, so the probe needs no frame tags.
    """
    if picture not in PICTURE_CHAINS:
        raise PipelineError(f"unknown picture chain {picture!r}; expected one of {PICTURE_CHAINS}")
    if picture != "ivtc":
        if ranges or video_cycles:
            raise PipelineError(f"repair ranges and video cycles belong to the IVTC chain, not {picture!r}")
        return _plain_vpy_script(source, pad, trim_start, trim_end, expected_frames, probe_json=probe_json,
                                 probe_head=probe_head, probe_tail=probe_tail, chroma=chroma, picture=picture,
                                 probe_indices=probe_indices)
    lines: list[str] = []
    a = lines.append
    a("# Generated by fstk.media.cadence_map (ported from v38 build_map_vpy.py).")
    a("# The repair set comes from fstk.media.cadence_map.repair_mask (v38 build_map.ps1 rules).")
    a("#")
    a("# Cadence is measured, not guessed.")
    a(f"# source       : {source}")
    a(f"# source pad   : {pad}   (audio capture alignment offset, pre-decimation)")
    a(f"# head trim    : {trim_start}   (post-decimation 23.976 output frames)")
    a(f"# tail trim    : {trim_end}")
    a(f"# repair set   : {len(ranges)} range(s) {ranges if ranges else ''}")
    vc = dict(sorted((int(k), str(v)) for k, v in (video_cycles or {}).items()))
    bad = {v for v in vc.values()} - {"NI", "NP", "II", "IP"}
    if bad:
        raise PipelineError(f"unknown video-stretch treatment code(s) {sorted(bad)}")
    a(f"# video cycles : {len(vc)} cycle(s) converted (nearest/interpolated), see fstk.media.hybrid")
    a("")
    a("import vapoursynth as vs")
    a("")
    a("core = vs.core")
    a(f"SOURCE = {source!r}")
    a(f"SOURCE_PAD = {pad}")
    a(f"TRIM_START = {trim_start}")
    a(f"TRIM_END = {trim_end}")
    a(f"REPAIR_RANGES = {ranges!r}")
    a("")
    a("# --- source -------------------------------------------------------------")
    a("# AviSynth: LSMASHVideoSource(SOURCE).Trim(SOURCE_PAD, 0)")
    a("# bestsource is the sanctioned macOS reader (macOS runbook: LSMASHSource")
    a("# has no VS-mac use here).")
    a("src = core.bs.VideoSource(SOURCE)")
    a("src = core.std.Trim(src, SOURCE_PAD, None)")
    a("# The master reports _FieldBased=0 (measured); TFM(order=-1) needs a real")
    a("# field order. The cadence LOG was generated with _FieldBased=2, so the")
    a("# encode chain must use the same value or TFM would decide differently")
    a("# from the log whose repair map it is following.")
    a("src = core.std.SetFrameProps(src, _FieldBased=2)")
    if probe_json:
        a("# --- probe: tag each source frame with its index (read back after decimation) ---")
        a("def _fstk_tag(n, f):")
        a("    fout = f.copy()")
        a("    fout.props['FstkN'] = n")
        a("    return fout")
        a("src = core.std.ModifyFrame(src, src, _fstk_tag)")
    a("")

    if ranges and repair == "none":
        raise PipelineError(
            f"{len(ranges)} repair range(s) were measured {ranges}, so a "
            "deinterlace stage is required. Choose repair='qtgmc' or 'pp2' "
            "(build_map.ps1's own documented fallback); do not leave the repair unwritten."
        )

    pp = 2 if (ranges and repair == "pp2") else 0
    a("# --- field match --------------------------------------------------------")
    a("# order=-1 reads _FieldBased (set above). Not invented here.")
    a(f"fm = core.tivtc.TFM(src, order=-1, PP={pp}, chroma=1, slow=2)")
    a("")

    if ranges and repair == "pp2":
        a("# --- repair: build_map.ps1's documented fallback ------------------------")
        a("# \"replace pp=0 with pp=2 and delete the ReplaceFramesSimple lines\" -")
        a("# the generated .avs header's own instruction when QTGMC is unavailable.")
        a("")
    elif ranges:
        a("# --- repair: targeted QTGMC map (ReplaceFramesSimple equivalent) --------")
        a("# Windows: di = src.QTGMC(Preset=\"Slower\", SourceMatch=3, Lossless=2,")
        a("#                      TR2=2, Sharpness=0.2, FPSDivisor=2)")
        a("# Every mapping below is read out of Swap Folder/plugins/QTGMC.avsi:")
        a("#   Preset=\"Slower\" -> QTGMC's OWN default (line 218 \"The default preset")
        a("#        is Slower\" / 285 default(Preset,\"Slower\")), so QTempGaussMC()")
        a("#        defaults stand in for it rather than an invented preset.")
        a("#   SourceMatch=3    -> source_match__iterations=3")
        a("#   Lossless=2       -> lossless__mode=PRESHARPEN; QTGMC.avsi:900 applies")
        a("#        QTGMC_MakeLossless *before* resharpen/final temporal smooth (its")
        a("#        own comment calls this not-true-lossless), i.e. the pre-sharpen")
        a("#        slot. Mode 1 (true) is the *post*-smooth slot at :961.")
        a("#   TR2=2            -> final__tr=2; QTGMC.avsi:943-946 maps TR2 to")
        a("#        MDegrain1/2/3, i.e. the final-stage degrain radius.")
        a("#   Sharpness=0.2    -> sharpen__strength=0.2. DELTA: QTGMC scales this")
        a("#        internally via sharpAdj (TR1/TR2 dependent); that scaling is not")
        a("#        replicated, so effective sharpness may differ slightly.")
        a("#   FPSDivisor=2     -> QTGMC.avsi:1002 SelectEvery(FPSDivisor, 0):")
        a("#        bob to double rate, then drop alternate frames, phase 0.")
        for line in QTGMC_LINES:
            a(line)
        a("bob = di                                  # 59.94p, every field a frame (reused for video stretches)")
        a("di = core.std.SelectEvery(di, 2, 0)      # FPSDivisor=2, phase 0")
        a("assert di.num_frames == fm.num_frames, (di.num_frames, fm.num_frames)")
        a("assert (di.fps_num, di.fps_den) == (fm.fps_num, fm.fps_den), \\")
        a("       (di.fps_num, di.fps_den, fm.fps_num, fm.fps_den)")
        a("")
        a("# ReplaceFramesSimple equivalent: 1:1 rate/count, pads only.")
        a("REPAIR = frozenset(n for lo, hi in REPAIR_RANGES for n in range(lo, hi + 1))")
        a("fm_raw = fm")
        a("fm = core.std.FrameEval(fm_raw, lambda n, f=None: di if n in REPAIR else fm_raw)")
        a("")
    else:
        a("# --- repair (no ranges measured; nothing to replace) ------------------")
        a("")
    a("# --- decimation ---------------------------------------------------------")
    a("# AviSynth: fm.TDecimate(mode=1, cycle=5, cycleR=1, chroma=true)")
    a("out = core.tivtc.TDecimate(fm, mode=1, cycle=5, cycleR=1, chroma=1)")
    a("")
    if vc:
        _video_stretches(a, vc, have_bob=bool(ranges and repair == "qtgmc"), probe=bool(probe_json))
    a("# --- trims (post-decimation 23.976 output frames) -----------------------")
    a("# Drop TRIM_START frames at the head and TRIM_END frames at the tail.")
    a("# (v38's AviSynth line Trim(start, -N) returned N frames: docs/findings/0002.)")
    if trim_end > 0:
        # std.Trim's ``last`` is inclusive, so dropping TRIM_END frames keeps up to index
        # num_frames - 1 - TRIM_END. (Before 2026-11-22 this was num_frames - TRIM_END, one frame
        # too many; video-trim's vspipe count check refused it, so nothing wrong was ever encoded.
        # Found on real VapourSynth; every v38 episode had TRIM_END = 0.)
        a("out = core.std.Trim(out, TRIM_START, out.num_frames - 1 - TRIM_END)")
    else:
        a("out = core.std.Trim(out, TRIM_START, None)")
    a("")
    _output_format(a, chroma)
    if expected_frames is not None:
        a(f"assert out.num_frames == {int(expected_frames)}, ('output frame count', out.num_frames)")
    if probe_json:
        a("")
        a("# --- probe: exact master frame of the head/tail output frames ------------------")
        a("import json as _json")
        a("_n = out.num_frames")
        a(f"_idx = sorted(set(range(min({int(probe_head)}, _n))) | set(range(max(_n - {int(probe_tail)}, 0), _n)))")
        if probe_indices:
            a(f"_idx = sorted(set(_idx) | {{_i for _i in {sorted(set(int(i) for i in probe_indices))!r} if 0 <= _i < _n}})")
        a("_map = {}")
        a("for _i in _idx:")
        a("    _p = out.get_frame(_i).props")
        a("    if 'FstkN' not in _p:")
        a("        raise RuntimeError('FstkN frame property lost in the IVTC chain at output frame %d' % _i)")
        a("    _map[str(_i)] = SOURCE_PAD + int(_p['FstkN'])")
        a(f"with open({probe_json!r}, 'w', encoding='utf-8') as _fh:")
        a("    _json.dump({'schema': 'fstk-ivtc-probe-v1', 'frames': _n, 'source_pad': SOURCE_PAD, 'map': _map}, _fh)")
    a("out.set_output()")
    return "\n".join(lines) + "\n"


def _output_format(a, chroma: str) -> None:
    if chroma == "422":
        a("# --- output format: 10-bit, the master's own 4:2:2 chroma ----------------")
        a("# Owner decision 2026-11-21 (audit 1, item A1): the stack master is yuv422p10le, so the")
        a("# delivery keeps 4:2:2 and no chroma resampling happens anywhere in the chain. v38")
        a("# encoded 4:2:0 and left the conversion to FFmpeg's default swscale kernel with no")
        a("# chroma siting information; that step is simply gone. Only the bit depth is raised,")
        a("# and only if the source is below 10-bit.")
        a("_f = out.format")
        a("if _f.sample_type == vs.INTEGER and _f.bits_per_sample < 10:")
        a("    _tgt = core.query_video_format(_f.color_family, vs.INTEGER, 10,")
        a("                                   _f.subsampling_w, _f.subsampling_h)")
        a("    out = core.resize.Spline36(out, format=_tgt, dither_type='error_diffusion')")
        a("")
    else:
        a("# --- output format: 10-bit 4:2:0, chroma resampled by zimg ---------------")
        a("# The compatible output (4:2:2 HEVC is outside most hardware decoders). The chroma")
        a("# resample is done here by zimg with Spline36 and MPEG-2/BT.601 left siting in and out")
        a("# (the DVD side reports chroma_location=left), not by FFmpeg's default swscale kernel")
        a("# with no siting information as in v38 (audit 1, item A1).")
        a("_f = out.format")
        a("if (_f.color_family, _f.sample_type, _f.bits_per_sample, _f.subsampling_w, _f.subsampling_h) != \\")
        a("        (vs.YUV, vs.INTEGER, 10, 1, 1):")
        a("    out = core.resize.Spline36(out, format=vs.YUV420P10, chromaloc_in_s='left',")
        a("                               chromaloc_s='left', dither_type='error_diffusion')")
        a("")


def _plain_vpy_script(source: str, pad: int, trim_start: int, trim_end: int, expected_frames: int | None, *,
                      probe_json: str | None, probe_head: int, probe_tail: int, chroma: str, picture: str,
                      probe_indices: list[int] | None = None) -> str:
    """The encode script without 3:2 pulldown removal (ADR 0016): PAL film (``match``), every field a frame
    (``bob``) or interlaced as on the disc (``interlaced``)."""
    per = 2 if picture == "bob" else 1
    lines: list[str] = []
    a = lines.append
    a("# Generated by fstk.media.cadence_map (ADR 0016: no 3:2 pulldown removal).")
    a(f"# picture      : {picture}")
    a(f"# source       : {source}")
    a(f"# source pad   : {pad}")
    a(f"# head trim    : {trim_start}   (output frames)")
    a(f"# tail trim    : {trim_end}")
    a("")
    a("import vapoursynth as vs")
    a("")
    a("core = vs.core")
    a(f"SOURCE = {source!r}")
    a(f"SOURCE_PAD = {pad}")
    a(f"TRIM_START = {trim_start}")
    a(f"TRIM_END = {trim_end}")
    a(f"PER_MASTER = {per}   # output frames per master frame")
    a("")
    a("src = core.bs.VideoSource(SOURCE)")
    a("src = core.std.Trim(src, SOURCE_PAD, None)")
    a("# top field first, as for the IVTC chain (the master reports _FieldBased=0). First PAL capture: confirm.")
    a("src = core.std.SetFrameProps(src, _FieldBased=2)")
    a("")
    if picture == "match":
        a("# --- PAL film: match fields into whole frames; nothing is decimated (original speed, 25p) ----")
        a("# PP=6 (TFM's default): a frame whose fields match nothing (a video edit) is deinterlaced, not left combed.")
        a("out = core.tivtc.TFM(src, order=-1, PP=6, chroma=1, slow=2)")
        a("out = core.std.SetFrameProps(out, _FieldBased=0)")
    elif picture == "bob":
        a("# --- every field a frame: QTGMC at double rate (the same call as the IVTC chain's repairs) ---")
        for line in QTGMC_LINES:
            a(line)
        a("out = di")
        a("assert out.num_frames == 2 * src.num_frames, ('bob length', out.num_frames, src.num_frames)")
        a("out = core.std.SetFrameProps(out, _FieldBased=0)")
    else:
        a("# --- interlaced: the fields as they are on the disc, top field first -------------------------")
        a("out = src")
    a("assert out.num_frames == PER_MASTER * src.num_frames, ('output length', out.num_frames)")
    a("")
    if trim_end > 0:
        a("out = core.std.Trim(out, TRIM_START, out.num_frames - 1 - TRIM_END)")
    else:
        a("out = core.std.Trim(out, TRIM_START, None)")
    a("")
    _output_format(a, chroma)
    if expected_frames is not None:
        a(f"assert out.num_frames == {int(expected_frames)}, ('output frame count', out.num_frames)")
    if probe_json:
        a("")
        a("# --- probe: master frame of each output frame (arithmetic: no decimation choices to read back) ---")
        a("import json as _json")
        a("_n = out.num_frames")
        a(f"_idx = sorted(set(range(min({int(probe_head)}, _n))) | set(range(max(_n - {int(probe_tail)}, 0), _n)))")
        if probe_indices:
            a(f"_idx = sorted(set(_idx) | {{_i for _i in {sorted(set(int(i) for i in probe_indices))!r} if 0 <= _i < _n}})")
        a("_map = {str(_i): SOURCE_PAD + (TRIM_START + _i) // PER_MASTER for _i in _idx}")
        a(f"with open({probe_json!r}, 'w', encoding='utf-8') as _fh:")
        a("    _json.dump({'schema': 'fstk-ivtc-probe-v1', 'frames': _n, 'source_pad': SOURCE_PAD, 'map': _map,")
        a(f"                'picture': {picture!r}}}, _fh)")
    a("out.set_output()")
    return "\n".join(lines) + "\n"


def _video_stretches(a, vc: dict[int, str], *, have_bob: bool, probe: bool) -> None:
    """Script lines replacing the decimated frames of video-origin cycles (see fstk.media.hybrid)."""
    from .hybrid import BOB_NEAREST, PROG_NEAREST

    codes = set(vc.values())
    a("# --- video-origin stretches at constant 23.976p (fstk.media.hybrid) -------")
    a("# Decimation would keep a 29.97 sample stream and drop one frame in five. For these cycles the")
    a("# output frame s of each 5-frame cycle is instead the real 59.94p (bobbed) frame nearest the")
    a("# 23.976 grid (NI), the nearest real 29.97p frame (NP), or a motion-compensated in-between frame")
    a("# (II/IP, operator choice). Always 4 frames per cycle: frame count and numbering are unchanged.")
    a(f"VIDEO_CYCLES = {vc!r}")
    if {"NI", "II"} & codes:
        if not have_bob:
            a("# 59.94p bob: znedi3 double rate, top field first (QTGMC repair not selected for this script)")
            a("bob = core.znedi3.nnedi3(src, field=3)")
        a("assert bob.num_frames == 2 * src.num_frames, ('bob length', bob.num_frames, src.num_frames)")
    if "NI" in codes:
        a(f"near_i = core.std.SelectEvery(bob, 10, {list(BOB_NEAREST)!r})")
    if "NP" in codes:
        a(f"near_p = core.std.SelectEvery(fm, 5, {list(PROG_NEAREST)!r})")
    if {"II", "IP"} & codes:
        a("def _flow(c, factor):")
        a("    sup = core.mv.Super(c, pel=2, sharp=2, rfilter=4)")
        a("    bv = core.mv.Analyse(sup, isb=True, blksize=16, overlap=8, search=3, truemotion=True)")
        a("    fv = core.mv.Analyse(sup, isb=False, blksize=16, overlap=8, search=3, truemotion=True)")
        a("    bv = core.mv.Recalculate(sup, bv, blksize=8, overlap=4)")
        a("    fv = core.mv.Recalculate(sup, fv, blksize=8, overlap=4)")
        a("    # mask=2 with ml: where vectors are unreliable FlowFPS falls back towards a blend, never a warp")
        a("    f = core.mv.FlowFPS(c, sup, bv, fv, num=c.fps_num * factor, den=c.fps_den, mask=2, ml=100)")
        a("    return core.std.SelectEvery(f, 20, [0, 5, 10, 15])     # 119.88p → 23.976 grid")
    if "II" in codes:
        a("interp_i = _flow(bob, 2)")
    if "IP" in codes:
        a("interp_p = _flow(fm, 4)")
    if probe:
        a("def _src_i(j):")
        a(f"    return (10 * (j // 4) + {list(BOB_NEAREST)!r}[j % 4]) // 2")
        a("def _src_p(j):")
        a(f"    return 5 * (j // 4) + {list(PROG_NEAREST)!r}[j % 4]")
    names = {"NI": ("near_i", "_src_i"), "NP": ("near_p", "_src_p"), "II": ("interp_i", "_src_i"),
             "IP": ("interp_p", "_src_p")}
    a("_alt = {" + ", ".join(f"{c!r}: {names[c][0]}" for c in sorted(codes)) + "}")
    if probe:
        a("# keep the probe's source-frame tag exact on replaced frames (nearest real field / source frame)")
        a("def _tagger(fn):")
        a("    def _t(n, f):")
        a("        g = f.copy()")
        a("        g.props['FstkN'] = fn(n)")
        a("        return g")
        a("    return _t")
        for c in sorted(codes):
            a(f"_alt[{c!r}] = core.std.ModifyFrame(_alt[{c!r}], _alt[{c!r}], _tagger({names[c][1]}))")
    a("dec = out")
    a("out = core.std.FrameEval(dec, lambda n: _alt[VIDEO_CYCLES[n // 4]] if (n // 4) in VIDEO_CYCLES else dec)")
    a("")
