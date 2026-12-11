from fractions import Fraction

import numpy as np


def test_a_muxer_rounded_sample_aspect_ratio_is_not_a_failure():
    """Mac S02E06 2026-11-30: SAR 1563:1847 was delivered as 8591:10152 (same ratio to 4e-5); DAR stayed exact."""
    from fstk.quality.geometry import check_colour_tags

    tags = {"color_primaries": "smpte170m", "color_transfer": "smpte170m", "color_space": "smpte170m",
            "color_range": "tv", "sample_aspect_ratio": "8591:10152", "display_aspect_ratio": "71:54"}
    rows = {r["check"]: r["status"] for r in check_colour_tags(tags, expect_dar="71:54", expect_sar="1563:1847")}
    assert rows["sample_aspect_ratio"] == "PASS" and rows["display_aspect_ratio"] == "PASS"
    wrong = dict(tags, sample_aspect_ratio="1:1")
    rows = {r["check"]: r["status"] for r in check_colour_tags(wrong, expect_dar="71:54", expect_sar="1563:1847")}
    assert rows["sample_aspect_ratio"] == "FAIL"
    assert {r["check"]: r["status"] for r in check_colour_tags(dict(tags, display_aspect_ratio="4:3"),
            expect_dar="71:54", expect_sar="1563:1847")}["display_aspect_ratio"] == "FAIL"


def _ld_frames(n=40, h=160, w=240, seed=3):
    """LD-like frames: black row 0, a caption row 1 (dashes that change every frame), the half-line row 2 (left half
    blanked), picture below; at each side one black column and two fading ones (S02E08's measured shape)."""
    import cv2

    rng = np.random.default_rng(seed)
    frames = []
    for _ in range(n):
        pic = cv2.GaussianBlur(rng.normal(0, 1, (h, w)).astype(np.float32), (0, 0), 3)
        pic = 110 + 60 * pic / (pic.std() or 1) + rng.uniform(-40, 40)
        y = np.clip(pic, 20, 235)
        y[0] = 2
        y[1] = np.where(rng.random(w) < 0.4, 120.0, 25.0)
        y[2, : w // 2] = 60.0
        for col, k in ((0, 0.0), (1, 0.3), (2, 0.8)):
            y[:, col] = 2 + (y[:, col] - 2) * k
            y[:, w - 1 - col] = 2 + (y[:, w - 1 - col] - 2) * k
        frames.append(y.astype(np.uint8))
    return frames


def test_the_caption_row_and_the_half_line_are_cut_and_the_picture_kept():
    from fstk.quality.geometry import edge_band, ld_crop

    ys = _ld_frames()
    top, rows = edge_band(ys, side="top")
    assert top == 3 and [r["kind"] for r in rows][1:] == ["data", "half-line"]
    assert edge_band(ys, side="bottom")[0] == 0                       # the bottom rows are picture
    crop, detail = ld_crop(ys)
    assert (crop.left, crop.top, crop.right, crop.bottom) == (4, 4, 4, 0)   # 3 → even, towards the band/bar
    assert detail["sides"]["left_profile"][:3][0] < 0.1 and detail["sides"]["left_profile"][3] > 0.85


def test_a_dark_episode_never_takes_picture_for_a_bar():
    from fstk.quality.geometry import side_edges

    ys = [(y * 0.1).astype(np.uint8) for y in _ld_frames(12)]       # nothing bright beside the edges
    out = side_edges(ys, rows=slice(4, 156))
    assert out["left"] is None and out["right"] is None and "too few frames" in out["left_basis"]


def test_registration_finds_where_the_dvd_sits_on_the_ld_and_sets_the_pixel_shape():
    import cv2

    from fstk.quality.geometry import Crop, combine_registrations, dvd_cross_check, lock_geometry, register

    regs = []
    for y in _ld_frames(4, h=200, w=320):
        # the DVD: the LD resampled at 1/1.0606 horizontally, starting 4.5 rows down and 6 columns in
        m = np.array([[1.0606, 0, 6.0], [0, 1.0, 4.5]], np.float32)
        dvd = cv2.warpAffine(y.astype(np.float32), m, (296, 190), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
        regs.append(register(y, dvd))
    reg = combine_registrations(regs)
    assert reg is not None and abs(reg["sx"] - 1.0606) < 0.003 and abs(reg["y0"] - 4.5) < 0.3
    assert abs(reg["x0"] - 6.0) < 0.5 and reg["cc"] > 0.99
    lock = lock_geometry(master_w=320, master_h=200, master_sar=Fraction(1, 1), ld_crop=Crop(4, 4, 4, 0),
                         dvd_dar=Fraction(4, 3), registration=reg, dvd_sar=Fraction(8, 9))
    sar = Fraction(*[int(x) for x in lock["sar"].split(":")])
    assert lock["source"].startswith("dvd registration") and abs(float(sar) - (8 / 9) / 1.0606) < 0.004
    checks = {c["side"]: c for c in dvd_cross_check(Crop(4, 4, 4, 0), 320, 200, reg, Crop(0, 0, 0, 0), 296, 190)}
    assert checks["top"]["status"] == "PASS" and checks["left"]["status"] == "PASS"
    cut = {c["side"]: c for c in dvd_cross_check(Crop(20, 4, 4, 0), 320, 200, reg, Crop(0, 0, 0, 0), 296, 190)}
    assert cut["left"]["status"] == "FLAG" and "trims picture the DVD shows" in cut["left"]["note"]


def test_a_measured_dar_signalled_with_small_terms_passes():
    """Mac 2026-12-10, S03E03: a DAR measured from the DVD (189857:145760) goes out through ffmpeg's -aspect, whose
    terms are at most 255, as 155:119 (8 ppm apart). That is the same picture, not a FAIL; 4:3 still fails."""
    from fstk.quality.geometry import check_colour_tags

    tags = {"color_primaries": "smpte170m", "color_transfer": "smpte170m", "color_space": "smpte170m",
            "color_range": "tv", "sample_aspect_ratio": "37200:44387", "display_aspect_ratio": "155:119"}
    rows = {r["check"]: r["status"] for r in check_colour_tags(tags, expect_dar="189857:145760", expect_sar="1527:1822")}
    assert rows["display_aspect_ratio"] == "PASS" and rows["sample_aspect_ratio"] == "PASS"
    rows = {r["check"]: r["status"] for r in check_colour_tags(dict(tags, display_aspect_ratio="4:3"),
                                                               expect_dar="189857:145760")}
    assert rows["display_aspect_ratio"] == "FAIL"
