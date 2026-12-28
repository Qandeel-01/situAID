"""
RAG (retrieval-augmented generation) layer.

Embeds text with sentence-transformers (all-MiniLM-L6-v2, 384 dim, local, no API key).
Stores vectors in the `documents` table via pgvector's <=> cosine distance operator.
"""
import logging
import os
from functools import lru_cache
from typing import Optional

from sqlalchemy import text

from db import SessionLocal

log = logging.getLogger(__name__)


# ── Embedding ─────────────────────────────────────────────────────────────────

@lru_cache(maxsize=1)
def _model():
    """Load the sentence-transformer once and cache it for the process lifetime."""
    from sentence_transformers import SentenceTransformer
    log.info("Loading embedding model (all-MiniLM-L6-v2)…")
    m = SentenceTransformer("all-MiniLM-L6-v2")
    log.info("Embedding model ready")
    return m


def embed(input_text: str) -> list[float]:
    """Return a normalized 384-dim embedding for input_text."""
    return _model().encode(input_text, normalize_embeddings=True).tolist()


def _vec_literal(vec: list[float]) -> str:
    """Format a Python list as the pgvector literal '[0.1,0.2,...]'."""
    return "[" + ",".join(f"{v:.6f}" for v in vec) + "]"


# ── Storage ───────────────────────────────────────────────────────────────────

def store_document(
    kind: str,
    body: str,
    ref_event_id: Optional[int] = None,
    geom_wkt: Optional[str] = None,
) -> int:
    """Embed body and insert into documents. Returns the new document id."""
    vec = embed(body)
    sql = text("""
        INSERT INTO documents (kind, ref_event_id, geom, text, embedding, created_at)
        VALUES (
            :kind,
            :ref_event_id,
            CASE WHEN :geom IS NOT NULL
                 THEN ST_GeomFromText(:geom, 4326)
                 ELSE NULL END,
            :body,
            :vec::vector,
            NOW()
        )
        RETURNING id
    """)
    with SessionLocal() as db:
        row = db.execute(sql, {
            "kind": kind,
            "ref_event_id": ref_event_id,
            "geom": geom_wkt,
            "body": body,
            "vec": _vec_literal(vec),
        }).fetchone()
        db.commit()
    return row[0]


def embed_new_events(event_ids: list[int]) -> None:
    """
    Generate and store an embedding summary for each newly ingested event.
    Called by the scheduler after every ingest cycle.
    Errors are logged but never re-raised (non-critical path).
    """
    if not event_ids:
        return

    # Worldwide ingest brings ~100k fire pixels a day: embedding each one would take
    # hours, so only strong fires are stored (strongest first, capped per cycle).
    # Floods are always embedded.
    min_frp = float(os.environ.get("RAG_FIRE_MIN_FRP", "100"))
    cap = int(os.environ.get("RAG_MAX_PER_CYCLE", "200"))
    sql = text("""
        SELECT e.id, e.hazard, e.frp, e.detected_at, e.props,
               ST_X(ST_Centroid(e.geom::geometry)) AS lon,
               ST_Y(ST_Centroid(e.geom::geometry)) AS lat
        FROM events e
        -- Skip events that already have a document
        WHERE e.id = ANY(:ids)
          AND (e.hazard <> 'fire' OR COALESCE(e.frp, 0) >= :min_frp)
          AND NOT EXISTS (
              SELECT 1 FROM documents d WHERE d.ref_event_id = e.id
          )
        ORDER BY (e.hazard = 'fire'), e.frp DESC NULLS LAST
        LIMIT :cap
    """)
    with SessionLocal() as db:
        rows = db.execute(sql, {"ids": event_ids, "min_frp": min_frp, "cap": cap}).mappings().all()

    for r in rows:
        hazard = r["hazard"]
        lat = round(float(r["lat"]), 3)
        lon = round(float(r["lon"]), 3)
        date = r["detected_at"].strftime("%Y-%m-%d")

        if hazard == "fire":
            frp = r["frp"] or 0
            severity = f"FRP {frp:.0f} MW"
        else:
            area = (r["props"] or {}).get("area_km2", "unknown")
            severity = f"flood area {area} km²"

        summary = (
            f"{hazard.capitalize()} detected near ({lat}, {lon}) "
            f"on {date}. Severity: {severity}."
        )
        try:
            store_document("event", summary, ref_event_id=r["id"])
        except Exception as exc:
            log.warning("RAG embed failed for event %d: %s", r["id"], exc)


# ── Retrieval ─────────────────────────────────────────────────────────────────

def search_context(query: str, k: int = 5) -> list[dict]:
    """
    Return the top-k documents most similar to query (cosine similarity via pgvector <=>).
    Returns [] if the documents table is empty or an error occurs.
    """
    try:
        vec = embed(query)
        sql = text("""
            SELECT id, kind, ref_event_id, text,
                   1 - (embedding <=> :vec::vector) AS similarity,
                   created_at
            FROM documents
            ORDER BY embedding <=> :vec::vector
            LIMIT :k
        """)
        with SessionLocal() as db:
            rows = db.execute(sql, {"vec": _vec_literal(vec), "k": k}).mappings().all()

        return [
            {
                "id": r["id"],
                "kind": r["kind"],
                "ref_event_id": r["ref_event_id"],
                "text": r["text"],
                "similarity": round(float(r["similarity"]), 3),
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ]
    except Exception as exc:
        log.warning("search_context failed: %s", exc)
        return []
