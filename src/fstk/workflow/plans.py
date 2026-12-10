"""Standard plan templates. Plans are data; these only assemble the usual step order."""
from __future__ import annotations

from typing import Any

from fstk.core.identity import EpisodeId
from fstk.core.timeutil import utc_stamp

from .engine import PLAN_SCHEMA, validate_plan


def expects_efm(manifest) -> bool:
    """EFM steps belong in the plan unless we already know the episode has no raw EFM."""
    caps = manifest.captures
    if caps:
        return any((c.get("files") or {}).get("efm") for c in caps)
    count = (manifest.doc["sources"].get("catalog") or {}).get("raw_efm_count")
    return count != 0


def intake_plan(episode: str | EpisodeId, *, download: bool, job: str | None = None,
                include_stack_reference: bool = True, include_efm: bool = True,
                rf_decode: bool = False) -> dict[str, Any]:
    """download → inventory → (stack-reference ∥ efm-decode) → efm-select.

    EFM decoding only needs the inventory, so it runs beside the stack-reference refresh loop
    (different resources permitting). Selection needs both: ``audio.pad_frames`` comes from the
    measured alignment map. ``include_efm`` adds the EFM steps only when captures carry EFM. ``rf_decode``: raw RF
    captures are decoded first (ADR 0019).
    """
    ep = episode if isinstance(episode, EpisodeId) else EpisodeId.parse(episode)
    steps: list[dict[str, Any]] = []
    if download:
        steps.append({"id": "download", "stage": "archive-download", "params": {}, "after": []})
    if rf_decode:
        steps.append({"id": "rf-decode", "stage": "rf-decode", "params": {}, "after": []})
    steps.append({"id": "inventory", "stage": "capture-inventory", "params": {},
                  "after": ["download"] if download else ["rf-decode"] if rf_decode else []})
    if include_stack_reference:
        steps.append({"id": "stack-reference", "stage": "stack-reference", "params": {}, "after": ["inventory"]})
    if include_efm:
        steps.append({"id": "efm-decode", "stage": "efm-decode", "params": {}, "after": ["inventory"]})
        if include_stack_reference:
            steps.append({"id": "efm-select", "stage": "efm-select", "params": {},
                          "after": ["stack-reference", "efm-decode"]})
    plan = {"schema": PLAN_SCHEMA, "episode": ep.canonical,
            "job": job or f"intake-{ep.slug}-{utc_stamp()[:15].lower()}", "steps": steps}
    validate_plan(plan)
    return plan


#: Disk estimates from real data (owner's PC-A): the S01E20 stack master is 287 KB/frame;
#: delivered v38 episodes are 4.1–4.7 GiB for ~65,200 frames (≈ 72 KB/frame). Margins included.
MASTER_BYTES_PER_STACK_FRAME = 500_000     # FFV1 10-bit 4:2:2: 415 KB/frame measured on S01E20 (ProRes HQ: 287)
ENCODE_BYTES_PER_OUTPUT_FRAME = 110_000


