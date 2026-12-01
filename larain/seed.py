"""One-off: export the local SQLite archive (+ NOAA/elevation caches) into the repo archive format."""
from __future__ import annotations

import json

from . import archive, config, store


def run() -> dict:
    gl = store.gauges()
    if not gl:
        raise SystemExit("local archive has no gauges")
    archive.save_gauges(gl)
    st = archive.state()
    st.setdefault("gauges", {})
    pulls = store.pulls()
    total = 0
    for g in gl:
        rows = store.get_rows(g["id"])
        total += archive.append_rows(g["id"], rows)
        p = pulls.get(g["id"]) or {}
        if p.get("last_pull_utc"):
            st["gauges"].setdefault(g["id"], {})["last_pull_utc"] = p["last_pull_utc"]
    archive.save_state(st)

    noaa_dir = config.CACHE / "noaa"
    n_noaa = 0
    for g in gl:
        src = noaa_dir / f"{g['lat']:.4f}_{g['lon']:.4f}.txt"
        if src.exists() and archive.noaa_text(g["id"]) is None:
            archive.save_noaa_text(g["id"], src.read_text())
            n_noaa += 1

    elev_cache = config.CACHE / "elev.json"
    cache = json.loads(elev_cache.read_text()) if elev_cache.exists() else {}
    elev = archive.elevations()
    for g in gl:
        v = cache.get(f"{g['lat']:.4f}_{g['lon']:.4f}")
        if v is not None:
            elev[g["id"]] = v
    archive.save_elevations(elev)
    return {"gauges": len(gl), "rows_written": total, "noaa_tables": n_noaa, "elevations": len(elev)}
