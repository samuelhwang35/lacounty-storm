"""Storm-event analysis: event splitting, sliding-window maxima, recurrence intervals, QC.

Conventions
- All math in UTC on a 1-minute grid; display in Pacific time.
- A row with one tip is placed at its timestamp. A row with k>=2 tips represents rain
  somewhere in (previous record, this record]; it is spread evenly over that interval.
  If that interval is longer than LUMP_GAP_MIN it is a "lump" of unknown timing and the
  maxima are also computed with the lump excluded, giving a range.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import pandas as pd

from . import config
from .dpw import GaugeSeries

MIN = pd.Timedelta(minutes=1)


# ---------------------------------------------------------------------------
# time helpers
# ---------------------------------------------------------------------------
def local(ts: pd.Timestamp | None) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    return ts.tz_convert(config.TZ).isoformat()


def local_label(ts: pd.Timestamp | None) -> str | None:
    if ts is None or pd.isna(ts):
        return None
    t = ts.tz_convert(config.TZ)
    return t.strftime("%b %d, %Y %I:%M %p ") + t.tzname()


def parse_local(s: str) -> pd.Timestamp:
    """Parse an ISO string; naive strings are Pacific local time."""
    t = pd.Timestamp(s)
    if t.tzinfo is None:
        t = t.tz_localize(config.TZ, ambiguous=True, nonexistent="shift_forward")
    return t.tz_convert("UTC")


def _overlap_min(a: pd.Timestamp, b: pd.Timestamp, intervals) -> float:
    tot = 0.0
    for s, e in intervals:
        lo, hi = max(a, s), min(b, e)
        if hi > lo:
            tot += (hi - lo).total_seconds() / 60
    return tot


# ---------------------------------------------------------------------------
# minute grid
# ---------------------------------------------------------------------------
@dataclass
class Grid:
    start: pd.Timestamp       # time of index 0 (minute floor)
    depth: np.ndarray         # in per minute
    lump: np.ndarray          # bool: minute lies inside a lump interval
    nodata: np.ndarray        # bool: minute lies inside a telemetry gap

    def idx(self, t: pd.Timestamp) -> int:
        return int((t - self.start) // MIN)

    def time(self, i: int) -> pd.Timestamp:
        return self.start + i * MIN


def build_grid(gs: GaugeSeries, start: pd.Timestamp, end: pd.Timestamp, mode: str = "spread") -> Grid:
    """mode: 'spread' (lumps spread evenly) or 'exclude' (lumps dropped)."""
    start = start.floor("min")
    n = max(1, int((end - start) // MIN) + 1)
    depth = np.zeros(n)
    lump = np.zeros(n, dtype=bool)
    nodata = np.zeros(n, dtype=bool)
    g = Grid(start, depth, lump, nodata)
    for s, e in gs.gaps:
        i0, i1 = max(0, g.idx(s) + 1), min(n, g.idx(e))
        if i1 > i0:
            nodata[i0:i1] = True
    df = gs.df
    if df.empty:
        return g
    sel = df[(df["tips"] > 0) & (df["t"] > start - pd.Timedelta(days=3)) & (df["t"] <= end + pd.Timedelta(days=3))]
    for r in sel.itertuples():
        i = g.idx(r.t)
        if r.tips == 1 or pd.isna(r.prev_t):
            if 0 <= i < n:
                depth[i] += r.depth
            continue
        a, b = g.idx(r.prev_t) + 1, i + 1          # minutes in (prev_t, t]
        a, b = min(a, b - 1), b
        lo, hi = max(a, 0), min(b, n)
        if r.lump:
            if hi > lo:
                lump[lo:hi] = True
            if mode == "exclude":
                continue
        if hi > lo:
            depth[lo:hi] += r.depth / (b - a)      # only the in-grid share is added
    return g


def _rolling(arr: np.ndarray, w: int) -> np.ndarray:
    cs = np.concatenate([[0.0], np.cumsum(arr)])
    if w >= len(arr):
        return np.array([cs[-1]])
    return cs[w:] - cs[:-w]


# ---------------------------------------------------------------------------
# recurrence interval
# ---------------------------------------------------------------------------
def _nice(t: float) -> str:
    if t < 10:
        return f"{t:.1f}"
    if t < 100:
        return f"{t:.0f}"
    return f"{round(t, -1):,.0f}"


def aep_pct(t: float) -> float:
    """Annual exceedance probability (%) for a NOAA partial-duration return period T: 1 - e^(-1/T)."""
    return 100.0 * (1.0 - math.exp(-1.0 / t))


def recurrence(depth: float, row: list[float]) -> dict:
    """Log-log interpolation of ARI from a PFDS depth row (ARIs 1..1000)."""
    aris = config.ARIS
    out = {"value": None, "lo": None, "hi": None, "pct_1yr": None, "label": None}
    if depth is None or row is None:
        out["label"] = "n/a"
        return out
    out["pct_1yr"] = round(100 * depth / row[0], 0) if row[0] > 0 else None
    if depth < row[0]:
        out["label"] = "< 1-yr"
        out["hi"] = 1
        return out
    if depth >= row[-1]:
        out["label"] = "> 1000-yr" if depth > row[-1] else "≈ 1000-yr"
        out["lo"] = 1000
        out["value"] = 1000.0
        return out
    for i in range(len(row) - 1):
        d0, d1 = row[i], row[i + 1]
        if d0 <= depth < d1:
            t0, t1 = aris[i], aris[i + 1]
            f = (math.log(depth) - math.log(d0)) / (math.log(d1) - math.log(d0))
            t = math.exp(math.log(t0) + f * (math.log(t1) - math.log(t0)))
            out.update(value=round(t, 2), lo=t0, hi=t1, aep_pct=round(aep_pct(t), 2), label=f"≈ {_nice(t)}-yr")
            return out
    out["label"] = "n/a"
    return out


def ri_short(ri: dict) -> str:
    """Compact label: '≈ 3.1-yr', '< 1-yr', '> 1000-yr'."""
    if ri.get("value") is not None and ri.get("lo") is not None and ri["value"] < 1000:
        return f"≈ {_nice(ri['value'])}-yr"
    return ri.get("label") or "n/a"


def ri_rank(ri: dict) -> float:
    """Sort key: interpolated ARI, or fraction of 1-yr depth when below 1-yr."""
    if ri.get("value") is not None:
        return ri["value"]
    if ri.get("pct_1yr") is not None:
        return ri["pct_1yr"] / 100.0 * 0.999
    return -1.0


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------
def split_events(gs: GaugeSeries, dry_gap_h: float = config.DEFAULT_DRY_GAP_H,
                 min_depth: float = config.MIN_EVENT_DEPTH_IN) -> list[dict]:
    df = gs.df
    if df.empty or gs.bucket_in is None:
        return []
    dry = pd.Timedelta(hours=dry_gap_h)
    periods = []
    for r in df[df["tips"] > 0].itertuples():
        s = r.t if (r.tips == 1 or pd.isna(r.prev_t)) else r.prev_t
        periods.append([s, r.t, float(r.depth), int(r.tips), bool(r.lump)])
    periods.sort(key=lambda p: p[1])
    events = []
    cur = None
    for p in periods:
        if cur is None:
            cur = {"start": p[0], "end": p[1], "depth": p[2], "tips": p[3], "lumps": int(p[4]), "merged_gap": False}
            continue
        gap = p[0] - cur["end"]
        merge = gap <= pd.Timedelta(0)
        if not merge:
            confirmed = gap - pd.Timedelta(minutes=_overlap_min(cur["end"], p[0], gs.gaps))
            if confirmed < dry:
                merge = True
                if gap >= dry:
                    cur["merged_gap"] = True
        if merge:
            cur["end"] = max(cur["end"], p[1])
            cur["start"] = min(cur["start"], p[0])
            cur["depth"] += p[2]
            cur["tips"] += p[3]
            cur["lumps"] += int(p[4])
        else:
            events.append(cur)
            cur = {"start": p[0], "end": p[1], "depth": p[2], "tips": p[3], "lumps": int(p[4]), "merged_gap": False}
    if cur:
        events.append(cur)
    out = []
    for e in events:
        if e["depth"] + 1e-9 < min_depth:
            continue
        after = gs.record_end - e["end"]
        confirmed_after = after - pd.Timedelta(minutes=_overlap_min(e["end"], gs.record_end, gs.gaps))
        e["ongoing"] = confirmed_after < dry
        out.append(e)
    for k, e in enumerate(out):
        e["id"] = k
    return out


def event_json(e: dict) -> dict:
    hrs = (e["end"] - e["start"]).total_seconds() / 3600
    fmt_in = lambda t: t.tz_convert(config.TZ).strftime("%Y-%m-%dT%H:%M")
    return {"id": e["id"], "start": local(e["start"]), "end": local(e["end"]),
            # minute-resolution inputs that still contain every tip (floor start, ceil end)
            "start_input": fmt_in(e["start"].floor("min")), "end_input": fmt_in(e["end"].ceil("min")),
            "start_label": local_label(e["start"]), "end_label": local_label(e["end"]),
            "duration_h": round(hrs, 1), "depth_in": round(e["depth"], 2), "lumps": e["lumps"],
            "merged_across_gap": e["merged_gap"], "ongoing": e["ongoing"]}


# ---------------------------------------------------------------------------
# per-gauge window analysis
# ---------------------------------------------------------------------------
def _dst_change(a: pd.Timestamp, b: pd.Timestamp) -> bool:
    return a.tz_convert(config.TZ).utcoffset() != b.tz_convert(config.TZ).utcoffset()


def analyze_gauge(gs: GaugeSeries, ev_start: pd.Timestamp, ev_end: pd.Timestamp,
                  pfds: dict | None, now: pd.Timestamp) -> dict:
    res = {"gauge_id": gs.gauge_id, "bucket_in": gs.bucket_in, "flags": [], "notes": list(gs.notes),
           "record_start": local(gs.record_start), "record_end": local(gs.record_end)}
    if gs.df.empty or gs.record_start is None:
        res["flags"].append({"level": "error", "msg": "No records for this gauge."})
        res["durations"] = []
        return res
    if gs.record_end < ev_start or gs.record_start > ev_end:
        res["flags"].append({"level": "error", "msg": "Gauge record does not cover the event window."})
        res["durations"] = []
        return res

    # The grid is padded by the longest duration so a window may START before the storm (e.g. a 48-hr
    # window around a 20-hr storm), but only rain INSIDE the storm window counts: rain from a neighbouring
    # storm never leaks into this storm's totals.
    g_start = max(ev_start - pd.Timedelta(minutes=config.PAD_MIN), gs.record_start)
    g_end = min(ev_end + pd.Timedelta(minutes=config.PAD_MIN), gs.record_end)
    gs_ = build_grid(gs, g_start, g_end, "spread")
    gx_ = build_grid(gs, g_start, g_end, "exclude")
    n = len(gs_.depth)
    es = max(0, gs_.idx(ev_start))
    ee = min(n - 1, gs_.idx(ev_end))
    for grid in (gs_, gx_):                       # storm-only rain
        grid.depth[:es] = 0.0
        grid.depth[ee + 1:] = 0.0
    record_short = bool(gs.record_start > ev_start or gs.record_end < ev_end)

    total = float(gs_.depth[es:ee + 1].sum())
    total_x = float(gx_.depth[es:ee + 1].sum())
    res["event_total_in"] = round(total, 3)
    res["event_total_excl_in"] = round(total_x, 3)

    durs = []
    for label, w, display in config.DURATIONS:
        row = pfds["depth_in"].get(label) if pfds else None
        out = {"duration": label, "display": display, "minutes": w}
        for key, grid in (("", gs_), ("_excl", gx_)):
            sums = _rolling(grid.depth, w)
            if len(sums) == 1:
                k_lo, k_hi = 0, 0
            else:
                k_lo, k_hi = max(0, es - w + 1), min(ee, len(sums) - 1)
            seg = sums[k_lo:k_hi + 1]
            # among tied maxima take the latest start, i.e. the window that begins at the first
            # contributing tip (reads naturally: "24 hr starting 3:56 AM")
            k = (k_lo + len(seg) - 1 - int(np.argmax(seg[::-1] >= seg.max() - 1e-9))) if seg.size else 0
            d = float(sums[k]) if sums.size else 0.0
            ws, we = grid.time(k), grid.time(min(k + w, n))
            out["depth_in" + key] = round(d, 3)
            out["ri" + key] = recurrence(d, row)
            if key == "":
                out["intensity_inhr"] = round(d / (w / 60), 2)
                out["window_start"] = local(ws)
                out["window_end"] = local(we)
                out["window_label"] = f"{local_label(ws)} – {local_label(we)}"
                sl = slice(k, min(k + w, n))
                out["touches_lump"] = bool(grid.lump[sl].any())
                out["touches_gap"] = bool(grid.nodata[sl].any())
                out["incomplete"] = record_short
        out["has_range"] = abs(out["depth_in"] - out["depth_in_excl"]) > 1e-6
        durs.append(out)
    res["durations"] = durs
    if durs:
        worst = max(durs, key=lambda d: ri_rank(d["ri"]))
        res["worst"] = {"duration": worst["duration"], "display": worst["display"], "ri": worst["ri"],
                        "ri_excl": worst["ri_excl"], "has_range": worst["has_range"], "touches_lump": worst["touches_lump"]}

    # hyetograph (15-min bins, spread mode) over the storm window only
    h0, h1 = es, ee + 1
    seg = gs_.depth[h0:h1]
    lseg = gs_.lump[h0:h1]
    bins = []
    cum = 0.0
    for b in range(0, len(seg), 15):
        d = float(seg[b:b + 15].sum())
        cum += d
        bins.append({"t": local(gs_.time(h0 + b)), "depth_in": round(d, 3), "cum_in": round(cum, 3),
                     "lump": bool(lseg[b:b + 15].any())})
    res["hyetograph"] = bins

    # ---- QC flags
    flags = res["flags"]
    lumps = [l for l in gs.lumps if l[1] > ev_start and l[0] < ev_end]
    if lumps:
        biggest = max(lumps, key=lambda l: l[2])
        flags.append({"level": "warn", "msg": (
            f"{len(lumps)} delayed 'lump' report(s) near this event (largest {biggest[2]:.2f} in arriving "
            f"{local_label(biggest[1])} after a {((biggest[1]-biggest[0]).total_seconds()/60):.0f}-min gap). "
            "Their timing is unknown; affected durations are shown as a range.")})
    gap_min = _overlap_min(ev_start, ev_end, gs.gaps)
    if gap_min > 0:
        flags.append({"level": "warn", "msg": f"{gap_min/60:.1f} h of missing telemetry inside the event window."})
    burst = _rolling(gs_.depth, 5).max() if n >= 5 else 0
    if burst > config.BURST_5MIN_IN:
        flags.append({"level": "warn", "msg": f"Implausible burst: {burst:.2f} in within 5 minutes."})
    if _dst_change(ev_start, ev_end):
        flags.append({"level": "info", "msg": "A daylight-saving change falls inside the analysis window; "
                                              "DPW timestamps near it may be ambiguous."})
    if record_short:
        flags.append({"level": "warn", "msg": "This gauge's record does not cover the whole storm window; totals may be incomplete."})
    if (now - gs.record_end) > pd.Timedelta(hours=config.STALE_H):
        flags.append({"level": "warn", "msg": f"Gauge has not reported since {local_label(gs.record_end)} (offline?)."})
    if gs.bucket_in is None:
        flags.append({"level": "info", "msg": "No rain recorded in this gauge's record; bucket size unknown."})
    return res


def county_outages(per_gauge_gaps: dict, ev_start, ev_end, min_gauges=2) -> list[str]:
    """Gaps (inside window) shared by >= min_gauges gauges -> likely system-wide telemetry outage."""
    items = []
    for gid, gaps in per_gauge_gaps.items():
        for s, e in gaps:
            if e > ev_start and s < ev_end:
                items.append((gid, s, e))
    msgs, used = [], set()
    for i, (g1, s1, e1) in enumerate(items):
        if i in used:
            continue
        group = {g1}
        for j, (g2, s2, e2) in enumerate(items):
            if j != i and g2 != g1 and s2 < e1 and s1 < e2:
                group.add(g2)
                used.add(j)
        if len(group) >= min_gauges:
            msgs.append(f"Telemetry gap {local_label(s1)} – {local_label(e1)} appears at {len(group)} gauges "
                        "(likely a DPW system-wide outage, not a gauge fault).")
    return msgs
