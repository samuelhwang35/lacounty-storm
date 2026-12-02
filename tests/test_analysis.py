import json
import math
from pathlib import Path

import pandas as pd
import pytest

from larain import analysis as A
from larain import dpw, geo, noaa

FIX = Path(__file__).parent / "fixtures"
NOW = pd.Timestamp("2026-12-01T00:00:00Z")


def row(t, inc, acc=None, raw=None):
    return {"Report_Time": t, "Rating1_Val": str(inc), "Rating2_Val": None if acc is None else str(acc),
            "Raw_Val": None if raw is None else str(raw), "DisplayName": "Test"}


def hourly(day, h0, h1, acc):
    """Heartbeat rows at :00:30 for hours h0..h1 (24h clock) on 'MM/DD/YYYY'."""
    out = []
    for h in range(h0, h1 + 1):
        hh = h % 12 or 12
        ap = "AM" if h < 12 else "PM"
        out.append(row(f"{day} {hh}:00:30 {ap}", 0, acc))
    return out


# --------------------------------------------------------------------- bucket
def test_bucket_1mm_corrects_rounded_increments():
    rows = hourly("11/19/2026", 0, 6, 0.0)
    rows += [row(f"11/19/2026 3:{m:02d}:00 AM", 0.04, None) for m in range(5, 50, 5)]   # 9 tips
    rows.append(row("11/19/2026 7:00:30 AM", 0, 0.35))   # 9 * 0.03937 = 0.354
    gs = dpw.condition("x", rows)
    assert gs.bucket_in == pytest.approx(0.03937)
    assert gs.df["depth"].sum() == pytest.approx(9 * 0.03937)


def test_bucket_from_tip_counter_and_no_double_count():
    # 1-mm gauge: each 0.04 row is ONE counted tip; same rows repeated with a different (window-relative) acc
    base = [("11/19/2026 3:05:00 AM", "0.04", "0.04", "26"), ("11/19/2026 3:10:00 AM", "0.04", "0.08", "27"),
            ("11/19/2026 3:15:00 AM", "0.04", "0.12", "28"), ("11/19/2026 3:20:00 AM", "0.08", "0.20", "30")]
    rows_ = [{"Report_Time": "11/19/2026 3:00:30 AM", "Rating1_Val": "0", "Rating2_Val": "0", "Raw_Val": "25"}]
    rows_ += [{"Report_Time": t, "Rating1_Val": i, "Rating2_Val": a, "Raw_Val": r} for t, i, a, r in base]
    rows_ += [{"Report_Time": t, "Rating1_Val": i, "Rating2_Val": str(float(a) + 3), "Raw_Val": r} for t, i, a, r in base]
    gs = dpw.condition("x", rows_)
    assert gs.bucket_in == pytest.approx(0.03937)
    assert gs.df["tips"].sum() == 5
    assert gs.df["depth"].sum() == pytest.approx(5 * 0.03937)


def test_bucket_001():
    rows = hourly("11/19/2026", 0, 3, 0.0) + [row("11/19/2026 1:10:00 AM", 0.01), row("11/19/2026 1:20:00 AM", 0.01),
                                              row("11/19/2026 4:00:30 AM", 0, 0.02)]
    gs = dpw.condition("x", rows)
    assert gs.bucket_in == 0.01


# --------------------------------------------------------------------- lumps and windows
def lump_series():
    # tips every 5 min 1:00-1:30 AM, then telemetry silent 1:30-3:00, then 0.20 in arrives at 3:00
    rows = hourly("11/20/2026", 0, 1, 0.0)
    rows += [row(f"11/20/2026 1:{m:02d}:00 AM", 0.01) for m in range(5, 31, 5)]      # 0.06
    rows.append(row("11/20/2026 3:00:00 AM", 0.20))                                     # lump over 90 min
    rows += hourly("11/20/2026", 4, 23, 0.26)
    return dpw.condition("x", rows)


def test_lump_detected_and_ranged():
    gs = lump_series()
    assert len(gs.lumps) == 1
    s, e, depth, tips = gs.lumps[0]
    assert tips == 20 and depth == pytest.approx(0.20)
    assert (e - s) == pd.Timedelta(minutes=90)
    pf = {"depth_in": {k: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10] for k in ["60-min", "6-hr", "12-hr", "24-hr", "2-day"]}}
    r = A.analyze_gauge(gs, A.parse_local("2026-11-20T00:30"), A.parse_local("2026-11-20T03:30"), pf, NOW)
    d1 = next(d for d in r["durations"] if d["duration"] == "60-min")
    # spread: 0.20 over 90 min -> ~0.133 in any hour; never the whole 0.20 lump inside one hour
    assert d1["depth_in"] < 0.15
    assert d1["touches_lump"] and d1["has_range"]
    d6 = next(d for d in r["durations"] if d["duration"] == "6-hr")
    assert d6["depth_in"] == pytest.approx(0.26, abs=0.005)
    assert d6["depth_in_excl"] == pytest.approx(0.06, abs=0.005)
    assert d6["has_range"] and d6["display"] == "6-hr"
    assert any("lump" in f["msg"] for f in r["flags"])


