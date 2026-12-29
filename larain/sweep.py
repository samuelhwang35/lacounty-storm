"""Polite collector for the GitHub version (runs in GitHub Actions every 30 minutes).

Every request is honest and identical (see net.UA); nothing tries to get past DPW's bot protection.

1. Main page (up to 3 identical attempts, spaced out): DPW intermittently serves an incomplete
   page from one of its servers. When the full page arrives it gives every gauge's rolling totals,
   so only gauges with new rain (or not refreshed in 6 h) are pulled ("targeted" mode).
2. If the full page never arrives: "sweep" mode pulls every gauge, but only every ~25 min while
   it has rained in the last 6 h and every ~3 h otherwise.
3. Missing NOAA tables / gauge elevations are fetched once and committed.
"""
from __future__ import annotations

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pandas as pd

from . import afd, archive, config, dpw, geo, net, noaa, streams

MAIN_ATTEMPTS = 3
MAIN_RETRY_S = 15
ROUTINE_H = 6
RAIN_RECENT_H = 6
SWEEP_RAINY_MIN = 25
SWEEP_DRY_MIN = 170
WORKERS = 2
BUDGET_S = 22 * 60
ELEV_PER_RUN = 5
PUBLISH_AT_LEAST_MIN = 60


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def fetch_main_full() -> list[dict] | None:
    for i in range(MAIN_ATTEMPTS):
        try:
            r = net.get(config.DPW_BASE, timeout=120)
            if r.status_code == 200 and "setRainFallMarker1(map, [" in r.text:
                g = dpw.parse_gauge_list(r.text)
                if len(g) > 100:
                    return g
        except Exception:
            pass
        if i < MAIN_ATTEMPTS - 1:
            time.sleep(MAIN_RETRY_S)
    return None


def plan(gauges: list[dict], st: dict, main: list[dict] | None, now: pd.Timestamp, force=False):
    """Return (mode, [(gid, since)])."""
    gst = st.get("gauges", {})

    def since_for(gid):
        last = gst.get(gid, {}).get("last_pull_utc")
        if not last or archive.latest_record_utc(gid) is None:
            return None                                    # backfill: whole season
        return pd.Timestamp(last) - pd.Timedelta(hours=1)

    if main is not None:
        totals = {g["id"]: g.get("totals") or {} for g in main}
        todo = []
        for g in gauges:
            gid = g["id"]
            last = gst.get(gid, {}).get("last_pull_utc")
            stale = not last or now - pd.Timestamp(last) > pd.Timedelta(hours=ROUTINE_H)
            h24 = totals.get(gid, {}).get("h24")
            pending = h24 is not None and h24 > archive.inc_sum_since(gid, now - pd.Timedelta(hours=24)) + 0.015
            if force or stale or pending:
                todo.append((gid, since_for(gid)))
        return "targeted", todo

    last_sweep = st.get("last_sweep_utc")
    rained = st.get("last_rain_utc") and now - pd.Timestamp(st["last_rain_utc"]) < pd.Timedelta(hours=RAIN_RECENT_H)
    interval = pd.Timedelta(minutes=SWEEP_RAINY_MIN if rained else SWEEP_DRY_MIN)
    if force or not last_sweep or now - pd.Timestamp(last_sweep) >= interval:
        return "sweep", [(g["id"], since_for(g["id"])) for g in gauges]
    return "waiting", []


