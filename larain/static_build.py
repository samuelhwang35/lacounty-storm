"""Build the static website data (GitHub Pages) from the repo archive.

Storms are defined countywide: every gauge's events (6-h dry gap) are merged across gauges, so all
gauges are analysed over the same storm window (consistent comparisons and a countywide storm map).

Output (under <out>/api/):
  status.json                         build/collector status
  gauges.json                         gauge list + recent totals + freshness
  storms.json                         all storms, newest first
  gauge/<id>.json                     storms at one gauge (its own timing, depth, worst RI)
  storm/<sid>/summary.json            every gauge's headline numbers for one storm (storm map)
  afd/index.json, afd/<id>.txt        saved NWS forecast discussions
  storm/<sid>/<id>.json               full analysis of one gauge for one storm (+ NOAA table)
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pandas as pd

from . import analysis as A
from . import afd, archive, config, dpw, noaa, streams

DRY_GAP_H = config.DEFAULT_DRY_GAP_H
LIVE_H = 2                                   # "in progress" = rain somewhere in the county within this many hours
OUTAGE_MIN_GAUGES = 10


def _dump(p: Path, obj):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, separators=(",", ":"), default=str), encoding="utf-8")


def _season_start(now: pd.Timestamp) -> pd.Timestamp:
    loc = now.tz_convert(config.TZ)
    y = loc.year if loc.month >= 10 else loc.year - 1
    return pd.Timestamp(f"{y}-10-01", tz=config.TZ).tz_convert("UTC")


def _sum_between(gs, a, b) -> float:
    if gs.df.empty:
        return 0.0
    m = (gs.df["t"] > a) & (gs.df["t"] <= b)
    return round(float(gs.df.loc[m, "depth"].sum()), 2)


def merge_storms(events_by_gauge: dict) -> list[dict]:
    iv = sorted((e["start"], e["end"]) for evs in events_by_gauge.values() for e in evs)
    storms, gap = [], pd.Timedelta(hours=DRY_GAP_H)
    for s, e in iv:
        if storms and s <= storms[-1]["end"] + gap:
            storms[-1]["end"] = max(storms[-1]["end"], e)
        else:
            storms.append({"start": s, "end": e})
    for st in storms:
        st["id"] = st["start"].tz_convert(config.TZ).strftime("%Y%m%d-%H%M")
    return storms


def archive_storms() -> list[dict]:
    """The countywide storms in the archive, without the per-gauge analysis (used by the discussion backfill)."""
    events = {}
    for g in archive.gauges():
        gs = dpw.condition(g["id"], archive.load_rows(g["id"]))
        events[g["id"]] = A.split_events(gs, DRY_GAP_H) if gs.bucket_in else []
    return merge_storms(events)


def build(out: Path, web_dir: Path | None = None) -> dict:
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    api = out / "api"
    st = archive.state()
    now = pd.Timestamp(st["last_run_utc"]) if st.get("last_run_utc") else pd.Timestamp.now(tz="UTC")
    gauges = archive.gauges()
    elev = archive.elevations()
    gst = st.get("gauges", {})

    series, pfds, events = {}, {}, {}
    for g in gauges:
        gid = g["id"]
        series[gid] = dpw.condition(gid, archive.load_rows(gid))
        txt = archive.noaa_text(gid)
        try:
            pfds[gid] = noaa.parse_pfds(txt) if txt else None
        except noaa.NoaaError:
            pfds[gid] = None
        events[gid] = A.split_events(series[gid], DRY_GAP_H) if series[gid].bucket_in else []
    storms = merge_storms(events)
    season0 = _season_start(now)

    def as_of(gid):
        lp = gst.get(gid, {}).get("last_pull_utc")
        return pd.Timestamp(lp) if lp else now

    # ---- gauges.json
    glist = []
    for g in gauges:
        gs = series[g["id"]]
        glist.append({**g, "elev_ft": elev.get(g["id"]), "bucket_in": gs.bucket_in,
                      "last_record_utc": A.local(gs.record_end) if gs.record_end is not None else None,
                      "last_pull_utc": gst.get(g["id"], {}).get("last_pull_utc"),
                      "totals": {"h1": _sum_between(gs, now - pd.Timedelta(hours=1), now),
                                 "h24": _sum_between(gs, now - pd.Timedelta(hours=24), now),
                                 "season": _sum_between(gs, season0, now)}})
    _dump(api / "gauges.json", glist)

    # ---- stream gauges: metadata + each one's nearest rain gauge (for the rain panel under its hydrograph)
    sgauges = [sg for sg in streams.gauges() if streams.has_flow(sg)]   # flow matters most; stage-only gauges aren't shown
    for sg in sgauges:
        near = min(glist, key=lambda r: (r["lat"] - sg["lat"]) ** 2 + ((r["lon"] - sg["lon"]) * 0.83) ** 2, default=None)
        sg["rain_gauge"] = near["id"] if near else None
    _dump(api / "streams.json", [{k: sg.get(k) for k in ("id", "name", "lat", "lon", "agency", "flood", "nwps", "dpw",
                                                         "dpw_name", "usgs", "rain_gauge")} for sg in sgauges])

    # ---- storms
    gauge_storms = {g["id"]: [] for g in gauges}
    storm_index = []
    meta = {g["id"]: g for g in glist}
    storms = sorted(storms, key=lambda x: x["start"])
    for si, s in enumerate(storms):
        sid, a, b = s["id"], s["start"], s["end"]
        prev_end = storms[si - 1]["end"] if si > 0 else None
        next_start = storms[si + 1]["start"] if si + 1 < len(storms) else None
        ongoing = (now - b) < pd.Timedelta(hours=LIVE_H)          # the site re-checks this against the viewer's clock
        summary_rows = []
        for g in gauges:
            gid, gs = g["id"], series[g["id"]]
            if gs.df.empty or gs.record_end is None or gs.record_end < a or gs.record_start > b:
                continue
            r = A.analyze_gauge(gs, a, b, pfds[gid], as_of(gid))
            if not r.get("durations"):
                continue
            w = r["worst"]
            detail = {**r, "id": gid, "name": g["name"], "short": g["short"], "lat": g["lat"], "lon": g["lon"],
                      "elev_ft": elev.get(gid), "pfds": pfds[gid], "storm": sid}
            _dump(api / "storm" / sid / f"{gid}.json", detail)
            summary_rows.append({"id": gid, "name": g["name"], "lat": g["lat"], "lon": g["lon"],
                                 "total_in": r["event_total_in"], "worst_duration": w["display"],
                                 "worst_label": w["ri"]["label"], "worst_rank": A.ri_rank(w["ri"]),
                                 "worst_excl_label": w["ri_excl"]["label"], "has_range": w["has_range"],
                                 # per-duration values for the map's 1/6/12/24/48-hr switch
                                 "by": {x["display"]: {"depth": x["depth_in"], "label": x["ri"]["label"],
                                                       "short": A.ri_short(x["ri"]), "rank": A.ri_rank(x["ri"]),
                                                       "range": x["has_range"]} for x in r["durations"]},
                                 "flags": [f["msg"] for f in r["flags"]]})
            # the gauge's own timing within the storm (for its storm list)
            wet = gs.df[(gs.df["tips"] > 0) & (gs.df["t"] >= a) & (gs.df["t"] <= b)]
            if r["event_total_in"] >= config.MIN_EVENT_DEPTH_IN and not wet.empty:
                t0, t1 = wet["t"].iloc[0], wet["t"].iloc[-1]
                gauge_storms[gid].append({
                    "storm": sid, "start": A.local(t0), "end": A.local(t1),
                    "duration_h": round((t1 - t0).total_seconds() / 3600, 1),
                    "depth_in": round(r["event_total_in"], 2), "lumps": int(wet["lump"].sum()),
                    "ongoing": bool(ongoing),
                    "worst": {"label": w["ri"]["label"], "short": A.ri_short(w["ri"]), "rank": A.ri_rank(w["ri"]),
                              "duration": w["display"], "has_range": w["has_range"]} if pfds[gid] else None})
        if not summary_rows:
            continue
        outages = A.county_outages({gid: series[gid].gaps for gid in series}, a, b, min_gauges=OUTAGE_MIN_GAUGES)
        smeta = {"id": sid, "start": A.local(a), "end": A.local(b),
                 "duration_h": round((b - a).total_seconds() / 3600, 1), "ongoing": bool(ongoing)}
        _dump(api / "storm" / sid / "summary.json", {**smeta, "gauges": summary_rows, "outages": outages})
        # stream peaks for this storm (6 h before the rain to 24 h after) + per-gauge series for the detailed view
        if sgauges:
            totals = {x["id"]: x["total_in"] for x in summary_rows}
            near = {sg["id"]: (sg["rain_gauge"], totals.get(sg["rain_gauge"])) for sg in sgauges}
            peaks, sser = streams.storm_peaks(sgauges, a, b, near, now, prev_end, next_start)
            _dump(api / "storm" / sid / "streams.json", peaks)
            smap = {sg["id"]: sg for sg in sgauges}
            for gid, ser in sser.items():
                g = smap[gid]
                _dump(api / "storm" / sid / "stream" / f"{gid}.json",
                      {"id": gid, "name": g["name"], "agency": g.get("agency"), "flood": g.get("flood") or {},
                       "nwps": g.get("nwps"), "dpw": g.get("dpw"), "usgs": g.get("usgs"), "storm": sid,
                       **peaks[gid], **ser})
        wet_rows = [x for x in summary_rows if x["total_in"] >= config.MIN_EVENT_DEPTH_IN]
        top = max(summary_rows, key=lambda x: x["worst_rank"])
        storm_index.append({**smeta, "n_wet": len(wet_rows), "max_total_in": max(x["total_in"] for x in summary_rows),
                            "top": {k: top[k] for k in ("id", "name", "worst_label", "worst_rank", "worst_duration")}})
    storm_index.sort(key=lambda s: s["start"], reverse=True)
    _dump(api / "storms.json", storm_index)
    for gid, lst in gauge_storms.items():
        _dump(api / "gauge" / f"{gid}.json", {"id": gid, "storms": sorted(lst, key=lambda x: x["start"], reverse=True)})

    try:                                         # the forecast area is an extra: it can never stop a rain/stream build
        afd.publish(api)
    except Exception as e:
        print(f"Forecast discussions not published: {type(e).__name__}: {e}")

    status = {"built_utc": pd.Timestamp.now(tz="UTC").isoformat(), "data_as_of_utc": now.isoformat(),
              "collector": {k: st.get(k) for k in ("last_run_utc", "last_mode", "main_page_ok", "last_run_stats",
                                                    "last_sweep_utc", "last_rain_utc")},
              "n_gauges": len(gauges), "n_stream_gauges": len(sgauges), "n_storms": len(storm_index), "n_records": archive.record_count(),
              "archive_start": min((A.local(series[g].record_start) for g in series if series[g].record_start is not None),
                                   default=None),
              "noaa_version": next((p["version"] for p in pfds.values() if p), None),
              "dry_gap_h": DRY_GAP_H, "disclaimer": config.DISCLAIMER,
              "durations": [{"key": k, "display": d, "minutes": m} for k, m, d in config.DURATIONS]}
    _dump(api / "status.json", status)

    if web_dir and Path(web_dir).exists():
        for f in Path(web_dir).iterdir():
            (shutil.copytree if f.is_dir() else shutil.copy2)(f, out / f.name)
        # cache-busting: browsers may cache Pages files ~10 min; versioned URLs make a new deploy load as a
        # matching set (never new HTML with an old script, or vice versa)
        idx = out / "index.html"
        if idx.exists():
            ver = pd.Timestamp.now(tz="UTC").strftime("%Y%m%d%H%M%S")
            html = idx.read_text(encoding="utf-8")
            html = html.replace('src="app.js"', f'src="app.js?v={ver}"').replace('src="forecast.js"', f'src="forecast.js?v={ver}"').replace('href="style.css"', f'href="style.css?v={ver}"')
            idx.write_text(html, encoding="utf-8")
    (out / ".nojekyll").write_text("")
    return {"storms": len(storm_index), "gauges": len(gauges)}
