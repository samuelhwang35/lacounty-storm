"""Local SQLite archive of DPW gauge records (also the long-term archive, phase 2).

Rows are stored exactly as DPW reported them (Report_Time string + values) and de-duplicated,
so DPW's rolling ~season window is preserved locally indefinitely.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone

import pandas as pd

from . import config

DB_PATH = config.DB_PATH
_local = threading.local()
_open_lock = threading.Lock()
_checked: set = set()


def _copy_db(src_path, dst_path):
    """Consistent copy via SQLite's online backup API (includes un-checkpointed WAL content).
    Never copy -wal/-shm files directly: that is what corrupted the first local archive.
    Writes to a temp file and renames, so a half-written copy is never opened."""
    tmp = dst_path.with_name(dst_path.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    src = sqlite3.connect(f"file:{src_path.as_posix()}?mode=ro", uri=True)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    tmp.replace(dst_path)


def _migrate_legacy_location(target):
    """Copy a v1 archive (project/data/rain.db) to the local data folder once."""
    import shutil
    legacy = config.LEGACY_DATA / "rain.db"
    if target.exists() or not legacy.exists():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    _copy_db(legacy, target)
    noaa = config.LEGACY_DATA / "cache" / "noaa"
    if noaa.exists() and not (config.CACHE / "noaa").exists():
        shutil.copytree(noaa, config.CACHE / "noaa")


def _healthy(path) -> bool:
    c = sqlite3.connect(path, timeout=30)
    try:
        return c.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    except sqlite3.DatabaseError:
        return False
    finally:
        c.close()   # always release the handle, or Windows cannot rename a damaged file


def _ensure_healthy(path):
    """Once per process: if the archive is damaged, set it aside (never deleted) and rebuild it
    from the legacy copy if one exists; otherwise start empty and let the collector backfill."""
    if path in _checked or not path.exists():
        _checked.add(path)
        return
    if not _healthy(path):
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        for suffix in ("", "-wal", "-shm"):
            f = path.with_name(path.name + suffix)
            if f.exists():
                f.replace(path.with_name(f"{path.name}{suffix}.damaged-{stamp}"))
        if path == config.DB_PATH:
            _migrate_legacy_location(path)
    _checked.add(path)

SCHEMA = """
CREATE TABLE IF NOT EXISTS gauges(id TEXT PRIMARY KEY, name TEXT, short TEXT, lat REAL, lon REAL, updated_utc TEXT);
-- identity = (gauge, timestamp, increment). DPW's "Accumulated" (acc) is relative to the requested
-- window (season vs 1-day pulls differ), so it is stored for reference only and never used as identity.
CREATE TABLE IF NOT EXISTS records(
  gauge_id TEXT, report_time TEXT, t_utc TEXT, raw TEXT, inc TEXT, acc TEXT,
  PRIMARY KEY(gauge_id, report_time, inc));
CREATE INDEX IF NOT EXISTS rec_g_t ON records(gauge_id, t_utc);
CREATE TABLE IF NOT EXISTS pulls(
  gauge_id TEXT PRIMARY KEY, last_pull_utc TEXT, last_code INTEGER, last_method TEXT,
  last_error TEXT, last_error_utc TEXT, n_rows INTEGER);
CREATE TABLE IF NOT EXISTS polls(
  ts_utc TEXT, gauge_id TEXT, totals TEXT, PRIMARY KEY(ts_utc, gauge_id));
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def conn() -> sqlite3.Connection:
    c = getattr(_local, "c", None)
    if c is None:
        with _open_lock:   # one thread migrates/checks; others wait instead of opening a half-made file
            if DB_PATH == config.DB_PATH:
                _migrate_legacy_location(DB_PATH)
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            _ensure_healthy(DB_PATH)
        c = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=30000")
        _migrate(c)
        c.executescript(SCHEMA)
        c.row_factory = sqlite3.Row
        _local.c = c
    return c


