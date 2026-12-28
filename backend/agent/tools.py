"""
Geospatial tool functions exposed to the LLM agent.

Each function does real work (HTTP / DB / GEE / raster IO).
TOOL_SCHEMAS is the Anthropic function-calling manifest consumed by agent.py.
"""
import logging
import math
import os
from datetime import datetime, timedelta, timezone

import httpx
from shapely.geometry import MultiPolygon, Polygon, mapping, shape
from shapely.ops import unary_union
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from db import Event, SessionLocal

log = logging.getLogger(__name__)

# ── Anthropic tool schemas ────────────────────────────────────────────────────

TOOL_SCHEMAS = [
    {
        "name": "geocode",
        "description": (
            "Convert a place name to geographic coordinates and a bounding box. "
            "Always call this first to resolve a named location before querying events."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "place": {
                    "type": "string",
                    "description": "Place name to geocode, e.g. 'Nowshera, Pakistan'",
                }
            },
            "required": ["place"],
        },
    },
    {
        "name": "search_events",
        "description": (
            "Search the PostGIS database for hazard detections within a bounding box "
            "and time window. For fires, returns the number of distinct fires (incidents: "
            "clusters of satellite pixels) as well as raw detections, and the strongest "
            "fires by fire radiative power."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hazard": {
                    "type": "string",
                    "description": "Hazard type: 'fire' or 'flood'",
                },
                "bbox": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Bounding box [west, south, east, north] in decimal degrees (WGS84)",
                },
                "hours": {
                    "type": "integer",
                    "description": "Look-back window in hours (e.g. 48)",
                },
            },
            "required": ["hazard", "bbox", "hours"],
        },
    },
    {
        "name": "search_hazards",
        "description": (
            "Search current disasters of every type: earthquakes (USGS), tropical cyclones, "
            "floods, volcanoes, droughts and wildfires (GDACS global disaster alerts), plus "
            "satellite-detected fires. Each result has a GDACS alert level (green/orange/red, "
            "which accounts for population exposure), severity, country and dates. Use this "
            "for any disaster question that is not specifically about satellite fire pixels. "
            "Omit bbox for a worldwide search."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hazards": {
                    "type": "array",
                    "items": {"type": "string",
                              "enum": ["earthquake", "cyclone", "flood", "volcano", "drought", "wildfire"]},
                    "description": "Disaster types to include; omit for all types",
                },
                "bbox": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Optional [west, south, east, north] in WGS84, e.g. from geocode",
                },
                "days": {"type": "integer", "description": "Active within the last N days (default 7)"},
                "min_alert": {"type": "string", "enum": ["green", "orange", "red"],
                              "description": "Only events at or above this GDACS alert level"},
            },
        },
    },
    {
        "name": "history_search",
        "description": (
            "Search the worldwide disaster archive (USGS earthquakes M5+ and GDACS cyclones, "
            "floods, volcanoes, droughts, and Orange/Red wildfires, typically from 2015 on). Returns counts "
            "per year or month and type, and the most severe events. Use for questions about the "
            "past, trends, records and comparisons, e.g. 'earthquakes over M6 in Turkey since "
            "2010' or 'worst cyclones in Bangladesh in the last 10 years'."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "hazards": {
                    "type": "array",
                    "items": {"type": "string",
                              "enum": ["earthquake", "cyclone", "flood", "volcano", "drought", "wildfire"]},
                    "description": "Types to include; omit for all",
                },
                "start_date": {"type": "string", "description": "YYYY-MM-DD (inclusive)"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD (exclusive); omit for today"},
                "country": {"type": "string", "description": "Country name, e.g. 'Pakistan'"},
                "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                         "description": "Optional [west, south, east, north] instead of a country"},
                "min_alert": {"type": "string", "enum": ["green", "orange", "red"]},
                "min_magnitude": {"type": "number",
                                  "description": "For earthquakes: only events at least this strong"},
                "group_by": {"type": "string", "enum": ["year", "month"],
                             "description": "Period for the counts (default year)"},
            },
        },
    },
    {
        "name": "compare_to_normal",
        "description": (
            "Is current disaster activity unusual? Compares the number of events in the last N "
            "days with the same calendar window in each earlier year of the archive, per type, "
            "and flags 'high' or 'low' activity. Optionally for one country or area."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "Window length in days (default 30)"},
                "hazards": {"type": "array", "items": {"type": "string",
                            "enum": ["earthquake", "cyclone", "flood", "volcano", "drought", "wildfire"]}},
                "country": {"type": "string"},
                "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
            },
        },
    },
    {
        "name": "disaster_impact",
        "description": (
            "People and facilities in the impact zone of one disaster: population (WorldPop "
            "2020, by country; by shaking intensity for earthquakes) and OpenStreetMap "
            "hospitals, schools, fire/police stations, power plants, water works and airports, "
            "with names of hospitals, power plants and airports. Pass the event id from "
            "search_hazards (a number, or 'firms-<n>' for a satellite fire). Can take up to a minute."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_id": {"type": "string", "description": "id from search_hazards results"},
            },
            "required": ["event_id"],
        },
    },
    {
        "name": "population_exposure",
        "description": (
            "Estimate the number of people within a circular radius of a point "
            "using WorldPop population data. Also returns the buffer polygon for map rendering."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "lon": {"type": "number", "description": "Longitude of center point (WGS84)"},
                "lat": {"type": "number", "description": "Latitude of center point (WGS84)"},
                "radius_km": {"type": "number", "description": "Buffer radius in kilometres"},
            },
            "required": ["lon", "lat", "radius_km"],
        },
    },
    {
        "name": "search_context",
        "description": (
            "Search the RAG document store for stored hazard events and field reports "
            "semantically similar to a query. Use this for historical questions, trend "
            "analysis, or to find past detections before querying the live database."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Natural-language description of what to search for",
                },
                "k": {
                    "type": "integer",
                    "description": "Number of documents to return (default 5, max 20)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "detect_flood",
        "description": (
            "Detect flood extent in a bounding box using Sentinel-1 SAR imagery from Google Earth Engine. "
            "Compares pre-event and post-event radar backscatter to find new water surfaces, "
            "masking out permanent rivers/lakes (JRC) and steep terrain (SRTM). "
            "The result is saved to the database and returned as a GeoJSON polygon. "
            "This call takes 30–90 seconds. Use geocode first to get the bbox."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "bbox": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                    "description": "Bounding box [west, south, east, north] in WGS84. Use the geocode result.",
                },
                "event_date": {
                    "type": "string",
                    "description": (
                        "Start of the post-event window in YYYY-MM-DD format. "
                        "Use the date the flooding is expected to have begun."
                    ),
                },
                "window_days": {
                    "type": "integer",
                    "description": "Days after event_date included in the post-event composite. Default 12.",
                },
            },
            "required": ["bbox", "event_date"],
        },
    },
]

