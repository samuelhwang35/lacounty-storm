"""Stream gauges (v2): parsing, source pairing, archive merge, storm peaks and data-quality flags.
Several tests reproduce findings from the adversarial QA review (2026-12-02)."""
import pandas as pd
import pytest

from larain import streams as S


@pytest.fixture
def tmp_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "STREAMS", tmp_path / "streams")
    return tmp_path / "streams"


def ts(s):
    return pd.Timestamp(s, tz="UTC")


def _write(src, sid, rows):
    S.append(src, sid, [(ts(t), stg, flw) for t, stg, flw in rows])


def _frame(stage, start="2026-12-01T00:00:00", step="15min", flow=None):
    idx = pd.date_range(ts(start), periods=len(stage), freq=step)
    return pd.DataFrame({"stage_ft": stage, "flow_cfs": flow if flow is not None else [float("nan")] * len(stage)}, index=idx)


# ------------------------------------------------------------------ parsing, pairing, archive
def test_parse_dpw_flow_list_dedupes_and_decodes():
    block = ('markerDisplayText +=  "{n}"+" ("+Math.round(hrNum)+")";\n'
             '            var viewDurationURL = goToUrl = "ViewDurationFlow?id=" + "{i}" + "&duration=100";\n'
             '            var Marker = setRainFallMarker1(map, [{la}], [{lo}], markerDisplayText, viewDurationURL, siteName, [1.00]);')
    html = "\n".join([block.format(n="LAR @ Firestone", i="3344", la="33.9494", lo="-118.1731"),
                      block.format(n="Devil\\u0027s Gate Dam", i="2510307", la="34.18", lo="-118.17"),
                      block.format(n="LAR @ Firestone", i="3344", la="33.9494", lo="-118.1731")])
    out = S.parse_dpw_flow_list(html)
    assert [o["id"] for o in out] == ["3344", "2510307"]
    assert out[1]["name"] == "Devil's Gate Dam"
    assert out[0]["lat"] == pytest.approx(33.9494)


def test_merge_pairs_same_site_only():
    nwps = [{"lid": "LOFC1", "name": "Los Angeles River at Firestone", "lat": 33.949444, "lon": -118.173056, "usgs": None,
             "agency": "USACE", "flood": {"action": 11.0}, "upstream": None, "downstream": None},
            {"lid": "ECCC1", "name": "Elizabeth Canyon Creek", "lat": 34.6, "lon": -118.5, "usgs": None,
             "agency": "LACDPW", "flood": {}, "upstream": None, "downstream": None}]
    dpw_st = [{"id": "3344", "name": "LAR @ Firestone", "lat": 33.9494, "lon": -118.1731},
              {"id": "2516707", "name": "SGR @ Florence", "lat": 33.93, "lon": -118.10}]   # ~4 mi away: not the same site
    gs = {g["id"]: g for g in S.merge_sources(nwps, dpw_st)}
    assert gs["LOFC1"]["dpw"] == "3344" and gs["LOFC1"]["flood"] == {"action": 11.0}
    assert gs["ECCC1"]["dpw"] is None
    assert gs["DPW2516707"]["nwps"] is None and gs["DPW2516707"]["flood"] == {}
    assert len(gs) == 3


def test_crosswalk_pairs_same_sensor_listed_miles_apart(tmp_streams, monkeypatch):
    now = ts("2026-12-01T12:00:00")
    monkeypatch.setattr(S, "_now", lambda: now)
    t = [now - pd.Timedelta(minutes=15 * i) for i in range(40)]
    S.append("nwps", "BQUC1", [(x, 5 + 0.01 * i, None) for i, x in enumerate(t)])
    S.append("dpw", "2540907", [(x, 5 + 0.01 * i, 100.0 + i) for i, x in enumerate(t)])
    gs = [{"id": "BQUC1", "name": "Bouquet Canyon Creek", "lat": 34.45, "lon": -118.50, "nwps": "BQUC1", "dpw": None, "flood": {"action": 9.25}},
          {"id": "DPW2540907", "name": "Bouquet Cyn", "lat": 34.49, "lon": -118.45, "nwps": None, "dpw": "2540907", "flood": {}}]
    out = S.crosswalk(gs)
    assert len(out) == 1 and out[0]["id"] == "BQUC1" and out[0]["dpw"] == "2540907" and out[0]["flood"] == {"action": 9.25}


