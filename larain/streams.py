"""Stream gauges (v2): stage + flow at LA County stream gauges, archived for post-storm reporting.

Sources (both honest, polite requests with the project user agent):
  * NWS National Water Prediction Service (NWPS) -- 15-min **stage** (ft) for LA County river gauges
    (USACE / LA County / USGS sensors), a rolling ~30 days, plus each gauge's NWS flood stages.
      - one cheap listing request per run gives every gauge's latest reading;
      - full 30-day series are refreshed on a slower cadence to fill in the 15-min record.
  * LA County DPW rainfall site, Flow pages -- 15-min **stage + flow** (cfs). A station page always
    returns its whole record (~12 MB), so each station is pulled at most once a day, only while it is wet.
Stations from the two sources are paired by location (same site within 0.3 mi). Flood stages are only
compared with NWS stage (same sensor, same datum); DPW stage is used only where NWS has no gauge.

Archive (in the repo, like rain): data/streams/<source>/<station>/<YYYY-MM>.csv  (t_utc, stage_ft, flow_cfs)
and data/streams/gauges.json (merged gauge list + metadata).
"""
from __future__ import annotations

import csv
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

from . import archive, config, dpw, net

NWPS = "https://api.water.noaa.gov/nwps/v1"
BBOX = {"bbox.xmin": -118.95, "bbox.ymin": 33.3, "bbox.xmax": -117.64, "bbox.ymax": 34.83, "srid": "EPSG_4326"}
DPW_FLOW_LIST = config.DPW_BASE + "Home/Flow"
DPW_FLOW_VIEW = config.DPW_BASE + "Home/ViewDurationFlow"
STREAMS = archive.DATA / "streams"
GAUGES_FILE = STREAMS / "gauges.json"
FIELDS = ["t_utc", "stage_ft", "flow_cfs"]

PAIR_MI = 0.3                 # same site if within this distance
DISCOVER_EVERY_D = 7
WET_H = 48                    # "wet" = rain anywhere in the county within this many hours
NWPS_FULL_WET_H, NWPS_FULL_DRY_H = 2, 12
NWPS_FULL_PER_RUN = 15
DPW_EVERY_H = 24              # each DPW station at most once a day ...
DPW_PER_RUN = 4               # ... and only a few per run, to spread the load
ARCHIVE_START = pd.Timestamp("2026-10-01T07:00:00Z")   # same start as the rain archive (Oct 1, Pacific)
FLOOD_KEYS = ("action", "minor", "moderate", "major")


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def _mi(a, b, c, d):
    r = math.pi / 180
    h = math.sin((c - a) * r / 2) ** 2 + math.cos(a * r) * math.cos(c * r) * math.sin((d - b) * r / 2) ** 2
    return 2 * 3958.8 * math.asin(math.sqrt(h))


