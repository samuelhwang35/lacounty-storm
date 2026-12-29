# LA County Storm Events

**What storm hit your site?** Search an address in Los Angeles County, pick a storm, and see how rare it was. The tool reports peak 1-, 6-, 12-, 24- and 48-hour rainfall at the nearest LA County Public Works rain gauges, compared with NOAA Atlas 14 recurrence intervals, with data-quality checks and a shareable link.

**Live site:** https://samuelhwang35.github.io/lacounty-storm/

It's free, has no servers and no accounts, and is fully open: the code and the rain-gauge archive both live in this repository.

## How it works

```
GitHub Actions (every 10 min)                     GitHub Pages
┌───────────────────────────────┐                 ┌─────────────────────────┐
│ 1. collect  DPW gauge data    │  data/ (git)    │ static site (web/)      │
│ 2. commit   new records       │ ──────────────▶ │ + pre-built JSON (api/) │
│ 3. build    storms + analyses │   _site/        │ map · storms · results  │
│ 4. deploy   to Pages          │                 └─────────────────────────┘
└───────────────────────────────┘
```

1. **Collect** (`python -m larain sweep`). The collector first requests DPW's rainfall page, which carries every gauge's recent totals, and pulls detailed records only for gauges with new rain.
   - That page is intermittently served incomplete, so the request is retried twice with the identical request.
   - If the full page doesn't arrive, the collector falls back to a polite sweep of every gauge: about every 25 min while it's raining, every 3 h otherwise.
   - Requests identify themselves honestly (`lacounty-storm/1.0 (+repo URL)`) and never try to get around DPW's protections.
2. **Archive.** Records are stored in `data/records/<gauge>/<YYYY-MM>.csv` exactly as DPW reported them, de-duplicated. DPW only serves the current season, so **this repository is a growing public archive** of LA County gauge data.
3. **Build** (`python -m larain build`):
   - Storms are detected countywide: a 6-hour dry gap separates storms, and events are merged across gauges.
   - Every gauge is analysed over each storm window, with the results written as static JSON.
4. **Publish.** A static site on GitHub Pages reads those files. Results are instant, and nothing is computed on a server.

## Stream gauges

The map also shows about 50 LA County **stream gauges** as triangles: the LA River (Sepulveda Dam, Tujunga Ave, Arroyo Seco, Firestone, Wardlow Rd), its tributaries, the Rio Hondo, the San Gabriel River, Ballona Creek and others. They're there for post-storm reporting: what each stream did during a storm.

- **Stage** comes every 15 minutes from the NWS National Water Prediction Service. It's the USACE, LA County or USGS sensor that NWS publishes.
- **Flow (cfs)** comes from LA County DPW's Flow pages, with NWS flow where DPW has none.
  - DPW and NWS stations are paired when they're within 0.3 mi of each other.
  - A DPW station page always returns its whole record, so each station is pulled at most once a day, and only while it's wet.
- **NWS action and flood stages** are compared only with NWS stage, the same sensor and datum. Many gauges have no flood stages defined.
- The **storm window** for streams runs from 6 h before the rain starts to 24 h after it ends, to allow for runoff lag. A gauge's detailed view shows stage, flow and the nearest rain gauge's rainfall on one time axis.
- **No flow return periods.** The channels are controlled by dams and concrete, so a Bulletin 17C frequency would mislead.
- **Quality checks:** a stuck sensor (stage flat while rain fell nearby), isolated spikes, telemetry gaps, a stale gauge, and flow more than 3× any other gauge. Values are flagged, never hidden.
- **Archive:** `data/streams/<nwps|dpw>/<station>/<YYYY-MM>.csv` (`t_utc, stage_ft, flow_cfs`). The merged gauge list is in `data/streams/gauges.json`.

## Reliable scheduling (backup trigger)

GitHub runs the collector on a 10-minute schedule, but it may delay or skip scheduled runs when Actions is busy. A free external scheduler can call the workflow's `workflow_dispatch` endpoint as a backup:

1. **Create a fine-grained token:** GitHub → Settings → Developer settings → Fine-grained tokens → *Generate new token*.
   - *Repository access:* only this repository.
   - *Permissions:* **Actions: Read and write**. Nothing else is needed; Metadata: read is added automatically.
   - Set an expiry date.
