import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

import gee
import scheduler
from db import get_db, init_db
import history
import httpx
from sim import run as sim_run
from hazards import HAZARD_TYPES, query_hazards

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    gee.init()          # non-fatal: logs a warning if env vars are absent
    scheduler.start()   # returns at once; the first ingest runs in the background
    yield
    scheduler.stop()


app = FastAPI(title="situAID backend", lifespan=lifespan)

app.add_middleware(GZipMiddleware, minimum_size=2000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    import llm
    return {
        "status": "ok",
        "gee": gee.ready(),
        "llm": llm.describe(),
        "ingest": scheduler.status(),
        "hazard_feeds": scheduler.hazard_status(),
        "history": history.status(),
    }


# ── Events (Phase 1) ──────────────────────────────────────────────────────────

@app.get("/events")
def get_events(
    hazard: Optional[str] = Query(None),
    hours: int = Query(48, ge=1, le=720),
    bbox: Optional[str] = Query(None, description="w,s,e,n"),
    db: Session = Depends(get_db),
):
    """Return a GeoJSON FeatureCollection of recent events (fires and floods)."""
    filters = ["detected_at >= NOW() - (:hours * INTERVAL '1 hour')"]
    params: dict = {"hours": hours}

    if hazard:
        filters.append("hazard = :hazard")
        params["hazard"] = hazard

    bbox_clause = ""
    if bbox:
        try:
            w, s, e, n = [float(x) for x in bbox.split(",")]
            bbox_clause = " AND ST_Intersects(geom, ST_MakeEnvelope(:w, :s, :e, :n, 4326))"
            params.update({"w": w, "s": s, "e": e, "n": n})
        except ValueError:
            pass

    where = " AND ".join(filters) + bbox_clause

    # Use ST_Centroid so both point (fire) and polygon (flood) rows return usable coordinates
    sql = text(f"""
        SELECT
            id, hazard,
            ST_X(ST_Centroid(geom::geometry)) AS lon,
            ST_Y(ST_Centroid(geom::geometry)) AS lat,
            detected_at, frp, confidence, source, props, incident_id
        FROM events
        WHERE {where}
        ORDER BY detected_at DESC
        LIMIT 5000
    """)

    rows = db.execute(sql, params).mappings().all()
    features = [
        {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
            "properties": {
                "id": r["id"],
                "hazard": r["hazard"],
                "detected_at": r["detected_at"].isoformat(),
                "frp": r["frp"],
                "confidence": r["confidence"],
                "source": r["source"],
                "incident_id": r["incident_id"],
                **(r["props"] or {}),
            },
        }
        for r in rows
    ]
    return {"type": "FeatureCollection", "features": features}


@app.post("/ingest")
def trigger_ingest():
    """
    Manually run the full pipeline (FIRMS ingest → clustering → embed → alerts) and
    return the count of new events. 409 if a run (e.g. the scheduled one) is in progress.
    """
    try:
        inserted = scheduler.run_pipeline(wait=False)
    except scheduler.IngestBusy:
        raise HTTPException(status_code=409, detail="An ingest run is already in progress")
    return {"inserted": inserted, "ingest": scheduler.status()}


# ── Satellite fires as vector tiles (worldwide: ~200k detections in 48 h) ──────

_MVT_EXTENT = 4096
_WORLD_M = 40075016.685578488      # Web Mercator width in metres
FIRE_TILE_RAW_ZOOM = 6             # below this, detections are summed into grid cells


@app.get("/tiles/fires/{z}/{x}/{y}.pbf")
def fire_tiles(z: int, x: int, y: int,
               hours: int = Query(48, ge=1, le=168),
               db: Session = Depends(get_db)):
    """
    Mapbox vector tile, layer 'fires'. From zoom 6 one point per detection (id, frp,
    confidence, source, incident_id, detected_at); below that one point per grid
    cell (1/128 of the tile) with n = detections and frp = the strongest.
    """
    if not (0 <= z <= 16 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise HTTPException(status_code=404, detail="No such tile")
    params = {"z": z, "x": x, "y": y, "hours": hours, "ext": _MVT_EXTENT}
    base = """
        WITH b AS (SELECT ST_TileEnvelope(:z, :x, :y) AS env),
        pts AS (
            SELECT e.*, ST_Transform(e.geom, 3857) AS g3857
            FROM events e, b
            WHERE e.hazard = 'fire'
              AND e.detected_at >= NOW() - make_interval(hours => :hours)
              AND e.geom && ST_Transform(b.env, 4326)
              AND ST_Y(e.geom) BETWEEN -85 AND 85
        )
    """
    if z >= FIRE_TILE_RAW_ZOOM:
        sql = base + """
            SELECT ST_AsMVT(t, 'fires', :ext, 'g') FROM (
                SELECT ST_AsMVTGeom(p.g3857, b.env, :ext, 64, true) AS g,
                       p.id, p.frp, p.confidence, p.source, p.incident_id, 1 AS n,
                       to_char(p.detected_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI"Z"') AS detected_at
                FROM pts p, b
            ) t WHERE g IS NOT NULL
        """
    else:
        params["cell"] = _WORLD_M / 2 ** z / 128
        sql = base + """
            , cells AS (
                SELECT ST_SnapToGrid(g3857, :cell) AS g, COUNT(*) AS n, MAX(frp) AS frp
                FROM pts GROUP BY 1
            )
            SELECT ST_AsMVT(t, 'fires', :ext, 'g') FROM (
                SELECT ST_AsMVTGeom(c.g, b.env, :ext, 64, true) AS g, c.n, c.frp
                FROM cells c, b
            ) t WHERE g IS NOT NULL
        """
    tile = db.execute(text(sql), params).scalar() or b""
    return Response(content=bytes(tile), media_type="application/vnd.mapbox-vector-tile",
                    headers={"Cache-Control": "public, max-age=300"})


@app.get("/fires/summary")
def fire_summary(hours: int = Query(48, ge=1, le=168), db: Session = Depends(get_db)):
    """Counts behind the map's fire layer, plus the area FIRMS is fetched for."""
    from ingest import area
    row = db.execute(text("""
        SELECT
            (SELECT COUNT(*) FROM events
              WHERE hazard = 'fire' AND detected_at >= NOW() - make_interval(hours => :h)) AS detections,
            (SELECT COUNT(*) FROM fire_incidents
              WHERE merged_into IS NULL AND last_seen >= NOW() - make_interval(hours => :h)) AS fires,
            (SELECT MAX(detected_at) FROM events WHERE hazard = 'fire') AS latest
    """), {"h": hours}).mappings().one()
    try:
        where = area()
    except ValueError:
        where = "invalid AOI_BBOX"
    return {"hours": hours, "detections": int(row["detections"]), "fires": int(row["fires"]),
            "latest": row["latest"].isoformat() if row["latest"] else None, "area": where}


# ── Impact: people and facilities affected ────────────────────────────────────

@app.get("/impact/ranking")
def impact_ranking(days: int = Query(7, ge=1, le=60), limit: int = Query(20, ge=1, le=100),
                   db: Session = Depends(get_db)):
    """Current disasters ranked by the people in their impact zone (computed in the background)."""
    import impact
    return {"events": impact.ranking(db, days, limit), "source": impact.POP_SOURCE}


@app.get("/impact/{kind}/{ident}")
def get_impact(kind: str, ident: int, facilities: bool = Query(True), db: Session = Depends(get_db)):
    """
    People and facilities in the impact zone of a hazard event (kind=hazard, the
    /hazards id) or a satellite fire (kind=fire, the incident id). The first call for
    an event can take 10-60 s (population data download, OpenStreetMap lookup).
    """
    import impact
    try:
        out = impact.impact(db, kind, ident, with_facilities=facilities)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if out is None:
        raise HTTPException(status_code=404, detail="No such event")
    return out


@app.get("/incidents")
def get_incidents(
    hours: int = Query(48, ge=1, le=720),
    bbox: Optional[str] = Query(None, description="w,s,e,n"),
    min_frp: float = Query(0, ge=0),
    limit: int = Query(2000, ge=1, le=2000, description="strongest fires first"),
    db: Session = Depends(get_db),
):
    """GeoJSON of fire incidents (clustered FIRMS pixels), one feature per fire, as its extent."""
    filters = [
        "merged_into IS NULL",
        "last_seen >= NOW() - (:hours * INTERVAL '1 hour')",
        "COALESCE(max_frp, 0) >= :min_frp",
    ]
    params: dict = {"hours": hours, "min_frp": min_frp, "limit": limit}
    if bbox:
        try:
            w, s, e, n = [float(x) for x in bbox.split(",")]
            filters.append("ST_Intersects(hull, ST_MakeEnvelope(:w, :s, :e, :n, 4326))")
            params.update({"w": w, "s": s, "e": e, "n": n})
        except ValueError:
            pass

    sql = text(f"""
        SELECT id, first_seen, last_seen, pixel_count, max_frp, alerted_at,
               ST_AsGeoJSON(hull)::json AS geometry,
               ST_X(centroid) AS lon, ST_Y(centroid) AS lat
        FROM fire_incidents
        WHERE {" AND ".join(filters)}
        ORDER BY max_frp DESC NULLS LAST
        LIMIT :limit
    """)
    rows = db.execute(sql, params).mappings().all()
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": r["geometry"],
                "properties": {
                    "incident_id": r["id"],
                    "hazard": "fire",
                    "first_seen": r["first_seen"].isoformat(),
                    "last_seen": r["last_seen"].isoformat(),
                    "pixel_count": r["pixel_count"],
                    "max_frp": r["max_frp"],
                    "lon": r["lon"],
                    "lat": r["lat"],
                    "alerted": r["alerted_at"] is not None,
                },
            }
            for r in rows
        ],
    }


