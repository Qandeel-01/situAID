"""
Simulation runs: choose the grid, fetch terrain/weather/places, run the model, and
package grids as base64 float32 (row 0 = north) for the map.
"""
import base64
from datetime import timedelta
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


def _places_wrapped(db, grid, min_pop):
    """Places in the grid's box, for grids that cross the antimeridian too (lons in the grid's frame)."""
    if db is None:
        return []
    places.ensure_loaded(db)
    w, e, s, n = grid.west, grid.east, max(grid.south, -90), min(grid.north, 90)
    boxes = [(max(w, -180), min(e, 180), 0.0)]
    if w < -180:
        boxes.append((w + 360, 180, -360.0))
    if e > 180:
        boxes.append((-180, e - 360, 360.0))
    rows = []
    for bw, be, shift in boxes:
        if be > bw:
            rows += [{**p, "lon": p["lon"] + shift}
                     for p in places.in_bbox(db, bw, s, be, n, min_pop=min_pop, limit=5000)]
    return sorted(rows, key=lambda p: -p["pop"])


COAST_KM = (4.0, 9.0, 15.0)


def _coastal(rows) -> list[bool]:
    """Whether the sea lies within ~15 km of each place, from ~2.4 km elevation tiles."""
    if not rows:
        return []
    ang = np.radians(np.arange(0, 360, 30))
    lons, lats = [], []
    for p in rows:
        k = 111.32 * math.cos(math.radians(p["lat"]))
        for r in COAST_KM:
            lons.append(p["lon"] + r * np.sin(ang) / k)
            lats.append(p["lat"] + r * np.cos(ang) / 110.574)
    e = terrain.sample(np.concatenate(lons), np.concatenate(lats), 6)
    per = len(ang) * len(COAST_KM)
    return [bool((e[i * per:(i + 1) * per] < -1).any()) for i in range(len(rows))]


def _nearest_arrival(field, i, j, r=2):
    """Arrival at the reached sea cell nearest to (i, j): a town takes the wave of its own shore."""
    best = None
    for ii in range(max(i - r, 0), min(i + r + 1, field.shape[0])):
        for jj in range(max(j - r, 0), min(j + r + 1, field.shape[1])):
            v = field[ii, jj]
            if np.isfinite(v):
                key = ((ii - i) ** 2 + (jj - j) ** 2, v)
                if best is None or key < best:
                    best = key
    return None if best is None else float(best[1])


def _connected_sea(sea: np.ndarray, seed) -> np.ndarray:
    """Sea cells joined to the seed (8-neighbour flood fill): lakes and closed seas drop out."""
    from collections import deque
    ny, nx = sea.shape
    out = np.zeros_like(sea, dtype=bool)
    out[seed] = True
    q = deque([seed])
    while q:
        i, j = q.popleft()
        for ii in (i - 1, i, i + 1):
            for jj in (j - 1, j, j + 1):
                if 0 <= ii < ny and 0 <= jj < nx and sea[ii, jj] and not out[ii, jj]:
                    out[ii, jj] = True
                    q.append((ii, jj))
    return out


def _sea(elev, i, j, r=1):
    return elev[max(i - r, 0):i + r + 1, max(j - r, 0):j + r + 1]


# ── Tropical cyclone ──────────────────────────────────────────────────────────

