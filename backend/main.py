import logging
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import Depends, FastAPI, Query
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
    scheduler.start()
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
    return {"status": "ok", "gee": gee.ready()}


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
            detected_at, frp, confidence, source, props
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
                **(r["props"] or {}),
            },
        }
        for r in rows
    ]
    return {"type": "FeatureCollection", "features": features}


@app.post("/ingest")
def trigger_ingest():
    """Manually trigger a FIRMS ingest (returns count of new events)."""
    from ingest import ingest as run_ingest
    ids = run_ingest()
    return {"inserted": len(ids)}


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
        SELECT a.id, a.event_id, a.sent_at, a.channel, a.message, e.hazard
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
