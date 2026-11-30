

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
