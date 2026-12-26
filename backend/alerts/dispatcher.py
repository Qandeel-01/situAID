"""
Alert dispatcher: find qualifying new hazards, generate an LLM briefing, send Telegram.
Called after every ingest cycle. Errors are always caught — never crashes the scheduler.

Fires are alerted once per *incident* (a cluster of FIRMS pixels, see clustering.py),
not once per pixel. Floods are alerted once per flood event.

"New" is judged by when a row reached the database (events.ingested_at /
fire_incidents.updated_at), never by satellite detection time: FIRMS NRT data
typically arrives ~3 h after the pass, so a detection-time window silently drops
most events.
"""
import logging
import os
import time

import anthropic
import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db import Alert, SessionLocal

log = logging.getLogger(__name__)

# Nominatim usage policy: at most 1 request per second
_NOMINATIM_MIN_INTERVAL_S = 1.1
_last_nominatim_call = 0.0


def _reverse_geocode(lon: float, lat: float) -> str:
    """Return a human-readable place name for (lon, lat), or coordinate string on failure."""
    global _last_nominatim_call
    wait = _NOMINATIM_MIN_INTERVAL_S - (time.monotonic() - _last_nominatim_call)
    if wait > 0:
        time.sleep(wait)

    contact = os.environ.get("CONTACT_EMAIL", "admin@localhost")
    headers = {"User-Agent": f"situAID/2.0 (alert dispatcher; {contact})"}
    try:
        with httpx.Client(timeout=10) as client:
            resp = client.get(
                "https://nominatim.openstreetmap.org/reverse",
                params={"lat": lat, "lon": lon, "format": "json"},
                headers=headers,
            )
            resp.raise_for_status()
            data = resp.json()
        return data.get("display_name", f"{lat:.3f}, {lon:.3f}")
    except Exception as exc:
        log.debug("Reverse geocode failed: %s", exc)
        return f"{lat:.3f}, {lon:.3f}"
    finally:
        _last_nominatim_call = time.monotonic()


def _fmt_coord(lat: float, lon: float) -> str:
    return f"{abs(lat):.3f}°{'N' if lat >= 0 else 'S'}, {abs(lon):.3f}°{'E' if lon >= 0 else 'W'}"


def _severity(event: dict) -> str:
    if event["hazard"] == "fire":
        s = f"max FRP {event.get('frp') or 0:.0f} MW"
        pixels = event.get("pixel_count")
        if pixels:
            s += f" across {pixels} satellite detection{'s' if pixels != 1 else ''}"
            if event.get("first_seen") and event.get("last_seen") and pixels > 1:
                s += (
                    f" between {event['first_seen'].strftime('%Y-%m-%d %H:%MZ')}"
                    f" and {event['last_seen'].strftime('%Y-%m-%d %H:%MZ')}"
                )
        return s
    area = (event.get("props") or {}).get("area_km2", "unknown")
    return f"flood area {area} km²"


def _generate_briefing(event: dict, place: str) -> str:
    """
    Ask Claude Haiku for a 2-sentence emergency alert briefing.
    Falls back to a plain-text summary if the API key is absent.
    """
    hazard = event["hazard"]
    coord = _fmt_coord(float(event["lat"]), float(event["lon"]))
    date = event["detected_at"].strftime("%Y-%m-%d %H:%MZ")
    severity = _severity(event)
    fallback = f"{hazard.capitalize()} detected near {place} ({coord}) on {date}. Severity: {severity}."

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return fallback

    prompt = (
        f"Write exactly 2 sentences: an emergency alert briefing for field coordinators. "
        f"Event: {hazard} detected near {place} ({coord}) "
        f"at {date}, severity {severity}. "
        f"Be factual, specific, and action-oriented. No preamble or sign-off."
    )
    try:
        client = anthropic.Anthropic(api_key=api_key)
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=150,
            messages=[{"role": "user", "content": prompt}],
        )
        return response.content[0].text.strip()
    except Exception as exc:
        log.warning("Haiku briefing failed: %s", exc)
        return fallback