def cyclone(db, track: dict, n: int = 220) -> dict:
    pts = track["points"]
    key = ("tc", track["name"], len(pts), pts[0]["time"].isoformat(), pts[-1]["time"].isoformat(),
           round(pts[0]["lon"], 2), round(pts[-1]["lon"], 2), round(pts[-1]["wind_ms"], 1), n)

    def run():
        # Continuous longitudes across the antimeridian, centred in [-180, 180)
        lons = [pts[0]["lon"]]
        for p in pts[1:]:
            d = p["lon"] - lons[-1]
            lons.append(p["lon"] - 360 * round(d / 360))
        lats = [p["lat"] for p in pts]
        mid = (min(lons) + max(lons)) / 2
        if mid >= 180 or mid < -180:
            off = 360 * math.floor((mid + 180) / 360)
            lons = [x - off for x in lons]
        t0 = pts[0]["time"]
        th = np.array([(p["time"] - t0).total_seconds() / 3600 for p in pts])
        total = float(th[-1])
        if total <= 0:
            raise ValueError("The track has no duration.")

        # Grid around the whole track plus the outer winds
        clat = (min(lats) + max(lats)) / 2
        clon = (min(lons) + max(lons)) / 2
        w_km = (max(lons) - min(lons)) * 111.32 * math.cos(math.radians(clat))
        h_km = (max(lats) - min(lats)) * 110.574
        half = min(max(max(w_km, h_km) / 2 + 450, 500.0), 4000.0)
        grid = terrain.Grid.around(clon, clat, half, n)
        elev = terrain.elevation(grid)
        glon, glat = grid.centers()

        # Hourly steps (coarser for very long tracks), positions and winds interpolated
        dt = max(0.5, total / 600)
        steps = np.arange(0.0, total + 1e-9, dt)
        s_lon = np.interp(steps, th, lons)
        s_lat = np.interp(steps, th, lats)
        s_v = np.interp(steps, th, [p["wind_ms"] for p in pts])
        known = [(t, p["r_gale_km"]) for t, p in zip(th, pts) if p.get("r_gale_km")]
        s_rg = np.interp(steps, [k[0] for k in known], [k[1] for k in known]) if known else None
        observed_until = max((t for t, p in zip(th, pts) if not p["forecast"]), default=total)

        # What-if storms weaken over land (real tracks already carry the observed winds)
        if track.get("synthetic"):
            v_land, over = None, 0.0
            for k in range(len(steps)):
                i, j = grid.index(s_lon[k], s_lat[k])
                if elev[i, j] > 0:
                    v_land = s_v[k] if v_land is None else v_land
                    over += dt
                    s_v[k] = models.inland_decay(v_land, over)
                elif v_land is not None:
                    s_v[k] = models.inland_decay(v_land, over)

        peak = np.zeros(glon.shape)
        t_gale = np.full(glon.shape, np.inf)
        # Places get winds at their own location (grid cells can be wider than the eyewall)
        cands = _places_wrapped(db, grid, 10_000)
        plon = np.array([p["lon"] for p in cands], dtype=np.float64)
        plat = np.array([p["lat"] for p in cands], dtype=np.float64)
        p_peak = np.zeros(len(cands))
        p_gale = np.full(len(cands), np.inf)
        out_track, landfalls = [], []
        prev_land = None
        for k, t in enumerate(steps):
            a, b_ = max(k - 1, 0), min(k + 1, len(steps) - 1)
            span_h = (steps[b_] - steps[a]) or dt
            ue = (s_lon[b_] - s_lon[a]) * 111_320 * math.cos(math.radians(s_lat[k])) / (span_h * 3600)
            vn = (s_lat[b_] - s_lat[a]) * 110_574 / (span_h * 3600)
            v = float(s_v[k])
            b = models.holland_b(v, s_lat[k])
            rm = models.fit_rmax(v, float(s_rg[k]) if s_rg is not None else None, b, s_lat[k])
            wind = models.cyclone_wind(glon, glat, s_lon[k], s_lat[k], v, rm, b, ue, vn)
            np.maximum(peak, wind, out=peak)
            t_gale[(wind >= models.GALE_MS) & ~np.isfinite(t_gale)] = t
            if len(cands):
                pw = models.cyclone_wind(plon, plat, s_lon[k], s_lat[k], v, rm, b, ue, vn)
                np.maximum(p_peak, pw, out=p_peak)
                p_gale[(pw >= models.GALE_MS) & ~np.isfinite(p_gale)] = t
            i, j = grid.index(s_lon[k], s_lat[k])
            on_land = bool(elev[i, j] > 0)
            if prev_land is False and on_land and len(landfalls) < 6:
                landfalls.append({"t_h": round(float(t), 1), "lon": round(float(s_lon[a]), 4),
                                  "lat": round(float(s_lat[a]), 4), "wind_kmh": round(v * 3.6),
                                  "category": models.cyclone_category(v * 3.6),
                                  "time": (t0 + timedelta(hours=float(t))).isoformat()})
            prev_land = on_land
            out_track.append({"t": round(float(t), 2), "lon": round(float(s_lon[k]), 4),
                              "lat": round(float(s_lat[k]), 4), "wind_kmh": round(v * 3.6),
                              "rm_km": round(rm, 1),
                              "r_gale_km": round(models.wind_radius_km(v, rm, b, models.GALE_MS)),
                              "r_hur_km": round(models.wind_radius_km(v, rm, b, models.HURRICANE_MS)),
                              "forecast": bool(t > observed_until + 1e-6)})

        peak_kmh = peak * 3.6
        field = np.where(peak_kmh >= 40, peak_kmh, np.nan)
        cell_km2 = (grid.cell_m / 1000) ** 2
        land = elev > 0
        rows = []
        for p, pk, pg in zip(cands, p_peak * 3.6, p_gale):
            if pk < 63:
                continue
            rows.append({**p, "peak_kmh": round(float(pk)), "category": models.cyclone_category(float(pk)),
                         "gale_h": round(float(pg), 1) if np.isfinite(pg) else None})
        rows.sort(key=lambda r: (-r["peak_kmh"], -r["pop"]))
        top = max(pts, key=lambda p: p["wind_ms"])
        summary = {
            "name": track["name"],
            "start": t0.isoformat(),
            "duration_h": round(total, 1),
            "peak_wind_kmh": round(top["wind_ms"] * 3.6),
            "peak_category": models.cyclone_category(top["wind_ms"] * 3.6),
            "min_pressure_hpa": min((p["pressure_hpa"] for p in pts if p.get("pressure_hpa")), default=None),
            "land_km2_gale": round(float(((peak_kmh >= 63) & land).sum() * cell_km2)),
            "land_km2_hurricane": round(float(((peak_kmh >= 119) & land).sum() * cell_km2)),
            "places_gale": len(rows),
            "people_in_places_gale": int(sum(r["pop"] for r in rows)),
            "people_in_places_hurricane": int(sum(r["pop"] for r in rows if r["peak_kmh"] >= 119)),
            "landfalls": landfalls,
            "forecast_from_h": round(observed_until, 1) if observed_until < total else None,
        }
        rmax_note = ("Radius of maximum wind fitted so the predicted gale radius matches each "
                     "advisory's 34-kt radii" if known else
                     "Radius of maximum wind from Willoughby et al. (2006)")
        return _package(
            "cyclone", grid, elev, field,
            {"name": "Peak wind", "unit": "km/h"},
            {"lon": float(s_lon[0]), "lat": float(s_lat[0]), "name": track["name"], "source": track["source"],
             **track.get("params", {})},
            summary,
            [f"Track: {track['source']}"
             + ("; positions after the last advisory are the official forecast." if summary["forecast_from_h"] else "."),
             "Wind field: Holland (1980) profile with B from Willoughby & Rahn (2004); "
             f"{rmax_note}. Forward motion adds up to half its speed on one side.",
             "1-minute sustained winds over open water: winds over land are usually weaker (surface "
             "roughness), gusts are 20-40% stronger. No rain, flooding or storm surge: for surge, run "
             "the flood simulation at the landfall point.",
             ("What-if storms keep their wind at sea and weaken over land as in Kaplan & DeMaria (1995)."
              if track.get("synthetic") else
              "Between advisories the position and wind are interpolated in a straight line.")],
            rows[:80],
            {"timeline": {"unit": "h", "end": round(total, 2), "start": t0.isoformat()},
             "arrival": _b64(np.where(np.isfinite(t_gale), t_gale, np.nan)),
             "track": out_track},
        )
    return _cached(key, run)