def _migrate(c):
    """v1 archive keyed records on acc too, which duplicated rows across pull windows."""
    row = c.execute("SELECT sql FROM sqlite_master WHERE name='records'").fetchone()
    if row and "inc, acc)" in row[0].replace("\n", " "):
        c.executescript("""
            BEGIN;
            ALTER TABLE records RENAME TO records_v1;
            CREATE TABLE records(gauge_id TEXT, report_time TEXT, t_utc TEXT, raw TEXT, inc TEXT, acc TEXT,
                                 PRIMARY KEY(gauge_id, report_time, inc));
            INSERT OR IGNORE INTO records SELECT gauge_id, report_time, t_utc, raw, inc, acc FROM records_v1;
            DROP TABLE records_v1;
            DROP INDEX IF EXISTS rec_g_t;
            COMMIT;""")


# ---------------------------------------------------------------- gauges / polls
def upsert_gauges(gauges: list[dict]):
    ts = now_utc()
    conn().executemany(
        "INSERT INTO gauges(id,name,short,lat,lon,updated_utc) VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, short=excluded.short, lat=excluded.lat, "
        "lon=excluded.lon, updated_utc=excluded.updated_utc",
        [(g["id"], g["name"], g["short"], g["lat"], g["lon"], ts) for g in gauges])


def gauges() -> list[dict]:
    rows = conn().execute("SELECT id,name,short,lat,lon FROM gauges").fetchall()
    out = [dict(r) for r in rows]
    poll = latest_poll()
    for g in out:
        t = poll["totals"].get(g["id"], {})
        g["season_total_in"] = t.get("season")
        g["totals"] = t
    return out


def insert_poll(totals: dict[str, dict]):
    ts = now_utc()
    conn().executemany("INSERT OR IGNORE INTO polls(ts_utc,gauge_id,totals) VALUES(?,?,?)",
                       [(ts, gid, json.dumps(t)) for gid, t in totals.items()])
    set_meta("last_poll_utc", ts)


def latest_poll() -> dict:
    ts = get_meta("last_poll_utc")
    if not ts:
        return {"ts": None, "totals": {}}
    rows = conn().execute("SELECT gauge_id, totals FROM polls WHERE ts_utc=?", (ts,)).fetchall()
    return {"ts": ts, "totals": {r["gauge_id"]: json.loads(r["totals"]) for r in rows}}


# ---------------------------------------------------------------- records
def _t_utc(report_times: list[str]) -> list[str | None]:
    from .dpw import _localize
    naive = pd.to_datetime(pd.Series(report_times), format="%m/%d/%Y %I:%M:%S %p", errors="coerce")
    ok = naive.notna()
    out = [None] * len(report_times)
    if ok.any():
        t, _, _ = _localize(naive[ok])
        for i, v in zip(naive[ok].index, t):
            out[i] = v.isoformat()
    return out


def insert_rows(gid: str, rows: list[dict]) -> int:
    if not rows:
        return 0
    tu = _t_utc([r.get("Report_Time") for r in rows])
    data = [(gid, r.get("Report_Time"), t, r.get("Raw_Val"), r.get("Rating1_Val"), r.get("Rating2_Val"))
            for r, t in zip(rows, tu) if t is not None]
    c = conn()
    before = c.total_changes
    c.execute("BEGIN")
    c.executemany("INSERT OR IGNORE INTO records(gauge_id,report_time,t_utc,raw,inc,acc) VALUES(?,?,?,?,?,?)", data)
    c.execute("COMMIT")
    return c.total_changes - before


def get_rows(gid: str, since_utc: pd.Timestamp | None = None) -> list[dict]:
    q = "SELECT report_time, raw, inc, acc FROM records WHERE gauge_id=?"
    args: list = [gid]
    if since_utc is not None:
        q += " AND t_utc >= ?"
        args.append(since_utc.isoformat())
    q += " ORDER BY t_utc"
    return [{"Report_Time": r["report_time"], "Raw_Val": r["raw"], "Rating1_Val": r["inc"],
             "Rating2_Val": r["acc"], "DisplayName": None} for r in conn().execute(q, args)]