def delivery_plan(manifest, *, job: str | None = None) -> dict[str, Any]:
    """Everything after intake, in order, for the episode's DVD choice.

    DVD:    stack-render → dvd-probe → dvd-alignment → cadence-evidence → video-trim →
            dvd-ld-audio → dvd-retime → frame-fixes → video-quality → encode-final → remux → qc-report →
            episode-report (stretch-preview after video-trim)
    no DVD: stack-render → cadence-evidence → (picture, not Star Trek) → video-trim → dvd-free-audio → frame-fixes →
            video-quality → encode-final → remux → qc-report → episode-report (stretch-preview after video-trim)

    There is no PAD step: the stack master no longer contains Orc's CLV time-code PAD frames (ADR 0004).

    Every step's prerequisites are still gated by the engine; finished steps are reused on resume.
    The only human review left is the A/V check after ``qc-report``.
    """
    from fstk.core.errors import FstkError

    ep = manifest.episode
    dvd = manifest.get("mode.dvd_reference_available")
    if dvd is None:
        raise FstkError("choose the DVD first (Choose DVD… in the app, or `fstk episode dvd <episode> --find`, --file PATH, or --none "
            "for LD-only)")
    stack_frames = manifest.get("stack.frames")
    if not stack_frames:
        raise FstkError("run intake first: stack.frames is not measured")
    master_gib = stack_frames * MASTER_BYTES_PER_STACK_FRAME / 2**30
    from fstk.media.rates import project_rates

    out_frames = manifest.get("video.frames") or int(stack_frames * project_rates(manifest).per_master)
    encode_gib = out_frames * ENCODE_BYTES_PER_OUTPUT_FRAME / 2**30
    steps: list[dict[str, Any]] = []

    def add(sid: str, stage: str, after: list[str], **params) -> None:
        steps.append({"id": sid, "stage": stage, "after": after, "params": params})

    add("stack-render", "stack-render", [], planned_gib=round(master_gib, 2),
        estimate_basis=f"{stack_frames} stack frames × {MASTER_BYTES_PER_STACK_FRAME} B (S01E20 FFV1 measured 415 KB/frame, ProRes 287 KB)")
    from fstk.stages.soundtracks import has_digital, needs_sound_step

    sound = needs_sound_step(ep, manifest)
    if sound:
        # which disc sound to deliver (CP176); with no digital sound it also sets where picture and sound start
        add("sound", "sound-tracks", ["stack-render"])
    add("cadence", "cadence-evidence", ["stack-render"] + (["sound"] if sound and not has_digital(manifest) else []))
    if dvd:
        add("dvd-probe", "dvd-probe", [])
        add("dvd-alignment", "dvd-alignment", ["stack-render", "dvd-probe"])
        add("video-trim", "video-trim", ["cadence", "dvd-alignment"])
        add("ld-audio", "dvd-ld-audio", ["video-trim"])
        add("retime", "dvd-retime", ["ld-audio"])
        audio_done = ["retime"]
        trim_done = ["video-trim"]
    else:
        from fstk.stages.picture import needs_picture_step
        from fstk.stages.programme_start import offers_choice

        before_trim = ["cadence"]
        if needs_picture_step(ep, manifest):
            # not Star Trek: film, every field a frame, or interlaced (ADR 0016; asked only when unclear)
            add("picture", "picture", ["cadence"])
            before_trim = ["picture"]
        from fstk.stages.programme_end import needs_end_choice

        if needs_end_choice(ep, manifest):
            # a film on several sides: where this side ends before the next (ADR 0017)
            add("programme-end", "programme-end", ["stack-render"])
            before_trim = [*before_trim, "programme-end"]
        if offers_choice(ep, manifest):
            # no DVD: the person picks the start from thumbnails of the first two minutes (owner 2026-12-10); Star
            # Trek only when the opening pack and the fade-up rule find no start (DS9 S04E15)
            add("programme-start", "programme-start", ["stack-render"])
            add("video-trim", "video-trim", [*before_trim, "programme-start"])
        else:
            add("video-trim", "video-trim", before_trim)
        add("ld-audio", "dvd-free-audio", ["video-trim"] + (["sound"] if sound else []))
        audio_done = ["ld-audio"]
        from fstk.stages.ac3sound import needs_ac3

        if needs_ac3(ep, manifest):
            # NTSC raw RF with Dolby Digital: the AC-3 placed like the LD sound, as the 5.1 track (ADR 0019)
            add("ac3", "ac3-sound", ["ld-audio"])
            audio_done = ["ac3"]
        trim_done = ["video-trim"]
    from fstk.stages.splits import needs_splits

    splits = needs_splits(ep, manifest)
    if splits:
        # several episodes on one side: where each starts, before the encode puts a key frame there (ADR 0018)
        add("episode-splits", "episode-splits", trim_done)
    from fstk.stages.chapters import needs_disc_chapters

    disc_chapters = needs_disc_chapters(ep, manifest)
    if disc_chapters:
        # not Star Trek: the disc's own chapter numbers for the file's chapters (ADR 0016 phase 2)
        add("disc-chapters", "disc-chapters", trim_done)
    add("stretch-preview", "stretch-preview", trim_done)
    add("frame-fixes", "frame-fixes", trim_done)
    add("video-quality", "video-quality", ["frame-fixes"])
    add("encode", "encode-final", ["video-quality", *(["episode-splits"] if splits else [])], planned_gib=round(encode_gib, 2),
        estimate_basis=f"{out_frames} output frames × {ENCODE_BYTES_PER_OUTPUT_FRAME} B (v38 deliveries ≈ 72 KB/frame)")
    add("audio-quality", "audio-quality", [*audio_done])
    add("remux", "remux", ["encode", "audio-quality", *(["disc-chapters"] if disc_chapters else [])])
    add("qc", "qc-report", ["remux"])
    add("episode-report", "episode-report", ["qc", "stretch-preview"])
    link = (manifest.doc.get("sources") or {}).get("pair")
    if isinstance(link, dict) and int(link.get("part") or 0) == 2 and len(link.get("parts") or []) == 2:
        # a two-part story: Part II's delivery ends by joining the two approved parts into one file (ADR 0008
        # option C, owner 2026-12-08)
        add("pair-join", "pair-join", ["episode-report"])
    if splits:
        add("episode-split", "episode-split", ["episode-report"])
    from fstk.workspace.sides import joins_the_sides

    if joins_the_sides(manifest):
        # the last side of a film on several sides: the approved sides joined into one file (ADR 0017)
        add("side-join", "side-join", ["episode-report"])
    plan = {"schema": PLAN_SCHEMA, "episode": ep.canonical,
            "job": job or f"delivery-{ep.slug}-{utc_stamp()[:15].lower()}", "steps": steps}
    validate_plan(plan)
    return plan
