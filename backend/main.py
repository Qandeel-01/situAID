import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.orm import Session

import gee
import scheduler
from db import get_db, init_db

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

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {"status": "ok", "gee": gee.ready(), "ingest": scheduler.status()}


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


@app.get("/incidents")
def get_incidents(
    hours: int = Query(48, ge=1, le=720),
    bbox: Optional[str] = Query(None, description="w,s,e,n"),
    min_frp: float = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """GeoJSON of fire incidents (clustered FIRMS pixels), one feature per fire, as its extent."""
    filters = [
        "merged_into IS NULL",
        "last_seen >= NOW() - (:hours * INTERVAL '1 hour')",
        "COALESCE(max_frp, 0) >= :min_frp",
    ]
    params: dict = {"hours": hours, "min_frp": min_frp}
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
        LIMIT 2000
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


# ── Alerts feed (Phase 5) ─────────────────────────────────────────────────────

@app.get("/alerts")
def get_alerts(
    limit: int = Query(50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Return recent alerts joined with the event hazard type."""
    sql = text("""
        SELECT a.id, a.event_id, a.incident_id, a.sent_at, a.channel, a.message, e.hazard
        FROM alerts a
        LEFT JOIN events e ON e.id = a.event_id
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
