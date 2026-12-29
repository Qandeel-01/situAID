"""
Tropical cyclone tracks for the simulation.

Real storms: the GDACS advisory timeline (one observed position per advisory with
1-minute sustained wind, pressure and the 34-kt wind radii by quadrant, plus the
latest advisory's forecast points), from the JTWC / NOAA bulletins GDACS ingests.
What-if storms: a straight track through a chosen point.
"""
import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger(__name__)

EVENT_URL = "https://www.gdacs.org/gdacsapi/api/events/geteventdata?eventtype=TC&eventid={eid}"
USER_AGENT = "situAID/2.0 (simulation)"
NM_KM = 1.852
_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()
TTL_S = 1800


def _num(v, default=0.0) -> float:
    try:
        return float(str(v).strip().rstrip(">"))
    except (TypeError, ValueError):
        return default


def parse_timeline(doc: dict) -> list[dict]:
    """Track points from a GDACS gettimeline document, oldest first, one per time."""
    items = (doc.get("channel") or {}).get("item") or []
    if isinstance(items, dict):
        items = [items]
    by_time: dict[datetime, dict] = {}
    for it in items:
        try:
            t = datetime.strptime(it["advisory_datetime"].strip(), "%d %b %Y %H:%M").replace(tzinfo=timezone.utc)
            lat, lon = float(it["latitude"]), float(it["longitude"])
        except (KeyError, ValueError, AttributeError):
            continue
        radii = [_num(it.get(f"windrad_nm_34kt_{q}")) for q in ("ne", "se", "sw", "nw")]
        radii = [r for r in radii if r > 0]
        point = {
            "time": t, "lon": lon, "lat": lat,
            "wind_ms": _num(it.get("wind_speed")),
            "pressure_hpa": _num(it.get("pressure")) or None,
            "r_gale_km": round(sum(radii) / len(radii) * NM_KM, 1) if radii else None,
            "forecast": str(it.get("actual", "True")).lower() != "true",
            "status": (it.get("storm_status") or [None])[0] if isinstance(it.get("storm_status"), list)
            else it.get("storm_status"),
        }
        old = by_time.get(t)
        if old is None or (old["forecast"] and not point["forecast"]):   # observed beats forecast
            by_time[t] = point
    return [by_time[t] for t in sorted(by_time)]


def _get_json(client: httpx.Client, url: str) -> dict:
    r = client.get(url)
    r.raise_for_status()
    return r.json()


def gdacs_track(event_id: int, client: httpx.Client | None = None) -> dict:
    """{name, points} for a GDACS cyclone event id. Raises ValueError if GDACS has no track."""
    key = str(event_id)
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < TTL_S:
            return hit[1]
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True, headers={"User-Agent": USER_AGENT})
    try:
        ev = _get_json(client, EVENT_URL.format(eid=int(event_id)))
        props = ev.get("properties") or {}
        url = next((i["resource"]["timeline"] for i in props.get("impacts") or []
                    if isinstance(i, dict) and (i.get("resource") or {}).get("timeline")), None)
        if not url:
            raise ValueError("GDACS has no track for this storm.")
        points = parse_timeline(_get_json(client, url))
    finally:
        if own:
            client.close()
    if len(points) < 2:
        raise ValueError("GDACS has too few track points for this storm.")
    out = {"name": props.get("name") or props.get("eventname") or f"Cyclone {event_id}",
           "source": f"GDACS advisories ({props.get('source') or 'JTWC/NOAA'})", "points": points}
    with _lock:
        _cache[key] = (time.time(), out)
    return out


def synthetic_track(lon: float, lat: float, heading_deg: float, speed_kmh: float, wind_kmh: float,
                    hours: int = 48, at_fraction: float = 0.6) -> dict:
    """A straight track at constant speed that passes (lon, lat) at at_fraction of `hours`."""
    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    h = math.radians(heading_deg)
    t_pass = 3 * round(at_fraction * hours / 3)                         # the point is a track point
    points = []
    for k in range(0, hours + 1, 3):
        d = (k - t_pass) * speed_kmh                                    # km along the track
        plat = lat + d * math.cos(h) / 110.574
        plon = lon + d * math.sin(h) / (111.32 * math.cos(math.radians((plat + lat) / 2)))
        points.append({"time": start + timedelta(hours=k), "lon": plon, "lat": plat,
                       "wind_ms": wind_kmh / 3.6, "pressure_hpa": None, "r_gale_km": None,
                       "forecast": False, "status": None})
    return {"name": f"What-if cyclone ({round(wind_kmh)} km/h)", "source": "set by user",
            "points": points, "synthetic": True}