# ── Tool implementations ──────────────────────────────────────────────────────

def geocode(place: str) -> dict:
    """Nominatim geocoder → {name, bbox:[w,s,e,n], center:[lon,lat]}"""
    contact = os.environ.get("CONTACT_EMAIL", "admin@localhost")
    headers = {"User-Agent": f"situAID/2.0 (geospatial monitoring; {contact})"}
    params = {"q": place, "format": "json", "limit": 1}
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.get(
                "https://nominatim.openstreetmap.org/search",
                params=params,
                headers=headers,
            )
            resp.raise_for_status()
            results = resp.json()
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Nominatim request failed: {exc}") from exc

    if not results:
        raise ValueError(f"No geocoding result for '{place}'")

    r = results[0]
    # Nominatim boundingbox: [south, north, west, east]
    s, n, w, e = (float(x) for x in r["boundingbox"])
    return {
        "name": r.get("display_name", place),
        "bbox": [w, s, e, n],
        "center": [float(r["lon"]), float(r["lat"])],
    }


def search_events(hazard: str, bbox: list, hours: int) -> dict:
    """
    Query PostGIS for hazard detections. Uses ST_Centroid so it works for both
    point (fire) and polygon (flood) geometries.
    """
    w, s, e, n = bbox
    sql = text("""
        SELECT
            id, hazard,
            ST_X(ST_Centroid(geom::geometry)) AS lon,
            ST_Y(ST_Centroid(geom::geometry)) AS lat,
            detected_at, frp, confidence, source, incident_id
        FROM events
        WHERE hazard = :hazard
          AND detected_at >= NOW() - (:hours * INTERVAL '1 hour')
          AND ST_Intersects(geom, ST_MakeEnvelope(:w, :s, :e, :n, 4326))
        ORDER BY frp DESC NULLS LAST
        LIMIT 500
    """)
    with SessionLocal() as db:
        rows = db.execute(
            sql, {"hazard": hazard, "hours": hours, "w": w, "s": s, "e": e, "n": n}
        ).mappings().all()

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
            },
        }
        for r in rows
    ]

    # Group pixels into fires. Pixels not yet clustered (ingested moments ago)
    # count as their own fire until the next clustering run.
    fires: dict = {}
    for f in features:
        p = f["properties"]
        key = p["incident_id"] if p["incident_id"] is not None else f"px{p['id']}"
        g = fires.setdefault(key, {"pixels": 0, "max": None, "first": None, "last": None})
        g["pixels"] += 1
        if g["max"] is None or (p["frp"] or 0) > (g["max"]["properties"]["frp"] or 0):
            g["max"] = f
        t = p["detected_at"]
        g["first"] = t if g["first"] is None or t < g["first"] else g["first"]
        g["last"] = t if g["last"] is None or t > g["last"] else g["last"]

    top_fires = sorted(
        fires.items(), key=lambda kv: kv[1]["max"]["properties"]["frp"] or 0, reverse=True
    )[:5]
    fires_summary = [
        {
            "incident_id": k if isinstance(k, int) else None,
            "detections": g["pixels"],
            "max_frp_mw": g["max"]["properties"]["frp"],
            "lat": g["max"]["geometry"]["coordinates"][1],
            "lon": g["max"]["geometry"]["coordinates"][0],
            "first_seen": g["first"],
            "last_seen": g["last"],
        }
        for k, g in top_fires
    ]

    top_summary = [
        {
            "lat": f["geometry"]["coordinates"][1],
            "lon": f["geometry"]["coordinates"][0],
            "frp_mw": f["properties"]["frp"],
            "confidence": f["properties"]["confidence"],
            "detected_at": f["properties"]["detected_at"],
            "source": f["properties"]["source"],
        }
        for f in features[:5]
    ]

    result = {
        "count": len(features),
        "hazard": hazard,
        "hours": hours,
        "top_detections": top_summary,
        "_geojson": {"type": "FeatureCollection", "features": features},
    }
    if hazard == "fire":
        result["fire_count"] = len(fires)
        result["top_fires"] = fires_summary
        # Truncation note: LIMIT 500 keeps the strongest pixels, so counts are lower bounds
        if len(features) == 500:
            result["note"] = "Result capped at 500 detections; counts are lower bounds."
    return result


