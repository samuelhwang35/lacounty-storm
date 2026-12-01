"""Background collector: keeps the local archive current so lookups never wait on DPW.

Each cycle (default every 5 min):
  1. Poll DPW's main page (~0.5 s): every gauge's rolling totals.
  2. Plan pulls, in priority order:
       0 = new rain (main page shows recent rain / a 24-h total the archive does not have yet)
       1 = backfill (gauge never pulled)
       2 = routine refresh (last pull > 6 h ago, keeps heartbeats/gap detection intact)
  3. Pull detailed records (~30 s each, 2 workers) until the cycle budget is used.
A lease in the DB ensures only one collector (app or scheduled task) runs at a time.
"""
from __future__ import annotations

import json
import os
import queue
import socket
import threading
import time
from datetime import datetime, timezone

import pandas as pd

from . import config, dpw, store

POLL_S = 300
LEASE_TTL_S = 900
WORKERS = 2                  # leaves one DPW slot free for on-demand refreshes
RAIN_REPULL_MIN = 8
ROUTINE_H = 6
ERROR_BACKOFF_MIN = 15


class Collector:
    def __init__(self, owner: str | None = None):
        self.owner = owner or f"{socket.gethostname()}:{os.getpid()}"
        self._stop = threading.Event()
        self.thread = None
        self.state = {"status": "idle", "owner": self.owner, "last_cycle_utc": None, "pulled_last_cycle": 0,
                      "due_last_cycle": 0, "errors_last_cycle": 0, "last_error": None, "in_flight": []}

    # ------------------------------------------------------------- pieces
    def poll(self) -> list[dict]:
        gauges = dpw.fetch_main_page()
        store.upsert_gauges(gauges)
        store.insert_poll({g["id"]: g["totals"] for g in gauges})
        return gauges

    def plan(self, gauges: list[dict], poll_ts: str | None = None) -> list[tuple]:
        pulls = store.pulls()
        now = pd.Timestamp.now(tz="UTC")
        poll_ts = poll_ts or store.get_meta("last_poll_utc")
        due = []
        for g in gauges:
            gid = g["id"]
            p = pulls.get(gid) or {}
            if p.get("last_error_utc") and (not p.get("last_pull_utc") or p["last_error_utc"] > p["last_pull_utc"]):
                if now - pd.Timestamp(p["last_error_utc"]) < pd.Timedelta(minutes=ERROR_BACKOFF_MIN):
                    continue
            latest = store.latest_record(gid)
            if not p.get("last_pull_utc") or latest is None:
                due.append((1, g.get("distance", 0), gid, None, "backfill"))
                continue
            last = pd.Timestamp(p["last_pull_utc"])
            age = now - last
            raining = store.pending_rain(gid, g.get("totals") or {}, poll_ts)
            since = last - pd.Timedelta(hours=1)
            if raining and age > pd.Timedelta(minutes=RAIN_REPULL_MIN):
                due.append((0, 0, gid, since, "new rain"))
            elif age > pd.Timedelta(hours=ROUTINE_H):
                due.append((2, 0, gid, since, "routine"))
        due.sort(key=lambda d: (d[0], d[1]))
        return due

    def pull(self, gid: str, since=None) -> dict:
        try:
            d = dpw.fetch_gauge_rows(gid, since, use_cache=False)
            n_new = store.insert_rows(gid, d["rows"])
            store.set_pull(gid, d.get("code"), d.get("method"), len(d["rows"]))
            return {"gauge_id": gid, "ok": True, "rows": len(d["rows"]), "new": n_new}
        except Exception as e:
            store.set_pull(gid, error=f"{type(e).__name__}: {e}")
            return {"gauge_id": gid, "ok": False, "error": str(e),
                    "manual_import": isinstance(e, dpw.ManualImportRequired)}

    # ------------------------------------------------------------- cycle
    def cycle(self, budget_s: float = POLL_S) -> dict:
        if not store.try_lease(self.owner, LEASE_TTL_S):
            self.state["status"] = "standby (another collector holds the lease)"
            return self.state
        self.state["status"] = "polling"
        try:
            gauges = self.poll()
        except Exception as e:
            self.state.update(status="error", last_error=f"main page: {e}")
            return self.state
        due = self.plan(gauges)
        self.state.update(status="collecting", due_last_cycle=len(due), pulled_last_cycle=0, errors_last_cycle=0,
                          last_cycle_utc=datetime.now(timezone.utc).isoformat())
        q: queue.Queue = queue.Queue()
        for d in due:
            q.put(d)
        deadline = time.time() + budget_s

        def worker():
            while time.time() < deadline and not self._stop.is_set():
                try:
                    _, _, gid, since, _reason = q.get_nowait()
                except queue.Empty:
                    return
                self.state["in_flight"].append(gid)
                r = self.pull(gid, since)
                self.state["in_flight"].remove(gid)
                self.state["pulled_last_cycle"] += 1
                if not r["ok"]:
                    self.state["errors_last_cycle"] += 1
                    self.state["last_error"] = f"{gid}: {r['error']}"
                store.try_lease(self.owner, LEASE_TTL_S)

        threads = [threading.Thread(target=worker, daemon=True) for _ in range(WORKERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.state["status"] = "idle"
        return self.state

    def run_forever(self):
        seed_from_json_cache()
        while not self._stop.is_set():
            t0 = time.time()
            try:
                self.cycle(POLL_S)
            except Exception as e:  # never let the thread die
                self.state.update(status="error", last_error=str(e))
            self._stop.wait(max(5.0, POLL_S - (time.time() - t0)))
        store.release_lease(self.owner)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.thread = threading.Thread(target=self.run_forever, name="collector", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()


def seed_from_json_cache():
    """One-time import of gauge pages fetched by v1's JSON cache into the archive."""
    if store.get_meta("seeded_json_cache"):
        return
    folder = config.CACHE / "gauges"
    for p in folder.glob("*.json") if folder.exists() else []:
        try:
            d = json.loads(p.read_text())
            store.insert_rows(d["gauge_id"], d["rows"])
            pulls = store.pulls().get(d["gauge_id"]) or {}
            if not pulls.get("last_pull_utc") or pulls["last_pull_utc"] < d["fetched_at"]:
                store.conn().execute(
                    "INSERT INTO pulls(gauge_id,last_pull_utc,last_code,last_method,n_rows) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(gauge_id) DO UPDATE SET last_pull_utc=excluded.last_pull_utc",
                    (d["gauge_id"], d["fetched_at"], d.get("code"), d.get("method"), len(d["rows"])))
        except Exception:
            continue
    store.set_meta("seeded_json_cache", store.now_utc())


COLLECTOR = Collector()
