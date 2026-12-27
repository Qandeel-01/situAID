"""
Populated places (Natural Earth 1:10m, public domain: 7,342 cities and towns with
population estimates) to say who a simulated event reaches. Loaded once, on first use.
"""
import logging
import math
import os

import httpx
from sqlalchemy import text

log = logging.getLogger(__name__)

PLACES_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
              "ne_10m_populated_places_simple.geojson")


def loaded(db) -> bool:
    return bool(db.execute(text("SELECT EXISTS (SELECT 1 FROM places)")).scalar())


def load_geojson(db, fc: dict) -> int:
    rows = []
    for f in fc.get("features", []):
        p = f.get("properties") or {}
        lon, lat = p.get("longitude"), p.get("latitude")
        if lon is None or lat is None or not p.get("name"):
            continue
        rows.append({"name": p["name"], "country": p.get("adm0name"), "pop": int(p.get("pop_max") or 0),
                     "kind": p.get("featurecla"), "lon": float(lon), "lat": float(lat)})
    db.execute(text("TRUNCATE places"))
    for i in range(0, len(rows), 1000):
        db.execute(text("""
            INSERT INTO places (name, country, pop, kind, geom)
            VALUES (:name, :country, :pop, :kind, ST_SetSRID(ST_MakePoint(:lon, :lat), 4326))
        """), rows[i:i + 1000])
    db.commit()
    return len(rows)


def ensure_loaded(db, client: httpx.Client | None = None) -> bool:
    if loaded(db):
        return True
    url = os.environ.get("PLACES_URL", PLACES_URL)   # empty: never download
    if not url:
        return False
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True)
    try:
        r = client.get(url)
        r.raise_for_status()
        n = load_geojson(db, r.json())
        log.info("Loaded %d populated places", n)
        return n > 0
    except Exception as exc:
        log.warning("Populated places not loaded (%s); simulations list no places", exc)
        db.rollback()
        return False
    finally:
        if own:
            client.close()


def haversine_km(lon1, lat1, lon2, lat2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def in_bbox(db, west, south, east, north, min_pop: int = 0, limit: int = 400) -> list[dict]:
    rows = db.execute(text("""
        SELECT name, country, pop, kind, ST_X(geom) AS lon, ST_Y(geom) AS lat
        FROM places
        WHERE geom && ST_MakeEnvelope(:w, :s, :e, :n, 4326) AND pop >= :min_pop
        ORDER BY pop DESC
        LIMIT :limit
    """), {"w": west, "s": south, "e": east, "n": north, "min_pop": min_pop, "limit": limit}).mappings().all()
    return [dict(r) for r in rows]
