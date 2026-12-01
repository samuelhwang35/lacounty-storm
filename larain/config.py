"""Central settings for the LA County storm-event dashboard."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
# Live data (SQLite archive + caches) lives on the local disk, NOT in the project folder: the project
# may sit in OneDrive, and syncing a database that is written every few minutes risks corruption.
# Override with the LARAIN_DATA environment variable.
DATA = Path(os.environ.get("LARAIN_DATA") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "larain")
CACHE = DATA / "cache"
DB_PATH = DATA / "rain.db"
LEGACY_DATA = ROOT / "data"           # v1 location; migrated automatically on first run
# Saved analyses are small reproducibility bundles worth backing up, so they stay with the project.
SNAPSHOTS = ROOT / "data" / "snapshots"

TZ = "America/Los_Angeles"

# --- DPW -------------------------------------------------------------------
DPW_BASE = "https://dpw.lacounty.gov/wrd/rainfall/"
# DPW "duration" codes and the look-back each returns (days). 100 = season (since Oct 1).
DPW_DURATION_DAYS = [(24, 1), (2, 2), (33, 3), (4, 4), (7, 7), (100, None)]
GAUGE_CACHE_TTL_S = 15 * 60
GAUGE_LIST_TTL_S = 15 * 60
DPW_CONCURRENCY = 3          # simultaneous DPW requests (server is slow, ~25-35 s each)
DPW_TIMEOUT_S = 180

# Bucket sizes seen in DPW data: 0.01 in, and 1 mm (reported rounded to 0.04 in).
BUCKETS = {0.01: 0.01, 0.03937: 0.04}   # true size -> nominal value in Rating1_Val

# --- NOAA ------------------------------------------------------------------
NOAA_PFDS_URL = "https://hdsc.nws.noaa.gov/cgi-bin/hdsc/new/fe_text_mean.csv"
ARIS = [1, 2, 5, 10, 25, 50, 100, 200, 500, 1000]

# --- Analysis --------------------------------------------------------------
# (label used in NOAA table, minutes)
# (NOAA PFDS row label, minutes, display label). Used everywhere: tables, worst RI, map switch.
DURATIONS = [("60-min", 60, "1-hr"), ("6-hr", 360, "6-hr"), ("12-hr", 720, "12-hr"),
             ("24-hr", 1440, "24-hr"), ("2-day", 2880, "48-hr")]
DURATION_DISPLAY = {k: d for k, _, d in DURATIONS}
HEARTBEAT_GAP_MIN = 75       # gap between records longer than this = missing data
LUMP_GAP_MIN = 15            # multi-tip row after a gap longer than this = "lump" of unknown timing
DEFAULT_DRY_GAP_H = 6.0
MIN_EVENT_DEPTH_IN = 0.04
PAD_MIN = 2880               # grid padding = longest duration (window placement only; rain outside the storm is excluded)
STALE_H = 3.0                # gauge with no record in this many hours = offline
BURST_5MIN_IN = 2.0          # implausible 5-minute depth
FAR_MI = 4.0                 # warn when nearest gauge is farther than this
ELEV_DIFF_FT = 1000.0        # warn when gauge/site elevation differs more than this
N_GAUGES = 4                 # primary + 3 comparison gauges
# Rough LA County bounding box (approximate; used only for a warning).
LA_BBOX = (33.28, -118.96, 34.83, -117.64)   # (min_lat, min_lon, max_lat, max_lon)

DISCLAIMER = (
    "Point rainfall from LA County DPW real-time telemetry (provisional, subject to "
    "transmission errors, provided as-is). Recurrence intervals are relative to NOAA "
    "Atlas 14 Vol. 6 partial-duration point estimates at the gauge location and carry "
    "their own uncertainty. A gauge measures rainfall at one point; rainfall at the "
    "project site may differ. Engineering judgment is required before citing results."
)