def search_hazards(hazards: list | None = None, bbox: list | None = None,
                   days: int = 7, min_alert: str | None = None) -> dict:
    """Multi-hazard search (USGS, GDACS, FIRMS). Returns a compact list plus GeoJSON."""
    from hazards import query_hazards
    with SessionLocal() as db:
        rows = query_hazards(db, hazards, int(days or 7), min_alert, bbox, footprints=True, limit=200)

    def compact(r):
        return {
            "id": r["id"],
            "type": r["hazard"],
            "title": r["title"],
            "alert_level": r["alert_level"],
            "severity": r["severity_text"],
            "country": r["country"],
            "started": r["started_at"].isoformat() if r["started_at"] else None,
            "lat": round(r["lat"], 3),
            "lon": round(r["lon"], 3),
            "source": r["source"],
            **({"people_in_zone": r["people_affected"]} if r.get("people_affected") is not None else {}),
            **({"tsunami": True} if (r["props"] or {}).get("tsunami") else {}),
        }

    counts: dict = {}
    for r in rows:
        counts[r["hazard"]] = counts.get(r["hazard"], 0) + 1
    features = []
    for r in rows:
        props = {"hazard": r["hazard"], "title": r["title"], "alert_level": r["alert_level"],
                 "severity_text": r["severity_text"], "source": r["source"]}
        features.append({"type": "Feature",
                         "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]},
                         "properties": props})
        if r.get("footprint") and r["source"] != "firms":
            features.append({"type": "Feature", "geometry": r["footprint"],
                             "properties": {**props, "footprint": True}})
    return {
        "total": len(rows),
        "counts_by_type": counts,
        # Most severe first; cap what the model reads to keep prompts small
        "events": [compact(r) for r in rows[:15]],
        "_geojson": {"type": "FeatureCollection", "features": features},
    }