def _qualifying_fires(db, frp_min: float, max_age_h: int, limit: int) -> list[dict]:
    """Fire incidents above threshold, never alerted, still burning recently."""
    sql = text("""
        SELECT
            fi.id              AS incident_id,
            fi.max_frp_event_id AS id,
            'fire'             AS hazard,
            fi.max_frp         AS frp,
            fi.pixel_count,
            fi.first_seen,
            fi.last_seen,
            fi.last_seen       AS detected_at,
            NULL::jsonb        AS props,
            ST_X(fi.centroid)  AS lon,
            ST_Y(fi.centroid)  AS lat
        FROM fire_incidents fi
        WHERE fi.merged_into IS NULL
          AND fi.alerted_at IS NULL
          AND fi.max_frp >= :frp_min
          AND fi.last_seen >= NOW() - make_interval(hours => :max_age_h)
        ORDER BY fi.max_frp DESC
        LIMIT :limit
    """)
    return [dict(r) for r in db.execute(
        sql, {"frp_min": frp_min, "max_age_h": max_age_h, "limit": limit}
    ).mappings().all()]


def _qualifying_floods(db, flood_min: float, max_age_h: int, limit: int) -> list[dict]:
    """Flood events above threshold, stored recently, never alerted."""
    sql = text("""
        SELECT
            NULL::int AS incident_id,
            e.id, e.hazard, e.frp, e.detected_at, e.props,
            ST_X(ST_Centroid(e.geom::geometry)) AS lon,
            ST_Y(ST_Centroid(e.geom::geometry)) AS lat
        FROM events e
        WHERE e.hazard = 'flood'
          AND e.ingested_at >= NOW() - make_interval(hours => :max_age_h)
          AND (e.props->>'area_km2')::float >= :flood_min
          AND NOT EXISTS (
              SELECT 1 FROM alerts a
              WHERE a.event_id = e.id AND a.channel = 'telegram'
          )
        ORDER BY e.ingested_at DESC
        LIMIT :limit
    """)
    return [dict(r) for r in db.execute(
        sql, {"flood_min": flood_min, "max_age_h": max_age_h, "limit": limit}
    ).mappings().all()]


def _record(event: dict, message: str) -> None:
    with SessionLocal() as db:
        db.execute(
            pg_insert(Alert)
            .values(
                event_id=event["id"],
                incident_id=event.get("incident_id"),
                channel="telegram",
                message=message,
            )
            .on_conflict_do_nothing(constraint="uq_alert_event_channel")
        )
        if event.get("incident_id"):
            db.execute(
                text("UPDATE fire_incidents SET alerted_at = NOW() WHERE id = :id"),
                {"id": event["incident_id"]},
            )
        db.commit()


def dispatch() -> None:
    """
    Find fire incidents and floods that exceed alert thresholds and have not been
    alerted, generate a briefing for each, send to Telegram, and record the alert.
    """
    frp_min   = float(os.environ.get("ALERT_FRP_MIN", "100"))
    flood_min = float(os.environ.get("ALERT_FLOOD_KM2_MIN", "5"))
    # Don't alert on fires that stopped burning long ago (e.g. on first startup backfill)
    max_age_h = int(os.environ.get("ALERT_MAX_AGE_HOURS", "24"))
    limit     = int(os.environ.get("ALERT_MAX_PER_CYCLE", "20"))

    with SessionLocal() as db:
        rows = _qualifying_fires(db, frp_min, max_age_h, limit)
        rows += _qualifying_floods(db, flood_min, max_age_h, limit)

    if not rows:
        return

    log.info("Dispatching alerts for %d qualifying event(s)", len(rows))

    from alerts.telegram import send_message

    for event in rows:
        label = f"incident {event['incident_id']}" if event.get("incident_id") else f"event {event['id']}"
        try:
            place = _reverse_geocode(event["lon"], event["lat"])
            message = _generate_briefing(event, place)

            sent = send_message(message)
            if sent is False:
                # Telegram is configured but the send failed: leave it unrecorded
                # so the next cycle retries it.
                log.warning("Alert for %s not recorded; will retry next cycle", label)
                continue

            _record(event, message)
            log.info("Alert recorded for %s", label)
        except Exception as exc:
            log.warning("Alert failed for %s: %s", label, exc)
