"""
Shared multi-hazard query: disasters from hazard_events (USGS, GDACS) plus FIRMS
fire incidents presented as wildfires. Used by GET /hazards, GET /stats and the
agent's search_hazards tool.
"""
from sqlalchemy import text

HAZARD_TYPES = ("earthquake", "cyclone", "flood", "volcano", "drought", "wildfire")
ALERT_LEVELS = ("green", "orange", "red")


def query_hazards(
    db,
    hazards: list[str] | None = None,
    days: int = 7,
    min_alert: str | None = None,
    bbox: list[float] | None = None,
    current_only: bool = True,
    include_fires: bool = True,
    footprints: bool = False,
    limit: int = 1000,
) -> list[dict]:
    """
    Disasters active within the last `days`, most severe first. Shared by
    GET /hazards and the agent's search_hazards tool. FIRMS fire incidents are
    included as wildfires (source 'firms', no alert level) when include_fires.
    """
    hazards = [h for h in (hazards or HAZARD_TYPES) if h in HAZARD_TYPES]
    if not hazards:
        return []
    min_rank = ALERT_LEVELS.index(min_alert) + 1 if min_alert in ALERT_LEVELS else 0
    params = {"hazards": hazards, "days": days, "min_rank": min_rank, "limit": limit}
    bbox_sql = ""
    if bbox:
        w, s_, e, n = bbox
        params.update(w=w, s=s_, e=e, n=n)
        bbox_sql = "AND ST_Intersects(COALESCE(footprint, centroid), ST_MakeEnvelope(:w, :s, :e, :n, 4326))"

    rows = [dict(r) for r in db.execute(text(f"""
        SELECT id, source, source_id, hazard, title, alert_level, severity, severity_unit,
               severity_text, country, started_at, ended_at, source_updated_at, is_current,
               url, props, ST_X(centroid) AS lon, ST_Y(centroid) AS lat,
               {"ST_AsGeoJSON(footprint)::json" if footprints else "NULL::json"} AS footprint,
               footprint IS NOT NULL AS has_footprint
        FROM hazard_events
        WHERE hazard = ANY(:hazards)
          AND COALESCE(ended_at, started_at) >= NOW() - make_interval(days => :days)
          {"AND is_current" if current_only else ""}
          AND (CASE alert_level WHEN 'green' THEN 1 WHEN 'orange' THEN 2 WHEN 'red' THEN 3 ELSE 0 END) >= :min_rank
          {bbox_sql}
        ORDER BY CASE alert_level WHEN 'red' THEN 3 WHEN 'orange' THEN 2 WHEN 'green' THEN 1 ELSE 0 END DESC,
                 started_at DESC
        LIMIT :limit
    """), params).mappings().all()]

    if include_fires and "wildfire" in hazards and min_rank == 0:
        fire_bbox = bbox_sql.replace("COALESCE(footprint, centroid)", "hull")
        for r in db.execute(text(f"""
            SELECT id, first_seen, last_seen, pixel_count, max_frp,
                   ST_X(centroid) AS lon, ST_Y(centroid) AS lat,
                   {"ST_AsGeoJSON(hull)::json" if footprints else "NULL::json"} AS footprint
            FROM fire_incidents
            WHERE merged_into IS NULL
              AND last_seen >= NOW() - make_interval(days => :days)
              {fire_bbox}
            ORDER BY max_frp DESC NULLS LAST
            LIMIT :limit
        """), params).mappings().all():
            rows.append({
                "id": f"firms-{r['id']}", "source": "firms", "source_id": str(r["id"]),
                "hazard": "wildfire",
                "title": f"Fire ({r['pixel_count']} satellite detections)",
                "alert_level": None, "severity": r["max_frp"], "severity_unit": "MW",
                "severity_text": f"Max fire radiative power {round(r['max_frp'] or 0)} MW",
                "country": None, "started_at": r["first_seen"], "ended_at": r["last_seen"],
                "source_updated_at": r["last_seen"], "is_current": True, "url": None,
                "props": {"incident_id": r["id"], "detections": r["pixel_count"]},
                "lon": r["lon"], "lat": r["lat"], "footprint": r["footprint"],
                "has_footprint": True,
            })

    # People in each event's impact zone, where already computed (impact.py)
    keys = [f"fire:{r['source_id']}" if r["source"] == "firms" else f"hazard:{r['id']}" for r in rows]
    if keys and _has_impacts(db):
        people = {k: (p, broad) for k, p, broad in db.execute(text("""
            SELECT key, people_total, (result -> 'zone' ->> 'area_km2')::float > 300000
            FROM impacts WHERE key = ANY(:k)"""), {"k": keys}).all()}
        for r, k in zip(rows, keys):
            p, broad = people.get(k, (None, False))
            r["people_affected"] = p
            r["people_upper_bound"] = bool(broad)      # broad alert area: an upper bound
    return rows


def _has_impacts(db) -> bool:
    return bool(db.execute(text("SELECT to_regclass('public.impacts') IS NOT NULL")).scalar())