def history_search(hazards: list | None = None, start_date: str | None = None,
                   end_date: str | None = None, country: str | None = None,
                   bbox: list | None = None, min_alert: str | None = None,
                   min_magnitude: float | None = None, group_by: str = "year") -> dict:
    """Archive search: counts per period/type plus the most severe events."""
    import history
    f = {"hazards": hazards, "start": start_date, "end": end_date, "country": country,
         "bbox": bbox, "min_alert": min_alert, "min_magnitude": min_magnitude}
    with SessionLocal() as db:
        rows = history.summary(db, group_by or "year", **f)
        top = history.events(db, "severity", 12, **f)
        cov = history.coverage(db)

    totals: dict = {}
    for r in rows:
        t = totals.setdefault(r["hazard"], {"count": 0, "orange": 0, "red": 0})
        for k in ("count", "orange", "red"):
            t[k] += r[k]

    by_period: dict = {}
    for r in rows:
        by_period.setdefault(r["period"][:7 if group_by == "month" else 4], {})[r["hazard"]] = r["count"]

    def compact(e):
        return {"type": e["hazard"], "title": e["title"], "alert_level": e["alert_level"],
                "severity": e["severity_text"], "country": e["country"],
                "date": e["started_at"].date().isoformat()}

    periods = sorted(by_period)
    return {
        "archive_starts": cov["first_event"][:10] if cov["first_event"] else None,
        "earthquakes_counted_from_magnitude": max(cov["earthquake_min_magnitude"], min_magnitude or 0),
        "totals_by_type": totals,
        # Keep the prompt small: at most 40 periods (the most recent)
        "counts_by_period": {p: by_period[p] for p in periods[-40:]},
        "most_severe": [compact(e) for e in top[:12]],
    }


def compare_to_normal(days: int = 30, hazards: list | None = None,
                      country: str | None = None, bbox: list | None = None) -> dict:
    import history
    with SessionLocal() as db:
        res = history.anomalies(db, int(days or 30), hazards=hazards, country=country, bbox=bbox)
    return {"window_days": int(days or 30), "by_type": res}


def disaster_impact(event_id) -> dict:
    """People and facilities in one disaster's impact zone (impact.py), compact for the model."""
    import impact
    raw = str(event_id).strip()
    kind, ident = ("fire", raw.split("-", 1)[1]) if raw.startswith("firms-") else ("hazard", raw)
    try:
        ident = int(ident)
    except ValueError:
        return {"error": f"Unknown event id {event_id!r}; use an id from search_hazards."}
    with SessionLocal() as db:
        r = impact.impact(db, kind, ident, with_facilities=True)
    if r is None:
        return {"error": f"No event with id {event_id}."}
    p, f = r["people"], r.get("facilities") or {}
    out = {
        "title": r["title"],
        "impact_zone": r["zone"]["label"],
        "zone_area_km2": r["zone"]["area_km2"],
        "people_in_zone": p["total"],
        "by_country": [(c["name"], c["people"]) for c in p["by_country"][:5]],
        "population_source": p["source"],
        "_geojson": {"type": "FeatureCollection", "features": [] if not r["zone"]["geometry"] else [
            {"type": "Feature", "geometry": r["zone"]["geometry"],
             "properties": {"people": p["total"], "label": r["zone"]["label"]}}]},
    }
    if p.get("bands"):
        out["people_by_shaking"] = [(b["label"], b["words"], b["people"]) for b in p["bands"]]
    if p.get("note"):
        out["note"] = p["note"]
    if f.get("counts"):
        out["facilities"] = {c["label"]: c["count"] for c in f["counts"]}
        out["hospitals"] = [h["name"] for h in f["named"]["hospitals"][:8]]
        out["power_plants"] = [h["name"] for h in f["named"]["power_plants"][:5]]
        out["airports"] = [f'{a["name"]} ({a.get("iata")})' for a in f["named"]["airports"][:5]]
    elif f.get("note"):
        out["facilities_note"] = f["note"]
    return out


