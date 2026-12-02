"""Stream gauges (v2): parsing, source pairing, archive merge, storm peaks and data-quality flags."""
import pandas as pd
import pytest

from larain import streams as S


@pytest.fixture
def tmp_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "STREAMS", tmp_path / "streams")
    return tmp_path / "streams"


def ts(s):
    return pd.Timestamp(s, tz="UTC")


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


def test_archive_merge_replaces_revised_values(tmp_streams):
    t1, t2 = ts("2026-12-01T10:00:00"), ts("2026-12-01T10:15:00")
    assert S.append("nwps", "LOFC1", [(t1, 5.0, None), (t2, 5.5, None)]) == 2
    assert S.append("nwps", "LOFC1", [(t1, 5.0, None), (t2, 5.6, 1200.0)]) == 1      # only the revised row counts
    df = S.load("nwps", "LOFC1", t1, t2)
    assert list(df["stage_ft"]) == [5.0, 5.6] and df["flow_cfs"].iloc[1] == 1200.0
    assert S.append("nwps", "LOFC1", [(ts("2025-01-01"), 1.0, None)]) == 0           # before the archive start
    assert S.last_time("nwps", "LOFC1") == t2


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
    out = S.parse_dpw_flow_rows(rows)
    assert out[0] == (ts("2026-12-02T21:15:00"), 2.19, 295.5)     # PST = UTC-8
    assert out[1][0] == ts("2026-07-04T16:00:00") and out[1][2] is None   # PDT = UTC-7


def test_category():
    fl = {"action": 12.0, "minor": 13.9}
    assert S.category(9.99, fl) == "below"
    assert S.category(12.5, fl) == "action"
    assert S.category(14.0, fl) == "minor"
    assert S.category(9.0, {}) is None


def _frame(stage, start="2026-12-01T00:00:00", step="15min", flow=None):
    idx = pd.date_range(ts(start), periods=len(stage), freq=step)
    return pd.DataFrame({"stage_ft": stage, "flow_cfs": flow if flow is not None else [float("nan")] * len(stage)}, index=idx)


def test_qa_flags_stuck_gap_spike():
    now = ts("2026-12-01T12:00:00")
    stuck = S.qa_flags(_frame([1.44] * 20), rain_in=3.46, now=now, w_end=now)
    assert any("stuck" in f["msg"] for f in stuck)
    assert not any("stuck" in f["msg"] for f in S.qa_flags(_frame([1.44] * 20), rain_in=0.1, now=now, w_end=now))
    df = _frame([2.0, 2.1, 2.2])
    df = pd.concat([df, _frame([2.3, 2.4], start="2026-12-01T05:00:00")])
    assert any("gap of" in f["msg"] for f in S.qa_flags(df, None, now, now))
    spike = S.qa_flags(_frame([2.0, 2.1, 9.5, 2.2, 2.3, 2.4]), None, now, now)
    assert any("spike" in f["msg"] for f in spike)
    smooth = S.qa_flags(_frame([2.0, 3.0, 4.0, 5.0, 6.0, 7.0]), None, now, now)
    assert not any("spike" in f["msg"] for f in smooth)


def test_storm_peaks_uses_nws_stage_dpw_flow_and_flags_outlier_flow(tmp_streams):
    t = [ts("2026-12-01T10:00:00") + pd.Timedelta(minutes=15 * i) for i in range(8)]
    S.append("nwps", "LRTC1", [(x, 5 + i, 9000.0) for i, x in enumerate(t)])           # NWS stage 5..12 ft
    S.append("dpw", "3346", [(x, 3 + i, 1000.0 * (i + 1)) for i, x in enumerate(t)])   # DPW flow up to 8,000 cfs
    S.append("nwps", "LOFC1", [(x, 2.0, 400.0) for x in t])
    gs = [{"id": "LRTC1", "name": "LA R at Tujunga", "nwps": "LRTC1", "dpw": "3346", "flood": {"action": 12.0, "minor": 13.9}},
          {"id": "LOFC1", "name": "LA R at Firestone", "nwps": "LOFC1", "dpw": None, "flood": {"action": 11.0}}]
    peaks, series = S.storm_peaks(gs, ts("2026-12-01T09:00:00"), ts("2026-12-01T12:00:00"), {}, now=ts("2026-12-01T12:00:00"))
    p = peaks["LRTC1"]
    assert p["peak_stage"] == 12 and p["stage_src"] == "NWS" and p["category"] == "action"
    assert p["peak_flow"] == 8000 and p["flow_src"] == "DPW"
    assert any("3×" in f["msg"] for f in p["flags"])           # 8,000 cfs vs 400 cfs at the only other gauge
    assert peaks["LOFC1"]["category"] == "below"
    assert series["LRTC1"]["stage_src"] == "NWS" and len(series["LRTC1"]["t"]) == 8
