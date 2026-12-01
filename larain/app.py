"""FastAPI app: JSON API + static Leaflet frontend.  Run:  python -m larain"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import config, dpw, geo, noaa, service, store
from .collector import COLLECTOR


@asynccontextmanager
async def lifespan(_app):
    for d in (config.CACHE, config.SNAPSHOTS):
        d.mkdir(parents=True, exist_ok=True)
    store.conn()
    if os.environ.get("LARAIN_NO_COLLECTOR") != "1":
        COLLECTOR.start()
    yield
    COLLECTOR.stop()


app = FastAPI(title="LA County Storm Event Dashboard", lifespan=lifespan)


@app.exception_handler(dpw.ManualImportRequired)
async def _manual(_, exc: dpw.ManualImportRequired):
    return JSONResponse(status_code=409, content={"detail": str(exc), "manual_import": True,
                                                  "gauge_id": exc.gauge_id})


@app.get("/api/status")
def status():
    return service.status()


@app.get("/api/gauges")
def gauges():
    prov = service.StoreProvider()
    return {"gauges": prov.gauge_list(), "fetched_at": store.get_meta("last_poll_utc")}


@app.get("/api/geocode")
def geocode(q: str):
    try:
        return {"matches": geo.geocode(q)}
    except Exception as e:
        raise HTTPException(502, f"Geocoder error: {e}")


@app.get("/api/coords")
def coords(q: str):
    try:
        lat, lon, w = geo.parse_coords(q)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"lat": lat, "lon": lon, "warnings": w}


class SiteReq(BaseModel):
    lat: float
    lon: float
    dry_gap_h: float = config.DEFAULT_DRY_GAP_H


@app.post("/api/site")
def site(req: SiteReq):
    return service.site_overview(req.lat, req.lon, req.dry_gap_h)


class RefreshReq(BaseModel):
    gauge_ids: list[str]


@app.post("/api/refresh")
def refresh(req: RefreshReq):
    return service.refresh(req.gauge_ids[:8])


class AnalyzeReq(BaseModel):
    lat: float
    lon: float
    event_start: str
    event_end: str
    gauge_ids: list[str]
    label: str = ""
    dry_gap_h: float = config.DEFAULT_DRY_GAP_H
    save: bool = True


@app.post("/api/analyze")
def analyze(req: AnalyzeReq):
    try:
        return service.analyze(req.lat, req.lon, req.event_start, req.event_end, req.gauge_ids,
                               label=req.label, dry_gap_h=req.dry_gap_h, save=req.save)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/pfds")
def pfds(lat: float, lon: float):
    try:
        return noaa.parse_pfds(noaa.fetch_pfds_text(lat, lon))
    except noaa.NoaaError as e:
        raise HTTPException(422, str(e))


@app.post("/api/import/{gauge_id}")
async def import_export(gauge_id: str, file: UploadFile = File(...)):
    content = await file.read()
    try:
        d = dpw.import_manual_export(gauge_id, file.filename or "upload.xlsx", content)
        store.insert_rows(gauge_id, d["rows"])
        store.set_pull(gauge_id, 100, "manual", len(d["rows"]))
    except Exception as e:
        raise HTTPException(400, f"Could not read file: {e}")
    return {"gauge_id": gauge_id, "rows": len(d["rows"])}


@app.get("/api/snapshots")
def snapshots():
    return {"snapshots": service.list_snapshots()}


@app.get("/api/snapshots/{name}")
def snapshot(name: str):
    try:
        return service.rerun_snapshot(name)
    except FileNotFoundError:
        raise HTTPException(404, "snapshot not found")


@app.get("/api/snapshots/{name}/zip")
def snapshot_zip(name: str):
    try:
        p = service.zip_snapshot(name)
    except FileNotFoundError:
        raise HTTPException(404, "snapshot not found")
    return FileResponse(p, filename=f"{name}.zip", media_type="application/zip")


class StormReq(BaseModel):
    event_start: str
    event_end: str


@app.post("/api/stormmap")
def stormmap(req: StormReq):
    return service.storm_map(req.event_start, req.event_end)


@app.get("/")
def index():
    return FileResponse(config.STATIC / "index.html")


app.mount("/static", StaticFiles(directory=config.STATIC), name="static")
