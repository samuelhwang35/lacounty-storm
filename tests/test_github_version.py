import pandas as pd
import pytest

from larain import archive, static_build, sweep


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(archive, "DATA", tmp_path)
    monkeypatch.setattr(archive, "RECORDS", tmp_path / "records")
    monkeypatch.setattr(archive, "NOAA", tmp_path / "noaa")
    return tmp_path


def rows(*items):
    return [{"Report_Time": t, "Raw_Val": None, "Rating1_Val": str(i), "Rating2_Val": str(a)} for t, i, a in items]


def test_archive_dedups_across_windows_and_months(repo):
    season = rows(("10/31/2026 11:50:00 PM", 0.01, 3.30), ("11/1/2026 12:10:00 AM", 0.01, 3.31))
    day = rows(("10/31/2026 11:50:00 PM", 0.01, 0.38), ("11/1/2026 12:10:00 AM", 0.01, 0.39), ("11/1/2026 12:20:00 AM", 0.01, 0.40))
    assert archive.append_rows("g", season) == 2
    assert archive.append_rows("g", day) == 1                     # only the genuinely new tip
    files = sorted(p.name for p in (repo / "records" / "g").glob("*.csv"))
    assert files == ["2026-11.csv"]                                # 11:50 PM PDT Oct 31 = Nov 1 UTC
    got = archive.load_rows("g")
    assert [r["Report_Time"] for r in got] == ["10/31/2026 11:50:00 PM", "11/1/2026 12:10:00 AM", "11/1/2026 12:20:00 AM"]


def test_merge_storms_joins_within_dry_gap():
    T = lambda s: pd.Timestamp(s, tz="UTC")
    ev = {"a": [{"start": T("2026-11-19 10:00"), "end": T("2026-11-19 14:00")}],
          "b": [{"start": T("2026-11-19 18:00"), "end": T("2026-11-19 20:00")},        # 4 h after a ends -> same storm
                {"start": T("2026-11-22 05:00"), "end": T("2026-11-22 06:00")}]}       # days later -> new storm
    storms = static_build.merge_storms(ev)
    assert len(storms) == 2
    assert storms[0]["end"] == T("2026-11-19 20:00")
    assert storms[0]["id"] == "20261119-0200"                     # id uses Pacific local start time


def test_sweep_plan_targeted_and_fallback(repo):
    now = pd.Timestamp("2026-12-01T18:00:00Z")
    gauges = [{"id": "dry"}, {"id": "wet"}, {"id": "new"}]
    archive.append_rows("dry", rows(("12/1/2026 9:00:00 AM", 0, 0)))
    archive.append_rows("wet", rows(("12/1/2026 9:00:00 AM", 0, 0)))
    recent = (now - pd.Timedelta(minutes=40)).isoformat()
    st = {"gauges": {"dry": {"last_pull_utc": recent}, "wet": {"last_pull_utc": recent}}}
    main = [{"id": "dry", "totals": {"h24": 0.0}}, {"id": "wet", "totals": {"h24": 0.3}}, {"id": "new", "totals": {"h24": 0.0}}]
    mode, todo = sweep.plan(gauges, st, main, now)
    assert mode == "targeted" and {g for g, _ in todo} == {"wet", "new"}
    assert dict(todo)["new"] is None                              # never pulled -> season backfill
    # main page incomplete: sweep only when the cadence has elapsed
    st["last_sweep_utc"] = (now - pd.Timedelta(minutes=60)).isoformat()
    assert sweep.plan(gauges, st, None, now)[0] == "waiting"      # dry weather: every ~3 h
    st["last_rain_utc"] = (now - pd.Timedelta(hours=1)).isoformat()
    assert sweep.plan(gauges, st, None, now)[0] == "sweep"        # raining: every ~25 min