def test_archive_merge_replaces_revised_values(tmp_streams):
    t1, t2 = ts("2026-12-01T10:00:00"), ts("2026-12-01T10:15:00")
    assert S.append("nwps", "LOFC1", [(t1, 5.0, None), (t2, 5.5, None)]) == 2
    assert S.append("nwps", "LOFC1", [(t1, 5.0, None), (t2, 5.6, 1200.0)]) == 1      # only the revised row counts
    df = S.load("nwps", "LOFC1", t1, t2)
    assert list(df["stage_ft"]) == [5.0, 5.6] and df["flow_cfs"].iloc[1] == 1200.0
    assert S.append("nwps", "LOFC1", [(ts("2025-01-01"), 1.0, None)]) == 0           # before the archive start
    assert S.last_time("nwps", "LOFC1") == t2


def test_latest_reading_without_flow_keeps_archived_flow(tmp_streams):
    t = ts("2026-12-01T10:00:00")
    S.append("nwps", "LRTC1", [(t, 9.0, 18000.0)])
    assert S.append("nwps", "LRTC1", [(t, 9.0, None)]) == 0
    assert S.load("nwps", "LRTC1", t, t)["flow_cfs"].iloc[0] == 18000.0


def test_parse_nwps_series_units_and_missing():
    js = {"secondaryUnits": "kcfs", "data": [
        {"validTime": "2026-12-01T17:45:00Z", "primary": 8.77, "secondary": 9.0},
        {"validTime": "2026-12-01T18:00:00Z", "primary": -999, "secondary": -999}]}
    out = S.parse_nwps_series(js)
    assert out[0] == (ts("2026-12-01T17:45:00"), 8.77, 9000.0)
    assert out[1][1] is None and out[1][2] is None


def test_parse_dpw_flow_rows_pacific_to_utc():
    rows = [{"Report_Time": "12/2/2026 1:15:00 PM", "Scaled_Val": "2.19", "Rating1_Val_Flow": "295.50"},
            {"Report_Time": "7/4/2026 9:00:00 AM", "Scaled_Val": "1.70", "Rating1_Val_Flow": ""}]
    out = sorted(S.parse_dpw_flow_rows(rows))
    assert out[1] == (ts("2026-12-02T21:15:00"), 2.19, 295.5)     # PST = UTC-8
    assert out[0][0] == ts("2026-07-04T16:00:00") and out[0][2] is None   # PDT = UTC-7


def test_dst_fall_back_keeps_both_hours():
    # DPW lists newest first; 1:15 AM appears twice on Nov 1 2026 (PDT, then PST)
    rows = [{"Report_Time": t, "Scaled_Val": v, "Rating1_Val_Flow": f} for t, v, f in [
        ("11/1/2026 2:00:00 AM", "2.40", "700"), ("11/1/2026 1:15:00 AM", "2.50", "900"),
        ("11/1/2026 1:15:00 AM", "2.61", "1166"), ("11/1/2026 12:45:00 AM", "2.00", "160")]]
    out = S.parse_dpw_flow_rows(rows)
    times = [t for t, _, _ in out]
    assert times == sorted(times) and len(set(times)) == 4
    assert out[1][0] == ts("2026-11-01T08:15:00") and out[1][2] == 1166.0     # first 1:15 = PDT
    assert out[2][0] == ts("2026-11-01T09:15:00") and out[2][2] == 900.0      # second 1:15 = PST


def test_parsing_never_falls_back_to_raw_values_and_drops_negative_flow():
    out = S.parse_dpw_flow_rows([{"Report_Time": "12/2/2026 1:15:00 PM", "Scaled_Val": "0", "Raw_Val": "812",
                                  "Rating1_Val_Flow": "-99", "Rating1_Val": "5.5"}])
    assert out[0][1] == 0.0 and out[0][2] is None


# ------------------------------------------------------------------ peaks
def test_category():
    fl = {"action": 12.0, "minor": 13.9}
    assert S.category(9.99, fl) == "below"
    assert S.category(12.5, fl) == "action"
    assert S.category(14.0, fl) == "minor"
    assert S.category(9.0, {}) is None


