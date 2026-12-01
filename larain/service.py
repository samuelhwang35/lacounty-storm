"""Orchestration: data providers (local archive / snapshot), site overview, analysis,
on-demand refresh, snapshots, storm map, status."""
from __future__ import annotations

import json
import re
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from . import analysis as A
from . import config, dpw, geo, noaa, store
from .collector import COLLECTOR

EVENT_LOOKBACK_DAYS = 400       # events listed from the archive
REFRESH_IF_OLDER_MIN = 60       # a gauge's archive older than this gets a background refresh


class CacheMiss(Exception):
    pass


def _nkey(lat, lon):
    return f"{lat:.4f}_{lon:.4f}"


# ---------------------------------------------------------------------------
# Providers
# ---------------------------------------------------------------------------
class StoreProvider:
    """Reads gauge records from the local archive (instant). Records what it used for snapshots."""
    mode = "live"

    def __init__(self):
        self.rec = {"gauge_list": None, "gauges": {}, "noaa": {}, "elev": {}}
        self._lock = threading.Lock()
        self._pulls = store.pulls()

    def now(self):
        return pd.Timestamp.now(tz="UTC")

    def gauge_list(self):
        g = store.gauges()
        if not g:  # very first run: one fast main-page poll
            COLLECTOR.poll()
            g = store.gauges()
        self.rec["gauge_list"] = {"gauges": g, "fetched_at": store.get_meta("last_poll_utc")}
        return g

    def gauge_rows(self, gid, since=None):
        since = since if since is not None else self.now() - pd.Timedelta(days=EVENT_LOOKBACK_DAYS)
        rows = store.get_rows(gid, since)
        if not rows:
            raise CacheMiss(f"gauge {gid} not yet in the local archive")
        p = self._pulls.get(gid) or {}
        d = {"rows": rows, "fetched_at": p.get("last_pull_utc"), "method": "local archive", "gauge_id": gid}
        with self._lock:
            self.rec["gauges"][gid] = d
        return d

    def as_of(self, gid):
        p = self._pulls.get(gid) or {}
        return pd.Timestamp(p["last_pull_utc"]) if p.get("last_pull_utc") else None

    def pfds(self, lat, lon):
        t = noaa.fetch_pfds_text(lat, lon)
        with self._lock:
            self.rec["noaa"][_nkey(lat, lon)] = t
        return noaa.parse_pfds(t)

    def elevation(self, lat, lon):
        v = geo.elevation_ft(lat, lon)
        with self._lock:
            self.rec["elev"][_nkey(lat, lon)] = v
        return v


class SnapshotProvider:
    mode = "snapshot"

    def __init__(self, folder: Path):
        self.folder = folder
        self.params = json.loads((folder / "params.json").read_text())
        raw = folder / "raw"
        self._gl = json.loads((raw / "gauge_list.json").read_text())
        self._elev = json.loads((raw / "elev.json").read_text()) if (raw / "elev.json").exists() else {}
        self.raw = raw

    def now(self):
        return pd.Timestamp(self.params["analyzed_at"])

    def as_of(self, gid):
        return self.now()

    def gauge_list(self):
        return self._gl["gauges"]

    def gauge_rows(self, gid, since=None):
        p = self.raw / "gauges" / f"{gid}.json"
        if not p.exists():
            raise CacheMiss(f"gauge {gid} not in snapshot")
        return json.loads(p.read_text())

    def pfds(self, lat, lon):
        p = self.raw / "noaa" / f"{_nkey(lat, lon)}.txt"
        if not p.exists():
            raise noaa.NoaaError("NOAA table not in snapshot")
        return noaa.parse_pfds(p.read_text())

    def elevation(self, lat, lon):
        return self._elev.get(_nkey(lat, lon))


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _ranked_gauges(provider, lat, lon):
    out = [{**g, "distance_mi": round(geo.haversine_mi(lat, lon, g["lat"], g["lon"]), 2)}
           for g in provider.gauge_list()]
    out.sort(key=lambda g: g["distance_mi"])
    return out


