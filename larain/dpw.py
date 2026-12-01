"""LA County DPW rain-gauge access and record conditioning.

Fetch tiers (CONTEXT.md):
  1. plain requests (browser UA)
  2. Playwright headless Chromium, if installed, reading the same embedded JSON
  3. ManualImportRequired -> user exports from DPW in their browser and imports the file
A CAPTCHA is never bypassed: it raises ManualImportRequired.
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

import numpy as np
import pandas as pd

from . import config, net


class ManualImportRequired(Exception):
    def __init__(self, msg, gauge_id=None):
        super().__init__(msg)
        self.gauge_id = gauge_id


_dpw_sem = threading.BoundedSemaphore(config.DPW_CONCURRENCY)


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------
def _is_captcha(text: str) -> bool:
    t = text.lower()
    return "captcha" in t and ("incapsula" in t or "imperva" in t or "hcaptcha" in t or "recaptcha" in t)


def _fetch_playwright(url: str, why: str = "") -> str:
    try:
        from playwright.sync_api import sync_playwright  # optional dependency
    except ImportError as e:
        raise ManualImportRequired(
            f"DPW request failed ({why or 'no data in response'}); the headless-browser fallback is not "
            "installed (pip install playwright; playwright install chromium).") from e
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(user_agent=net.UA)
            page.goto(config.DPW_BASE, wait_until="domcontentloaded", timeout=120_000)
            page.goto(url, wait_until="domcontentloaded", timeout=config.DPW_TIMEOUT_S * 1000)
            html = page.content()
        finally:
            browser.close()
    if _is_captcha(html):
        raise ManualImportRequired("DPW presented a CAPTCHA to the headless browser.")
    return html


def fetch_dpw(url: str, must_contain: str) -> tuple[str, str]:
    """Return (html, method). Raises ManualImportRequired if every tier fails."""
    with _dpw_sem:
        err = None
        try:
            r = net.get(url, timeout=config.DPW_TIMEOUT_S)
            if r.status_code == 200 and must_contain in r.text:
                return r.text, "requests"
            if _is_captcha(r.text):
                raise ManualImportRequired("DPW presented a CAPTCHA.")
            err = f"HTTP {r.status_code}, expected content missing"
        except ManualImportRequired:
            raise
        except Exception as e:  # network error, timeout
            err = str(e)
        html = _fetch_playwright(url, err)
        if must_contain not in html:
            raise ManualImportRequired(f"DPW page did not contain data (requests: {err}).")
        return html, "playwright"


# ---------------------------------------------------------------------------
# Gauge list
# ---------------------------------------------------------------------------
_MARKER_RE = re.compile(
    r'setRainFallMarker1\(map, \[([-\d.]+)\], \[([-\d.]+)\], markerDisplayText, '
    r'viewDurationURL, \["([^"]*)"\]\)')
_ID_RE = re.compile(r'ViewDuration\?id=" \+ "(\d+)"')
_DISP_RE = re.compile(r'markerDisplayText = \["([^"]*)"\]')
_SEASON_RE = re.compile(r'num == 100\)\s*hrNum \+= \["([^"]*)"\]')
_TOTAL_RE = re.compile(r'num == (\d+)\)\s*hrNum \+= \["([^"]*)"\]')
# DPW main-page rolling totals: duration code -> key
TOTAL_KEYS = {"15": "m15", "30": "m30", "1": "h1", "3": "h3", "6": "h6", "12": "h12", "24": "h24",
              "2": "d2", "33": "d3", "4": "d4", "7": "d7", "99": "avg", "100": "season"}


def _js_str(s: str) -> str:
    """Decode JavaScript string escapes in names (e.g. 'Brown\\u0027s Canyon')."""
    try:
        return json.loads('"' + s + '"')
    except ValueError:
        return s


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_gauge_list(html: str) -> list[dict]:
    gauges, seen, prev = [], set(), 0
    for m in _MARKER_RE.finditer(html):
        seg = html[prev:m.start()]
        prev = m.end()
        ids = _ID_RE.findall(seg)
        if not ids:
            continue
        gid = ids[-1]
        if gid in seen:
            continue
        seen.add(gid)
        disp = _DISP_RE.findall(seg)
        season = _SEASON_RE.findall(seg)
        totals = {TOTAL_KEYS[c]: _num(v) for c, v in _TOTAL_RE.findall(seg) if c in TOTAL_KEYS}
        gauges.append({
            "totals": totals,
            "id": gid,
            "name": _js_str(m.group(3)).strip(),
            "short": _js_str(disp[-1] if disp else m.group(3)).strip(),
            "lat": float(m.group(1)),
            "lon": float(m.group(2)),
            "season_total_in": _num(season[-1]) if season else None,
        })
    return gauges


_gauge_list_lock = threading.Lock()


def get_gauge_list(force=False) -> tuple[list[dict], str]:
    """Return (gauges, fetched_at ISO). Falls back to the last good cached list."""
    path = config.CACHE / "gauges.json"
    with _gauge_list_lock:
        cached = None
        if path.exists():
            cached = json.loads(path.read_text())
            age = time.time() - cached.get("ts", 0)
            if not force and age < config.GAUGE_LIST_TTL_S:
                return cached["gauges"], cached["fetched_at"]
        try:
            html, _ = fetch_dpw(config.DPW_BASE, "setRainFallMarker1")
            gauges = parse_gauge_list(html)
            if len(gauges) < 20:
                raise ValueError(f"only {len(gauges)} gauges parsed")
            fetched = datetime.now(timezone.utc).isoformat()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"ts": time.time(), "fetched_at": fetched, "gauges": gauges}))
            return gauges, fetched
        except Exception:
            if cached:
                return cached["gauges"], cached["fetched_at"] + " (cached; refresh failed)"
            raise


# ---------------------------------------------------------------------------
# Gauge records
# ---------------------------------------------------------------------------
def extract_data_json(html: str) -> list[dict]:
    i = html.find('"Data":[')
    if i < 0:
        raise ValueError("no Data array in DPW page")
    j = i + len('"Data":')
    depth, in_str, esc = 0, False, False
    for k in range(j, len(html)):
        c = html[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return json.loads(html[j:k + 1])
    raise ValueError("unterminated Data array")


KEEP = ("Report_Time", "Raw_Val", "Rating1_Val", "Rating2_Val", "DisplayName")


def slim_rows(rows: list[dict]) -> list[dict]:
    return [{k: r.get(k) for k in KEEP} for r in rows]


def duration_code_for(since_utc: pd.Timestamp | None) -> int:
    """Smallest DPW duration code whose look-back covers `since_utc`."""
    if since_utc is None:
        return 100
    now = pd.Timestamp.now(tz="UTC")
    need_days = (now - since_utc).total_seconds() / 86400 + 0.25
    for code, days in config.DPW_DURATION_DAYS:
        if days is None or days >= need_days:
            return code
    return 100


_rec_lock = threading.Lock()


def _cache_path(gid, code):
    return config.CACHE / "gauges" / f"{gid}_{code}.json"


def fetch_main_page() -> list[dict]:
    """Fast (~0.5 s): all gauges with metadata and current rolling totals."""
    html, _ = fetch_dpw(config.DPW_BASE, "setRainFallMarker1")
    gauges = parse_gauge_list(html)
    if len(gauges) < 20:
        raise ValueError(f"only {len(gauges)} gauges parsed from DPW main page")
    return gauges


def fetch_gauge_rows(gid: str, since_utc: pd.Timestamp | None = None, use_cache: bool = True) -> dict:
    """Return {"rows": [...], "fetched_at": iso, "method": str, "code": int}.
    Uses a 15-minute disk cache; a fresh longer-look-back cache satisfies shorter requests."""
    code = duration_code_for(since_utc)
    order = [c for c, _ in config.DPW_DURATION_DAYS]
    usable = order[order.index(code):]
    for c in (usable if use_cache else []):
        p = _cache_path(gid, c)
        if p.exists():
            d = json.loads(p.read_text())
            if time.time() - d["ts"] < config.GAUGE_CACHE_TTL_S or d.get("method") == "manual":
                return d
    url = f"{config.DPW_BASE}Home/ViewDuration?id={gid}&duration={code}"
    try:
        html, method = fetch_dpw(url, '"Data":[')
    except ManualImportRequired as e:
        e.gauge_id = gid
        raise
    rows = slim_rows(extract_data_json(html))
    d = {"ts": time.time(), "fetched_at": datetime.now(timezone.utc).isoformat(),
         "method": method, "code": code, "gauge_id": gid, "rows": rows}
    p = _cache_path(gid, code)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d))
    return d


def import_manual_export(gid: str, filename: str, content: bytes) -> dict:
    """Import DPW 'Export to Excel' (or CSV) output: Date/Time, Incremental (in), Accumulated (in)."""
    if filename.lower().endswith((".xlsx", ".xls")):
        df = pd.read_excel(io.BytesIO(content))
    else:
        df = pd.read_csv(io.BytesIO(content))
    cols = {c: str(c).lower() for c in df.columns}
    tcol = next((c for c, l in cols.items() if "date" in l or "time" in l), None)
    icol = next((c for c, l in cols.items() if "increment" in l), None)
    acol = next((c for c, l in cols.items() if "accum" in l), None)
    if tcol is None or icol is None:
        raise ValueError("expected columns 'Date/Time' and 'Incremental (in)'")
    rows = []
    for _, r in df.iterrows():
        t = pd.to_datetime(r[tcol])
        if pd.isna(t):
            continue
        rows.append({"Report_Time": t.strftime("%m/%d/%Y %I:%M:%S %p"), "Raw_Val": None,
                     "Rating1_Val": str(r[icol]), "Rating2_Val": str(r[acol]) if acol else None,
                     "DisplayName": None})
    d = {"ts": time.time(), "fetched_at": datetime.now(timezone.utc).isoformat(),
         "method": "manual", "code": 100, "gauge_id": gid, "rows": rows,
         "source_file": filename}
    p = _cache_path(gid, 100)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(d))
    return d


# ---------------------------------------------------------------------------
# Conditioning: rows -> tip series with bucket size, lumps, gaps
# ---------------------------------------------------------------------------
@dataclass
class GaugeSeries:
    gauge_id: str
    df: pd.DataFrame                 # columns: t (UTC), inc, acc, raw, tips, depth, prev_t, gap_min, lump, ambiguous, nonexistent
    bucket_in: float | None          # true bucket size, None if no tips in record
    nominal_in: float | None
    record_start: pd.Timestamp | None
    record_end: pd.Timestamp | None
    gaps: list = field(default_factory=list)    # [(start, end)] intervals with no records > HEARTBEAT_GAP_MIN
    lumps: list = field(default_factory=list)   # [(start, end, depth, tips)]
    notes: list = field(default_factory=list)


def _localize(naive: pd.Series):
    """Localize DPW naive Pacific timestamps. Ambiguous (fall-back) times are taken as
    the earlier (PDT) instant, which makes adjacent gaps longer and spreads lumps
    more conservatively. Nonexistent (spring-forward) times are shifted forward."""
    s = pd.DatetimeIndex(naive)
    amb_flags = np.zeros(len(s), dtype=bool)
    try:
        loc = s.tz_localize(config.TZ, ambiguous="raise", nonexistent="raise")
        non_flags = np.zeros(len(s), dtype=bool)
    except Exception:
        loc_nat = s.tz_localize(config.TZ, ambiguous="NaT", nonexistent="NaT")
        amb_or_non = np.asarray(loc_nat.isna()) & ~np.asarray(s.isna())
        loc = s.tz_localize(config.TZ, ambiguous=np.ones(len(s), dtype=bool),
                            nonexistent="shift_forward")
        # distinguish: a time that exists twice vs. not at all
        shifted = s.tz_localize(config.TZ, ambiguous=np.ones(len(s), dtype=bool),
                                nonexistent="NaT")
        non_flags = amb_or_non & np.asarray(shifted.isna())
        amb_flags = amb_or_non & ~non_flags
    return loc.tz_convert("UTC"), amb_flags, non_flags


def infer_bucket(inc: np.ndarray, total_acc: float | None, raw_diff: np.ndarray | None = None):
    """Pick the bucket size. Preferred: DPW's tip counter (Raw_Val) - nominal inches per counted tip
    is 0.01 for 0.01-in buckets and 0.04 for 1-mm buckets. Fallback (no counter, e.g. manual
    imports): the size consistent with the increments and the accumulated total."""
    wet = inc[inc > 0]
    if wet.size == 0:
        return None, None
    if raw_diff is not None:
        m = (inc > 0) & np.isfinite(raw_diff) & (raw_diff > 0) & (raw_diff < 50)
        if m.sum() >= 3:
            per_tip = float(np.median(inc[m] / raw_diff[m]))
            return (0.03937, 0.04) if per_tip > 0.025 else (0.01, 0.01)
    best = None
    for true_b, nominal in config.BUCKETS.items():
        tips = np.round(wet / nominal)
        if np.any(tips < 1) or np.any(np.abs(wet - tips * nominal) > 0.0051):
            continue
        pred = tips.sum() * true_b
        err = abs(pred - total_acc) if total_acc is not None else 0.0
        if best is None or err < best[0]:
            best = (err, true_b, nominal)
    if best is None:  # unexpected increments: fall back to 0.01 resolution
        return 0.01, 0.01
    return best[1], best[2]


def condition(gid: str, rows: list[dict]) -> GaugeSeries:
    if not rows:
        return GaugeSeries(gid, pd.DataFrame(), None, None, None, None, notes=["No records returned."])
    df = pd.DataFrame(rows)
    naive = pd.to_datetime(df["Report_Time"], format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    df = df.loc[naive.notna()].copy()
    naive = naive[naive.notna()]
    t, amb, non = _localize(naive)
    df["t"] = t
    df["ambiguous"] = amb
    df["nonexistent"] = non
    df["inc"] = pd.to_numeric(df["Rating1_Val"], errors="coerce").fillna(0.0)
    df["acc"] = pd.to_numeric(df.get("Rating2_Val"), errors="coerce")
    df["raw"] = pd.to_numeric(df.get("Raw_Val"), errors="coerce")
    # identity is (time, increment): 'Accumulated' is relative to the requested window and differs
    # between season and short pulls of the same record, so it must not make rows look distinct.
    df = df.sort_values("t", kind="stable").drop_duplicates(subset=["t", "inc"]).reset_index(drop=True)

    # accumulated total (fallback for bucket inference only; water-year resets handled)
    acc = df["acc"].to_numpy()
    total_acc = None
    if np.isfinite(acc).any():
        d = np.diff(acc[np.isfinite(acc)])
        total_acc = float(np.where(d < -0.005, 0, d).clip(min=0).sum())
    raw = df["raw"].to_numpy(dtype=float)
    raw_diff = np.concatenate([[np.nan], np.diff(raw)]) if np.isfinite(raw).sum() >= 2 else None
    bucket, nominal = infer_bucket(df["inc"].to_numpy(), total_acc, raw_diff)
    notes = []
    if bucket is None:
        df["tips"] = 0
        df["depth"] = 0.0
    else:
        df["tips"] = np.round(df["inc"] / nominal).astype(int).clip(lower=0)
        df["depth"] = df["tips"] * bucket
        if bucket > 0.02:
            notes.append("1 mm (0.0394 in) bucket: short-duration depths resolve only in ~0.04-in steps; "
                         "DPW's rounded 0.04-in increments were corrected to 0.0394 in.")

    df["prev_t"] = df["t"].shift(1)
    df["gap_min"] = (df["t"] - df["prev_t"]).dt.total_seconds() / 60.0
    df["lump"] = (df["tips"] >= 2) & (df["gap_min"] > config.LUMP_GAP_MIN)

    gaps = [(r.prev_t, r.t) for r in df.itertuples() if pd.notna(r.gap_min) and r.gap_min > config.HEARTBEAT_GAP_MIN]
    lumps = [(r.prev_t, r.t, float(r.depth), int(r.tips)) for r in df.itertuples() if r.lump]
    if df["ambiguous"].any():
        notes.append("Record contains ambiguous fall-back DST timestamps (interpreted as PDT).")
    if df["nonexistent"].any():
        notes.append("Record contains spring-forward DST timestamps that do not exist (shifted forward).")
    return GaugeSeries(gid, df, bucket, nominal, df["t"].iloc[0], df["t"].iloc[-1], gaps, lumps, notes)
