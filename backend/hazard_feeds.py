"""
Multi-hazard feeds: USGS earthquakes and GDACS global disaster alerts.

ingest_hazards() runs on its own schedule (see scheduler.py) and upserts every
event into hazard_events on (source, source_id), so repeated runs update events
in place (new GDACS episodes, revised magnitudes) instead of duplicating them.

Sources (both free, no key):
- USGS earthquake feed (GeoJSON): magnitude, depth, tsunami flag, PAGER alert.
- GDACS (Global Disaster Alert and Coordination System, UN/EC): earthquakes,
  tropical cyclones, floods, volcanoes, droughts, wildfires, each with a
  Green/Orange/Red alert level that already accounts for population exposure.

Earthquakes appear in both feeds without a shared id. USGS is the record of
truth (richer data); a GDACS earthquake is matched to the USGS event at the same
place and time, and only contributes its alert level and report link. Unmatched
GDACS earthquakes are stored on their own.

Footprints: for cyclones, floods, volcanoes and droughts the GDACS polygon set
(wind-speed zones, flood/drought areas) is fetched when an event is new or has
changed, a limited number per run to stay gentle on the service.
"""
import logging
import os
from datetime import datetime, timedelta, timezone

import httpx
from shapely.geometry import shape
from shapely.ops import unary_union
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db import HazardEvent, SessionLocal

log = logging.getLogger(__name__)

USER_AGENT = "situAID/2.0 (hazard monitoring)"
USGS_DEFAULT_FEED = "https://earthquake.usgs.gov/earthquakes/feed/v1.0/summary/4.5_week.geojson"
GDACS_SEARCH = (
    "https://www.gdacs.org/gdacsapi/api/Events/geteventlist/SEARCH"
    "?eventlist={type}&alertlevel=green;orange;red"
)
GDACS_TYPES = {
    "EQ": "earthquake",
    "TC": "cyclone",
    "FL": "flood",
    "VO": "volcano",
    "DR": "drought",
    "WF": "wildfire",
}
FOOTPRINT_TYPES = {"TC", "FL", "VO", "DR"}
FOOTPRINTS_PER_RUN = 15
EARTHQUAKE_CURRENT_DAYS = 7   # a quake counts as "current" for a week (aftershock period)
ALERT_RANK = {None: 0, "green": 1, "orange": 2, "red": 3}
# USGS PAGER levels → GDACS-style three levels (PAGER yellow = regional response)
PAGER_TO_ALERT = {"green": "green", "yellow": "orange", "orange": "red", "red": "red"}


def _get(client: httpx.Client, url: str) -> dict | None:
    try:
        r = client.get(url, timeout=30)
        r.raise_for_status()
        # GDACS answers "204 No Content" when nothing matches: an empty result, not a failure
        if r.status_code == 204 or not r.content.strip():
            return {"type": "FeatureCollection", "features": []}
        return r.json()
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Feed request failed (%s): %s", url.split("?")[0], exc)
        return None


def _ts_ms(ms) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc) if ms is not None else None