def _load_series(provider, gids, since=None):
    """Condition gauges from the provider. Returns {gid: (GaugeSeries|None, meta)}."""
    out = {}
    for gid in gids:
        try:
            d = provider.gauge_rows(gid, since)
            out[gid] = (dpw.condition(gid, d["rows"]), {"fetched_at": d.get("fetched_at"), "method": d.get("method")})
        except CacheMiss as e:
            out[gid] = (None, {"error": str(e), "missing": True})
        except Exception as e:
            out[gid] = (None, {"error": f"{type(e).__name__}: {e}"})
    return out


def freshness(gids) -> dict:
    """Per gauge: last pull, latest record, whether DPW shows rain newer than the archive."""
    pulls = store.pulls()
    poll = store.latest_poll()
    totals = poll["totals"]
    now = pd.Timestamp.now(tz="UTC")
    out = {}
    for gid in gids:
        p = pulls.get(gid) or {}
        latest = store.latest_record(gid)
        pending = store.pending_rain(gid, totals.get(gid) or {}, poll["ts"])
        last = p.get("last_pull_utc")
        age_min = (now - pd.Timestamp(last)).total_seconds() / 60 if last else None
        out[gid] = {"last_pull_utc": last, "age_min": round(age_min, 1) if age_min is not None else None,
                    "latest_record_utc": latest["t_utc"] if latest else None, "pending_rain": pending,
                    "missing": latest is None, "error": p.get("last_error"),
                    "needs_refresh": latest is None or pending or (age_min is not None and age_min > REFRESH_IF_OLDER_MIN)}
    return out


def _gauge_ok(gs, as_of):
    """Gauge was reporting when last pulled (its latest record is close to the pull time)."""
    if gs is None or gs.df.empty or gs.record_end is None:
        return False
    ref = as_of if as_of is not None else pd.Timestamp.now(tz="UTC")
    return (ref - gs.record_end) <= pd.Timedelta(hours=config.STALE_H)


def site_warnings(lat, lon, nearest_mi):
    w = []
    if not geo.in_la_bbox(lat, lon) or nearest_mi > 10:
        w.append("Site may be outside LA County. Only LA County DPW gauges are used; closer gauges "
                 "operated by other agencies may exist.")
    if nearest_mi > config.FAR_MI:
        w.append(f"Nearest DPW gauge is {nearest_mi:.1f} mi away; rainfall at the site may differ substantially.")
    return w


# ---------------------------------------------------------------------------
# site overview (instant, from the archive)
# ---------------------------------------------------------------------------
def site_overview(lat, lon, dry_gap_h=config.DEFAULT_DRY_GAP_H, provider=None):
    provider = provider or StoreProvider()
    ranked = _ranked_gauges(provider, lat, lon)
    candidates = ranked[: config.N_GAUGES + 4]
    loaded = _load_series(provider, [g["id"] for g in candidates])
    fresh = freshness([g["id"] for g in candidates])
    chosen, skipped = [], []
    for g in candidates:
        gs, meta = loaded[g["id"]]
        f = fresh[g["id"]]
        ok = _gauge_ok(gs, provider.as_of(g["id"]))
        entry = {"id": g["id"], "name": g["name"], "short": g["short"], "lat": g["lat"], "lon": g["lon"],
                 "distance_mi": g["distance_mi"], "ok": ok, "meta": meta, "fresh": f,
                 "record_end": A.local(gs.record_end) if gs is not None else None,
                 "bucket_in": gs.bucket_in if gs is not None else None}
        # a gauge not yet archived is kept (the refresh will fill it); a dead/offline gauge is skipped
        if not ok and not f["missing"]:
            skipped.append(entry)
            continue
        chosen.append(entry)
        if len(chosen) >= config.N_GAUGES:
            break
    chosen += skipped[: max(0, config.N_GAUGES - len(chosen))]
    primary = next((c for c in chosen if c["ok"]), None)
    events = []
    if primary:
        gs, _ = loaded[primary["id"]]
        try:
            pf = provider.pfds(primary["lat"], primary["lon"])
        except Exception:
            pf = None
        as_of = provider.as_of(primary["id"]) or provider.now()
        for e in reversed(A.split_events(gs, dry_gap_h)):
            ej = A.event_json(e)
            r = A.analyze_gauge(gs, e["start"], e["end"], pf, as_of)
            w = r.get("worst")
            if w and pf:   # quick-look severity for the event list
                ej["worst"] = {"label": w["ri"]["label"], "short": A.ri_short(w["ri"]), "rank": A.ri_rank(w["ri"]),
                               "duration": w["duration"], "has_range": w["has_range"]}
            events.append(ej)
    return {
        "site": {"lat": lat, "lon": lon},
        "gauges": chosen,
        "primary_id": primary["id"] if primary else None,
        "events": events,
        "warnings": site_warnings(lat, lon, ranked[0]["distance_mi"]),
        "needs_refresh": [c["id"] for c in chosen if c["fresh"]["needs_refresh"]],
        "dry_gap_h": dry_gap_h,
    }


