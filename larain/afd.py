"""NWS Los Angeles/Oxnard (LOX) Area Forecast Discussions: collect, archive, backfill, publish.

The page reads the newest discussion straight from api.weather.gov; the copies kept here are its fallback
and the history behind "This storm".

  data/afd/<YYYY-MM>/<id>.txt     one issued version, NWS's words unchanged (only transmission codes and
                                  trailing spaces removed). id = UTC issue time YYYYMMDDHHMM from the WMO
                                  header, plus -<BBB> for a correction/amendment, plus -2, -3… if two
                                  different texts carry the same header.

Requests to NWS and Iowa State use a generic client name: no repository link, account or contact details.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

import pandas as pd

from . import archive, net

NWS_LIST = "https://api.weather.gov/products/types/AFD/locations/LOX"
NWS_PRODUCT = "https://api.weather.gov/products/"
IEM_RETRIEVE = "https://mesonet.agron.iastate.edu/cgi-bin/afos/retrieve.py"
HEADERS = {"User-Agent": "rainfall-dashboard/1.0"}
TIMEOUT_S = 20
BUDGET_S = 60                 # collector: never hold up a run
PER_RUN = 12                  # new versions fetched per run, newest first (NWS issues about 4-8 a day)
BEFORE_H = 72                 # "This storm" starts this long before the rain
IEM_TRIES, IEM_WAIT_S = 4, 5  # Iowa State drops some connections; retry slowly

WMO = re.compile(r"^FXUS66 KLOX (\d{2})(\d{2})(\d{2})(?: ([A-Z]{3}))?\s*$", re.M)
LOCAL = re.compile(r"^\d{3,4} [AP]M P[SD]T \w{3} (\w{3} \d{1,2} \d{4})\s*$", re.M)


def root() -> Path:
    return archive.DATA / "afd"


def clean(raw: str) -> str:
    """The discussion from its WMO header on, without transmission codes. '' if it isn't a LOX discussion."""
    t = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", raw.replace("\r\n", "\n"))
    m = WMO.search(t)
    if not m:
        return ""
    return "\n".join(line.rstrip() for line in t[m.start():].split("\n")).strip() + "\n"


def issued(text: str, hint=None) -> pd.Timestamp | None:
    """UTC issue time: day + time from the WMO header; month and year from hint or the dated local line."""
    m = WMO.search(text)
    loc = LOCAL.search(text)
    if not m or (hint is None and not loc):
        return None
    try:
        ref = pd.Timestamp(hint) if hint is not None else pd.Timestamp(pd.to_datetime(loc[1], format="%b %d %Y"), tz="UTC")
        ref = ref.tz_convert("UTC").normalize()
    except (ValueError, TypeError):
        return None
    for d in (0, 1, -1):                       # the UTC day can differ from the local date by one
        day = ref + pd.Timedelta(days=d)
        if day.day == int(m[1]) and int(m[2]) < 24 and int(m[3]) < 60:
            return day + pd.Timedelta(hours=int(m[2]), minutes=int(m[3]))
    return None


def _words(text: str) -> str:
    return " ".join(text.split())


def save(raw: str, hint=None) -> bool:
    """Archive one version. True if it is new; the same version from either source is stored once."""
    text = clean(raw)
    t = issued(text, hint) if text else None
    if t is None:
        raise ValueError("not a dated LOX discussion")
    bbb = WMO.search(text)[4]
    base = t.strftime("%Y%m%d%H%M") + (f"-{bbb}" if bbb else "")
    folder, n = root() / t.strftime("%Y-%m"), 1
    while True:
        p = folder / f"{base}{f'-{n}' if n > 1 else ''}.txt"
        if not p.exists():
            break
        if _words(p.read_text(encoding="utf-8")) == _words(text):
            return False
        n += 1
    folder.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    tmp.replace(p)
    return True