def run(force=False) -> dict:
    t0 = time.time()
    now = _now()
    st = archive.state()
    st.setdefault("gauges", {})
    gauges = archive.gauges()

    main = fetch_main_full()
    if main:
        def sig(gs):
            return {(g["id"], g["name"], g["short"], round(g["lat"], 5), round(g["lon"], 5)) for g in gs}
        if sig(main) != sig(gauges):          # gauges added/removed/renamed/moved
            archive.save_gauges(main)
            gauges = archive.gauges()
    mode, todo = plan(gauges, st, main, now, force)

    stats = {"new_rows": 0, "pulled": 0, "errors": 0}

    def one(item):
        gid, since = item
        if time.time() - t0 > BUDGET_S:
            return gid, None, "time budget reached"
        try:
            d = dpw.fetch_gauge_rows(gid, since, use_cache=False)
            return gid, d["rows"], None
        except Exception as e:
            return gid, None, f"{type(e).__name__}: {e}"

    with ThreadPoolExecutor(max_workers=WORKERS) as ex:
        for gid, rows, err in ex.map(one, todo):
            g = st["gauges"].setdefault(gid, {})
            if err:
                if err != "time budget reached":
                    stats["errors"] += 1
                    g.update(last_error=err[:300], last_error_utc=now.isoformat())
                continue
            stats["new_rows"] += archive.append_rows(gid, rows)
            stats["pulled"] += 1
            g.update(last_pull_utc=_now().isoformat(), last_error=None)
            tips = [r for r in rows if (r.get("Rating1_Val") or "0") not in ("0", "0.0", "")]
            if tips:
                from .store import _t_utc
                last_tip = max(t for t in _t_utc([r["Report_Time"] for r in tips]) if t)
                g["last_tip_utc"] = max(g.get("last_tip_utc") or "", last_tip)

    tips = [g.get("last_tip_utc") for g in st["gauges"].values() if g.get("last_tip_utc")]
    if tips:
        st["last_rain_utc"] = max(tips)
    if mode == "sweep":
        st["last_sweep_utc"] = now.isoformat()
    # stream gauges (stage + flow): own cadence and budget; a failure never blocks the rain archive
    try:
        stats.update(streams.collect(st, now))
    except Exception as e:
        stats["stream_errors"] = stats.get("stream_errors", 0) + 1
        st.setdefault("streams", {})["fatal"] = f"{type(e).__name__}: {e}"[:300]
    # NWS forecast discussions: last and separate, so a failure never touches rain or stream data
    try:
        stats.update(afd.collect(st))
    except Exception as e:
        stats["afd_errors"] = 1
        st.setdefault("afd", {})["last_error"] = f"{type(e).__name__}: {e}"[:300]
    # publish (rebuild + deploy) only when there is new data, or at least hourly so the site's
    # freshness stamp stays honest; runs every 10 min otherwise just check and exit quietly
    last_pub = st.get("last_publish_utc")
    publish = force or stats["new_rows"] > 0 or stats.get("stream_rows", 0) > 0 or stats.get("afd_new", 0) > 0 or not last_pub or \
        now - pd.Timestamp(last_pub) >= pd.Timedelta(minutes=PUBLISH_AT_LEAST_MIN)
    if publish:
        st["last_publish_utc"] = now.isoformat()
    st.update(last_run_utc=now.isoformat(), last_mode=mode, main_page_ok=bool(main),
              last_run_stats={**stats, "planned": len(todo), "seconds": round(time.time() - t0)})

    fill_static_inputs(gauges)
    archive.save_state(st)
    return st["last_run_stats"] | {"mode": mode, "main_page_ok": bool(main), "publish": publish}


def fill_static_inputs(gauges):
    """NOAA tables and elevations change essentially never: fetch any missing ones once."""
    for g in gauges:
        if archive.noaa_text(g["id"]) is None:
            try:
                archive.save_noaa_text(g["id"], noaa.fetch_pfds_text(g["lat"], g["lon"]))
            except Exception:
                pass
    # USGS elevation lookups can be slow or fail: at most a few per run, so runs stay short.
    elev = archive.elevations()
    missing = [g for g in gauges if g["id"] not in elev][:ELEV_PER_RUN]
    changed = False
    for g in missing:
        v = geo.elevation_ft(g["lat"], g["lon"])
        if v is not None:
            elev[g["id"]] = v
            changed = True
    if changed:
        archive.save_elevations(elev)


def write_github_output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")