# ---------------------------------------------------------------------------
# on-demand refresh (live DPW pull into the archive, ~30-40 s)
# ---------------------------------------------------------------------------
def refresh(gauge_ids: list[str]) -> dict:
    pulls = store.pulls()
    def one(gid):
        p = pulls.get(gid) or {}
        since = pd.Timestamp(p["last_pull_utc"]) - pd.Timedelta(hours=1) if p.get("last_pull_utc") and \
            store.latest_record(gid) else None
        return COLLECTOR.pull(gid, since)
    with ThreadPoolExecutor(max_workers=config.DPW_CONCURRENCY) as ex:
        results = list(ex.map(one, gauge_ids))
    return {"results": results, "fresh": freshness(gauge_ids),
            "manual_import_needed": [r["gauge_id"] for r in results if r.get("manual_import")]}


# ---------------------------------------------------------------------------
# full analysis (instant, from the archive)
# ---------------------------------------------------------------------------
def analyze(lat, lon, ev_start, ev_end, gauge_ids, provider=None, label="", dry_gap_h=config.DEFAULT_DRY_GAP_H,
            save=True):
    provider = provider or StoreProvider()
    now = provider.now()
    ev_start = A.parse_local(ev_start) if isinstance(ev_start, str) else ev_start
    ev_end = A.parse_local(ev_end) if isinstance(ev_end, str) else ev_end
    if ev_end <= ev_start:
        raise ValueError("Event end must be after start")
    ranked = {g["id"]: g for g in _ranked_gauges(provider, lat, lon)}
    gauge_ids = [g for g in gauge_ids if g in ranked]
    since = ev_start - pd.Timedelta(minutes=config.PAD_MIN) - pd.Timedelta(days=1)
    loaded = _load_series(provider, gauge_ids, since)
    fresh = freshness(gauge_ids) if provider.mode == "live" else {}

    site_elev = provider.elevation(lat, lon)
    try:
        site_pfds, site_pfds_err = provider.pfds(lat, lon), None
    except Exception as e:
        site_pfds, site_pfds_err = None, str(e)

    gauges = []
    for gid in gauge_ids:
        g = ranked[gid]
        gs, meta = loaded[gid]
        entry = {"id": gid, "name": g["name"], "short": g["short"], "lat": g["lat"], "lon": g["lon"],
                 "distance_mi": g["distance_mi"], "meta": meta, "fresh": fresh.get(gid)}
        if gs is None:
            entry.update(error=meta.get("error"), missing=meta.get("missing", False))
            gauges.append(entry)
            continue
        try:
            gp = provider.pfds(g["lat"], g["lon"])
        except Exception as e:
            gp = None
            entry["pfds_error"] = str(e)
        entry["pfds"] = gp
        entry["elev_ft"] = provider.elevation(g["lat"], g["lon"])
        as_of = provider.as_of(gid) or now
        entry.update(A.analyze_gauge(gs, ev_start, ev_end, gp, as_of))
        if site_elev is not None and entry["elev_ft"] is not None and \
                abs(site_elev - entry["elev_ft"]) > config.ELEV_DIFF_FT:
            entry["flags"].append({"level": "warn", "msg": (
                f"Gauge elevation ({entry['elev_ft']:.0f} ft) differs from the site ({site_elev:.0f} ft) by more "
                f"than {config.ELEV_DIFF_FT:.0f} ft.")})
        if g["distance_mi"] > config.FAR_MI:
            entry["flags"].append({"level": "warn", "msg": f"Gauge is {g['distance_mi']:.1f} mi from the site."})
        f = fresh.get(gid)
        if f and f["pending_rain"]:
            entry["flags"].append({"level": "info", "msg": "DPW shows newer rain at this gauge than the local archive; "
                                                           "a refresh is in progress or recommended."})
        gauges.append(entry)

    valid = [g for g in gauges if g.get("durations")]
    for g in valid:
        others = [o["event_total_in"] for o in valid if o is not g]
        if len(others) >= 2:
            med = float(pd.Series(others).median())
            if med >= 0.2 and g["event_total_in"] < 0.3 * med:
                g["flags"].append({"level": "warn", "msg": (
                    f"Event total ({g['event_total_in']:.2f} in) is far below nearby gauges (median {med:.2f} in): "
                    "possible clogged gauge or very localized rain.")})
            elif med >= 0.1 and g["event_total_in"] > 3 * med:
                g["flags"].append({"level": "warn", "msg": (
                    f"Event total ({g['event_total_in']:.2f} in) is far above nearby gauges (median {med:.2f} in).")})
    outages = A.county_outages({gid: loaded[gid][0].gaps for gid in gauge_ids if loaded[gid][0] is not None},
                               ev_start, ev_end)

    primary = valid[0] if valid else None
    headline = None
    if primary:
        d = {x["duration"]: x for x in primary["durations"]}
        p_gs = loaded[primary["id"]][0]
        ongoing = (now - ev_end) < pd.Timedelta(hours=dry_gap_h) or \
            (p_gs.record_end - ev_end) < pd.Timedelta(hours=dry_gap_h)
        headline = {
            "gauge_id": primary["id"], "gauge_name": primary["name"], "distance_mi": primary["distance_mi"],
            "event_total_in": primary["event_total_in"], "event_total_excl_in": primary["event_total_excl_in"],
            "peak15": d.get("15-min"), "peak60": d.get("60-min"), "d24": d.get("24-hr"),
            "worst": primary.get("worst"), "ongoing": bool(ongoing),
        }

    result = {
        "label": label,
        "analyzed_at": now.isoformat(),
        "mode": provider.mode,
        "site": {"lat": lat, "lon": lon, "elev_ft": site_elev, "pfds": site_pfds, "pfds_error": site_pfds_err},
        "event": {"start": A.local(ev_start), "end": A.local(ev_end),
                  "start_label": A.local_label(ev_start), "end_label": A.local_label(ev_end),
                  "duration_h": round((ev_end - ev_start).total_seconds() / 3600, 1)},
        "headline": headline,
        "gauges": gauges,
        "site_warnings": site_warnings(lat, lon, min(g["distance_mi"] for g in ranked.values())),
        "outages": outages,
        "disclaimer": config.DISCLAIMER,
        "noaa_version": (site_pfds or (primary or {}).get("pfds") or {}).get("version"),
        "needs_refresh": [gid for gid, f in fresh.items() if f["needs_refresh"]],
    }
    if save and provider.mode == "live":
        params = {"lat": lat, "lon": lon, "event_start": A.local(ev_start), "event_end": A.local(ev_end),
                  "gauge_ids": gauge_ids, "label": label, "dry_gap_h": dry_gap_h, "analyzed_at": now.isoformat()}
        result["snapshot"] = save_snapshot(provider, params, result)
    return result


