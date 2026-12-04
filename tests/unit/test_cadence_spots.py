from fstk.media import cadence_visual as cv


def iv(a, b, *reasons):
    return {"start_frame": a, "end_frame_inclusive": b, "frame_count": b - a + 1, "reasons": list(reasons)}


def whole_episode(count=60000):
    """Every window flagged, so the merged interval is the whole episode and clean_samples is empty."""
    windows = [{"start_frame": s, "end_frame_exclusive": min(count, s + 899), "combed_count": 5 + (s // 899) % 3,
                "mic_mean": 20.0 + (s // 899) % 5} for s in range(0, count, 899)]
    return {
        "review_intervals": [iv(0, count - 1, "period-5 deviations", "combed frames")],
        "insert_regions": [iv(s, s + 150, "interlaced-insert-density") for s in range(1000, count - 1000, 6000)],
        "combed_spans": [iv(s, s + 2, "combed frames") for s in range(500, count, 700)],
        "unmatched_spans": [], "clean_samples": [], "windows_30s": windows,
    }


def test_a_whole_episode_interval_still_shows_many_places_and_clean_comparisons():
    a = whole_episode()
    spots = cv.choose_spots(a, [10] * 60000)
    flagged = [s for s in spots if s.tone != "good"]
    good = [s for s in spots if s.tone == "good"]
    assert len(flagged) == cv.MAX_SPOTS - 2 and len(good) == 2
    assert flagged[-1].frame - flagged[0].frame >= 30000          # spread over the programme
    assert all("insert" in s.label for s in flagged)             # worst kind first, not three-frame blips
    assert all("calmest" in s.label for s in good)


def test_unmatched_runs_come_first_and_are_marked_bad():
    a = whole_episode()
    a["unmatched_spans"] = [iv(30000, 30010, "unmatched frames")]
    spots = cv.choose_spots(a, [10] * 60000)
    assert any(s.tone == "bad" and 30000 <= s.frame <= 30010 for s in spots)


def test_short_intervals_are_kept_as_they_were():
    a = {"review_intervals": [iv(100, 200, "period-5 deviations")], "clean_samples": [iv(500, 500, "clean")]}
    mics = [0] * 1000
    mics[150] = 90
    spots = cv.choose_spots(a, mics)
    assert [(s.frame, s.tone) for s in spots] == [(150, "warn"), (500, "good")]


def test_spots_stay_distinct_and_inside_the_episode():
    a = whole_episode(2000)
    spots = cv.choose_spots(a, [10] * 2000)
    frames = [s.frame for s in spots]
    assert len(frames) == len(set(frames)) and all(0 <= f <= 1998 for f in frames)
