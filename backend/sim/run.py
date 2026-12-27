"""
Simulation runs: choose the grid, fetch terrain/weather/places, run the model, and
package grids as base64 float32 (row 0 = north) for the map.
"""
import base64
import math
import threading
from collections import OrderedDict

import numpy as np

from . import models, places, terrain, weather

NODATA = -9999.0
_results: "OrderedDict[tuple, dict]" = OrderedDict()
_lock = threading.Lock()


def _b64(a: np.ndarray) -> str:
    a = np.where(np.isfinite(a), a, NODATA).astype("<f4")
    return base64.b64encode(a.tobytes()).decode()


def _cached(key, fn):
    with _lock:
        if key in _results:
            _results.move_to_end(key)
            return _results[key]
    out = fn()
    with _lock:
        _results[key] = out
        if len(_results) > 24:
            _results.popitem(last=False)
    return out


def _package(kind, grid, elev, field, field_meta, params, summary, assumptions, place_rows, extra=None):
    finite = field[np.isfinite(field)]
    return {
        "kind": kind,
        "params": params,
        "grid": grid.describe(),
        "elevation": _b64(elev),
        "elevation_range": [float(np.min(elev)), float(np.max(elev))],
        "field": _b64(field),
        "field_meta": {**field_meta, "nodata": NODATA,
                       "min": float(finite.min()) if finite.size else None,
                       "max": float(finite.max()) if finite.size else None},
        "places": place_rows,
        "summary": summary,
        "assumptions": assumptions,
        **(extra or {}),
    }


def _places(db, grid, min_pop=1000):
    if db is None:
        return []
    places.ensure_loaded(db)
    return places.in_bbox(db, grid.west, grid.south, grid.east, grid.north, min_pop=min_pop)


def _value_at(grid, field, lon, lat):
    i, j = grid.index(lon, lat)
    v = field[i, j]
    return None if not np.isfinite(v) else float(v)


# ── Earthquake ────────────────────────────────────────────────────────────────

def earthquake(db, lon: float, lat: float, magnitude: float, depth_km: float = 10.0, n: int = 160) -> dict:
    key = ("eq", round(lon, 3), round(lat, 3), round(magnitude, 1), round(depth_km), n)

    def run():
        # Out to intensity IV (light shaking, felt indoors by many)
        radius = min(max(models.shaking_radius_km(magnitude, depth_km, floor_mmi=4.0), 30.0), 600.0)
        grid = terrain.Grid.around(lon, lat, radius, n)
        elev = terrain.elevation(grid)
        lons, lats = grid.centers()
        # Epicentral distance in km on the local grid (fine at these scales)
        dx = (lons - lon) * terrain.M_PER_DEG_LON_EQ * math.cos(math.radians(grid.lat)) / 1000
        dy = (lats - lat) * terrain.M_PER_DEG_LAT / 1000
        r_hypo = np.sqrt(dx ** 2 + dy ** 2 + depth_km ** 2)
        field = models.mmi(magnitude, r_hypo).astype(np.float64)

        rows = []
        for p in _places(db, grid):
            d = places.haversine_km(lon, lat, p["lon"], p["lat"])
            rh = math.hypot(d, depth_km)
            m = float(models.mmi(magnitude, rh))
            if m < 3:
                continue
            rows.append({**p, "dist_km": round(d, 1), "mmi": round(m, 1),
                         "p_arrival_s": round(rh / models.P_KMS, 1),
                         "s_arrival_s": round(rh / models.S_KMS, 1),
                         # S minus P: the warning time an alert at the first P wave could give
                         "warning_s": round(rh / models.S_KMS - rh / models.P_KMS, 1)})
        rows.sort(key=lambda r: (-r["mmi"], -r["pop"]))
        cell_km2 = (grid.cell_m / 1000) ** 2
        land = elev > 0
        summary = {
            "area_km2_mmi6": round(float(((field >= 6) & land).sum() * cell_km2)),
            "area_km2_mmi8": round(float(((field >= 8) & land).sum() * cell_km2)),
            "max_mmi": round(float(field.max()), 1),
            "people_in_places_mmi6": int(sum(r["pop"] for r in rows if r["mmi"] >= 6)),
            "places_mmi6": sum(1 for r in rows if r["mmi"] >= 6),
            "radius_km": round(radius),
            "duration_s": round(math.hypot(radius, depth_km) / models.S_KMS),
        }
        return _package(
            "earthquake", grid, elev, field,
            {"name": "Shaking intensity", "unit": "MMI"},
            {"lon": lon, "lat": lat, "magnitude": magnitude, "depth_km": depth_km},
            summary,
            ["Intensity from the Allen, Wald & Worden (2012) global equation for active crustal "
             "regions: a point source, no fault length, site soil or directivity.",
             f"P waves at {models.P_KMS} km/s, S waves at {models.S_KMS} km/s from the hypocentre.",
             "Real shaking varies a lot locally; USGS ShakeMap is the authoritative product."],
            rows[:60],
            {"timeline": {"unit": "s", "end": summary["duration_s"],
                          "p_kms": models.P_KMS, "s_kms": models.S_KMS}},
        )
    return _cached(key, run)