# ── LLM Agent (Phase 2) ───────────────────────────────────────────────────────

class ChatRequest(BaseModel):
    message: str
    history: list[dict] = []


@app.post("/chat")
def chat(req: ChatRequest):
    """Run the LLM agent. Returns {answer, map_layers}. Never raises a 500."""
    try:
        from agent.agent import run_agent
        return run_agent(req.message, req.history)
    except Exception as exc:
        log.exception("Unhandled agent error")
        return {"answer": f"Unexpected error: {exc}", "map_layers": []}


# ── RAG document store (Phase 5) ─────────────────────────────────────────────

class DocRequest(BaseModel):
    text: str
    kind: str = "manual"


@app.post("/docs")
def store_doc(req: DocRequest):
    """Embed and store a free-text document in the RAG store."""
    try:
        from rag import store_document
        doc_id = store_document(kind=req.kind, body=req.text)
        return {"id": doc_id, "kind": req.kind}
    except Exception as exc:
        log.exception("Document store error")
        return {"error": str(exc)}


# ── Multi-hazard events (USGS, GDACS, FIRMS) ─────────────────────────────────

def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


@app.get("/hazards")
def get_hazards(
    hazard: Optional[str] = Query(None, description="comma list: " + ",".join(HAZARD_TYPES)),
    days: int = Query(7, ge=1, le=365),
    min_alert: Optional[str] = Query(None, description="green | orange | red"),
    bbox: Optional[str] = Query(None, description="w,s,e,n"),
    current_only: bool = Query(True),
    include_fires: bool = Query(True, description="include FIRMS fire incidents as wildfires"),
    footprints: bool = Query(False, description="include footprint polygons"),
    db: Session = Depends(get_db),
):
    """GeoJSON of disasters from USGS, GDACS and FIRMS: one point feature per event."""
    box = None
    if bbox:
        try:
            box = [float(x) for x in bbox.split(",")]
        except ValueError:
            box = None
    rows = query_hazards(
        db, hazard.split(",") if hazard else None, days, min_alert, box,
        current_only, include_fires, footprints,
    )
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
                "properties": {
                    **{k: _iso(v) for k, v in r.items() if k not in ("lon", "lat", "props")},
                    **(r["props"] or {}),
                },
            }
            for r in rows
        ],
    }


