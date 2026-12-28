"""
Impact of a disaster: the people and facilities inside its impact zone.

Zone      earthquake: predicted shaking of intensity VI+ (Allen, Wald & Worden 2012,
          the simulation model), split into VI / VII / VIII+ bands;
          cyclone, flood, drought, wildfire: the GDACS footprint, else a radius;
          volcano: 30 km; satellite fire: its outline plus 5 km.
People    WorldPop 2020 (UN-adjusted, 1 km), one GeoTIFF per country, downloaded on
          first use and cached in POP_CACHE_DIR.
Facility  OpenStreetMap via the Overpass API: health, education, emergency services,
          power plants, water works and airports, with names for the critical ones.

People counts are cheap and are refreshed in the background for current disasters;
facilities are looked up when an event is opened. Both are cached in `impacts`.
"""
import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx
from shapely.geometry import box, mapping, shape
from shapely.prepared import prep
from sqlalchemy import text

log = logging.getLogger(__name__)

POP_URL = ("https://data.worldpop.org/GIS/Population/Global_2000_2020_1km_UNadj/2020/"
           "{iso}/{iso_l}_ppp_2020_1km_Aggregated_UNadj.tif")
POP_SOURCE = "WorldPop 2020, UN-adjusted, 1 km"
OVERPASS_DEFAULT = "https://overpass-api.de/api/interpreter"
USER_AGENT = "situAID/2.0 (disaster impact)"
VERSION = "2"                          # bump to recompute every cached impact

# Natural Earth ADM0_A3 codes that differ from the ISO 3166 codes WorldPop uses
ISO_FIX = {"SDS": "SSD", "SAH": "ESH", "PSX": "PSE", "CYN": "CYP", "SOL": "SOM",
           "KAB": "KAZ", "ALD": "ALA", "KOS": "KOS"}

RADIUS_KM = {"volcano": 30, "cyclone": 100, "flood": 50, "wildfire": 10, "drought": 100}
FIRE_BUFFER_KM = 5
EQ_BANDS = [(8, "VIII+", "Severe shaking"), (7, "VII", "Very strong shaking"), (6, "VI", "Strong shaking")]

FACILITY_TYPES = [
    # key, label, Overpass filter, keep names?
    ("health", "Hospitals & clinics", '["amenity"~"^(hospital|clinic)$"]', True),
    ("education", "Schools & universities", '["amenity"~"^(school|kindergarten|college|university)$"]', False),
    ("emergency", "Fire & police stations", '["amenity"~"^(fire_station|police)$"]', False),
    ("power", "Power plants", '["power"="plant"]', True),
    ("water", "Water & wastewater works", '["man_made"~"^(water_works|wastewater_plant)$"]', False),
    ("airports", "Airports", '["aeroway"="aerodrome"]["iata"]', True),
]


def _max_facility_km2() -> float:
    return float(os.environ.get("IMPACT_FACILITY_MAX_KM2", "150000"))


# ── Population rasters ────────────────────────────────────────────────────────

_dl_lock = threading.Lock()
_missing: set[str] = set()


