"""
FIRMS satellite fire ingest, worldwide by default.

A worldwide 48 h window holds roughly 150-250k detections, so rows are inserted in
batches, rows already stored are skipped before they reach the database, and old
detections are purged after FIRE_RETENTION_DAYS (fire incidents are kept).
"""
import csv
import io
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from db import Event, SessionLocal

log = logging.getLogger(__name__)

FIRMS_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
DEFAULT_SOURCES = "VIIRS_NOAA20_NRT,VIIRS_NOAA21_NRT,VIIRS_SNPP_NRT,MODIS_NRT"
# Always fetch two days: "1 day" is the current UTC day only, which would miss late
# NRT rows from yesterday's passes just after midnight.
DAYS = 2
BATCH = 5000
# NRT rows for one overpass arrive within ~3 h; anything older than the newest stored
# detection for that source minus this margin is already in the database.
SKIP_MARGIN = timedelta(hours=12)


def sources() -> list[str]:
    raw = os.environ.get("FIRMS_SOURCES", DEFAULT_SOURCES)
    return [s.strip() for s in raw.split(",") if s.strip()]


def area() -> str:
    """FIRMS area: 'world' (default, also for an empty AOI_BBOX) or 'w,s,e,n'."""
    raw = os.environ.get("AOI_BBOX", "").strip()
    if not raw or raw.lower() == "world":
        return "world"
    parts = [float(x) for x in raw.split(",")]
    if len(parts) != 4:
        raise ValueError("AOI_BBOX must be 'world' or 'west,south,east,north'")
    return ",".join(f"{p:g}" for p in parts)


def parse_csv(body: str, source: str) -> list[dict]:
    rows = []
    for row in csv.DictReader(io.StringIO(body)):
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
            time_str = row.get("acq_time", "0000").zfill(4)
            dt = datetime.strptime(
                f"{row['acq_date']} {time_str[:2]}:{time_str[2:]}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=timezone.utc)
            rows.append({
                "hazard": "fire",
                "geom": f"SRID=4326;POINT({lon} {lat})",
                "detected_at": dt,
                "frp": float(row.get("frp") or 0) or None,
                "confidence": row.get("confidence", ""),
                "source": source,
                "props": {
                    "latitude": lat,
                    "longitude": lon,
                    "brightness": row.get("bright_ti4") or row.get("brightness"),
                    "satellite": row.get("satellite", ""),
                    "instrument": row.get("instrument", ""),
                    "daynight": row.get("daynight", ""),
                },
            })
        except (KeyError, ValueError) as exc:
            log.debug("Skipping malformed row from %s: %s", source, exc)
    return rows


def _fetch_source(client: httpx.Client, key: str, source: str, where: str) -> list[dict]:
    url = f"{FIRMS_BASE}/{key}/{source}/{where}/{DAYS}"
    try:
        resp = client.get(url, timeout=240)   # a worldwide request takes ~30 s
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        # Never log the URL: it contains the MAP key
        log.warning("FIRMS fetch failed for %s: %s", source, type(exc).__name__)
        return []
    if not resp.text.lstrip().startswith("latitude"):
        log.warning("FIRMS returned no CSV for %s: %s", source, resp.text[:120].strip())
        return []
    return parse_csv(resp.text, source)


def _newest(db, source: str):
    return db.execute(text(
        "SELECT MAX(detected_at) FROM events WHERE hazard = 'fire' AND source = :s"
    ), {"s": source}).scalar()


def store(db, rows: list[dict]) -> list[int]:
    """Insert in batches (Postgres caps one statement at 65,535 parameters)."""
    ids: list[int] = []
    for i in range(0, len(rows), BATCH):
        stmt = (
            insert(Event)
            .values(rows[i:i + BATCH])
            .on_conflict_do_nothing(constraint="uq_event_source_geom_time")
            .returning(Event.id)
        )
        ids.extend(r[0] for r in db.execute(stmt).fetchall())
        db.commit()
    return ids


def ingest() -> list[int]:
    """Fetch FIRMS data and upsert into events. Returns IDs of newly inserted rows."""
    key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    if not key:
        log.error("FIRMS_MAP_KEY not set")
        return []

    where = area()
    new_ids: list[int] = []
    with httpx.Client(headers={"User-Agent": "situAID/2.0 (fire monitor)"}) as client, SessionLocal() as db:
        for source in sources():
            rows = _fetch_source(client, key, source, where)
            if not rows:
                continue
            newest = _newest(db, source)
            if newest is not None:
                cutoff = newest - SKIP_MARGIN
                rows = [r for r in rows if r["detected_at"] >= cutoff]
            ids = store(db, rows)
            new_ids.extend(ids)
            log.info("FIRMS %s (%s): %d rows, %d new", source, where, len(rows), len(ids))
    return new_ids


def purge_old_fires() -> int:
    """Delete fire detections older than FIRE_RETENTION_DAYS (default 14)."""
    days = int(os.environ.get("FIRE_RETENTION_DAYS", "14"))
    if days <= 0:
        return 0
    with SessionLocal() as db:
        n = db.execute(text(
            "DELETE FROM events WHERE hazard = 'fire' AND detected_at < NOW() - make_interval(days => :d)"
        ), {"d": days}).rowcount
        db.commit()
    if n:
        log.info("Purged %d fire detections older than %d days", n, days)
    return n