# ── History (worldwide archive) ──────────────────────────────────────────────

def _history_filters(hazard, start, end, country, bbox, min_alert) -> dict:
    box = None
    if bbox:
        try:
            box = [float(x) for x in bbox.split(",")]
        except ValueError:
            box = None
    return {
        "hazards": hazard.split(",") if hazard else None,
        "start": start, "end": end, "country": country, "bbox": box, "min_alert": min_alert,
    }


@app.get("/history/summary")
def history_summary(
    group: str = Query("year", description="year | month | week"),
    hazard: Optional[str] = Query(None), start: Optional[str] = Query(None, description="YYYY-MM-DD"),
    end: Optional[str] = Query(None), country: Optional[str] = Query(None),
    bbox: Optional[str] = Query(None), min_alert: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """Disaster counts per period and type (with Orange/Red counts), worldwide or filtered."""
    return {
        "coverage": history.coverage(db),
        "rows": history.summary(db, group, **_history_filters(hazard, start, end, country, bbox, min_alert)),
    }


@app.get("/history/events")
def history_events(
    hazard: Optional[str] = Query(None), start: Optional[str] = Query(None),
    end: Optional[str] = Query(None), country: Optional[str] = Query(None),
    bbox: Optional[str] = Query(None), min_alert: Optional[str] = Query(None),
    order: str = Query("severity", description="severity | date"),
    limit: int = Query(500, ge=1, le=5000),
    db: Session = Depends(get_db),
):
    """GeoJSON of past disasters in a range: most severe first, or newest first."""
    rows = history.events(db, order, limit, **_history_filters(hazard, start, end, country, bbox, min_alert))
    return {
        "type": "FeatureCollection",
        "features": [
            {"type": "Feature",
             "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
             "properties": {**{k: _iso(v) for k, v in r.items() if k not in ("lon", "lat", "props")},
                            **(r["props"] or {})}}
            for r in rows
        ],
    }


@app.get("/history/anomalies")
def history_anomalies(
    days: int = Query(30, ge=7, le=365),
    hazard: Optional[str] = Query(None), country: Optional[str] = Query(None),
    bbox: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    """'Is this normal?': last N days vs the same window in previous years, per type."""
    f = _history_filters(hazard, None, None, country, bbox, None)
    f.pop("start"), f.pop("end")
    return {"anomalies": history.anomalies(db, days, **f), "coverage": history.coverage(db)}


# ── Simulations ───────────────────────────────────────────────────────────────

def _sim(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Terrain or weather service unavailable: {exc}")


@app.get("/simulate/earthquake")
def simulate_earthquake(lat: float = Query(..., ge=-85, le=85), lon: float = Query(..., ge=-180, le=180),
                        magnitude: float = Query(..., ge=4.0, le=9.6), depth_km: float = Query(10, ge=0, le=700),
                        db: Session = Depends(get_db)):
    """Shaking intensity and P/S wave arrival for a scenario earthquake."""
    return _sim(sim_run.earthquake, db, lon, lat, magnitude, depth_km)


@app.get("/simulate/wildfire")
def simulate_wildfire(lat: float = Query(..., ge=-85, le=85), lon: float = Query(..., ge=-180, le=180),
                      hours: int = Query(24, ge=1, le=48), fuel: str = Query("grass", pattern="^(grass|forest)$"),
                      curing_pct: float = Query(90, ge=20, le=100), drought_factor: float = Query(10, ge=1, le=10),
                      fuel_t_ha: float = Query(15, ge=2, le=40),
                      wind_kmh: Optional[float] = Query(None, ge=0, le=150),
                      wind_from_deg: Optional[float] = Query(None, ge=0, le=360),
                      temp_c: Optional[float] = Query(None, ge=-20, le=55),
                      rh: Optional[float] = Query(None, ge=1, le=100),
                      db: Session = Depends(get_db)):
    """Fire spread from an ignition point: forecast weather, or a set wind/temperature/humidity."""
    return _sim(sim_run.wildfire, db, lon, lat, hours, fuel, curing_pct, drought_factor, fuel_t_ha,
                wind_kmh, wind_from_deg, temp_c, rh)


@app.get("/simulate/flood")
def simulate_flood(lat: float = Query(..., ge=-85, le=85), lon: float = Query(..., ge=-180, le=180),
                   max_rise_m: float = Query(8, ge=0.5, le=30), half_km: float = Query(15, ge=3, le=60),
                   db: Session = Depends(get_db)):
    """Which ground floods first as water rises from a river point or the sea."""
    return _sim(sim_run.flood, db, lon, lat, max_rise_m, half_km)


@app.get("/simulate/cyclone")
def simulate_cyclone(hazard_id: Optional[int] = Query(None, description="a cyclone's /hazards id"),
                     event_id: Optional[int] = Query(None, description="a GDACS cyclone event id"),
                     lat: Optional[float] = Query(None, ge=-60, le=60), lon: Optional[float] = Query(None, ge=-180, le=180),
                     heading_deg: float = Query(315, ge=0, le=360), speed_kmh: float = Query(15, ge=3, le=60),
                     wind_kmh: float = Query(200, ge=65, le=320), hours: int = Query(48, ge=12, le=120),
                     db: Session = Depends(get_db)):
    """
    Wind swath of a tropical cyclone: a real storm's track and forecast (hazard_id or
    event_id), or a what-if storm passing (lat, lon) with a heading, speed and peak wind.
    """
    from sim import tracks

    def run():
        if hazard_id is not None or event_id is not None:
            eid = event_id
            if eid is None:
                row = db.execute(text("SELECT props->>'event_id' FROM hazard_events "
                                      "WHERE id = :i AND hazard = 'cyclone'"), {"i": hazard_id}).scalar()
                if not row:
                    raise HTTPException(status_code=404, detail="No cyclone with that id")
                eid = int(row)
            track = tracks.gdacs_track(eid)
        elif lat is not None and lon is not None:
            track = tracks.synthetic_track(lon, lat, heading_deg, speed_kmh, wind_kmh, hours)
            track["params"] = {"landfall": [lon, lat], "heading_deg": heading_deg,
                               "speed_kmh": speed_kmh, "wind_kmh": wind_kmh, "hours": hours}
        else:
            raise ValueError("Give a cyclone (hazard_id or event_id) or a what-if point (lat, lon).")
        return sim_run.cyclone(db, track)
    return _sim(run)


@app.get("/simulate/tsunami")
def simulate_tsunami(lat: float = Query(..., ge=-80, le=80), lon: float = Query(..., ge=-180, le=180),
                     magnitude: float = Query(..., ge=6.5, le=9.6), depth_km: float = Query(20, ge=0, le=700),
                     hours: float = Query(8, ge=1, le=24), db: Session = Depends(get_db)):
    """Travel time of a tsunami across the ocean and the wave height expected on each coast."""
    return _sim(sim_run.tsunami, db, lon, lat, magnitude, depth_km, hours)


@app.get("/simulate/scenarios")
def simulate_scenarios(db: Session = Depends(get_db)):
    """Ready-made scenarios from live data and the archive."""
    out = []
    q = db.execute(text("""
        SELECT title, severity, COALESCE((props->>'depth_km')::float, 10) AS depth,
               ST_X(centroid) AS lon, ST_Y(centroid) AS lat, started_at
        FROM hazard_events
        WHERE hazard = 'earthquake' AND started_at >= NOW() - INTERVAL '7 days'
        ORDER BY severity DESC NULLS LAST LIMIT 1
    """)).mappings().first()
    if q:
        out.append({"kind": "earthquake", "group": "Live", "title": q["title"],
                    "params": {"lat": q["lat"], "lon": q["lon"], "magnitude": q["severity"], "depth_km": q["depth"]}})
    f = db.execute(text("""
        SELECT id, max_frp, ST_Y(centroid) AS lat, ST_X(centroid) AS lon, last_seen
        FROM fire_incidents
        WHERE merged_into IS NULL AND last_seen >= NOW() - INTERVAL '48 hours'
        ORDER BY max_frp DESC NULLS LAST LIMIT 1
    """)).mappings().first() if _has_table(db, "fire_incidents") else None
    if f:
        out.append({"kind": "wildfire", "group": "Live",
                    "title": f"Largest active fire ({round(f['max_frp'] or 0)} MW)",
                    "params": {"lat": f["lat"], "lon": f["lon"], "hours": 24, "fuel": "forest"}})
    fl = db.execute(text("""
        SELECT title, ST_X(centroid) AS lon, ST_Y(centroid) AS lat
        FROM hazard_events WHERE hazard = 'flood' AND is_current
        ORDER BY CASE alert_level WHEN 'red' THEN 0 WHEN 'orange' THEN 1 ELSE 2 END, started_at DESC LIMIT 1
    """)).mappings().first()
    if fl:
        out.append({"kind": "flood", "group": "Live", "title": fl["title"],
                    "params": {"lat": fl["lat"], "lon": fl["lon"], "max_rise_m": 6}})
    for c in db.execute(text("""
        SELECT id, title, severity FROM hazard_events
        WHERE hazard = 'cyclone' AND is_current AND props ? 'event_id'
        ORDER BY severity DESC NULLS LAST LIMIT 3
    """)).mappings().all():
        out.append({"kind": "cyclone", "group": "Live", "title": c["title"].replace("Tropical Cyclone ", ""),
                    "params": {"hazard_id": c["id"]}})
    t = db.execute(text("""
        SELECT title, severity, COALESCE((props->>'depth_km')::float, 10) AS depth,
               ST_X(centroid) AS lon, ST_Y(centroid) AS lat
        FROM hazard_events
        WHERE hazard = 'earthquake' AND severity >= 6.5 AND started_at >= NOW() - INTERVAL '7 days'
          AND COALESCE((props->>'depth_km')::float, 10) <= 100
        ORDER BY severity DESC LIMIT 1
    """)).mappings().first()
    if t:
        out.append({"kind": "tsunami", "group": "Live", "title": t["title"],
                    "params": {"lat": t["lat"], "lon": t["lon"], "magnitude": t["severity"],
                               "depth_km": t["depth"], "hours": 8}})
    # Well-known places to explore the models (coordinates only; the run uses real terrain)
    out += [
        # Cyclones: GDACS event ids (tracks fetched from GDACS)
        {"kind": "cyclone", "group": "Historical", "title": "Cyclone Amphan · Bay of Bengal · May 2020",
         "params": {"event_id": 1000667}},
        {"kind": "cyclone", "group": "Historical", "title": "Hurricane Dorian · Bahamas · Sep 2019",
         "params": {"event_id": 1000588}},
        {"kind": "cyclone", "group": "Historical", "title": "Cyclone Idai · Mozambique · Mar 2019",
         "params": {"event_id": 1000552}},
        {"kind": "cyclone", "group": "Historical", "title": "Cyclone Biparjoy · Arabian Sea · Jun 2023",
         "params": {"event_id": 1000975}},
        {"kind": "cyclone", "group": "What if", "title": "Category 4 cyclone into Karachi",
         "params": {"lat": 24.80, "lon": 66.95, "heading_deg": 20, "speed_kmh": 14, "wind_kmh": 220, "hours": 48}},
        {"kind": "cyclone", "group": "What if", "title": "Category 5 cyclone into Chittagong, Bangladesh",
         "params": {"lat": 22.30, "lon": 91.75, "heading_deg": 15, "speed_kmh": 18, "wind_kmh": 260, "hours": 48}},
        # Tsunamis: USGS epicentres
        {"kind": "tsunami", "group": "Historical", "title": "Tōhoku, Japan · M9.1 · 11 Mar 2011",
         "params": {"lat": 38.297, "lon": 142.373, "magnitude": 9.1, "depth_km": 29, "hours": 12}},
        {"kind": "tsunami", "group": "Historical", "title": "Sumatra–Andaman · M9.1 · 26 Dec 2004",
         "params": {"lat": 3.316, "lon": 95.854, "magnitude": 9.1, "depth_km": 30, "hours": 10}},
        {"kind": "tsunami", "group": "Historical", "title": "Maule, Chile · M8.8 · 27 Feb 2010",
         "params": {"lat": -36.122, "lon": -72.898, "magnitude": 8.8, "depth_km": 23, "hours": 16}},
        {"kind": "tsunami", "group": "What if", "title": "M8.7 on the Makran coast, off Pakistan",
         "params": {"lat": 24.9, "lon": 63.5, "magnitude": 8.7, "depth_km": 20, "hours": 6}},
        {"kind": "tsunami", "group": "What if", "title": "M9.0 Cascadia, off Oregon and Washington",
         "params": {"lat": 45.5, "lon": -125.0, "magnitude": 9.0, "depth_km": 20, "hours": 12}},
        {"kind": "earthquake", "group": "Historical", "title": "Kahramanmaraş, Türkiye · M7.8 · 6 Feb 2023",
         "params": {"lat": 37.226, "lon": 37.014, "magnitude": 7.8, "depth_km": 10}},
        {"kind": "earthquake", "group": "What if", "title": "M7.5 under Karachi",
         "params": {"lat": 24.86, "lon": 67.01, "magnitude": 7.5, "depth_km": 15}},
        {"kind": "wildfire", "group": "What if", "title": "Grass fire east of Kamloops, BC · hot dry day",
         "params": {"lat": 50.70, "lon": -120.15, "hours": 12, "fuel": "grass",
                    "wind_kmh": 35, "wind_from_deg": 250, "temp_c": 34, "rh": 15}},
        {"kind": "wildfire", "group": "What if", "title": "Forest fire on Mount Penteli, Athens · 'meltemi' day",
         "params": {"lat": 38.07, "lon": 23.88, "hours": 12, "fuel": "forest",
                    "wind_kmh": 50, "wind_from_deg": 300, "temp_c": 38, "rh": 12}},
        {"kind": "flood", "group": "What if", "title": "Indus rising at Sukkur, Pakistan",
         "params": {"lat": 27.70, "lon": 68.86, "max_rise_m": 6, "half_km": 25}},
        {"kind": "flood", "group": "What if", "title": "Storm surge on the Ganges delta, Bangladesh",
         "params": {"lat": 21.75, "lon": 89.6, "max_rise_m": 5, "half_km": 40}},
    ]
    return {"scenarios": out}


def _has_table(db, name: str) -> bool:
    return bool(db.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": name}).scalar())


# ── Dashboard stats ───────────────────────────────────────────────────────────

@app.get("/stats")
def get_stats(
    days: int = Query(7, ge=1, le=90),
    db: Session = Depends(get_db),
):
    """
    Headline numbers and per-day counts for the dashboard.
    Days are UTC calendar days, oldest first, zero-filled, ending today.
    """
    kpis = db.execute(text("""
        SELECT
            (SELECT COUNT(*) FROM fire_incidents
              WHERE merged_into IS NULL AND last_seen >= NOW() - INTERVAL '24 hours')
                AS active_fires_24h,
            (SELECT COUNT(*) FROM fire_incidents
              WHERE merged_into IS NULL AND first_seen >= NOW() - INTERVAL '24 hours')
                AS new_fires_24h,
            (SELECT COUNT(*) FROM events
              WHERE hazard = 'fire' AND detected_at >= NOW() - INTERVAL '24 hours')
                AS detections_24h,
            (SELECT COUNT(*) FROM alerts WHERE sent_at >= NOW() - INTERVAL '24 hours')
                AS alerts_24h,
            (SELECT COUNT(*) FROM events
              WHERE hazard = 'flood' AND ingested_at >= NOW() - INTERVAL '30 days')
                AS floods_30d
    """)).mappings().one()

    strongest = db.execute(text("""
        SELECT id, max_frp, pixel_count, last_seen,
               ST_X(centroid) AS lon, ST_Y(centroid) AS lat
        FROM fire_incidents
        WHERE merged_into IS NULL AND last_seen >= NOW() - INTERVAL '24 hours'
        ORDER BY max_frp DESC NULLS LAST
        LIMIT 1
    """)).mappings().first()

    daily = db.execute(text("""
        WITH bounds AS (
            -- Midnight UTC at the start of the first day, as an absolute timestamp
            SELECT (((NOW() AT TIME ZONE 'UTC')::date - (:days - 1))::timestamp
                    AT TIME ZONE 'UTC') AS start_ts
        ),
        d AS (
            SELECT generate_series(
                (NOW() AT TIME ZONE 'UTC')::date - (:days - 1),
                (NOW() AT TIME ZONE 'UTC')::date,
                INTERVAL '1 day'
            )::date AS day
        ),
        det AS (
            SELECT (detected_at AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS n
            FROM events
            WHERE hazard = 'fire'
              AND detected_at >= (SELECT start_ts FROM bounds)
            GROUP BY 1
        ),
        inc AS (
            SELECT (first_seen AT TIME ZONE 'UTC')::date AS day, COUNT(*) AS n
            FROM fire_incidents
            WHERE merged_into IS NULL
              AND first_seen >= (SELECT start_ts FROM bounds)
            GROUP BY 1
        )
        SELECT d.day, COALESCE(det.n, 0) AS detections, COALESCE(inc.n, 0) AS new_fires
        FROM d
        LEFT JOIN det USING (day)
        LEFT JOIN inc USING (day)
        ORDER BY d.day
    """), {"days": days}).mappings().all()

    by_type = db.execute(text("""
        SELECT hazard,
               COUNT(*)                                     AS total,
               COUNT(*) FILTER (WHERE alert_level = 'orange') AS orange,
               COUNT(*) FILTER (WHERE alert_level = 'red')    AS red
        FROM hazard_events
        WHERE is_current AND COALESCE(ended_at, started_at) >= NOW() - INTERVAL '7 days'
        GROUP BY hazard
    """)).mappings().all()
    hazards_7d = {h: {"total": 0, "orange": 0, "red": 0} for h in HAZARD_TYPES}
    for r in by_type:
        hazards_7d[r["hazard"]] = {"total": int(r["total"]), "orange": int(r["orange"]), "red": int(r["red"])}
    hazards_7d["wildfire"]["firms_active_24h"] = int(kpis["active_fires_24h"])

    return {
        "hazards_7d": hazards_7d,
        "kpis": {k: int(v) for k, v in kpis.items()},
        "strongest_fire": (
            {
                "incident_id": strongest["id"],
                "max_frp": strongest["max_frp"],
                "detections": strongest["pixel_count"],
                "last_seen": strongest["last_seen"].isoformat(),
                "lon": strongest["lon"],
                "lat": strongest["lat"],
            }
            if strongest else None
        ),
        "daily": [
            {"date": r["day"].isoformat(), "detections": int(r["detections"]),
             "new_fires": int(r["new_fires"])}
            for r in daily
        ],
    }


# ── Alerts feed (Phase 5) ─────────────────────────────────────────────────────

@app.get("/alerts")
def get_alerts(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Return recent alerts joined with the event hazard type."""
    sql = text("""
        SELECT a.id, a.event_id, a.incident_id, a.hazard_event_id, a.sent_at, a.channel,
               a.message, COALESCE(e.hazard, h.hazard) AS hazard
        FROM alerts a
        LEFT JOIN events e ON e.id = a.event_id
        LEFT JOIN hazard_events h ON h.id = a.hazard_event_id
        ORDER BY a.sent_at DESC
        LIMIT :limit
    """)
    rows = db.execute(sql, {"limit": limit}).mappings().all()
    return {
        "alerts": [
            {
                "id": r["id"],
                "event_id": r["event_id"],
                "incident_id": r["incident_id"],
                "hazard_event_id": r["hazard_event_id"],
                "sent_at": r["sent_at"].isoformat() if r["sent_at"] else None,
                "channel": r["channel"],
                "message": r["message"],
                "hazard": r["hazard"],
            }
            for r in rows
        ]
    }


# ── Flood detection (Phase 3) — direct endpoint for testing ──────────────────

class FloodRequest(BaseModel):
    bbox: list[float]           # [w, s, e, n]
    event_date: str             # YYYY-MM-DD
    window_days: int = 12


@app.post("/detect/flood")
def detect_flood_endpoint(req: FloodRequest):
    """
    Direct Sentinel-1 flood detection (bypasses the LLM).
    Returns {area_km2, geometry (GeoJSON), pre_date, post_date}.
    Use for testing or scripted ingestion.
    """
    try:
        from agent.tools import detect_flood
        result = detect_flood(req.bbox, req.event_date, req.window_days)
        return result
    except Exception as exc:
        log.exception("Flood detection error")
        return {"error": str(exc), "area_km2": 0, "geometry": None}