def population_exposure(lon: float, lat: float, radius_km: float) -> dict:
    """
    Estimate population within radius_km of (lon, lat).
    Returns {people, geometry (GeoJSON of buffer polygon)}.
    """
    buf_polygon = _circular_buffer_wgs84(lon, lat, radius_km)
    buf_geojson = mapping(buf_polygon)

    cog_path = os.environ.get("POP_COG_PATH", "")
    if not cog_path or not os.path.exists(cog_path):
        return {
            "people": None,
            "note": (
                "WorldPop COG not configured. Set POP_COG_PATH in .env and mount the file. "
                "Download: https://www.worldpop.org/geodata/listing?id=75"
            ),
            "geometry": buf_geojson,
        }

    try:
        import numpy as np
        import rasterio
        from rasterio.mask import mask as rio_mask

        with rasterio.open(cog_path) as ds:
            out_image, _ = rio_mask(ds, [buf_geojson], crop=True, nodata=0, all_touched=True)
        people = int(np.nansum(out_image[out_image > 0]))
        return {"people": people, "geometry": buf_geojson}

    except Exception as exc:
        log.warning("Population COG read error: %s", exc)
        return {
            "people": None,
            "note": f"Population data read error: {exc}",
            "geometry": buf_geojson,
        }


def detect_flood(bbox: list, event_date: str, window_days: int = 12) -> dict:
    """
    Detect flood extent using Sentinel-1 SAR change detection in Google Earth Engine.

    Algorithm:
      1. Pre-composite:  median VV over [event_date - 40d, event_date - window_days]
      2. Post-composite: median VV over [event_date, event_date + window_days]
      3. Speckle filter with focal median (50 m radius)
      4. Flood mask: post < WATER_THRESH_DB AND post/pre ratio < RATIO_THRESH
      5. Exclude permanent water (JRC occurrence > 50 %)
      6. Exclude steep terrain (SRTM slope > 5°)
      7. Vectorize → union → upsert into events table

    Returns {area_km2, geometry (GeoJSON), pre_date, post_date}.
    """
    import gee
    gee.require()

    import ee

    # ── Date windows ──
    event_dt = datetime.strptime(event_date, "%Y-%m-%d")
    pre_start  = (event_dt - timedelta(days=40)).strftime("%Y-%m-%d")
    pre_end    = (event_dt - timedelta(days=window_days)).strftime("%Y-%m-%d")
    post_start = event_date
    post_end   = (event_dt + timedelta(days=window_days)).strftime("%Y-%m-%d")

    region = ee.Geometry.Rectangle([bbox[0], bbox[1], bbox[2], bbox[3]])

    # ── Sentinel-1 GRD, VV, IW mode ──
    s1 = (
        ee.ImageCollection("COPERNICUS/S1_GRD")
        .filterBounds(region)
        .filter(ee.Filter.eq("instrumentMode", "IW"))
        .filter(ee.Filter.listContains("transmitterReceiverPolarisation", "VV"))
        .select("VV")
    )

    pre_col  = s1.filterDate(pre_start,  pre_end)
    post_col = s1.filterDate(post_start, post_end)

    # Fail fast if no imagery exists rather than silently returning nothing
    pre_count  = pre_col.size().getInfo()
    post_count = post_col.size().getInfo()
    if pre_count == 0 or post_count == 0:
        raise RuntimeError(
            f"Insufficient Sentinel-1 coverage: {pre_count} pre-event image(s), "
            f"{post_count} post-event image(s) for bbox={bbox}, date={event_date}. "
            "Try a different date or a larger window_days."
        )

    # ── Median composites + speckle filtering ──
    pre_smooth  = pre_col.median().focal_median(50, "circle", "meters")
    post_smooth = post_col.median().focal_median(50, "circle", "meters")

    # ── Change detection ──
    # Convert dB → linear power for the ratio comparison
    pre_lin  = ee.Image(10).pow(pre_smooth.divide(10))
    post_lin = ee.Image(10).pow(post_smooth.divide(10))
    ratio    = post_lin.divide(pre_lin)

    WATER_THRESH_DB = -16   # dB: open water is typically < -16 dB in VV
    RATIO_THRESH    = 0.75  # 25 % backscatter decrease = new water surface

    flooded = post_smooth.lt(WATER_THRESH_DB).And(ratio.lt(RATIO_THRESH))

    # ── Mask permanent water (JRC Global Surface Water) ──
    jrc = ee.Image("JRC/GSW1_4/GlobalSurfaceWater").select("occurrence")
    flooded = flooded.updateMask(jrc.unmask(0).lt(50))

    # ── Mask steep terrain (SRTM) ──
    slope = ee.Terrain.slope(ee.Image("USGS/SRTMGL1_003"))
    flooded = flooded.updateMask(slope.lt(5))

    flooded = flooded.rename("flood").selfMask()

    # ── Area (m² → km²) ──
    area_result = (
        flooded.multiply(ee.Image.pixelArea())
        .reduceRegion(
            reducer=ee.Reducer.sum(),
            geometry=region,
            scale=100,
            maxPixels=1e9,
            bestEffort=True,
        )
        .getInfo()
    )
    area_km2 = round((area_result.get("flood") or 0) / 1e6, 2)

    # ── Vectorize ──
    vectors = flooded.reduceToVectors(
        geometry=region,
        scale=100,
        maxPixels=1e9,
        geometryType="polygon",
        eightConnected=False,
        labelProperty="flood",
        bestEffort=True,
    )
    # Simplify polygons to ~200 m to keep GeoJSON manageable
    vectors = vectors.map(lambda f: f.simplify(maxError=200))

    try:
        geojson_fc = vectors.getInfo()
    except Exception as exc:
        log.warning("Flood vectorization failed (%s); returning area only", exc)
        geojson_fc = {"features": []}

    # ── Union all polygons in Python ──
    raw_features = geojson_fc.get("features", [])
    geoms = [shape(f["geometry"]) for f in raw_features if f.get("geometry")]

    if not geoms:
        return {
            "area_km2": area_km2,
            "geometry": None,
            "pre_date":  f"{pre_start}/{pre_end}",
            "post_date": f"{post_start}/{post_end}",
            "note": "No flood polygons detected above the noise threshold.",
        }

    union = unary_union(geoms)
    if union.geom_type == "Polygon":
        union = MultiPolygon([union])
    geom_dict = mapping(union)

    # ── Persist to events table ──
    _upsert_flood_event(bbox, event_date, area_km2, union)

    return {
        "area_km2": area_km2,
        "geometry": geom_dict,
        "pre_date":  f"{pre_start}/{pre_end}",
        "post_date": f"{post_start}/{post_end}",
    }