def versions() -> list[dict]:
    """Every archived version, newest first: {id, t (UTC ISO), path}."""
    out = []
    for p in root().glob("*/*.txt"):
        try:
            t = pd.to_datetime(p.stem[:12], format="%Y%m%d%H%M", utc=True)
        except ValueError:
            continue
        out.append({"id": p.stem, "t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "path": p})
    return sorted(out, key=lambda v: (v["t"], v["id"]), reverse=True)


# ---------------------------------------------------------------- collector (NWS)
def collect(st: dict, budget_s: float = BUDGET_S) -> dict:
    """Save versions NWS lists that haven't been seen. Touches only data/afd and st['afd']."""
    t0 = time.time()
    s = st.setdefault("afd", {})
    seen = list(s.get("seen", []))
    r = net.get(NWS_LIST, headers=HEADERS, timeout=TIMEOUT_S)
    r.raise_for_status()
    listed = [(p["id"], p["issuanceTime"]) for p in r.json()["@graph"]]
    new = errors = 0
    for pid, t in [x for x in listed if x[0] not in seen][:PER_RUN]:
        if time.time() - t0 > budget_s:
            break
        try:
            p = net.get(NWS_PRODUCT + pid, headers=HEADERS, timeout=TIMEOUT_S)
            p.raise_for_status()
            new += save(p.json()["productText"], t)
            seen.append(pid)
        except Exception as e:                 # try this version again next run; keep going
            errors += 1
            s["last_error"] = f"{type(e).__name__}: {e}"[:300]
    if not errors:
        s.pop("last_error", None)
    s["seen"] = [i for i in seen if i in {x[0] for x in listed}]
    return {"afd_new": new, "afd_errors": errors}


# ---------------------------------------------------------------- backfill (Iowa State)
def split_iem(body: str) -> list[str]:
    return [x for x in re.split(r"[\x01\x03]", body) if WMO.search(x.replace("\r", ""))]


def merge_windows(storms: list[dict]) -> list[tuple]:
    """Each storm's window (72 h before it starts → its end), overlapping ones joined."""
    out = []
    for a, b in sorted((s["start"] - pd.Timedelta(hours=BEFORE_H), s["end"]) for s in storms):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def backfill(storms: list[dict]) -> dict:
    stats = {"windows": 0, "found": 0, "new": 0, "skipped": 0, "failed": []}
    for a, b in merge_windows(storms):
        # whole minutes, end rounded up: Iowa State's end time is exclusive
        lo, hi = a.floor("min"), b.floor("min") + pd.Timedelta(minutes=1)
        q = {"pil": "AFDLOX", "fmt": "text", "limit": 9999,
             "sdate": lo.strftime("%Y-%m-%dT%H:%MZ"), "edate": hi.strftime("%Y-%m-%dT%H:%MZ")}
        for i in range(IEM_TRIES):
            try:
                r = net.get(IEM_RETRIEVE, params=q, headers=HEADERS, timeout=TIMEOUT_S * 2)
                r.raise_for_status()
                break
            except Exception as e:
                err = type(e).__name__
                time.sleep(IEM_WAIT_S * (i + 1))
        else:
            stats["failed"].append(f"{q['sdate']} to {q['edate']}: {err}")
            continue
        stats["windows"] += 1
        for raw in split_iem(r.text):
            stats["found"] += 1
            try:
                stats["new"] += save(raw)
            except ValueError:
                stats["skipped"] += 1
        time.sleep(1)
    return stats


# ---------------------------------------------------------------- site files
def publish(api: Path) -> int:
    """api/afd/index.json (newest first) + api/afd/<id>.txt"""
    vs = versions()
    out = api / "afd"
    out.mkdir(parents=True, exist_ok=True)
    for v in vs:
        (out / f"{v['id']}.txt").write_bytes(v["path"].read_bytes())
    archive._write_json(out / "index.json", [{"id": v["id"], "t": v["t"]} for v in vs], indent=None)
    return len(vs)