# ---------------------------------------------------------------------------
# snapshots
# ---------------------------------------------------------------------------
def _slug(s):
    s = re.sub(r"[^A-Za-z0-9]+", "-", s or "").strip("-")
    return s[:40] or "analysis"


def save_snapshot(provider: StoreProvider, params: dict, result: dict) -> str:
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = config.SNAPSHOTS / f"{ts}_{_slug(params.get('label'))}"
    raw = folder / "raw"
    (raw / "gauges").mkdir(parents=True, exist_ok=True)
    (raw / "noaa").mkdir(parents=True, exist_ok=True)
    (folder / "params.json").write_text(json.dumps(params, indent=2))
    (folder / "results.json").write_text(json.dumps(result, indent=2, default=str))
    (raw / "gauge_list.json").write_text(json.dumps(provider.rec["gauge_list"], indent=2))
    for gid, d in provider.rec["gauges"].items():
        (raw / "gauges" / f"{gid}.json").write_text(json.dumps(d))
    for k, t in provider.rec["noaa"].items():
        (raw / "noaa" / f"{k}.txt").write_text(t)
    (raw / "elev.json").write_text(json.dumps(provider.rec["elev"], indent=2))
    return folder.name


def list_snapshots():
    out = []
    if not config.SNAPSHOTS.exists():
        return out
    for f in sorted(config.SNAPSHOTS.iterdir(), reverse=True):
        p = f / "params.json"
        if p.exists():
            out.append({"name": f.name, **json.loads(p.read_text())})
    return out


