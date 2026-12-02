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
PAIRING_V = 2                 # bump to force rediscovery when the pairing rules change
CROSSWALK_MI = 5.0            # unpaired NWS/DPW stations this close are checked for being the same sensor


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


def _nwps_gauges(old: list[dict] | None = None) -> list[dict]:
    lst = net.get(f"{NWPS}/gauges", params=BBOX, timeout=60).json().get("gauges", [])
    prev = {g["nwps"]: g for g in (old or []) if g.get("nwps")}

    def detail(g):
        try:
            return net.get(f"{NWPS}/gauges/{g['lid']}", timeout=60).json()
        except Exception:
            return None
    with ThreadPoolExecutor(max_workers=3) as ex:
        ds = list(ex.map(detail, lst))
    keep = []
    for g, d in zip(lst, ds):
        if d is None:                      # a failed request must not drop a known gauge for a week
            o = prev.get(g.get("lid"))
            if o:
                keep.append({"lid": o["nwps"], "name": o["name"], "lat": o["lat"], "lon": o["lon"], "usgs": o.get("usgs"),
                             "agency": o.get("agency"), "flood": o.get("flood") or {}, "upstream": o.get("upstream"),
                             "downstream": o.get("downstream")})
            continue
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


def crosswalk(gs: list[dict], days: int = 45) -> list[dict]:
    """Pair NWS-only and DPW-only gauges a few miles apart when their archived stage proves they are the same sensor
    (listed coordinates are sometimes off by miles). The NWS entry keeps its id and flood stages."""
    end = _now(); start = end - pd.Timedelta(days=days)
    n_only = [g for g in gs if g.get("nwps") and not g.get("dpw")]
    d_only = [g for g in gs if g.get("dpw") and not g.get("nwps")]
    used = set()
    for g in n_only:
        cands = sorted((_mi(g["lat"], g["lon"], h["lat"], h["lon"]), h["id"], h) for h in d_only if h["id"] not in used)
        for dist, _, h in cands:
            if dist > CROSSWALK_MI:
                break
            if same_sensor(load("nwps", g["nwps"], start, end), load("dpw", h["dpw"], start, end)) is True:
                g.update(dpw=h["dpw"], dpw_name=h["name"], paired_by="stage"); used.add(h["id"])
                break
    return [g for g in gs if g["id"] not in used]


def gauges() -> list[dict]:
    try:
        return json.loads(GAUGES_FILE.read_text(encoding="utf-8")).get("gauges", [])
    except FileNotFoundError:
        return []


def discover(st: dict, force=False) -> list[dict]:
    """Refresh the merged gauge list weekly (or when missing / when the pairing rules change). Keeps the old list
    if a source fails."""
    s = st.setdefault("streams", {})
    last = s.get("discovered_utc")
    gs = gauges()
    try:
        ver = json.loads(GAUGES_FILE.read_text(encoding="utf-8")).get("pairing_v")
    except FileNotFoundError:
        ver = None
    if gs and not force and ver == PAIRING_V and last and _now() - pd.Timestamp(last) < pd.Timedelta(days=DISCOVER_EVERY_D):
        return gs
    try:
        nwps = _nwps_gauges(gs)
        html = net.get(DPW_FLOW_LIST, timeout=90).text
        dpw_st = parse_dpw_flow_list(html)
        if not nwps or not dpw_st:
            raise RuntimeError(f"empty source (nwps={len(nwps)}, dpw={len(dpw_st)})")
    except Exception as e:
        s["discover_error"] = f"{type(e).__name__}: {e}"[:300]
        return gs
    gs = crosswalk(merge_sources(nwps, dpw_st))
    STREAMS.mkdir(parents=True, exist_ok=True)
    GAUGES_FILE.write_text(json.dumps({"generated_utc": _now().isoformat(), "pairing_v": PAIRING_V, "gauges": gs}, indent=1),
                           encoding="utf-8")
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
            old = cur.get(k, ("", ""))
            v = (old[0] if stg is None else f"{stg:g}", old[1] if flw is None else f"{flw:g}")
            if old != v:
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
    """True if this gauge's archive (DPW or NWS) has a usable flow record: values that actually vary
    (an all-zero or constant column is a placeholder or a stuck sensor, not flow)."""
    for src in ("dpw", "nwps"):
        sid = g.get(src)
        d = STREAMS / src / sid if sid else None
        if not d or not d.exists():
            continue
        lo, hi = math.inf, -math.inf
        for p in d.glob("*.csv"):
            f = pd.read_csv(p, usecols=["flow_cfs"])["flow_cfs"].dropna()
            if len(f):
                lo, hi = min(lo, f.min()), max(hi, f.max())
        if hi > lo:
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
def _flow(v):
    x = _f(v)
    return None if x is None or x < 0 else x          # negative flow is a sentinel, never a reading