def _f(v):
    """Float or None; NWPS uses -999 / -9999 for 'missing'."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return None if (x <= -999 or math.isnan(x)) else x


# ---------------------------------------------------------------------------------------------- discovery
_DPW_MARKER = re.compile(
    r'markerDisplayText \+=\s*"([^"]+)"\+" \("\+Math\.round\(hrNum\)\+"\)";\s*'
    r'var viewDurationURL = goToUrl = "ViewDurationFlow\?id=" \+ "(\d+)"[^;]*;\s*'
    r'var Marker = setRainFallMarker1\(map, \[([-\d.]+)\], \[([-\d.]+)\]')


def parse_dpw_flow_list(html: str) -> list[dict]:
    out, seen = [], set()
    for name, sid, lat, lon in _DPW_MARKER.findall(html):
        if sid in seen:
            continue
        seen.add(sid)
        out.append({"id": sid, "name": dpw._js_str(name).strip(), "lat": float(lat), "lon": float(lon)})
    return out


def _nwps_gauges() -> list[dict]:
    lst = net.get(f"{NWPS}/gauges", params=BBOX, timeout=60).json().get("gauges", [])

    def detail(g):
        try:
            return net.get(f"{NWPS}/gauges/{g['lid']}", timeout=60).json()
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=3) as ex:
        ds = [d for d in ex.map(detail, lst) if d]
    keep = []
    for d in ds:
        pe = (d.get("pedts") or {}).get("observed", "")
        obs = ((d.get("status") or {}).get("observed") or {})
        if d.get("county") != "Los Angeles" or not pe.startswith("HG"):     # river stage only (no tide, no pool)
            continue
        if str(obs.get("validTime", "")).startswith("0001"):                # never reported / retired
            continue
        cats = (d.get("flood") or {}).get("categories") or {}
        flood = {k: _f((cats.get(k) or {}).get("stage")) for k in FLOOD_KEYS}
        keep.append({"lid": d["lid"], "name": d.get("name", d["lid"]), "lat": d["latitude"], "lon": d["longitude"],
                     "usgs": (d.get("usgsId") or "").strip() or None,
                     "agency": ", ".join(dict.fromkeys(a.get("abbrev") or a.get("text") or "" for a in (d.get("dataAttribution") or []))) or None,
                     "flood": {k: v for k, v in flood.items() if v is not None},
                     "upstream": d.get("upstreamLid") or None, "downstream": d.get("downstreamLid") or None})
    return keep


def merge_sources(nwps: list[dict], dpw_st: list[dict]) -> list[dict]:
    """One gauge per site: pair DPW flow stations with NWS stage gauges within PAIR_MI (closest first)."""
    pairs = sorted(((_mi(n["lat"], n["lon"], d["lat"], d["lon"]), n["lid"], d["id"]) for n in nwps for d in dpw_st))
    used_n, used_d, match = set(), set(), {}
    for dist, lid, sid in pairs:
        if dist > PAIR_MI:
            break
        if lid in used_n or sid in used_d:
            continue
        used_n.add(lid); used_d.add(sid); match[lid] = sid
    dmap = {d["id"]: d for d in dpw_st}
    out = []
    for n in nwps:
        sid = match.get(n["lid"])
        out.append({"id": n["lid"], "name": n["name"], "lat": n["lat"], "lon": n["lon"], "nwps": n["lid"],
                    "dpw": sid, "dpw_name": dmap[sid]["name"] if sid else None, "usgs": n["usgs"],
                    "agency": n["agency"], "flood": n["flood"], "upstream": n["upstream"], "downstream": n["downstream"]})
    for d in dpw_st:
        if d["id"] in used_d:
            continue
        out.append({"id": f"DPW{d['id']}", "name": d["name"], "lat": d["lat"], "lon": d["lon"], "nwps": None,
                    "dpw": d["id"], "dpw_name": d["name"], "usgs": None, "agency": "LA County DPW", "flood": {},
                    "upstream": None, "downstream": None})
    return sorted(out, key=lambda g: g["name"].lower())


def gauges() -> list[dict]:
    try:
        return json.loads(GAUGES_FILE.read_text(encoding="utf-8")).get("gauges", [])
    except FileNotFoundError:
        return []


def discover(st: dict, force=False) -> list[dict]:
    """Refresh the merged gauge list weekly (or when missing). Keeps the old list if a source fails."""
    s = st.setdefault("streams", {})
    last = s.get("discovered_utc")
    gs = gauges()
    if gs and not force and last and _now() - pd.Timestamp(last) < pd.Timedelta(days=DISCOVER_EVERY_D):
        return gs
    try:
        nwps = _nwps_gauges()
        html = net.get(DPW_FLOW_LIST, timeout=90).text
        dpw_st = parse_dpw_flow_list(html)
        if not nwps or not dpw_st:
            raise RuntimeError(f"empty source (nwps={len(nwps)}, dpw={len(dpw_st)})")
    except Exception as e:
        s["discover_error"] = f"{type(e).__name__}: {e}"[:300]
        return gs
    gs = merge_sources(nwps, dpw_st)
    STREAMS.mkdir(parents=True, exist_ok=True)
    GAUGES_FILE.write_text(json.dumps({"generated_utc": _now().isoformat(), "gauges": gs}, indent=1), encoding="utf-8")
    s.update(discovered_utc=_now().isoformat(), discover_error=None)
    return gs


# ---------------------------------------------------------------------------------------------- archive
def _month_path(src: str, sid: str, t: pd.Timestamp) -> Path:
    return STREAMS / src / sid / f"{t:%Y-%m}.csv"


def append(src: str, sid: str, rows: list[tuple]) -> int:
    """rows: (t_utc Timestamp, stage_ft|None, flow_cfs|None). Merges into monthly CSVs; a re-reported time is
    replaced by the newer value. Returns the number of rows added or changed."""
    if not rows:
        return 0
    by_month: dict[str, list] = {}
    for t, stg, flw in rows:
        if t is None or (stg is None and flw is None) or t < ARCHIVE_START:
            continue
        by_month.setdefault(f"{t:%Y-%m}", []).append((t, stg, flw))
    changed = 0
    for _, items in by_month.items():
        p = _month_path(src, sid, items[0][0])
        cur = {}
        if p.exists():
            with p.open(newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    cur[r["t_utc"]] = (r["stage_ft"], r["flow_cfs"])
        for t, stg, flw in items:
            k = t.strftime("%Y-%m-%dT%H:%M:%SZ")
            v = ("" if stg is None else f"{stg:g}", "" if flw is None else f"{flw:g}")
            if cur.get(k) != v:
                cur[k] = v
                changed += 1
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh, lineterminator="\n")
            w.writerow(FIELDS)
            for k in sorted(cur):
                w.writerow([k, *cur[k]])
    return changed


def load(src: str, sid: str, start: pd.Timestamp, end: pd.Timestamp) -> pd.DataFrame:
    """Archived rows for [start, end] as a DataFrame indexed by UTC time (stage_ft, flow_cfs; NaN = missing)."""
    frames = []
    m = pd.Timestamp(start.year, start.month, 1, tz="UTC")
    while m <= end:
        p = _month_path(src, sid, m)
        if p.exists():
            frames.append(pd.read_csv(p))
        m = m + pd.offsets.MonthBegin(1)
    if not frames:
        return pd.DataFrame(columns=["stage_ft", "flow_cfs"], index=pd.DatetimeIndex([], tz="UTC"))
    df = pd.concat(frames)
    df.index = pd.to_datetime(df.pop("t_utc"), utc=True)
    df = df[~df.index.duplicated(keep="last")].sort_index()
    return df.loc[(df.index >= start) & (df.index <= end), ["stage_ft", "flow_cfs"]].astype(float)


def has_flow(g: dict) -> bool:
    """True if any archived row for this gauge (DPW or NWS) carries a flow value."""
    for src in ("dpw", "nwps"):
        sid = g.get(src)
        d = STREAMS / src / sid if sid else None
        if not d or not d.exists():
            continue
        for p in d.glob("*.csv"):
            if pd.read_csv(p, usecols=["flow_cfs"])["flow_cfs"].notna().any():
                return True
    return False


def last_time(src: str, sid: str) -> pd.Timestamp | None:
    d = STREAMS / src / sid
    files = sorted(d.glob("*.csv")) if d.exists() else []
    for p in reversed(files):
        df = pd.read_csv(p, usecols=["t_utc"])
        if len(df):
            return pd.Timestamp(df["t_utc"].iloc[-1])
    return None


# ---------------------------------------------------------------------------------------------- fetching
def parse_nwps_series(js: dict) -> list[tuple]:
    out = []
    flow_k = 1000.0 if str(js.get("secondaryUnits", "")).lower() == "kcfs" else 1.0
    for x in js.get("data", []):
        t = pd.Timestamp(x["validTime"])
        stg, flw = _f(x.get("primary")), _f(x.get("secondary"))
        out.append((t, stg, None if flw is None else round(flw * flow_k, 1)))
    return out


def parse_dpw_flow_rows(rows: list[dict]) -> list[tuple]:
    """DPW Flow page rows -> (t_utc, stage_ft, flow_cfs). Report_Time is naive Pacific time."""
    if not rows:
        return []
    naive = pd.to_datetime([r.get("Report_Time") for r in rows], format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    utc, _, _ = dpw._localize(pd.Series(naive))
    out = []
    for r, t in zip(rows, utc):
        if pd.isna(t):
            continue
        out.append((t, _f(r.get("Scaled_Val") or r.get("Raw_Val")), _f(r.get("Rating1_Val_Flow") or r.get("Rating1_Val"))))
    return out


def collect(st: dict, now: pd.Timestamp | None = None, budget_s: float = 8 * 60) -> dict:
    """One collector pass for stream gauges. Returns stats; never raises (errors are recorded)."""
    t0 = time.time()
    now = now or _now()
    s = st.setdefault("streams", {})
    stats = {"stream_rows": 0, "nwps_full": 0, "dpw_pulled": 0, "stream_errors": 0}
    gs = discover(st)
    if not gs:
        return stats
    last_rain = st.get("last_rain_utc")
    wet = bool(last_rain) and now - pd.Timestamp(last_rain) < pd.Timedelta(hours=WET_H)

    def err(key, e):
        stats["stream_errors"] += 1
        s.setdefault("errors", {})[key] = f"{now.isoformat()} {type(e).__name__}: {e}"[:300]

    # 1) every run: latest reading of every NWS gauge from one listing request
    nw = {g["nwps"] for g in gs if g["nwps"]}
    try:
        for g in net.get(f"{NWPS}/gauges", params=BBOX, timeout=60).json().get("gauges", []):
            if g.get("lid") in nw:
                o = (g.get("status") or {}).get("observed") or {}
                if str(o.get("validTime", "")).startswith("0001"):
                    continue
                k = 1000.0 if str(o.get("secondaryUnit", "")).lower() == "kcfs" else 1.0
                flw = _f(o.get("secondary"))
                stats["stream_rows"] += append("nwps", g["lid"], [(pd.Timestamp(o["validTime"]), _f(o.get("primary")),
                                                                    None if flw is None else round(flw * k, 1))])
    except Exception as e:
        err("nwps_latest", e)

    # 2) full 15-min series, oldest refresh first
    full = s.setdefault("nwps_full", {})
    every = pd.Timedelta(hours=NWPS_FULL_WET_H if wet else NWPS_FULL_DRY_H)
    due = sorted((l for l in nw if not full.get(l) or now - pd.Timestamp(full[l]) >= every), key=lambda l: full.get(l) or "")
    for lid in due[:NWPS_FULL_PER_RUN]:
        if time.time() - t0 > budget_s:
            break
        try:
            js = net.get(f"{NWPS}/gauges/{lid}/stageflow/observed", timeout=60).json()
            stats["stream_rows"] += append("nwps", lid, parse_nwps_series(js))
            full[lid] = now.isoformat()
            stats["nwps_full"] += 1
        except Exception as e:
            err(f"nwps:{lid}", e)

    # 3) DPW flow: whole-record pages, so at most once a day per station and only while wet (or never pulled)
    dp = s.setdefault("dpw", {})
    due = sorted((g["dpw"] for g in gs if g["dpw"] and (not dp.get(g["dpw"]) or (wet and now - pd.Timestamp(dp[g["dpw"]]) >= pd.Timedelta(hours=DPW_EVERY_H)))),
                 key=lambda i: dp.get(i) or "")
    for sid in due[:DPW_PER_RUN]:
        if time.time() - t0 > budget_s:
            break
        try:
            html = net.get(DPW_FLOW_VIEW, params={"id": sid, "duration": "24"}, timeout=180).text
            rows = dpw.extract_data_json(html)
            stats["stream_rows"] += append("dpw", sid, parse_dpw_flow_rows(rows))
            dp[sid] = now.isoformat()
            stats["dpw_pulled"] += 1
        except Exception as e:
            err(f"dpw:{sid}", e)
    s["last_run_utc"] = now.isoformat()
    return stats


# ---------------------------------------------------------------------------------------------- storm analysis
PRE_H, POST_H = 6, 24          # storm window for streams: 6 h before the rain starts to 24 h after it ends


def window(start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.Timestamp, pd.Timestamp]:
    return start - pd.Timedelta(hours=PRE_H), end + pd.Timedelta(hours=POST_H)


def series_for(g: dict, start: pd.Timestamp, end: pd.Timestamp) -> tuple[pd.DataFrame, str | None, str | None]:
    """Merged storm-window series for a gauge: NWS stage where there is an NWS gauge (DPW stage otherwise),
    flow from DPW where available (NWS flow otherwise). Returns (df[stage_ft, flow_cfs], stage_src, flow_src)."""
    n = load("nwps", g["nwps"], start, end) if g.get("nwps") else None
    d = load("dpw", g["dpw"], start, end) if g.get("dpw") else None
    has = lambda df, c: df is not None and df[c].notna().any()
    stage, ssrc = (n["stage_ft"], "NWS") if has(n, "stage_ft") else ((d["stage_ft"], "DPW") if has(d, "stage_ft") else (None, None))
    flow, fsrc = (d["flow_cfs"], "DPW") if has(d, "flow_cfs") else ((n["flow_cfs"], "NWS") if has(n, "flow_cfs") else (None, None))
    df = pd.DataFrame({"stage_ft": stage if stage is not None else pd.Series(dtype=float),
                       "flow_cfs": flow if flow is not None else pd.Series(dtype=float)}).sort_index()
    return df.dropna(how="all"), ssrc, fsrc


def category(stage: float | None, flood: dict) -> str | None:
    """Highest NWS category reached ('action' ... 'major'), 'below' if under action, None if undefined."""
    if stage is None or not flood:
        return None
    hit = [k for k in FLOOD_KEYS if k in flood and stage >= flood[k]]
    return hit[-1] if hit else "below"


def _lbl(t: pd.Timestamp) -> str:
    t = t.tz_convert(config.TZ)
    return f"{t:%b} {t.day}, {t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"


def qa_flags(df: pd.DataFrame, rain_in: float | None, now: pd.Timestamp, w_end: pd.Timestamp) -> list[dict]:
    """Automated checks; values are never hidden, only flagged."""
    flags = []
    st = df["stage_ft"].dropna()
    if len(df) > 1:
        gaps = df.index.to_series().diff().dropna()
        big = gaps[gaps > pd.Timedelta(hours=2)]
        if len(big):
            h = big.max().total_seconds() / 3600
            flags.append({"level": "warn", "msg": f"Telemetry gap of {h:.0f} h during the storm window."})
    if len(st) >= 8 and rain_in is not None and rain_in >= 0.5 and (st.max() - st.min()) < 0.05:
        flags.append({"level": "warn", "msg": f"Stage barely changed while {rain_in:.2f} in fell nearby; the sensor may be stuck."})
    if len(st) >= 3:
        v = st.values
        for i in range(1, len(v) - 1):
            if abs(v[i] - v[i - 1]) > 3 and abs(v[i] - v[i + 1]) > 3 and abs(v[i + 1] - v[i - 1]) < 1:
                flags.append({"level": "warn", "msg": f"Isolated stage spike at {_lbl(st.index[i])}, likely a sensor glitch."})
                break
    last = df.index.max() if len(df) else None
    if last is not None and min(now, w_end) - last > pd.Timedelta(hours=6):
        flags.append({"level": "warn", "msg": f"No data since {_lbl(last)}."})
    return flags


def storm_peaks(gs: list[dict], start: pd.Timestamp, end: pd.Timestamp, rain_near: dict, now: pd.Timestamp | None = None):
    """Per-gauge peaks for one storm. rain_near: gauge id -> (rain gauge id, storm total in) for QA context.
    Returns (peaks: {gid: summary}, series: {gid: dict for the detailed view})."""
    now = now or _now()
    w0, w1 = window(start, end)
    peaks, series = {}, {}
    for g in gs:
        df, ssrc, fsrc = series_for(g, w0, w1)
        if df.empty:
            continue
        rid, rtot = rain_near.get(g["id"], (None, None))
        st, fl = df["stage_ft"].dropna(), df["flow_cfs"].dropna()
        p = {"window": [w0.isoformat(), w1.isoformat()], "rain_gauge": rid}
        if len(st):
            p.update(peak_stage=round(float(st.max()), 2), t_stage=st.idxmax().isoformat(), stage_src=ssrc)
            cat = category(p["peak_stage"], g.get("flood") if ssrc == "NWS" else {})   # flood stages are NWS-sensor datum
            if cat:
                p["category"] = cat
        if len(fl):
            p.update(peak_flow=round(float(fl.max())), t_flow=fl.idxmax().isoformat(), flow_src=fsrc)
        p["flags"] = qa_flags(df, rtot, now, w1)
        peaks[g["id"]] = p
        series[g["id"]] = {"t": [t.isoformat() for t in df.index],
                           "stage": [None if pd.isna(v) else round(float(v), 2) for v in df["stage_ft"]],
                           "flow": [None if pd.isna(v) else round(float(v), 1) for v in df["flow_cfs"]],
                           "stage_src": ssrc, "flow_src": fsrc}
    # flow far above every other gauge this storm -> check the rating
    fl = {k: v["peak_flow"] for k, v in peaks.items() if v.get("peak_flow")}
    for k, v in fl.items():
        others = [x for kk, x in fl.items() if kk != k]
        if others and v > 3 * max(others) and v > 1000:
            peaks[k]["flags"].append({"level": "warn", "msg": "Peak flow is more than 3× any other gauge this storm; check the rating before citing."})
    return peaks, series