def _ts_iso(s) -> datetime | None:
    """GDACS timestamps are UTC without an offset."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def max_alert(a: str | None, b: str | None) -> str | None:
    return a if ALERT_RANK.get(a, 0) >= ALERT_RANK.get(b, 0) else b


# ── Parsing (pure, unit-tested) ───────────────────────────────────────────────

def parse_usgs(fc: dict) -> list[dict]:
    rows = []
    current_after = datetime.now(timezone.utc) - timedelta(days=EARTHQUAKE_CURRENT_DAYS)
    for f in fc.get("features", []):
        p = f.get("properties") or {}
        coords = (f.get("geometry") or {}).get("coordinates") or []
        if p.get("type") != "earthquake" or len(coords) < 2 or p.get("mag") is None:
            continue
        lon, lat = coords[0], coords[1]
        depth = coords[2] if len(coords) > 2 else None
        started = _ts_ms(p.get("time"))
        rows.append({
            "source": "usgs",
            "source_id": f["id"],
            "hazard": "earthquake",
            "title": p.get("title") or f"M {p['mag']} earthquake",
            "alert_level": PAGER_TO_ALERT.get(p.get("alert")),
            "severity": float(p["mag"]),
            "severity_unit": "M",
            "severity_text": f"Magnitude {p['mag']} {p.get('magType') or ''}".strip()
                             + (f", depth {depth:.0f} km" if depth is not None else ""),
            "country": (p.get("place") or "").split(", ")[-1] or None,
            "started_at": started,
            "ended_at": started,
            "source_updated_at": _ts_ms(p.get("updated")),
            "is_current": started is not None and started >= current_after,
            "centroid": f"SRID=4326;POINT({lon} {lat})",
            "url": p.get("url"),
            "props": {
                "place": p.get("place"),
                "magnitude": p.get("mag"),
                "mag_type": p.get("magType"),
                "depth_km": depth,
                "tsunami": bool(p.get("tsunami")),
                "felt_reports": p.get("felt"),
                "significance": p.get("sig"),
                "pager_alert": p.get("alert"),
            },
        })
    return rows


def parse_gdacs(fc: dict) -> list[dict]:
    rows = []
    for f in fc.get("features", []):
        p = f.get("properties") or {}
        etype = p.get("eventtype")
        if etype not in GDACS_TYPES or not f.get("geometry"):
            continue
        try:
            geom = shape(f["geometry"])
        except Exception:
            continue
        pt = geom if geom.geom_type == "Point" else geom.centroid
        sev = p.get("severitydata") or {}
        if not sev.get("severity"):
            # GDACS floods report a placeholder "Magnitude 0": treat as no severity
            sev = {}
        urls = p.get("url") or {}
        rows.append({
            "source": "gdacs",
            "source_id": f"{etype}-{p['eventid']}",
            "hazard": GDACS_TYPES[etype],
            "title": p.get("name") or p.get("description") or GDACS_TYPES[etype].title(),
            "alert_level": (p.get("alertlevel") or "").lower() or None,
            "severity": sev.get("severity") or None,
            "severity_unit": sev.get("severityunit") or None,
            "severity_text": (sev.get("severitytext") or "").strip() or None,
            "country": p.get("country") or None,
            "started_at": _ts_iso(p.get("fromdate")),
            "ended_at": _ts_iso(p.get("todate")),
            "source_updated_at": _ts_iso(p.get("datemodified")),
            "is_current": str(p.get("iscurrent")).lower() == "true",
            "centroid": f"SRID=4326;POINT({pt.x} {pt.y})",
            "url": urls.get("report"),
            "props": {
                "gdacs_type": etype,
                "event_id": p.get("eventid"),
                "episode_id": p.get("episodeid"),
                "alert_score": p.get("alertscore"),
                "geometry_url": urls.get("geometry"),
                "countries": [c.get("countryname") for c in p.get("affectedcountries") or []],
            },
        })
    return [r for r in rows if r["started_at"] is not None]


def footprint_wkt(fc: dict) -> str | None:
    """Union of the polygons in a GDACS geometry response, simplified (~1 km)."""
    polys = []
    for f in fc.get("features", []):
        g = f.get("geometry") or {}
        if g.get("type") in ("Polygon", "MultiPolygon"):
            try:
                polys.append(shape(g).buffer(0))
            except Exception:
                continue
    if not polys:
        return None
    u = unary_union(polys).simplify(0.01, preserve_topology=True)
    return None if u.is_empty else u.wkt


# ── Storage ───────────────────────────────────────────────────────────────────

_UPDATABLE = [
    "hazard", "title", "alert_level", "severity", "severity_unit", "severity_text",
    "country", "started_at", "ended_at", "source_updated_at", "is_current",
    "centroid", "url",
]


def _upsert(db, rows: list[dict]) -> list[int]:
    """Upsert rows; returns ids of rows inserted by this call (new events)."""
    if not rows:
        return []
    stmt = pg_insert(HazardEvent).values(rows)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_hazard_source_id",
        set_={
            **{c: stmt.excluded[c] for c in _UPDATABLE},
            # Merge, don't replace: keeps keys added after ingest (footprint_for,
            # gdacs_alert/gdacs_report merged into USGS earthquakes)
            "props": HazardEvent.props.op("||")(stmt.excluded.props),
            "last_ingested_at": text("NOW()"),
        },
    ).returning(HazardEvent.id, HazardEvent.source_updated_at, HazardEvent.first_ingested_at,
                HazardEvent.last_ingested_at)
    # On insert both timestamps default to the same NOW(); an update moves last_ingested_at
    return [rid for rid, _upd, first, last in db.execute(stmt).all() if first == last]


def _merge_gdacs_earthquakes(db, rows: list[dict]) -> list[dict]:
    """
    Attach GDACS earthquakes to the matching USGS event (same place within ~50 km,
    same time within 2 min). Returns the GDACS rows with no USGS match.
    """
    unmatched = []
    for r in rows:
        match = db.execute(text("""
            SELECT id, alert_level FROM hazard_events
            WHERE source = 'usgs' AND hazard = 'earthquake'
              -- range form so the (hazard, started_at) index is used
              AND started_at BETWEEN CAST(:t AS timestamptz) - INTERVAL '2 minutes'
                                 AND CAST(:t AS timestamptz) + INTERVAL '2 minutes'
              AND ST_DWithin(centroid::geography, ST_GeomFromEWKT(:pt)::geography, 50000)
            ORDER BY ABS(EXTRACT(EPOCH FROM started_at - :t))
            LIMIT 1
        """), {"t": r["started_at"], "pt": r["centroid"]}).first()
        if match is None:
            unmatched.append(r)
            continue
        db.execute(text("""
            UPDATE hazard_events
            SET alert_level = :alert,
                props = COALESCE(props, '{}'::jsonb) || jsonb_build_object(
                    'gdacs_alert', CAST(:gdacs_alert AS text),
                    'gdacs_report', CAST(:report AS text),
                    'gdacs_event_id', CAST(:eid AS text))
            WHERE id = :id
        """), {
            "id": match.id,
            "alert": max_alert(match.alert_level, r["alert_level"]),
            "gdacs_alert": r["alert_level"],
            "report": r["url"],
            "eid": str(r["props"].get("event_id")),
        })
    return unmatched


def _fetch_footprints(client: httpx.Client, db) -> int:
    """Fetch GDACS footprints for new or changed events, a few per run."""
    todo = db.execute(text("""
        SELECT id, props->>'geometry_url' AS url
        FROM hazard_events
        WHERE source = 'gdacs'
          AND props->>'gdacs_type' = ANY(:types)
          AND props->>'geometry_url' IS NOT NULL
          -- Not yet fetched for this version of the event (marker set even when the
          -- response had no polygons, so such events aren't refetched every run)
          AND COALESCE(props->>'footprint_for', '<never>') <> COALESCE(source_updated_at::text, '')
          AND is_current
        ORDER BY CASE alert_level WHEN 'red' THEN 0 WHEN 'orange' THEN 1 ELSE 2 END,
                 started_at DESC
        LIMIT :n
    """), {"types": list(FOOTPRINT_TYPES), "n": FOOTPRINTS_PER_RUN}).all()

    done = 0
    for row in todo:
        fc = _get(client, row.url)
        wkt = footprint_wkt(fc) if fc else None
        # Record the attempt even without polygons, so it isn't refetched every run
        db.execute(text("""
            UPDATE hazard_events
            SET footprint = CASE WHEN CAST(:wkt AS text) IS NULL THEN footprint
                                 ELSE ST_GeomFromText(:wkt, 4326) END,
                props = props || jsonb_build_object('footprint_for', COALESCE(source_updated_at::text, '')),
                -- re-tag countries from the footprint
                country_codes = CASE WHEN CAST(:wkt AS text) IS NULL THEN country_codes ELSE NULL END
            WHERE id = :id
        """), {"id": row.id, "wkt": wkt})
        done += 1 if wkt else 0
    return done


def _retire_stale(db) -> int:
    """
    Events leave the live feeds without a final update (the USGS feed is a rolling
    week; GDACS lists the latest events), so clear is_current here: quakes after
    EARTHQUAKE_CURRENT_DAYS, GDACS events not seen in the feed for 3 days.
    """
    r = db.execute(text("""
        UPDATE hazard_events SET is_current = FALSE
        WHERE is_current AND (
            (hazard = 'earthquake' AND started_at < NOW() - make_interval(days => :eq_days))
            OR (source = 'gdacs' AND last_ingested_at < NOW() - INTERVAL '3 days')
        )
    """), {"eq_days": EARTHQUAKE_CURRENT_DAYS})
    return r.rowcount


def ingest_hazards(client: httpx.Client | None = None) -> dict:
    """Fetch USGS + GDACS, upsert into hazard_events. Returns counts per stage."""
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": USER_AGENT})
    stats = {"usgs": 0, "gdacs": 0, "new": 0, "footprints": 0, "new_ids": []}
    try:
        with SessionLocal() as db:
            usgs = _get(client, os.environ.get("USGS_FEED_URL", USGS_DEFAULT_FEED))
            if usgs:
                rows = parse_usgs(usgs)
                stats["usgs"] = len(rows)
                stats["new_ids"] += _upsert(db, rows)
                db.commit()

            for etype in GDACS_TYPES:
                fc = _get(client, GDACS_SEARCH.format(type=etype))
                if not fc:
                    continue
                rows = parse_gdacs(fc)
                stats["gdacs"] += len(rows)
                if etype == "EQ":
                    rows = _merge_gdacs_earthquakes(db, rows)
                # Dedupe within the batch (an upsert can't touch one row twice)
                rows = list({r["source_id"]: r for r in rows}.values())
                stats["new_ids"] += _upsert(db, rows)
                db.commit()

            stats["footprints"] = _fetch_footprints(client, db)
            stats["retired"] = _retire_stale(db)
            db.commit()
            from countries import tag_events
            stats["country_tagged"] = tag_events(db)
    finally:
        if own:
            client.close()

    stats["new"] = len(stats["new_ids"])
    log.info("Hazard feeds: %d USGS, %d GDACS events (%d new), %d footprints",
             stats["usgs"], stats["gdacs"], stats["new"], stats["footprints"])
    return stats
