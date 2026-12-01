"""NOAA Atlas 14 PFDS depth-duration-frequency tables (partial-duration series)."""
from __future__ import annotations

import json
import re

from . import config, net


class NoaaError(Exception):
    pass


_ROW_RE = re.compile(r"^\s*(\d+-(?:min|hr|day)):\s*,\s*(.+?)\s*$")


def parse_pfds(text: str) -> dict:
    if "ErrorMsg" in text or "result = 'none'" in text:
        m = re.search(r"ErrorMsg\s*=\s*'([^']*)'", text)
        raise NoaaError(m.group(1) if m else "NOAA returned an error for this location")
    lines = text.replace("\r", "").split("\n")
    version = next((l.strip() for l in lines if "NOAA Atlas" in l), "NOAA Atlas (version not stated)")
    series = next((l.split(":", 1)[1].strip() for l in lines if l.lower().startswith("time series type")), "")
    table = {}
    for l in lines:
        m = _ROW_RE.match(l)
        if m:
            vals = [float(v) for v in m.group(2).split(",") if v.strip()]
            if len(vals) == len(config.ARIS):
                table[m.group(1)] = vals
    if not table:
        raise NoaaError("Could not parse NOAA PFDS table")
    return {"version": version, "series": series, "aris": config.ARIS, "depth_in": table}


def fetch_pfds_text(lat: float, lon: float) -> str:
    """Raw PFDS CSV text, cached on disk permanently (tables are static)."""
    key = f"{lat:.4f}_{lon:.4f}"
    p = config.CACHE / "noaa" / f"{key}.txt"
    if p.exists():
        return p.read_text()
    r = net.get(config.NOAA_PFDS_URL, params={
        "lat": f"{lat:.4f}", "lon": f"{lon:.4f}", "data": "depth", "units": "english", "series": "pds"},
        timeout=60)
    r.raise_for_status()
    text = r.text
    parse_pfds(text)  # raises on error -> don't cache errors
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return text