# ── Wildfire ──────────────────────────────────────────────────────────────────

def wildfire(db, lon: float, lat: float, hours: int = 24, fuel: str = "grass",
             curing_pct: float = 90.0, drought_factor: float = 10.0, fuel_t_ha: float = 15.0,
             wind_kmh: float | None = None, wind_from_deg: float | None = None,
             temp_c: float | None = None, rh: float | None = None, n: int = 200) -> dict:
    """
    Weather: the live hourly forecast unless wind (speed and direction) is given, in
    which case it is held constant with temp_c/rh (default a hot, dry day: 35 °C, 15%).
    """
    hours = int(min(max(hours, 1), 48))
    custom = wind_kmh is not None and wind_from_deg is not None
    wx = None if custom else weather.hourly(lat, lon, hours)
    if custom:
        t, h = (35.0 if temp_c is None else temp_c), (15.0 if rh is None else rh)
        wx = weather.constant(hours, wind_kmh, wind_from_deg, t, h)
        source = f"set by user: {wind_kmh:g} km/h from {wind_from_deg:g}°, {t:g} °C, {h:g}% humidity"
    elif wx is None:
        wx = weather.constant(hours, 20.0, 270.0, 30.0, 25.0)
        source = "constant 20 km/h westerly, 30 °C, 25% (forecast unavailable)"
    else:
        source = "Open-Meteo hourly forecast"
    key = ("wf", round(lon, 3), round(lat, 3), hours, fuel, curing_pct, drought_factor, fuel_t_ha,
           wx[0]["time"], tuple(round(w["wind_kmh"]) for w in wx), n)

    def run():
        # Domain sized from the fastest head-fire rate in the forecast
        heads = [models.ros_forest(w["temp_c"], w["rh"], w["wind_kmh"], drought_factor, fuel_t_ha)
                 if fuel == "forest" else models.ros_grass(w["wind_kmh"], curing_pct) for w in wx]
        # The head runs downwind, so centre the domain on half of the downwind run and
        # leave a margin for the flanks and the slower backing fire.
        dx = sum(h * math.sin(math.radians(w["wind_from_deg"] + 180)) for h, w in zip(heads, wx))
        dy = sum(h * math.cos(math.radians(w["wind_from_deg"] + 180)) for h, w in zip(heads, wx))
        reach = sum(heads)
        run_km = math.hypot(dx, dy)
        half_km = min(max(run_km / 2 + 0.3 * reach + 3, 6.0), 120.0)
        shift = max(min(run_km / 2, half_km - 0.3 * reach - 3), 0.0) / max(run_km, 1e-9)
        clat = lat + dy * shift / 111.32
        clon = lon + dx * shift / (111.32 * math.cos(math.radians(lat)))
        grid = terrain.Grid.around(clon, clat, half_km, n)
        elev = terrain.elevation(grid)
        ign = grid.index(lon, lat)
        if elev[ign] <= 0:
            raise ValueError("The ignition point is in the sea. Pick a point on land.")
        field = models.fire_arrival(elev, grid.cell_m, ign, wx, fuel, curing_pct, drought_factor,
                                    fuel_t_ha, hours)
        burned = np.isfinite(field)
        cell_km2 = (grid.cell_m / 1000) ** 2
        edge = bool(burned[0, :].any() or burned[-1, :].any() or burned[:, 0].any() or burned[:, -1].any())
        rows = []
        for p in _places(db, grid, min_pop=500):
            t = _value_at(grid, field, p["lon"], p["lat"])
            rows.append({**p, "dist_km": round(places.haversine_km(lon, lat, p["lon"], p["lat"]), 1),
                         "arrival_h": None if t is None else round(t, 1)})
        rows.sort(key=lambda r: (r["arrival_h"] is None, r["arrival_h"] or 0, r["dist_km"]))
        by_hour = [round(float((field <= h).sum() * cell_km2), 1) for h in range(0, hours + 1)]
        summary = {
            "area_km2": by_hour[-1],
            "area_by_hour_km2": by_hour,
            "max_head_ros_kmh": round(max(heads), 2),
            "places_reached": sum(1 for r in rows if r["arrival_h"] is not None),
            "people_in_places_reached": int(sum(r["pop"] for r in rows if r["arrival_h"] is not None)),
            "reached_domain_edge": edge,
            "hours": hours,
        }
        model = ("Grassland: Cheney et al. (1998), curing " f"{curing_pct:.0f}%" if fuel != "forest" else
                 f"Forest: McArthur Mk5, drought factor {drought_factor:g}, fuel load {fuel_t_ha:g} t/ha")
        return _package(
            "wildfire", grid, elev, field,
            {"name": "Fire arrival", "unit": "h"},
            {"lon": lon, "lat": lat, "hours": hours, "fuel": fuel, "curing_pct": curing_pct,
             "drought_factor": drought_factor, "fuel_t_ha": fuel_t_ha, "weather_source": source},
            summary,
            [f"{model}; one fuel everywhere (no fuel map, roads, rivers or firebreaks).",
             "Fire shape: Alexander (1985) ellipse; slope doubles spread every 10° upslope.",
             f"Weather: {source}. Fuel is assumed dry and cured: season, snow and recent "
            "rain are not modelled. No spotting, suppression or night-time slowdown.",
             "Sea does not burn; lakes, rock and towns are treated as fuel."],
            rows[:60],
            {"timeline": {"unit": "h", "end": hours}, "weather": wx},
        )
    return _cached(key, run)