def snapshot_folder(name: str) -> Path:
    f = (config.SNAPSHOTS / name).resolve()
    if config.SNAPSHOTS.resolve() not in f.parents or not (f / "params.json").exists():
        raise FileNotFoundError(name)
    return f


def rerun_snapshot(name: str):
    folder = snapshot_folder(name)
    prov = SnapshotProvider(folder)
    p = prov.params
    res = analyze(p["lat"], p["lon"], p["event_start"], p["event_end"], p["gauge_ids"], provider=prov,
                  label=p.get("label", ""), dry_gap_h=p.get("dry_gap_h", config.DEFAULT_DRY_GAP_H), save=False)
    res["snapshot"] = name
    return res


def zip_snapshot(name: str) -> Path:
    folder = snapshot_folder(name)
    out = config.CACHE / "zips" / name
    out.parent.mkdir(parents=True, exist_ok=True)
    return Path(shutil.make_archive(str(out), "zip", folder))


# ---------------------------------------------------------------------------
# storm map (all gauges, from the archive - seconds, not minutes)
# ---------------------------------------------------------------------------
def storm_map(ev_start: str, ev_end: str) -> dict:
    s, e = A.parse_local(ev_start), A.parse_local(ev_end)
    prov = StoreProvider()
    gl = prov.gauge_list()
    since = s - pd.Timedelta(minutes=config.PAD_MIN) - pd.Timedelta(days=1)
    results, missing = [], []

    def one(g):
        try:
            d = prov.gauge_rows(g["id"], since)
        except CacheMiss:
            missing.append(g["id"])
            return None
        gs = dpw.condition(g["id"], d["rows"])
        try:
            pf = prov.pfds(g["lat"], g["lon"])
        except Exception:
            pf = None
        r = A.analyze_gauge(gs, s, e, pf, prov.as_of(g["id"]) or prov.now())
        if not r.get("durations"):
            missing.append(g["id"])
            return None
        w = r["worst"]
        return {"id": g["id"], "name": g["name"], "lat": g["lat"], "lon": g["lon"],
                "total_in": r.get("event_total_in"), "worst_duration": w["duration"],
                "worst_label": w["ri"]["label"], "worst_rank": A.ri_rank(w["ri"]),
                "worst_excl_label": w["ri_excl"]["label"], "has_range": w["has_range"],
                "flags": [f["msg"] for f in r["flags"]]}

    with ThreadPoolExecutor(max_workers=4) as ex:   # NOAA tables are cached after the first run
        results = [r for r in ex.map(one, gl) if r]
    return {"event": {"start": A.local(s), "end": A.local(e)}, "results": results, "missing": missing,
            "total": len(gl)}


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------
def status() -> dict:
    counts = store.record_counts()
    pulls = store.pulls()
    gl = store.gauges()
    now = pd.Timestamp.now(tz="UTC")
    ages = [(now - pd.Timestamp(p["last_pull_utc"])).total_seconds() / 60 for p in pulls.values() if p.get("last_pull_utc")]
    lease = store.get_meta("lease")
    return {
        "gauges_total": len(gl),
        "gauges_archived": sum(1 for g in gl if counts.get(g["id"])),
        "records": sum(counts.values()),
        "last_poll_utc": store.get_meta("last_poll_utc"),
        "median_age_min": round(float(pd.Series(ages).median()), 1) if ages else None,
        "collector": COLLECTOR.state,
        "lease": json.loads(lease) if lease else None,
    }