def test_only_this_storms_rain_counts():
    # storm A 1:00-1:30 AM (0.06 in); storm B 10:00-10:30 AM (0.10 in). A 48-hr or 24-hr window around
    # storm B must not include storm A's rain.
    rows = hourly("11/24/2026", 0, 12, 0.0)
    rows += [row(f"11/24/2026 1:{m:02d}:00 AM", 0.01) for m in range(5, 31, 5)]
    rows += [row(f"11/24/2026 10:{m:02d}:00 AM", 0.01) for m in range(3, 31, 3)]
    gs = dpw.condition("x", rows)
    r = A.analyze_gauge(gs, A.parse_local("2026-11-24T10:00"), A.parse_local("2026-11-24T10:31"), None, NOW)
    by = {d["duration"]: d for d in r["durations"]}
    assert r["event_total_in"] == pytest.approx(0.10)
    assert by["24-hr"]["depth_in"] == pytest.approx(0.10)
    assert by["2-day"]["depth_in"] == pytest.approx(0.10) and by["2-day"]["display"] == "48-hr"


def test_sliding_window_beats_clock_hour():
    # 0.30 in falls 1:40-2:20 AM; any clock hour holds at most 0.15-0.20, sliding 60-min holds all
    rows = hourly("11/21/2026", 0, 4, 0.0)
    rows += [row(f"11/21/2026 1:{m:02d}:00 AM", 0.01) for m in range(40, 60)]           # 20 tips
    rows += [row(f"11/21/2026 2:{m:02d}:00 AM", 0.01) for m in range(1, 11)]            # 10 tips
    gs = dpw.condition("x", rows)
    r = A.analyze_gauge(gs, A.parse_local("2026-11-21T01:00"), A.parse_local("2026-11-21T03:00"), None, NOW)
    d60 = next(d for d in r["durations"] if d["duration"] == "60-min")
    assert d60["depth_in"] == pytest.approx(0.30)


# --------------------------------------------------------------------- DST (real data)
def test_real_ballona_dst_lump():
    d = json.loads((FIX / "ballona_2026-11-01.json").read_text())
    gs = dpw.condition("2530900", d["rows"])
    assert gs.bucket_in == 0.01
    assert gs.df["t"].is_monotonic_increasing
    big = [l for l in gs.lumps if l[3] == 20]
    assert big, "the 0.20-in DST catch-up row must be flagged as a lump"
    evs = A.split_events(gs, 6)
    ev = max(evs, key=lambda e: e["depth"])
    r = A.analyze_gauge(gs, ev["start"], ev["end"], None, NOW)
    d1 = next(x for x in r["durations"] if x["duration"] == "60-min")
    assert d1["touches_lump"] and d1["has_range"], "the DST catch-up lump must be reported as a range"
    assert d1["depth_in_excl"] < d1["depth_in"]
    assert any("daylight-saving" in f["msg"] for f in r["flags"])


def test_dst_ambiguous_and_nonexistent_times_parse():
    rows = [row("11/1/2026 12:30:00 AM", 0), row("11/1/2026 1:30:00 AM", 0.01), row("11/1/2026 2:30:00 AM", 0, 0.01)]
    gs = dpw.condition("x", rows)
    assert gs.df["ambiguous"].sum() == 1
    rows = [row("3/14/2027 1:30:00 AM", 0), row("3/14/2027 2:30:00 AM", 0.01), row("3/14/2027 3:30:00 AM", 0, 0.01)]
    gs = dpw.condition("x", rows)
    assert gs.df["nonexistent"].sum() == 1
    assert gs.df["t"].is_monotonic_increasing


# --------------------------------------------------------------------- events
def test_events_split_on_confirmed_dry_gap():
    rows = hourly("11/22/2026", 0, 23, 0.0)
    rows += [row("11/22/2026 1:10:00 AM", 0.01), row("11/22/2026 1:20:00 AM", 0.01), row("11/22/2026 1:30:00 AM", 0.01),
             row("11/22/2026 9:10:00 AM", 0.01), row("11/22/2026 9:20:00 AM", 0.01), row("11/22/2026 9:30:00 AM", 0.01)]
    evs = A.split_events(dpw.condition("x", rows), 6, 0.02)
    assert len(evs) == 2


