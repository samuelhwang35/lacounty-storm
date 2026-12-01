"""Git-friendly public archive (the GitHub version's database).

Layout (all under data/ in the repository):
  gauges.json                     gauge metadata (id, name, short, lat, lon)
  records/<gauge>/<YYYY-MM>.csv   rows exactly as DPW reported them, one file per gauge per UTC month,
                                  append-only and de-duplicated on (report_time, inc); sorted by time so
                                  new data shows up as appended lines (small git diffs)
  noaa/<gauge>.txt                NOAA Atlas 14 PDS table text at the gauge (fetched once)
  elev.json                       gauge elevations (ft, USGS EPQS)
  state.json                      collector state (last pulls, errors, mode)
"""
from __future__ import annotations

import csv
import json
import os
from pathlib import Path

import pandas as pd

from . import config

DATA = Path(os.environ.get("LARAIN_REPO_DATA") or config.ROOT / "data")
RECORDS = DATA / "records"
NOAA = DATA / "noaa"
FIELDS = ["report_time", "t_utc", "raw", "inc", "acc"]


def _read_json(p: Path, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def _write_json(p: Path, obj, indent=1):
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=indent, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def gauges() -> list[dict]:
    return _read_json(DATA / "gauges.json", [])


def save_gauges(gs: list[dict]):
    keep = ("id", "name", "short", "lat", "lon")
    _write_json(DATA / "gauges.json", sorted(({k: g[k] for k in keep} for g in gs), key=lambda g: g["id"]))


def state() -> dict:
    return _read_json(DATA / "state.json", {"gauges": {}})


def save_state(s: dict):
    _write_json(DATA / "state.json", s)


def elevations() -> dict:
    return _read_json(DATA / "elev.json", {})


def save_elevations(e: dict):
    _write_json(DATA / "elev.json", e)


def noaa_text(gid: str) -> str | None:
    p = NOAA / f"{gid}.txt"
    return p.read_text(encoding="utf-8") if p.exists() else None


def save_noaa_text(gid: str, text: str):
    NOAA.mkdir(parents=True, exist_ok=True)
    (NOAA / f"{gid}.txt").write_text(text, encoding="utf-8")


# ---------------------------------------------------------------- records
def _month_files(gid: str) -> list[Path]:
    d = RECORDS / gid
    return sorted(d.glob("*.csv")) if d.exists() else []


def _read_month(p: Path) -> list[dict]:
    with p.open(newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _write_month(p: Path, rows: list[dict]):
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(rows, key=lambda r: (r["t_utc"], r["report_time"], r["inc"]))
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, lineterminator="\n")
        w.writeheader()
        w.writerows({k: r.get(k) or "" for k in FIELDS} for r in rows)
    tmp.replace(p)


def to_dpw_rows(rows: list[dict]) -> list[dict]:
    return [{"Report_Time": r["report_time"], "Raw_Val": r["raw"] or None, "Rating1_Val": r["inc"],
             "Rating2_Val": r["acc"] or None, "DisplayName": None} for r in rows]


def load_rows(gid: str, since_utc: pd.Timestamp | None = None) -> list[dict]:
    """Rows in DPW format (what dpw.condition expects), sorted by time."""
    out = []
    min_month = since_utc.strftime("%Y-%m") if since_utc is not None else None
    for p in _month_files(gid):
        if min_month and p.stem < min_month:
            continue
        out.extend(_read_month(p))
    if since_utc is not None:
        s = since_utc.isoformat()
        out = [r for r in out if r["t_utc"] >= s]
    out.sort(key=lambda r: r["t_utc"])
    return to_dpw_rows(out)


def append_rows(gid: str, dpw_rows: list[dict]) -> int:
    """Merge DPW rows into the monthly files. Identity = (report_time, inc): DPW's 'Accumulated'
    is relative to the requested window, so it never makes two rows distinct. Returns new-row count."""
    from .store import _t_utc
    if not dpw_rows:
        return 0
    tu = _t_utc([r.get("Report_Time") for r in dpw_rows])
    by_month: dict[str, list[dict]] = {}
    for r, t in zip(dpw_rows, tu):
        if t is None:
            continue
        by_month.setdefault(t[:7], []).append({"report_time": r.get("Report_Time"), "t_utc": t,
                                               "raw": r.get("Raw_Val") or "", "inc": str(r.get("Rating1_Val") or "0"),
                                               "acc": r.get("Rating2_Val") or ""})
    new = 0
    for month, rows in by_month.items():
        p = RECORDS / gid / f"{month}.csv"
        existing = _read_month(p) if p.exists() else []
        keys = {(r["report_time"], r["inc"]) for r in existing}
        added = []
        for r in rows:
            k = (r["report_time"], r["inc"])
            if k not in keys:
                keys.add(k)
                added.append(r)
        if added:
            _write_month(p, existing + added)
            new += len(added)
    return new


def inc_sum_since(gid: str, since_utc: pd.Timestamp) -> float:
    s = since_utc.isoformat()
    total = 0.0
    for p in _month_files(gid)[-2:]:
        for r in _read_month(p):
            if r["t_utc"] > s:
                try:
                    total += float(r["inc"])
                except ValueError:
                    pass
    return total


def latest_record_utc(gid: str) -> str | None:
    files = _month_files(gid)
    for p in reversed(files):
        rows = _read_month(p)
        if rows:
            return max(r["t_utc"] for r in rows)
    return None


def record_count() -> int:
    n = 0
    for p in RECORDS.glob("*/*.csv") if RECORDS.exists() else []:
        with p.open(encoding="utf-8") as f:
            n += max(0, sum(1 for _ in f) - 1)
    return n