def parse_nwps_series(js: dict) -> list[tuple]:
    out = []
    flow_k = 1000.0 if str(js.get("secondaryUnits", "")).lower() == "kcfs" else 1.0
    for x in js.get("data", []):
        t = pd.Timestamp(x["validTime"])
        stg, flw = _f(x.get("primary")), _flow(x.get("secondary"))
        out.append((t, stg, None if flw is None else round(flw * flow_k, 1)))
    return out


def _cell(r: dict, key: str):
    v = r.get(key)
    return None if v in (None, "") else v


def parse_dpw_flow_rows(rows: list[dict]) -> list[tuple]:
    """DPW Flow page rows -> (t_utc, stage_ft, flow_cfs). Report_Time is naive Pacific time. DPW lists newest first;
    in true time order the repeated 1:xx AM hour at the fall-back change is resolved (first = PDT, second = PST)."""
    if not rows:
        return []
    naive = pd.to_datetime([r.get("Report_Time") for r in rows], format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    keep = [i for i, t in enumerate(naive) if not pd.isna(t)]
    if not keep:
        return []
    if naive[keep[0]] > naive[keep[-1]]:                 # newest first -> true time order
        keep = keep[::-1]
    idx = pd.DatetimeIndex([naive[i] for i in keep])
    try:
        utc = idx.tz_localize(config.TZ, ambiguous="infer", nonexistent="shift_forward").tz_convert("UTC")
    except Exception:
        utc, _, _ = dpw._localize(pd.Series(idx))
    out = []
    for i, t in zip(keep, utc):
        r = rows[i]
        out.append((t, _f(_cell(r, "Scaled_Val")), _flow(_cell(r, "Rating1_Val_Flow"))))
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
PRE_H, POST_H = 6, 24              # storm window: 6 h before the rain starts to 24 h after it ends (runoff lag) ...
NEAR = pd.Timedelta(minutes=7)     # readings this close are the same observation (DPW logs with odd seconds)
EMPTY = pd.Series(dtype=float, index=pd.DatetimeIndex([], tz="UTC"))


def window(start, end, prev_end=None, next_start=None):
    """... clipped so it never reaches into the previous storm's rain or the next storm's."""
    w0, w1 = start - pd.Timedelta(hours=PRE_H), end + pd.Timedelta(hours=POST_H)
    if prev_end is not None:
        w0 = max(w0, prev_end)
    if next_start is not None:
        w1 = min(w1, next_start)
    return w0, w1


def _usable(x) -> bool:
    """A series worth citing: has values, and more than a single repeated value (stuck sensor or placeholder)."""
    x = x.dropna()
    return len(x) > 0 and (len(x) < 4 or float(x.max() - x.min()) > 1e-9)


def same_sensor(n: pd.DataFrame | None, d: pd.DataFrame | None) -> bool | None:
    """Compare NWS and DPW stage at matching times: True = same instrument, False = different, None = can't tell."""
    if n is None or d is None or n.empty or d.empty:
        return None
    a, b = n["stage_ft"].dropna(), d["stage_ft"].dropna()
    if len(a) < 10 or len(b) < 10 or not _usable(a) or not _usable(b):     # a constant series proves nothing
        return None
    A = a.rename("n").sort_index().to_frame().reset_index(names="t")
    B = b.rename("d").sort_index().to_frame().reset_index(names="t")
    m = pd.merge_asof(A, B, on="t", tolerance=pd.Timedelta(minutes=3), direction="nearest").dropna()
    if len(m) < 10:
        return None
    diff = float((m["n"] - m["d"]).abs().median())
    return True if diff <= 0.05 else (False if diff >= 0.3 else None)


def _fill(primary: pd.Series, other: pd.Series | None) -> tuple[pd.Series, bool]:
    """The primary series with its gaps filled by `other` readings that have no primary reading within NEAR."""
    p = primary.dropna()
    o = other.dropna() if other is not None else EMPTY
    if o.empty:
        return p, False
    if p.empty:
        return o, True
    pi = p.index
    pos = pi.searchsorted(o.index)
    left = pi[np.clip(pos - 1, 0, len(pi) - 1)]
    right = pi[np.clip(pos, 0, len(pi) - 1)]
    dist = np.minimum(np.abs((o.index - left).total_seconds()), np.abs((right - o.index).total_seconds()))
    add = o[dist > NEAR.total_seconds()]
    return pd.concat([p, add]).sort_index(), len(add) > 0


def series_for(g: dict, start: pd.Timestamp, end: pd.Timestamp) -> dict:
    """Storm-window series for one gauge.
    * NWS and DPW are merged reading by reading only when their stage proves they are the same sensor; each source
      then fills the other's gaps (a DPW hole at the peak no longer hides the peak).
    * Different sensors at one site are never mixed: one instrument supplies both stage and flow, with a warning.
    * Stage: NWS first (NWS flood stages use its datum). Flow: USGS's official values (via NWS) first where USGS runs
      the gauge, otherwise DPW; a constant or all-zero flow column is ignored.
    Returns {df, stage_src, flow_src, comparable (stage may be compared with NWS flood stages), notes}."""
    n = load("nwps", g["nwps"], start, end) if g.get("nwps") else None
    d = load("dpw", g["dpw"], start, end) if g.get("dpw") else None
    n = n if n is not None and len(n) else None
    d = d if d is not None and len(d) else None
    notes = []
    ok = lambda df, c: df is not None and _usable(df[c])
    for lab, df in (("NWS", n), ("DPW", d)):
        for col, what, unit in (("flow_cfs", "flow", "cfs"), ("stage_ft", "stage", "ft")):
            if df is not None and df[col].notna().sum() >= 4 and not _usable(df[col]):
                notes.append({"level": "info", "msg": f"{lab} {what} is constant at {df[col].dropna().iloc[0]:g} {unit} in this window; not used."})
    same = same_sensor(n, d)
    if same is False:
        use_n = ok(n, "flow_cfs") or not ok(d, "flow_cfs")
        src, lab = (n, "NWS") if use_n else (d, "DPW")
        notes.append({"level": "warn", "msg": f"The NWS and LA County DPW sensors here disagree (peak stage {n['stage_ft'].max():.2f} vs "
                                                 f"{d['stage_ft'].max():.2f} ft); showing {lab} only."})
        stage = src["stage_ft"].dropna() if ok(src, "stage_ft") else EMPTY
        flow = src["flow_cfs"].dropna() if ok(src, "flow_cfs") else EMPTY
        ssrc = lab if len(stage) else None
        fsrc = lab if len(flow) else None
        comparable = ssrc == "NWS"
    else:
        mix = same is True
        if ok(n, "stage_ft"):
            stage, filled = _fill(n["stage_ft"], d["stage_ft"] if mix and ok(d, "stage_ft") else None)
            ssrc = "NWS + DPW" if filled else "NWS"
        elif ok(d, "stage_ft"):
            stage, ssrc = d["stage_ft"].dropna(), "DPW"
        else:
            stage, ssrc = EMPTY, None
        comparable = bool(ssrc) and ssrc.startswith("NWS")
        order = [("NWS", n), ("DPW", d)] if g.get("usgs") else [("DPW", d), ("NWS", n)]
        (pl, ps), (ol, os_) = order
        if ok(ps, "flow_cfs"):
            other = os_["flow_cfs"] if mix and ok(os_, "flow_cfs") else None
            if other is not None and ps["flow_cfs"].median() > 0:
                other = other[other > 0]                # NWS reports 0 below its rating's floor; don't splice those in
            flow, filled = _fill(ps["flow_cfs"], other)
            fsrc = f"{pl} + {ol}" if filled else pl
        elif ok(os_, "flow_cfs"):
            flow, fsrc = os_["flow_cfs"].dropna(), ol
        else:
            flow, fsrc = EMPTY, None
    df = pd.concat([stage.rename("stage_ft"), flow.rename("flow_cfs")], axis=1, sort=True)
    return {"df": df, "stage_src": ssrc, "flow_src": fsrc, "comparable": comparable, "notes": notes}


def category(stage: float | None, flood: dict) -> str | None:
    """Highest NWS category reached ('action' ... 'major'), 'below' if under all defined stages, None if undefined."""
    if stage is None or not flood:
        return None
    hit = [k for k in FLOOD_KEYS if k in flood and stage >= flood[k]]
    return hit[-1] if hit else "below"


def _lbl(t: pd.Timestamp) -> str:
    t = t.tz_convert(config.TZ)
    return f"{t:%b} {t.day}, {t.hour % 12 or 12}:{t:%M} {'AM' if t.hour < 12 else 'PM'}"


def _gap_flag(x: pd.Series, what: str, step: float) -> dict | None:
    """A gap > 2 h, counted only when the value changed across it (DPW logs on change, so flat periods have no rows)."""
    if len(x) < 2:
        return None
    t = x.index.to_series()
    gaps = t.diff()
    jump = x.diff().abs()
    big = gaps[(gaps > pd.Timedelta(hours=2)) & (jump > step)]
    if big.empty:
        return None
    return {"level": "warn", "msg": f"{what} record has a {big.max().total_seconds() / 3600:.0f} h gap during the storm window."}


def qa_flags(df: pd.DataFrame, rain_in: float | None, now: pd.Timestamp, w0: pd.Timestamp, w1: pd.Timestamp) -> list[dict]:
    """Automated checks on each cited series separately; values are never hidden, only flagged."""
    flags = []
    st, fl = df["stage_ft"].dropna(), df["flow_cfs"].dropna()
    for x, what, step in ((st, "Stage", 0.3), (fl, "Flow", max(20.0, 0.25 * float(fl.max())) if len(fl) else 20.0)):
        f = _gap_flag(x, what, step)
        if f:
            flags.append(f)
    if len(st) >= 8 and rain_in is not None and rain_in >= 0.5 and (st.max() - st.min()) < 0.05:
        flags.append({"level": "warn", "msg": f"Stage barely changed while {rain_in:.2f} in fell nearby; the sensor may be stuck."})
    if len(fl) >= 8 and rain_in is not None and rain_in >= 0.25 and fl.mean() > 0 and (fl.max() - fl.min()) < max(1.0, 0.01 * fl.mean()):
        flags.append({"level": "warn", "msg": f"Flow barely changed (about {fl.mean():,.0f} cfs) while {rain_in:.2f} in fell nearby; the sensor or rating may be stuck."})
    if len(st) >= 3:
        v = st.values
        for i in range(1, len(v) - 1):
            if abs(v[i] - v[i - 1]) > 3 and abs(v[i] - v[i + 1]) > 3 and abs(v[i + 1] - v[i - 1]) < 1:
                flags.append({"level": "warn", "msg": f"Isolated stage spike at {_lbl(st.index[i])}, likely a sensor glitch."})
                break
    end = min(now, w1)
    recent = w1 > now - pd.Timedelta(days=2)      # DPW logs on change, so a quiet end only matters while the storm is current
    for x, what in ((st, "Stage"), (fl, "Flow")):
        if recent and len(x) and end - x.index.max() > pd.Timedelta(hours=6):
            flags.append({"level": "warn", "msg": f"{what} data ends {_lbl(x.index.max())}; the record may be incomplete."})
        if len(x) and x.index.min() - w0 > pd.Timedelta(hours=PRE_H):
            flags.append({"level": "warn", "msg": f"{what} record starts {_lbl(x.index.min())}, after the storm began; the true peak may be missing."})
    return flags


def storm_peaks(gs: list[dict], start: pd.Timestamp, end: pd.Timestamp, rain_near: dict, now: pd.Timestamp | None = None,
                prev_end: pd.Timestamp | None = None, next_start: pd.Timestamp | None = None):
    """Per-gauge peaks for one storm. rain_near: gauge id -> (rain gauge id, storm total in) for QA context.
    Returns (peaks: {gid: summary}, series: {gid: dict for the detailed view})."""
    now = now or _now()
    w0, w1 = window(start, end, prev_end, next_start)
    peaks, series = {}, {}
    for g in gs:
        r = series_for(g, w0, w1)
        df = r["df"]
        if df.empty:
            continue
        rid, rtot = rain_near.get(g["id"], (None, None))
        st, fl = df["stage_ft"].dropna(), df["flow_cfs"].dropna()
        p = {"window": [w0.isoformat(), w1.isoformat()], "rain_gauge": rid}
        flags = [x for x in r["notes"] if x["level"] != "info"]
        if len(st):
            p.update(peak_stage=round(float(st.max()), 2), t_stage=st.idxmax().isoformat(), stage_src=r["stage_src"])
            cat = category(p["peak_stage"], g.get("flood") if r["comparable"] else {})
            if cat:
                p["category"] = cat
        if len(fl):
            p.update(peak_flow=round(float(fl.max())), t_flow=fl.idxmax().isoformat(), flow_src=r["flow_src"])
        if len(st) and len(fl):
            ts, tf = st.idxmax(), fl.idxmax()
            near = fl[(fl.index >= ts - pd.Timedelta(minutes=30)) & (fl.index <= ts + pd.Timedelta(minutes=30))]
            if near.empty:
                flags.append({"level": "warn", "msg": f"No flow reading within 30 min of the stage peak ({p['peak_stage']:.2f} ft, {_lbl(ts)}); the peak flow may be understated."})
            elif abs((tf - ts).total_seconds()) > 3 * 3600:
                flags.append({"level": "warn", "msg": f"The stage and flow peaks are {abs((tf - ts).total_seconds()) / 3600:.0f} h apart; check the record."})
        lead = st if len(st) else fl
        tpk = lead.idxmax()
        if prev_end is not None and tpk - w0 <= pd.Timedelta(minutes=20) and w0 > start - pd.Timedelta(hours=PRE_H):
            flags.append({"level": "warn", "msg": "The peak is at the start of the window, still receding from the previous storm; this storm's own peak may be lower."})
        elif w1 - tpk <= pd.Timedelta(minutes=20) and w1 <= now:
            msg = ("The peak is at the end of the window, where the next storm begins; it may belong to that storm."
                   if next_start is not None and w1 >= next_start else "The peak is at the end of the window; levels may still have been rising.")
            flags.append({"level": "warn", "msg": msg})
        p["flags"] = flags + qa_flags(df, rtot, now, w0, w1)
        p["notes"] = [x["msg"] for x in r["notes"] if x["level"] == "info"]
        peaks[g["id"]] = p
        series[g["id"]] = {"t": [t.isoformat() for t in df.index],
                           "stage": [None if pd.isna(v) else round(float(v), 2) for v in df["stage_ft"]],
                           "flow": [None if pd.isna(v) else round(float(v), 1) for v in df["flow_cfs"]],
                           "stage_src": r["stage_src"], "flow_src": r["flow_src"]}
    fl = {k: v["peak_flow"] for k, v in peaks.items() if v.get("peak_flow")}
    for k, v in fl.items():
        others = [x for kk, x in fl.items() if kk != k]
        if others and v > 3 * max(others) and v > 1000:
            peaks[k]["flags"].append({"level": "warn", "msg": "Peak flow is more than 3× any other gauge this storm; check the rating before citing."})
    return peaks, series