# ── Flood ─────────────────────────────────────────────────────────────────────

def flood(db, lon: float, lat: float, max_rise_m: float = 8.0, half_km: float = 15.0, n: int = 240) -> dict:
    key = ("fl", round(lon, 3), round(lat, 3), round(max_rise_m, 1), round(half_km, 1), n)

    def run():
        grid = terrain.Grid.around(lon, lat, min(max(half_km, 3.0), 60.0), n)
        elev = terrain.elevation(grid)
        clicked = grid.index(lon, lat)
        coastal = bool(elev[clicked] <= 0)
        seed = clicked if coastal else models.snap_to_low(elev, clicked)
        base = 0.0 if coastal else float(elev[seed])
        levels = models.fill_levels(elev, seed)
        # Water rise above the seed (or above sea level for a coastal surge) needed to flood each cell
        field = levels - base
        field[(field > max_rise_m) | (elev <= 0)] = np.inf     # existing sea isn't new flooding
        cell_km2 = (grid.cell_m / 1000) ** 2
        steps = [round(max_rise_m * k / 16, 2) for k in range(17)]
        area = [round(float((field <= h).sum() * cell_km2), 2) for h in steps]
        rows = []
        for p in _places(db, grid, min_pop=500):
            v = _value_at(grid, field, p["lon"], p["lat"])
            rows.append({**p, "dist_km": round(places.haversine_km(lon, lat, p["lon"], p["lat"]), 1),
                         "floods_at_m": None if v is None else round(max(v, 0), 2)})
        rows.sort(key=lambda r: (r["floods_at_m"] is None, r["floods_at_m"] or 0, r["dist_km"]))
        summary = {
            "mode": "coastal surge" if coastal else "river / low ground",
            "base_elevation_m": round(base, 1),
            "area_km2_at_max": area[-1],
            "area_by_rise_km2": dict(zip(map(str, steps), area)),
            "places_flooded": sum(1 for r in rows if r["floods_at_m"] is not None),
            "people_in_places_flooded": int(sum(r["pop"] for r in rows if r["floods_at_m"] is not None)),
        }
        return _package(
            "flood", grid, elev, field,
            {"name": "Water rise needed to flood", "unit": "m"},
            {"lon": lon, "lat": lat, "max_rise_m": max_rise_m, "seed": [float(grid.centers()[0][seed]),
                                                                        float(grid.centers()[1][seed])]},
            summary,
            ["Connected bathtub model: water rises evenly from the "
             + ("sea" if coastal else "lowest ground near the chosen point")
             + " and floods every cell below the level that a path under water links to it.",
             "Terrain from the AWS global DEM (about 30-90 m, vertical error of metres); "
             "no levees, drainage, rainfall or flow speed.",
             "Use it to see which ground floods first, not when or how deep a real flood gets."],
            rows[:60],
            {"timeline": {"unit": "m", "end": max_rise_m}},
        )
    return _cached(key, run)