def test_events_merge_across_telemetry_gap():
    # same rain, but heartbeats missing 2:00-8:00 -> dry time cannot be confirmed -> one event
    rows = hourly("11/22/2026", 0, 1, 0.0) + hourly("11/22/2026", 9, 23, 0.06)
    rows += [row("11/22/2026 1:10:00 AM", 0.01), row("11/22/2026 1:20:00 AM", 0.01), row("11/22/2026 1:30:00 AM", 0.01),
             row("11/22/2026 9:10:00 AM", 0.01), row("11/22/2026 9:20:00 AM", 0.01), row("11/22/2026 9:30:00 AM", 0.01)]
    evs = A.split_events(dpw.condition("x", rows), 6, 0.02)
    assert len(evs) == 1 and evs[0]["merged_gap"]


def test_ongoing_flag():
    rows = hourly("11/23/2026", 0, 5, 0.0) + [row("11/23/2026 5:10:00 AM", 0.01), row("11/23/2026 5:20:00 AM", 0.01),
                                              row("11/23/2026 5:30:00 AM", 0.01)]
    evs = A.split_events(dpw.condition("x", rows), 6, 0.02)
    assert evs[-1]["ongoing"]


# --------------------------------------------------------------------- recurrence
ROW = [0.59, 0.786, 1.05, 1.27, 1.57, 1.81, 2.06, 2.32, 2.68, 2.97]


def test_recurrence_interpolation():
    assert A.recurrence(0.3, ROW)["label"] == "< 1-yr"
    assert A.recurrence(0.3, ROW)["pct_1yr"] == pytest.approx(51)
    r = A.recurrence(1.27, ROW)
    assert r["lo"] == 10 and r["value"] == pytest.approx(10)
    r = A.recurrence(1.40, ROW)
    assert r["lo"] == 10 and r["hi"] == 25 and 10 < r["value"] < 25
    assert r["label"].startswith("≈ ") and "–" not in r["label"]
    assert r["aep_pct"] == pytest.approx(100 * (1 - math.exp(-1 / r["value"])), abs=0.01)
    assert A.recurrence(3.5, ROW)["label"] == "> 1000-yr"


def test_ri_rank_orders_below_one_year():
    assert A.ri_rank(A.recurrence(0.5, ROW)) < A.ri_rank(A.recurrence(0.6, ROW)) < A.ri_rank(A.recurrence(0.9, ROW))


# --------------------------------------------------------------------- parsers
NOAA_TXT = """Point precipitation frequency estimates (inches)
NOAA Atlas 14 Volume 6 Version 2
Data type: Precipitation depth
Time series type: Partial duration
Project area: Southwest
PRECIPITATION FREQUENCY ESTIMATES
by duration for ARI (years):, 1,2,5,10,25,50,100,200,500,1000
5-min:, 0.1,0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9,1.0
15-min:, 0.2,0.3,0.4,0.5,0.6,0.7,0.8,0.9,1.0,1.1
60-min:, 0.590,0.786,1.05,1.27,1.57,1.81,2.06,2.32,2.68,2.97
"""


def test_noaa_parse_and_error():
    p = noaa.parse_pfds(NOAA_TXT)
    assert p["depth_in"]["60-min"][3] == 1.27
    assert "Atlas 14 Volume 6" in p["version"]
    with pytest.raises(noaa.NoaaError, match="not within a project area"):
        noaa.parse_pfds("result = 'none'; ErrorMsg = 'Error 3.0: Selected location is not within a project area';")


def test_gauge_list_parse():
    html = '''var markerDisplayText = ["Agoura "];
      if (num == 100) hrNum += ["3.32"]
      var viewDurationURL = goToUrl = "Home/ViewDuration?id=" + "2531600" + "&duration=" + num;
      var Marker = setRainFallMarker1(map, [34.135556], [-118.751944], markerDisplayText, viewDurationURL, ["Agoura Fire Station 65 Precip"]);'''
    g = dpw.parse_gauge_list(html)
    assert g == [{"totals": {"season": 3.32}, "id": "2531600", "name": "Agoura Fire Station 65 Precip",
                  "short": "Agoura", "lat": 34.135556, "lon": -118.751944, "season_total_in": 3.32}]


def test_extract_data_json():
    html = 'x {"Data":[{"Report_Time":"11/30/2026 1:00:43 PM","Rating1_Val":"0","Name":"a [b]"}],"Total":1}'
    assert dpw.extract_data_json(html)[0]["Name"] == "a [b]"


@pytest.mark.parametrize("text,lat,lon,warn", [
    ("34.0522, -118.2437", 34.0522, -118.2437, False),
    ("-118.2437, 34.0522", 34.0522, -118.2437, True),
    ("34.0522 118.2437", 34.0522, -118.2437, True),
    ("34°03'08\"N 118°14'37\"W", 34.0522, -118.2436, False),
])
def test_parse_coords(text, lat, lon, warn):
    a, b, w = geo.parse_coords(text)
    assert a == pytest.approx(lat, abs=1e-3) and b == pytest.approx(lon, abs=1e-3)
    assert bool(w) == warn