def _pop_dir() -> str:
    d = os.environ.get("POP_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "situaid-pop")
    os.makedirs(d, exist_ok=True)
    return d


def raster_path(iso: str) -> str | None:
    """Local path of the country's population GeoTIFF, downloading it once. None if absent."""
    iso = ISO_FIX.get(iso, iso)
    if iso in _missing:
        return None
    path = os.path.join(_pop_dir(), f"{iso}.tif")
    if os.path.exists(path):
        return path
    with _dl_lock:
        if os.path.exists(path):
            return path
        url = POP_URL.format(iso=iso, iso_l=iso.lower())
        tmp = path + ".part"
        try:
            with httpx.stream("GET", url, timeout=300, follow_redirects=True,
                              headers={"User-Agent": USER_AGENT}) as r:
                if r.status_code == 404:
                    _missing.add(iso)
                    return None
                r.raise_for_status()
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        f.write(chunk)
            os.replace(tmp, path)
            log.info("Population raster for %s downloaded", iso)
            return path
        except httpx.HTTPError as exc:
            log.warning("Population raster for %s failed: %s", iso, type(exc).__name__)
            if os.path.exists(tmp):
                os.remove(tmp)
            return None


def people_in(geom, isos: list[str]) -> tuple[int, dict[str, int], list[str]]:
    """Population inside geom (shapely, WGS84), summed over the given countries' rasters."""
    import numpy as np
    import rasterio
    from rasterio.mask import mask as rio_mask

    total, by_iso, missing = 0, {}, []
    shapes = [mapping(geom)]
    for iso in isos:
        path = raster_path(iso)
        if not path:
            missing.append(iso)
            continue
        with rasterio.open(path) as ds:
            if not box(*ds.bounds).intersects(geom):
                continue
            try:
                arr, _ = rio_mask(ds, shapes, crop=True, filled=False)
            except ValueError:                       # zone misses the raster's data
                continue
            vals = arr.compressed()
            n = int(np.round(vals[np.isfinite(vals) & (vals > 0)].sum()))
        if n:
            by_iso[iso] = n
            total += n
    return total, by_iso, missing


# ── Impact zones ──────────────────────────────────────────────────────────────

def _circle(db, lon: float, lat: float, km: float):
    gj = db.execute(text(
        "SELECT ST_AsGeoJSON(ST_Buffer(ST_SetSRID(ST_MakePoint(:lon, :lat), 4326)::geography, :m, 'quad_segs=16')::geometry)"
    ), {"lon": lon, "lat": lat, "m": km * 1000}).scalar()
    return shape(json.loads(gj))


def zone(db, kind: str, ident: int) -> dict | None:
    """The impact zone of a hazard event ('hazard') or satellite fire incident ('fire')."""
    if kind == "fire":
        r = db.execute(text(f"""
            SELECT id, max_frp, pixel_count, ST_X(centroid) AS lon, ST_Y(centroid) AS lat,
                   ST_AsGeoJSON(ST_Buffer(COALESCE(hull, centroid)::geography, {FIRE_BUFFER_KM * 1000},
                                          'quad_segs=8')::geometry) AS gj
            FROM fire_incidents WHERE id = :id
        """), {"id": ident}).mappings().first()
        if not r:
            return None
        return {"title": f"Fire ({r['pixel_count']} satellite detections, max {round(r['max_frp'] or 0)} MW)",
                "hazard": "wildfire", "lon": r["lon"], "lat": r["lat"],
                "geom": shape(json.loads(r["gj"])), "label": f"Fire area plus {FIRE_BUFFER_KM} km",
                "bands": None}

    r = db.execute(text("""
        SELECT id, hazard, title, severity, props, ST_X(centroid) AS lon, ST_Y(centroid) AS lat,
               ST_AsGeoJSON(footprint) AS gj
        FROM hazard_events WHERE id = :id
    """), {"id": ident}).mappings().first()
    if not r:
        return None
    out = {"title": r["title"], "hazard": r["hazard"], "lon": r["lon"], "lat": r["lat"], "bands": None}
    if r["hazard"] == "earthquake":
        from sim.models import shaking_radius_km
        mag = float(r["severity"] or 0)
        depth = float((r["props"] or {}).get("depth_km") or 10)
        rings = []
        for level, label, words in EQ_BANDS:
            km = shaking_radius_km(mag, depth, level) if mag else 0.0
            rings.append({"mmi": level, "label": label, "words": words, "radius_km": round(km, 1)})
        out["bands"] = rings
        r6 = rings[-1]["radius_km"]
        out["geom"] = _circle(db, r["lon"], r["lat"], r6) if r6 > 0 else None
        out["label"] = (f"Predicted strong shaking (intensity VI+), {r6:.0f} km radius"
                        if r6 > 0 else "No strong shaking predicted")
        return out
    if r["gj"]:
        out["geom"] = shape(json.loads(r["gj"])).buffer(0)
        out["label"] = "GDACS alert area"
    else:
        km = RADIUS_KM.get(r["hazard"], 50)
        out["geom"] = _circle(db, r["lon"], r["lat"], km)
        out["label"] = f"Within {km} km (no footprint published)"
    return out


def _area_km2(db, geom) -> float:
    return float(db.execute(text(
        "SELECT ST_Area(ST_GeomFromGeoJSON(:g)::geography) / 1e6"
    ), {"g": json.dumps(mapping(geom))}).scalar() or 0)


def _countries(db, geom) -> list[tuple[str, str]]:
    return [(r[0], r[1]) for r in db.execute(text("""
        SELECT adm0_a3, name FROM countries
        WHERE ST_Intersects(geom, ST_SetSRID(ST_GeomFromGeoJSON(:g), 4326))
    """), {"g": json.dumps(mapping(geom))}).all()]


# ── Facilities (OpenStreetMap) ────────────────────────────────────────────────

def _poly_filters(geom, max_vertices: int = 150) -> list[str]:
    """Overpass poly:"lat lon ..." filters, one per polygon part, simplified to stay small."""
    out = []
    for part in getattr(geom, "geoms", [geom]):
        if part.is_empty or part.geom_type != "Polygon":
            continue
        ring, tol = part.exterior, 0.002
        while len(ring.coords) > max_vertices:
            ring = part.exterior.simplify(tol, preserve_topology=False)
            tol *= 2
        coords = list(ring.coords)[:-1]
        if len(coords) >= 3:
            out.append('(poly:"' + " ".join(f"{y:.5f} {x:.5f}" for x, y in coords) + '")')
    return out


def _overpass_urls() -> list[str]:
    raw = os.environ.get("OVERPASS_URLS") or os.environ.get("OVERPASS_URL") or \
        OVERPASS_DEFAULT + ",https://overpass.private.coffee/api/interpreter"
    return [u.strip() for u in raw.split(",") if u.strip()]


def _overpass(query: str, client: httpx.Client | None = None) -> list[dict]:
    """POST a query, trying each mirror; busy (429/5xx) or timed-out servers are retried once."""
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": USER_AGENT})
    last: Exception | None = None
    try:
        for attempt in range(2):
            for url in _overpass_urls():
                try:
                    r = client.post(url, data={"data": query}, timeout=150)
                    if r.status_code in (429, 502, 503, 504):
                        last = httpx.HTTPStatusError(f"HTTP {r.status_code}", request=r.request, response=r)
                        continue
                    r.raise_for_status()
                    return r.json().get("elements", [])
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last = exc
            time.sleep(3 * (attempt + 1))
        raise last or httpx.HTTPError("Overpass unavailable")
    finally:
        if own:
            client.close()


def _center(el: dict) -> tuple[float, float] | None:
    if "lat" in el:
        return el["lon"], el["lat"]
    c = el.get("center")
    return (c["lon"], c["lat"]) if c else None


def facilities(geom, area_km2: float, client: httpx.Client | None = None) -> dict:
    """Facilities inside geom, by type, with names for hospitals, power plants and airports."""
    if area_km2 > _max_facility_km2():
        return {"skipped": True, "note": (f"Area too large for a facility search "
                                          f"({area_km2:,.0f} km²; limit {_max_facility_km2():,.0f})."),
                "source": "OpenStreetMap"}
    from shapely.geometry import Point
    polys = _poly_filters(geom)
    if not polys:
        return {"skipped": True, "note": "No area to search.", "source": "OpenStreetMap"}
    inside = prep(geom)

    def union(filt):
        return "(" + "".join(f"nwr{filt}{p};" for p in polys) + ")"

    named_types = [t for t in FACILITY_TYPES if t[3]]
    count_types = [t for t in FACILITY_TYPES if not t[3]]
    # One request: named types with tags, then one `out count` per count-only type
    q = ["[out:json][timeout:120];",
         "(" + "".join(union(f)[1:-1] for _, _, f, _ in named_types) + ")->.named;",
         ".named out tags center;"]
    for i, (_, _, f, _) in enumerate(count_types):
        q.append(f"{union(f)}->.c{i};.c{i} out count;")
    counts = {k: 0 for k, *_ in FACILITY_TYPES}
    named: dict[str, list] = {k: [] for k, _, _, keep in FACILITY_TYPES if keep}
    try:
        els = _overpass("".join(q), client)
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Overpass facility lookup failed: %s", exc)
        return {"error": True, "note": "OpenStreetMap lookup failed; try again later.",
                "source": "OpenStreetMap"}

    count_vals = [int(el.get("tags", {}).get("total", 0)) for el in els if el.get("type") == "count"]
    for (key, *_), n in zip(count_types, count_vals):
        counts[key] = n
    for el in els:
        if el.get("type") == "count":
            continue
        c = _center(el)
        if not c or not inside.contains(Point(c)):     # the zone's holes, simplification
            continue
        t = el.get("tags", {})
        key = ("health" if t.get("amenity") in ("hospital", "clinic") else
               "power" if t.get("power") == "plant" else "airports")
        counts[key] += 1
        if key == "health" and t.get("amenity") != "hospital":
            continue                                  # name hospitals, count clinics
        if t.get("name"):
            item = {"name": t.get("name:en") or t["name"], "lon": round(c[0], 5), "lat": round(c[1], 5)}
            if key == "power":
                item["source"] = t.get("plant:source")
                item["output"] = t.get("plant:output:electricity")
            if key == "airports":
                item["iata"] = t.get("iata")
            named[key].append(item)
    for k in named:
        named[k].sort(key=lambda x: x["name"])
    return {
        "counts": [{"key": k, "label": label, "count": counts[k]} for k, label, *_ in FACILITY_TYPES],
        "named": {"hospitals": named["health"][:40], "power_plants": named["power"][:25],
                  "airports": named["airports"][:25]},
        "totals": {"hospitals": len(named["health"])},
        "source": "OpenStreetMap contributors (ODbL), via Overpass",
    }


# ── Impact (cached) ───────────────────────────────────────────────────────────

def _key(kind, ident):
    return f"{kind}:{ident}"


def _zone_hash(z) -> str:
    return hashlib.md5((VERSION + z["geom"].wkt if z.get("geom") else VERSION).encode()).hexdigest()


def impact(db, kind: str, ident: int, with_facilities: bool = False,
           client: httpx.Client | None = None) -> dict | None:
    if kind not in ("hazard", "fire"):
        raise ValueError("kind must be 'hazard' or 'fire'")
    z = zone(db, kind, ident)
    if z is None:
        return None
    zh = _zone_hash(z)
    row = db.execute(text("SELECT zone_hash, result FROM impacts WHERE key = :k"),
                     {"k": _key(kind, ident)}).mappings().first()
    cached = row["result"] if row and row["zone_hash"] == zh else None
    fresh_fac = cached and cached.get("facilities") and not cached["facilities"].get("error") and \
        datetime.fromisoformat(cached["facilities_at"]) > datetime.now(timezone.utc) - timedelta(days=7)
    if cached and (not with_facilities or fresh_fac):
        return cached

    result = cached or _people_result(db, kind, ident, z)
    if with_facilities and z.get("geom") is not None:
        result["facilities"] = facilities(z["geom"], result["zone"]["area_km2"], client)
        result["facilities_at"] = datetime.now(timezone.utc).isoformat()
    db.execute(text("""
        INSERT INTO impacts (key, zone_hash, people_total, result, computed_at)
        VALUES (:k, :h, :p, CAST(:r AS jsonb), NOW())
        ON CONFLICT (key) DO UPDATE
        SET zone_hash = :h, people_total = :p, result = CAST(:r AS jsonb), computed_at = NOW()
    """), {"k": _key(kind, ident), "h": zh, "p": result["people"]["total"], "r": json.dumps(result)})
    db.commit()
    return result


def _people_result(db, kind, ident, z) -> dict:
    t0 = time.time()
    geom = z.get("geom")
    base = {"kind": kind, "id": ident, "title": z["title"], "hazard": z["hazard"],
            "lon": z["lon"], "lat": z["lat"], "facilities": None,
            "computed_at": datetime.now(timezone.utc).isoformat()}
    if geom is None:
        return {**base, "zone": {"label": z["label"], "area_km2": 0, "geometry": None},
                "people": {"total": 0, "by_country": [], "bands": None, "source": POP_SOURCE}}
    area = _area_km2(db, geom)
    countries = _countries(db, geom)
    names = {code: name for code, name in countries}
    total, by_iso, missing = people_in(geom, [c for c, _ in countries])

    bands = None
    if z["bands"]:
        # People within each ring, then per band (VIII+ inside the smallest ring)
        within = []
        for b in z["bands"]:
            if b["radius_km"] <= 0:
                within.append(0)
                continue
            ring = _circle(db, z["lon"], z["lat"], b["radius_km"])
            within.append(total if b["mmi"] == 6 else people_in(ring, list(by_iso) or [c for c, _ in countries])[0])
        bands, inner = [], 0
        for b, n in zip(z["bands"], within):
            bands.append({**b, "people": max(n - inner, 0)})
            inner = max(n, inner)

    notes = []
    if area > 300_000:
        notes.append("Broad alert area: an upper bound, not the people actually affected.")
    if missing:
        notes.append(f"No population data for {', '.join(missing)}.")
    simple = geom.simplify(0.01, preserve_topology=True)
    log.info("Impact %s:%s computed in %.1fs (%d people)", kind, ident, time.time() - t0, total)
    return {
        **base,
        "zone": {"label": z["label"], "area_km2": round(area, 1), "geometry": mapping(simple)},
        "people": {
            "total": total,
            "by_country": sorted(({"code": c, "name": names.get(c, c), "people": n}
                                  for c, n in by_iso.items()), key=lambda x: -x["people"]),
            "bands": bands,
            "source": POP_SOURCE,
            "note": " ".join(notes) or None,
        },
    }


def refresh_current(db, limit: int | None = None) -> int:
    """People counts for current disasters that have none (or a changed zone). Returns how many."""
    limit = limit or int(os.environ.get("IMPACT_MAX_PER_CYCLE", "40"))
    rows = db.execute(text("""
        SELECT h.id FROM hazard_events h
        LEFT JOIN impacts i ON i.key = 'hazard:' || h.id
        WHERE h.is_current AND (i.key IS NULL OR i.computed_at < h.last_ingested_at - INTERVAL '1 day')
        ORDER BY CASE h.alert_level WHEN 'red' THEN 3 WHEN 'orange' THEN 2 WHEN 'green' THEN 1 ELSE 0 END DESC,
                 h.started_at DESC
        LIMIT :n
    """), {"n": limit}).scalars().all()
    done = 0
    for hid in rows:
        try:
            impact(db, "hazard", hid)
            done += 1
        except Exception:
            db.rollback()
            log.exception("Impact for hazard %s failed", hid)
    return done


def ranking(db, days: int = 7, limit: int = 20) -> list[dict]:
    rows = db.execute(text("""
        SELECT h.id, h.hazard, h.title, h.alert_level, h.country, h.started_at,
               ST_X(h.centroid) AS lon, ST_Y(h.centroid) AS lat,
               i.people_total, i.result -> 'zone' ->> 'label' AS zone_label,
               (i.result -> 'zone' ->> 'area_km2')::float AS area_km2
        FROM hazard_events h JOIN impacts i ON i.key = 'hazard:' || h.id
        WHERE h.is_current AND i.people_total > 0
          AND COALESCE(h.ended_at, h.started_at) >= NOW() - make_interval(days => :d)
        ORDER BY ((i.result -> 'zone' ->> 'area_km2')::float > 300000), i.people_total DESC NULLS LAST
        LIMIT :n
    """), {"d": days, "n": limit}).mappings().all()
    return [{**dict(r), "started_at": r["started_at"].isoformat(),
             "broad_area": (r["area_km2"] or 0) > 300_000} for r in rows]


def people_for(db, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    return {int(k.split(":")[1]): p for k, p in db.execute(text(
        "SELECT key, people_total FROM impacts WHERE key = ANY(:k)"
    ), {"k": [f"hazard:{i}" for i in ids]}).all()}