# ── Private helpers ───────────────────────────────────────────────────────────

def search_context(query: str, k: int = 5) -> dict:
    """Retrieve top-k documents from the RAG store most similar to query."""
    from rag import search_context as _rag_search
    results = _rag_search(query, k=min(k, 20))
    return {"results": results, "count": len(results)}


def _upsert_flood_event(bbox: list, event_date: str, area_km2: float, geom_shapely) -> None:
    """Insert a flood detection into the events table (skip on duplicate)."""
    from shapely.wkt import dumps as wkt_dumps

    wkt = wkt_dumps(geom_shapely)
    detected_at = datetime.strptime(event_date, "%Y-%m-%d").replace(tzinfo=timezone.utc)

    with SessionLocal() as db:
        stmt = (
            pg_insert(Event)
            .values(
                hazard="flood",
                geom=f"SRID=4326;{wkt}",
                detected_at=detected_at,
                frp=None,
                confidence=None,
                source="sentinel1_gee",
                props={"area_km2": area_km2, "bbox": bbox},
            )
            .on_conflict_do_nothing(constraint="uq_event_source_geom_time")
        )
        db.execute(stmt)
        db.commit()
    log.info("Flood event upserted: %.1f km² at %s", area_km2, event_date)


def _circular_buffer_wgs84(lon: float, lat: float, radius_km: float, n_pts: int = 64) -> Polygon:
    """
    Approximate circular buffer in WGS84. Accurate to ~0.5 % for radii ≤ 100 km.
    """
    lat_deg = radius_km / 111.0
    lon_deg = radius_km / (111.0 * math.cos(math.radians(lat)))
    coords = [
        (
            lon + lon_deg * math.cos(2 * math.pi * i / n_pts),
            lat + lat_deg * math.sin(2 * math.pi * i / n_pts),
        )
        for i in range(n_pts)
    ]
    coords.append(coords[0])
    return Polygon(coords)
