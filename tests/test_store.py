import pandas as pd
import pytest

from larain import collector, store


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "rain.db")
    monkeypatch.setattr(store._local, "c", None, raising=False)
    yield
    c = getattr(store._local, "c", None)
    if c:
        c.close()
    store._local.c = None


def rows(*items):
    return [{"Report_Time": t, "Raw_Val": None, "Rating1_Val": str(i), "Rating2_Val": str(a)} for t, i, a in items]


def test_insert_dedup_and_range(tmp_db):
    r = rows(("11/19/2026 1:00:00 AM", 0, 0.0), ("11/19/2026 1:10:00 AM", 0.01, 0.01), ("11/19/2026 2:00:00 AM", 0, 0.01))
    assert store.insert_rows("g1", r) == 3
    assert store.insert_rows("g1", r) == 0                     # duplicates ignored
    got = store.get_rows("g1", pd.Timestamp("2026-11-19T09:05:00Z"))   # 1:05 AM PST
    assert [x["Report_Time"] for x in got] == ["11/19/2026 1:10:00 AM", "11/19/2026 2:00:00 AM"]
    assert store.latest_record("g1")["acc"] == "0.01"


def test_window_relative_acc_does_not_duplicate(tmp_db):
    # the same record fetched with a season window and a 1-day window: acc differs, identity does not
    season = rows(("11/30/2026 6:43:21 PM", 0.01, 3.30), ("11/30/2026 7:00:58 PM", 0, 3.30))
    day = rows(("11/30/2026 6:43:21 PM", 0.01, 0.38), ("11/30/2026 7:00:58 PM", 0, 0.38))
    store.insert_rows("g", season)
    assert store.insert_rows("g", day) == 0
    assert len(store.get_rows("g")) == 2


def test_copy_db_includes_uncheckpointed_wal(tmp_path):
    import sqlite3
    src = tmp_path / "src.db"
    c = sqlite3.connect(src)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA wal_autocheckpoint=0")
    c.execute("CREATE TABLE t(x)")
    c.executemany("INSERT INTO t VALUES(?)", [(i,) for i in range(5000)])
    c.commit()                                  # rows live only in the -wal file while c stays open
    assert (tmp_path / "src.db-wal").stat().st_size > 0
    dst = tmp_path / "dst.db"
    store._copy_db(src, dst)
    d = sqlite3.connect(dst)
    assert d.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert d.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 5000
    d.close(); c.close()


def test_damaged_archive_is_set_aside(tmp_path, monkeypatch):
    bad = tmp_path / "rain.db"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00" * 4000)   # garbage that claims to be SQLite
    monkeypatch.setattr(store, "_checked", set())
    store._ensure_healthy(bad)
    assert not bad.exists()
    assert list(tmp_path.glob("rain.db.damaged-*"))


def test_lease_excludes_second_collector(tmp_db):
    assert store.try_lease("app", 60)
    assert not store.try_lease("task", 60)
    store.release_lease("app")
    assert store.try_lease("task", 60)


def test_plan_priorities(tmp_db):
    store.insert_rows("dry", rows(("11/19/2026 1:00:00 AM", 0, 1.0)))
    store.insert_rows("wet", rows(("11/19/2026 1:00:00 AM", 0, 1.0)))
    store.set_pull("dry", 24, "requests", 1)
    store.set_pull("wet", 24, "requests", 1)
    old = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=20)).isoformat()
    store.conn().execute("UPDATE pulls SET last_pull_utc=?", (old,))
    gauges = [{"id": "dry", "totals": {"m30": 0.0, "h1": 0.0, "h24": 0.0}},
              {"id": "wet", "totals": {"m30": 0.04, "h1": 0.08, "h24": 0.2}},
              {"id": "new", "totals": {"season": 0.5}}]
    plan = collector.Collector("t").plan(gauges, poll_ts=pd.Timestamp.now(tz="UTC").isoformat())
    kinds = {p[2]: p[4] for p in plan}
    assert kinds == {"wet": "new rain", "new": "backfill"}       # dry gauge pulled 20 min ago: not due
    assert plan[0][2] == "wet"