def test_same_sensor_merge_fills_dpw_hole_at_the_peak(tmp_streams):
    # Tujunga Ave, Nov 19: DPW has no rows 08:15-09:00 PST; NWS (same sensor) caught 12.98 ft / 32,700 cfs
    base = [("2026-11-19T13:30:00", 1.40, 45.0), ("2026-11-19T13:45:00", 1.42, 46.0), ("2026-11-19T14:00:00", 1.45, 47.0),
            ("2026-11-19T14:15:00", 1.47, 48.0), ("2026-11-19T14:30:00", 1.50, 50.0), ("2026-11-19T14:45:00", 1.52, 52.0),
            ("2026-11-19T15:00:00", 1.55, 53.0), ("2026-11-19T15:15:00", 1.6, 55.0), ("2026-11-19T15:30:00", 1.8, 60.0),
            ("2026-11-19T15:45:00", 2.38, 88.5), ("2026-11-19T16:00:00", 3.94, 1078.2)]
    after = [("2026-11-19T17:15:00", 10.17, 20562.9), ("2026-11-19T17:30:00", 9.25, 16878.5), ("2026-11-19T17:45:00", 8.59, 14221.7),
             ("2026-11-19T18:00:00", 8.22, 12776.0), ("2026-11-19T18:15:00", 7.95, 11716.0), ("2026-11-19T18:30:00", 7.7, 11000.0)]
    _write("dpw", "3346", base + after)
    nws = [(t, s_, None) for t, s_, _ in base] + [("2026-11-19T16:15:00", 6.95, 7430.0), ("2026-11-19T16:30:00", 10.08, 20300.0),
           ("2026-11-19T16:45:00", 12.98, 32700.0), ("2026-11-19T17:00:00", 11.92, 27700.0)] + [(t, s_, None) for t, s_, _ in after]
    _write("nwps", "LRTC1", nws)
    g = {"id": "LRTC1", "name": "LA R at Tujunga", "nwps": "LRTC1", "dpw": "3346", "usgs": None, "flood": {"action": 12.0, "minor": 13.9}}
    peaks, _ = S.storm_peaks([g], ts("2026-11-19T15:00:00"), ts("2026-11-19T18:30:00"), {}, now=ts("2026-11-21T00:00:00"))
    p = peaks["LRTC1"]
    assert p["peak_flow"] == 32700 and p["flow_src"] == "DPW + NWS"
    assert p["peak_stage"] == 12.98 and p["category"] == "action"


def test_flow_hole_at_stage_peak_is_flagged(tmp_streams):
    t = [ts("2026-11-19T15:00:00") + pd.Timedelta(minutes=15 * i) for i in range(16)]
    stage = [2, 3, 4, 5, 6, 7, 8, 8.68, 8, 7, 6, 5, 4, 3.5, 3, 2.5]
    S.append("nwps", "LOFC1", [(x, s_, None) for x, s_ in zip(t, stage)])
    S.append("dpw", "3344", [(x, s_, 1000.0 * s_) for x, s_ in zip(t, stage) if not (5 <= t.index(x) <= 9)])
    g = {"id": "LOFC1", "name": "LA R at Firestone", "nwps": "LOFC1", "dpw": "3344", "usgs": None, "flood": {"action": 11.0}}
    peaks, _ = S.storm_peaks([g], t[0], t[-1], {}, now=ts("2026-11-21T00:00:00"))
    assert any("No flow reading within 30 min of the stage peak" in f["msg"] for f in peaks["LOFC1"]["flags"])


def test_different_sensors_are_not_mixed(tmp_streams):
    t = [f"2026-11-19T{h:02d}:{m:02d}:00" for h in range(10, 14) for m in (0, 15, 30, 45)]
    _write("nwps", "LAWC1", [(x, 1.5 + 0.01 * i, None) for i, x in enumerate(t)])          # NWS sensor: ~1.6 ft
    _write("dpw", "2516207", [(x, 1.6 + 0.6 * i, 500.0 * (i + 1)) for i, x in enumerate(t)])  # DPW sensor: up to 10.6 ft
    g = {"id": "LAWC1", "name": "LA R below Wardlow", "nwps": "LAWC1", "dpw": "2516207", "usgs": None, "flood": {}}
    peaks, _ = S.storm_peaks([g], ts("2026-11-19T10:00:00"), ts("2026-11-19T13:45:00"), {}, now=ts("2026-11-21T00:00:00"))
    p = peaks["LAWC1"]
    assert p["stage_src"] == "DPW" and p["flow_src"] == "DPW" and p["peak_stage"] == pytest.approx(10.6)
    assert any("disagree" in f["msg"] for f in p["flags"])


def test_constant_flow_column_is_ignored(tmp_streams):
    t = [f"2026-11-19T{h:02d}:{m:02d}:00" for h in range(10, 14) for m in (0, 15, 30, 45)]
    _write("nwps", "SFHC1", [(x, 5 + 0.1 * i, 10.0 * i) for i, x in enumerate(t)])
    _write("dpw", "2517007", [(x, 5 + 0.1 * i, 0.0) for i, x in enumerate(t)])
    g = {"id": "SFHC1", "name": "SGR below Santa Fe Dam", "nwps": "SFHC1", "dpw": "2517007", "usgs": None, "flood": {}}
    peaks, _ = S.storm_peaks([g], ts("2026-11-19T10:00:00"), ts("2026-11-19T13:45:00"), {}, now=ts("2026-11-21T00:00:00"))
    assert peaks["SFHC1"]["peak_flow"] == 150 and peaks["SFHC1"]["flow_src"] == "NWS"
    assert S.has_flow({"dpw": "2517007"}) is False and S.has_flow({"nwps": "SFHC1"}) is True


