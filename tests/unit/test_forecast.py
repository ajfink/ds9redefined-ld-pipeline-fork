from __future__ import annotations

from collections import namedtuple
from pathlib import Path

from fstk.workspace.forecast import Need, download_need, forecast
from fstk.workspace.space import GIB, volume_key

Usage = namedtuple("Usage", "total used free")


def test_the_first_item_that_does_not_fit_is_named(tmp_path):
    usage = lambda p: Usage(0, 0, 1000 * GIB)          # noqa: E731
    needs = [Need("S02E11 intake", tmp_path, 400), Need("S02E12 intake", tmp_path, 400),
             Need("S02E13 intake", tmp_path, 400)]
    fc = forecast(needs, ["S02E14 delivery"], reserve_gib=80, disk_usage=usage)
    [d] = fc.drives
    assert d.first_short == "S02E13 intake" and d.need_gib == 1200
    assert "runs out at S02E13 intake" in fc.line() and "S02E14 delivery" in fc.line()


def test_running_work_reservations_count(tmp_path):
    usage = lambda p: Usage(0, 0, 500 * GIB)          # noqa: E731
    rows = [{"volume": volume_key(tmp_path), "bytes": 300 * GIB}]
    fc = forecast([Need("S01E01 intake", tmp_path, 150)], [], reserve_gib=80, reservations=rows, disk_usage=usage)
    assert fc.drives[0].first_short == "S01E01 intake"
    fc = forecast([Need("S01E01 intake", tmp_path, 100)], [], reserve_gib=80, reservations=rows, disk_usage=usage)
    assert not fc.short and "fits" in fc.line()


def test_download_need_counts_bytes_already_on_disk(tmp_path):
    (tmp_path / "a-L1.tbc").write_bytes(b"x" * 1024)
    (tmp_path / "download-status.json").write_bytes(b"y" * 4096)       # not a capture: not counted
    assert abs(download_need(GIB, tmp_path) - (GIB - 1024) / GIB) < 1e-9
    assert download_need(GIB, Path(tmp_path / "missing")) == 1.0