# ── Tsunami ───────────────────────────────────────────────────────────────────

def tsunami(db, lon: float, lat: float, magnitude: float, depth_km: float = 20.0, hours: float = 8.0,
            n: int = 300) -> dict:
    hours = float(min(max(hours, 1.0), 24.0))
    key = ("ts", round(lon, 3), round(lat, 3), round(magnitude, 1), round(depth_km), round(hours, 1), n)

    def run():
        half = min(max(hours * 750.0, 800.0), 6500.0)
        hl = half / 110.574
        if hl > 78:
            half, hl = 78 * 110.574, 78.0
        clat = min(max(lat, -80 + hl), 80 - hl)
        grid = terrain.Grid.around(lon, clat, half, n)
        elev = terrain.elevation(grid)
        seed = grid.index(lon, lat)
        if elev[seed] >= -2:
            # Epicentres just inland or in a bay: start from the nearest sea within 100 km
            r = max(1, math.ceil(100_000 / grid.cell_m))
            i0, j0 = seed
            best = None
            for i in range(max(i0 - r, 0), min(i0 + r + 1, grid.ny)):
                for j in range(max(j0 - r, 0), min(j0 + r + 1, grid.nx)):
                    if elev[i, j] < -2:
                        d = (i - i0) ** 2 + (j - j0) ** 2
                        if best is None or d < best[0]:
                            best = (d, (i, j))
            if best is None:
                raise ValueError("This point is inland. A tsunami needs an earthquake under the sea; "
                                 "pick a point offshore.")
            seed = best[1]
        lats_row = grid.north - (np.arange(grid.ny) + 0.5) * grid.dlat
        dx_row = grid.dlon * terrain.M_PER_DEG_LON_EQ * np.cos(np.radians(lats_row))
        dy = grid.dlat * terrain.M_PER_DEG_LAT
        field = models.tsunami_arrival(elev, dx_row, dy, seed, hours)
        reached = np.isfinite(field)
        open_sea = _connected_sea(elev < -2, seed)       # coasts the wave can ever reach

        rows = []
        cands = []
        for p in _places_wrapped(db, grid, 5_000):      # near the sea on the coarse grid first
            i, j = grid.index(p["lon"], p["lat"])
            if _sea(open_sea, i, j, 2).any():
                cands.append(p)
        coastal = _coastal(cands)
        for p, on_coast in zip(cands, coastal):
            if not on_coast:
                continue
            i, j = grid.index(p["lon"], p["lat"])
            arr = _nearest_arrival(field, i, j)
            d = places.haversine_km(lon, lat, p["lon"], p["lat"])
            h = models.tsunami_height_m(magnitude, d)
            threat, words = models.tsunami_threat(h)
            rows.append({**p, "dist_km": round(d), "arrival_h": None if arr is None else round(arr, 2),
                         "height_m": round(h, 2), "threat": threat, "threat_text": words,
                         "far": d > models.FAR_KM})
        rows.sort(key=lambda r: (r["arrival_h"] is None, r["arrival_h"] or 0))
        hit = [r for r in rows if r["arrival_h"] is not None]
        edge = bool(reached[0, :].any() or reached[-1, :].any() or reached[:, 0].any() or reached[:, -1].any())
        sea_lats = np.repeat(lats_row[:, None], grid.nx, axis=1)
        cell_km2 = (dx_row[:, None] / 1000) * (dy / 1000) * np.ones_like(sea_lats)
        summary = {
            "hours": hours,
            "ocean_km2_reached": round(float(cell_km2[reached].sum())),
            "coastal_places_reached": len(hit),
            "first_arrival": ({"name": hit[0]["name"], "country": hit[0]["country"], "arrival_h": hit[0]["arrival_h"]}
                              if hit else None),
            "people_in_places_1m": int(sum(r["pop"] for r in hit if r["height_m"] >= 1)),
            "people_in_places_3m": int(sum(r["pop"] for r in hit if r["height_m"] >= 3)),
            "max_height_m": round(max((r["height_m"] for r in hit), default=0.0), 2),
            "reached_domain_edge": edge,
            "deep": depth_km > 100,
            "source_cell": [float(grid.centers()[0][seed]), float(grid.centers()[1][seed])],
        }
        return _package(
            "tsunami", grid, elev, np.where(reached, field, np.nan),
            {"name": "Wave arrival", "unit": "h"},
            {"lon": lon, "lat": lat, "magnitude": magnitude, "depth_km": depth_km, "hours": hours},
            summary,
            ["Travel time of the first wave: least-time path over the sea at the shallow-water speed "
             "√(g·depth), on GEBCO-class depths from the AWS terrain tiles "
             f"({grid.cell_m / 1000:.0f} km cells, so small islands and bays are missed).",
             "Height on each coast: Abe's empirical relation, log H = Mw − log Δ − 5.55 (local mean "
             "height; levelling off at Mw − 9.0 far away). Run-up can reach about twice that; "
             "bays and shelves change it a lot.",
             f"Beyond {models.FAR_KM:,.0f} km (marked ≈) the height is rough: the direction the fault "
             "faces and islands that shield a coast matter more there, and this model sees neither.",
             "Assumes a shallow thrust earthquake that lifts the sea floor. Strike-slip and deep "
             "earthquakes (over ~100 km) rarely cause tsunamis; slow 'tsunami earthquakes' cause "
             "bigger ones than their magnitude suggests.",
             "Threat levels follow the Pacific Tsunami Warning Center bands (0.3 m, 1 m, 3 m). "
             "Official warnings come from national tsunami warning centres."],
            rows[:300],
            {"timeline": {"unit": "h", "end": hours}},
        )
    return _cached(key, run)
