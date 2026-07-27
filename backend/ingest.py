import csv
import io
import logging
import os
from datetime import datetime, timezone

import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert

from db import Event, SessionLocal

log = logging.getLogger(__name__)

FIRMS_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
SOURCES = ["VIIRS_NOAA20_NRT", "VIIRS_SNPP_NRT", "MODIS_NRT"]
DAYS = 2


def _bbox() -> tuple[float, float, float, float]:
    raw = os.environ.get("AOI_BBOX", "-180,-60,180,80")
    parts = [float(x) for x in raw.split(",")]
    return parts[0], parts[1], parts[2], parts[3]


def _fetch_source(client: httpx.Client, key: str, source: str, bbox: tuple) -> list[dict]:
    w, s, e, n = bbox
    url = f"{FIRMS_BASE}/{key}/{source}/{w},{s},{e},{n}/{DAYS}"
    try:
        resp = client.get(url, timeout=60)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        log.warning("FIRMS fetch failed for %s: %s", source, exc)
        return []

    rows = []
    reader = csv.DictReader(io.StringIO(resp.text))
    for row in reader:
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
            date_str = row["acq_date"]
            time_str = row.get("acq_time", "0000").zfill(4)
            dt = datetime.strptime(
                f"{date_str} {time_str[:2]}:{time_str[2:]}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=timezone.utc)
            rows.append(
                {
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
                    },
                }
            )
        except (KeyError, ValueError) as exc:
            log.debug("Skipping malformed row from %s: %s", source, exc)
    return rows


def ingest() -> list[int]:
    """Fetch FIRMS data and upsert into events. Returns IDs of newly inserted rows."""
    key = os.environ.get("FIRMS_MAP_KEY", "")
    if not key:
        log.error("FIRMS_MAP_KEY not set")
        return []

    bbox = _bbox()
    new_ids: list[int] = []

    with httpx.Client() as client, SessionLocal() as db:
        for source in SOURCES:
            rows = _fetch_source(client, key, source, bbox)
            if not rows:
                continue

            stmt = (
                insert(Event)
                .values(rows)
                .on_conflict_do_nothing(constraint="uq_event_source_geom_time")
                .returning(Event.id)
            )
            result = db.execute(stmt)
            db.commit()
            ids = [row[0] for row in result.fetchall()]
            new_ids.extend(ids)
            log.info("Ingested %d new events from %s", len(ids), source)

    return new_ids
