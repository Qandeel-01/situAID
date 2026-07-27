"""
Alert dispatcher: find qualifying new events, generate LLM briefing, send Telegram.
Called after every ingest cycle. Errors are always caught — never crashes the scheduler.
"""
import logging
import os

import anthropic
import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db import Alert, SessionLocal

log = logging.getLogger(__name__)


def _reverse_geocode(lon: float, lat: float) -> str:
    """Return a human-readable place name for (lon, lat), or coordinate string on failure."""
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


def _generate_briefing(event: dict, place: str) -> str:
    """
    Ask Claude Haiku for a 2-sentence emergency alert briefing.
    Falls back to a plain-text summary if the API key is absent.
    """
    hazard = event["hazard"]
    lat = float(event["lat"])
    lon = float(event["lon"])
    date = event["detected_at"].strftime("%Y-%m-%d %H:%MZ")

    if hazard == "fire":
        frp = event.get("frp") or 0
        severity = f"FRP {frp:.0f} MW"
    else:
        area = (event.get("props") or {}).get("area_km2", "unknown")
        severity = f"flood area {area} km²"

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        return (
            f"{hazard.capitalize()} detected near {place} ({lat:.3f}°N, {lon:.3f}°E) "
            f"on {date}. Severity: {severity}."
        )

    prompt = (
        f"Write exactly 2 sentences: an emergency alert briefing for field coordinators. "
        f"Event: {hazard} detected near {place} ({lat:.3f}°N, {lon:.3f}°E) "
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
        return (
            f"{hazard.capitalize()} detected near {place} on {date}. "
            f"Severity: {severity}."
        )


def dispatch() -> None:
    """
    Find events that exceed alert thresholds and have not already been alerted,
    generate a briefing for each, send to Telegram, and record in the alerts table.
    """
    frp_min   = float(os.environ.get("ALERT_FRP_MIN", "100"))
    flood_min = float(os.environ.get("ALERT_FLOOD_KM2_MIN", "5"))

    sql = text("""
        SELECT
            e.id, e.hazard, e.frp, e.detected_at, e.props,
            ST_X(ST_Centroid(e.geom::geometry)) AS lon,
            ST_Y(ST_Centroid(e.geom::geometry)) AS lat
        FROM events e
        WHERE e.detected_at >= NOW() - INTERVAL '2 hours'
          AND NOT EXISTS (
              SELECT 1 FROM alerts a
              WHERE a.event_id = e.id AND a.channel = 'telegram'
          )
          AND (
              (e.hazard = 'fire'  AND e.frp >= :frp_min)
              OR
              (e.hazard = 'flood' AND (e.props->>'area_km2')::float >= :flood_min)
          )
        LIMIT 20
    """)

    with SessionLocal() as db:
        rows = db.execute(sql, {"frp_min": frp_min, "flood_min": flood_min}).mappings().all()

    if not rows:
        return

    log.info("Dispatching alerts for %d qualifying event(s)", len(rows))

    for r in rows:
        try:
            event = dict(r)
            place = _reverse_geocode(event["lon"], event["lat"])
            message = _generate_briefing(event, place)

            from alerts.telegram import send_message
            send_message(message)

            with SessionLocal() as db:
                stmt = (
                    pg_insert(Alert)
                    .values(
                        event_id=event["id"],
                        channel="telegram",
                        message=message,
                    )
                    .on_conflict_do_nothing(constraint="uq_alert_event_channel")
                )
                db.execute(stmt)
                db.commit()

            log.info("Alert recorded for event %d", event["id"])
        except Exception as exc:
            log.warning("Alert failed for event %d: %s", r["id"], exc)