2. **Create a job at [cron-job.org](https://cron-job.org)** (free), running every 10 minutes:
   - **URL:** `https://api.github.com/repos/<owner>/<repo>/actions/workflows/collect.yml/dispatches`
   - **Method:** `POST`, with **Body:** `{"ref":"main"}`
   - **Headers:**
     - `Accept: application/vnd.github+json`
     - `Authorization: Bearer <token>`
     - `X-GitHub-Api-Version: 2022-11-28`
     - `Content-Type: application/json`
   - **Expected response:** `204 No Content`.

Runs started this way behave like scheduled ones: they publish only when there's new data, and overlapping runs queue instead of doubling up. The token can only start workflows in this one repository. You can revoke it at any time under GitHub → Settings → Developer settings → Fine-grained tokens.

## Method

- **Depth:** tip counts × bucket size. The bucket size (0.01 in or 1 mm) is inferred for each gauge from DPW's tip counter. DPW reports 1-mm tips rounded to 0.04 in; the tool corrects this.
- **Peak depths:** 1-, 6-, 12-, 24- and 48-hr peaks use **sliding windows** on a 1-minute grid, not clock hours. Only the selected storm's rain counts.
- **Recurrence intervals:** log-log interpolation of **NOAA Atlas 14 partial-duration** depths at the gauge, shown as one estimate (e.g. `≈ 14-yr`, or `< 1-yr` / `> 1,000-yr`) with its **annual exceedance probability** (AEP). AEP follows the standard convention AEP = 1/*T* (25-yr = 4%, 100-yr = 1%).
- **Map colors:** a continuous scale on log(return period) from 1 to 1,000 years, the same scale shown under each value in the results.
- **Delayed data:** when several tips arrive in one report after a telemetry gap, they're spread over the gap (the value shown) and also excluded; the resulting range is listed in the per-gauge Details table. DPW timestamps carry no time zone, so daylight-saving changes are handled explicitly.
- **Quality flags:**
  - missing telemetry, and outages shared by many gauges
  - implausible bursts
  - offline gauges
  - distance or elevation difference between gauge and site
  - totals far from neighbouring gauges
  - windows that run past the end of the record
  - storms still in progress (provisional)

The analysis code is in `larain/` and covered by tests in `tests/`, including a real-data fixture of a daylight-saving catch-up report.

## Run it yourself

```bash
pip install -r requirements-ci.txt
python -m larain sweep          # collect (polite; uses the archive in data/)
python -m larain build          # build _site/
python -m http.server -d _site  # open http://localhost:8000
pytest -q
```

There's also a full local FastAPI version (`python -m larain`, see `requirements.txt`) with a background collector and on-demand refresh. It's useful offline or for development.

## Forecast discussion

The **Forecast** button shows the latest NWS Los Angeles/Oxnard (LOX) Area Forecast Discussion in NWS's own words. **This storm** lists every version issued from 72 h before the selected storm starts until it ends.

- The page reads the newest version directly from `api.weather.gov` on load and every 10 minutes. If that fails, it shows the last saved copy, marked as possibly out of date.
- The collector saves each version in `data/afd/<YYYY-MM>/<UTC issue time>.txt`. It runs last and on its own, so an NWS outage never affects rain or stream data.
- `python -m larain afd-backfill` fills in past storms from Iowa State University's archive.

## Limitations

- Point gauge data. Rainfall at a site can differ from the nearest gauge, especially in the foothills and mountains.
- DPW telemetry is provisional and provided as-is; check important results against official sources.
- NOAA Atlas 14 assumes a stationary climate. Results are "relative to NOAA Atlas 14", not a statement about future risk.
- Durations stop at 48 hours, so longer storms may be rarest over longer durations.
- The archive starts in October 2026 (the 2026–27 water year).
- **Not a warning system.** For live conditions, follow the National Weather Service.

## Data & licenses

- **Code:** MIT (see `LICENSE`).
- **Rain-gauge data:** LA County Department of Public Works real-time telemetry. Provided "as is" by DPW, subject to transmission errors. Not affiliated with or endorsed by LA County.
- **Precipitation frequency:** NOAA Atlas 14 Volume 6 (public domain).
- **Stream stage and flood stages:** NOAA National Weather Service, National Water Prediction Service (public domain); sensors operated by USACE, LA County DPW and USGS.
- **Forecast discussions:** NOAA National Weather Service, Los Angeles/Oxnard (public domain); past versions from the Iowa Environmental Mesonet, Iowa State University.
- **Stream flow:** LA County Department of Public Works real-time telemetry (provisional, provided "as is").
- **Imagery:** USGS The National Map (public domain), over Sentinel-2 cloudless 2016 by EOX IT Services GmbH (CC BY 4.0; contains modified Copernicus Sentinel data) to fill ocean and gaps.
- **Major channels:** LA County LSPC major channel network (`Major_Channel_Simple`, NAD83 California State Plane Zone V, US ft), reprojected to WGS84 and simplified to about 9 m, in `web/channels.geojson`.
- **County boundary:** US Census Bureau cartographic boundary (TIGERweb, public domain), simplified, in `web/la-county.geojson`.
- **Map labels:** © OpenStreetMap contributors (ODbL), via OpenFreeMap. Address search uses OpenStreetMap Nominatim.