def latest_record(gid: str) -> dict | None:
    r = conn().execute("SELECT t_utc, acc FROM records WHERE gauge_id=? ORDER BY t_utc DESC LIMIT 1", (gid,)).fetchone()
    return dict(r) if r else None


def inc_sum_since(gid: str, since_iso: str) -> float:
    r = conn().execute("SELECT COALESCE(SUM(CAST(inc AS REAL)),0) FROM records WHERE gauge_id=? AND t_utc > ?",
                       (gid, since_iso)).fetchone()
    return float(r[0] or 0)


def pending_rain(gid: str, totals: dict, poll_ts: str | None) -> bool:
    """DPW's main page shows rain the archive does not have yet.
    Compares DPW's own (nominal) increments, never the window-relative 'Accumulated' column."""
    if not totals or not poll_ts:
        return False
    lr = latest_record(gid)
    if lr is None:
        return False
    poll, last = pd.Timestamp(poll_ts), pd.Timestamp(lr["t_utc"])
    h24 = totals.get("h24")
    if h24 is not None:
        # primary test: DPW's 24-h total vs the archive's 24-h sum (same nominal units).
        # DPW's short windows (30 min / 1 h) lag its own clock, so they are only a fallback.
        archived = inc_sum_since(gid, (poll - pd.Timedelta(hours=24)).isoformat())
        return h24 > archived + 0.015
    if (totals.get("m30") or 0) > 0 and poll - last > pd.Timedelta(minutes=30):
        return True
    return (totals.get("h1") or 0) > 0 and poll - last > pd.Timedelta(minutes=60)


def record_counts() -> dict[str, int]:
    return {r[0]: r[1] for r in conn().execute("SELECT gauge_id, COUNT(*) FROM records GROUP BY gauge_id")}


# ---------------------------------------------------------------- pulls / meta
def set_pull(gid, code=None, method=None, n_rows=None, error=None):
    c = conn()
    if error:
        c.execute("INSERT INTO pulls(gauge_id,last_error,last_error_utc) VALUES(?,?,?) "
                  "ON CONFLICT(gauge_id) DO UPDATE SET last_error=excluded.last_error, last_error_utc=excluded.last_error_utc",
                  (gid, error, now_utc()))
    else:
        c.execute("INSERT INTO pulls(gauge_id,last_pull_utc,last_code,last_method,n_rows,last_error) VALUES(?,?,?,?,?,NULL) "
                  "ON CONFLICT(gauge_id) DO UPDATE SET last_pull_utc=excluded.last_pull_utc, last_code=excluded.last_code, "
                  "last_method=excluded.last_method, n_rows=excluded.n_rows, last_error=NULL",
                  (gid, now_utc(), code, method, n_rows))


def pulls() -> dict[str, dict]:
    return {r["gauge_id"]: dict(r) for r in conn().execute("SELECT * FROM pulls")}


def set_meta(k, v):
    conn().execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


def get_meta(k, default=None):
    r = conn().execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def try_lease(owner: str, ttl_s: int) -> bool:
    """Single-collector lease so the app and the scheduled task never collect at the same time."""
    c = conn()
    c.execute("BEGIN IMMEDIATE")
    try:
        cur = c.execute("SELECT v FROM meta WHERE k='lease'").fetchone()
        now = datetime.now(timezone.utc)
        if cur:
            d = json.loads(cur["v"])
            if d["owner"] != owner and datetime.fromisoformat(d["expires"]) > now:
                c.execute("ROLLBACK")
                return False
        exp = (now + pd.Timedelta(seconds=ttl_s)).isoformat()
        c.execute("INSERT INTO meta(k,v) VALUES('lease',?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                  (json.dumps({"owner": owner, "expires": exp}),))
        c.execute("COMMIT")
        return True
    except Exception:
        c.execute("ROLLBACK")
        raise


def release_lease(owner: str):
    cur = conn().execute("SELECT v FROM meta WHERE k='lease'").fetchone()
    if cur and json.loads(cur["v"])["owner"] == owner:
        conn().execute("DELETE FROM meta WHERE k='lease'")