def test_usgs_official_flow_wins_at_usgs_sites(tmp_streams):
    t = [f"2026-12-01T{h:02d}:{m:02d}:00" for h in range(15, 19) for m in (0, 15, 30, 45)]
    _write("nwps", "PVCC1", [(x, 5 + 0.2 * i, 8000.0 + 50 * i) for i, x in enumerate(t)])
    _write("dpw", "3382", [(x, 5 + 0.2 * i, 8300.0 + 50 * i) for i, x in enumerate(t)])
    g = {"id": "PVCC1", "name": "LA R below Sepulveda Dam", "nwps": "PVCC1", "dpw": "3382", "usgs": "11092450", "flood": {}}
    peaks, _ = S.storm_peaks([g], ts("2026-12-01T15:00:00"), ts("2026-12-01T18:45:00"), {}, now=ts("2026-12-03T00:00:00"))
    assert peaks["PVCC1"]["peak_flow"] == 8750 and peaks["PVCC1"]["flow_src"] == "NWS"


def test_flow_far_above_every_other_gauge_is_flagged(tmp_streams):
    t = [f"2026-12-01T{h:02d}:{m:02d}:00" for h in range(10, 12) for m in (0, 15, 30, 45)]
    _write("dpw", "1", [(x, 1 + i, 1000.0 * (i + 1)) for i, x in enumerate(t)])
    _write("dpw", "2", [(x, 1 + 0.1 * i, 100.0 + i) for i, x in enumerate(t)])
    gs = [{"id": "A", "name": "A", "nwps": None, "dpw": "1", "flood": {}}, {"id": "B", "name": "B", "nwps": None, "dpw": "2", "flood": {}}]
    peaks, _ = S.storm_peaks(gs, ts("2026-12-01T10:00:00"), ts("2026-12-01T11:45:00"), {}, now=ts("2026-12-03T00:00:00"))
    assert any("3×" in f["msg"] for f in peaks["A"]["flags"])


def test_windows_never_reach_into_neighbouring_storms():
    a, b = ts("2026-10-23T23:00:00"), ts("2026-10-24T05:00:00")
    w0, w1 = S.window(a, b, prev_end=ts("2026-10-23T15:00:00"), next_start=ts("2026-10-24T20:00:00"))
    assert w0 == ts("2026-10-23T17:00:00")                  # 6 h before; the previous storm ended earlier
    assert w1 == ts("2026-10-24T20:00:00")                  # clipped at the next storm, not +24 h
    w0, _ = S.window(a, b, prev_end=ts("2026-10-23T20:00:00"))
    assert w0 == ts("2026-10-23T20:00:00")


# ------------------------------------------------------------------ quality flags
def test_qa_flags_stuck_gap_spike():
    now = ts("2026-12-01T12:00:00"); w0 = ts("2026-12-01T00:00:00")
    stuck = S.qa_flags(_frame([1.44] * 20), 3.46, now, w0, now)
    assert any("stuck" in f["msg"] for f in stuck)
    assert not any("stuck" in f["msg"] for f in S.qa_flags(_frame([1.44] * 20), 0.1, now, w0, now))
    df = pd.concat([_frame([2.0, 2.1, 2.2]), _frame([4.3, 4.4], start="2026-12-01T05:00:00")])
    assert any("gap" in f["msg"] for f in S.qa_flags(df, None, now, w0, now))
    flat = pd.concat([_frame([2.0, 2.0, 2.0]), _frame([2.0, 2.0], start="2026-12-01T05:00:00")])   # logged on change: no gap
    assert not any("gap" in f["msg"] for f in S.qa_flags(flat, None, now, w0, now))
    assert any("spike" in f["msg"] for f in S.qa_flags(_frame([2.0, 2.1, 9.5, 2.2, 2.3, 2.4]), None, now, w0, now))
    assert not any("spike" in f["msg"] for f in S.qa_flags(_frame([2.0, 3.0, 4.0, 5.0, 6.0, 7.0]), None, now, w0, now))


def test_qa_flags_stuck_flow_and_stale_flow_series():
    now = ts("2026-12-02T12:00:00"); w0 = ts("2026-12-01T00:00:00")
    df = _frame([2.0 + 0.1 * i for i in range(20)], flow=[990 + (i % 3) for i in range(20)])
    assert any("Flow barely changed" in f["msg"] for f in S.qa_flags(df, 1.0, now, w0, now))
    # flow ends early while stage keeps reporting: the flow series is flagged on its own
    st = _frame([2.0 + 0.01 * i for i in range(96)])
    st.loc[st.index[:10], "flow_cfs"] = [100.0 + i for i in range(10)]
    end = ts("2026-12-01T23:59:00")
    assert any(f["msg"].startswith("Flow data ends") for f in S.qa_flags(st, None, end, w0, end))
