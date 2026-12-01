"""Location helpers: distance, coordinate parsing, geocoding, elevation."""
from __future__ import annotations

import json
import math
import re
import threading

from . import config, net


def haversine_mi(lat1, lon1, lat2, lon2) -> float:
    r = 3958.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


_DMS_RE = re.compile(
    r"""(-?\d+(?:\.\d+)?)\s*[°d:\s]\s*(?:(\d+(?:\.\d+)?)\s*['m:\s]\s*)?(?:(\d+(?:\.\d+)?)\s*(?:"|''|s)?\s*)?([NSEWnsew])?""")


def _dms_to_dd(deg, mins, secs, hemi):
    v = abs(float(deg)) + (float(mins) / 60 if mins else 0) + (float(secs) / 3600 if secs else 0)
    neg = str(deg).startswith("-") or (hemi and hemi.upper() in "SW")
    return -v if neg else v


def parse_coords(text: str) -> tuple[float, float, list[str]]:
    """Parse decimal or DMS coordinates; fix common SoCal mistakes. Returns (lat, lon, warnings)."""
    warnings = []
    s = text.strip()
    nums = re.findall(r"-?\d+(?:\.\d+)?", s)
    if re.search(r"[°'\"NSEWnsew]", s) and len(nums) >= 3:
        parts = [m for m in _DMS_RE.finditer(s) if m.group(1)]
        if len(parts) < 2:
            raise ValueError("Could not read DMS coordinates")
        a = _dms_to_dd(*parts[0].groups())
        b = _dms_to_dd(*parts[1].groups())
        if parts[0].group(4) and parts[0].group(4).upper() in "EW":
            a, b = b, a
    elif len(nums) == 2:
        a, b = float(nums[0]), float(nums[1])
    else:
        raise ValueError("Enter coordinates as 'lat, lon' (e.g. 34.0522, -118.2437) or DMS")
    lat, lon = a, b
    if 100 < abs(lat) < 125 and 30 < abs(lon) < 40:
        lat, lon = lon, lat
        warnings.append("Latitude and longitude looked swapped; swapped them.")
    if 100 < lon < 125:
        lon = -lon
        warnings.append("Longitude was positive; assumed west (negative).")
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Coordinates out of range")
    if not (32 <= lat <= 36 and -121 <= lon <= -116):
        warnings.append("Location is outside Southern California; DPW gauges will be far away.")
    return lat, lon, warnings


def in_la_bbox(lat, lon) -> bool:
    a, b, c, d = config.LA_BBOX
    return a <= lat <= c and b <= lon <= d


def geocode(address: str) -> list[dict]:
    """US Census one-line geocoder (no key)."""
    r = net.get("https://geocoding.geo.census.gov/geocoder/locations/onelineaddress",
                params={"address": address, "benchmark": "Public_AR_Current", "format": "json"},
                timeout=30)
    r.raise_for_status()
    matches = r.json().get("result", {}).get("addressMatches", [])
    return [{"address": m["matchedAddress"], "lat": m["coordinates"]["y"], "lon": m["coordinates"]["x"]}
            for m in matches]


_elev_lock = threading.Lock()


def elevation_ft(lat: float, lon: float) -> float | None:
    """USGS EPQS elevation in feet, cached. Returns None on failure."""
    key = f"{lat:.4f}_{lon:.4f}"
    p = config.CACHE / "elev.json"
    with _elev_lock:
        cache = json.loads(p.read_text()) if p.exists() else {}
    if key in cache:
        return cache[key]
    try:
        r = net.get("https://epqs.nationalmap.gov/v1/json",
                    params={"x": lon, "y": lat, "units": "Feet", "wkid": 4326, "includeDate": "false"},
                    timeout=20)
        v = float(r.json()["value"])
        if v < -1000:  # EPQS no-data
            return None
    except Exception:
        return None
    with _elev_lock:
        cache = json.loads(p.read_text()) if p.exists() else {}
        cache[key] = round(v, 1)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cache))
    return cache[key]
