"""
The physics of the five simulations, as pure functions on numpy grids.

These are simplified, published empirical models: good for "what would this look
like, and who does it reach first", not a substitute for an official forecast.

Earthquake  Shaking intensity (MMI) from magnitude and hypocentral distance with the
            Allen, Wald & Worden (2012) global intensity prediction equation for
            active crustal regions; P and S wavefronts at 6.0 and 3.5 km/s.
Wildfire    Fire arrival time by a least-time (Dijkstra) spread over the grid. Head-fire
            rate of spread from hourly 10 m wind, temperature and humidity: grassland by
            Cheney et al. (1998), forest by McArthur Mk5 (Noble et al. 1980). Elliptical
            spread shape from Alexander (1985); slope effect doubles the rate every 10
            degrees upslope (McArthur). Sea (elevation <= 0) does not burn.
Flood       Connected "bathtub" inundation: the water level at which each cell joins
            the water body that starts at the seed (priority flood). A cell floods when
            the level rises above it AND a path below that level links it to the seed,
            so ridges hold the water back. No flow dynamics, rainfall or defences.
Cyclone     Wind swath along a track: Holland (1980) profile, Willoughby & Rahn (2004)
            shape, radius of maximum wind fitted to the advisories' gale radii, forward-
            motion asymmetry; what-if storms decay inland (Kaplan & DeMaria 1995).
Tsunami     First-wave travel time at the shallow-water speed sqrt(g·depth) over real
            ocean depths (least-time path); coastal height from Abe's empirical relation.
"""
import heapq
import math

import numpy as np

# ── Earthquake ────────────────────────────────────────────────────────────────

P_KMS = 6.0
S_KMS = 3.5


def mmi(magnitude: float, r_hypo_km):
    """Allen, Wald & Worden (2012), Rhypo form, active crustal regions."""
    c0, c1, c2, c3, c4 = 2.085, 1.428, -1.402, 0.078, -0.209
    r = np.asarray(r_hypo_km, dtype=np.float64)
    term = np.sqrt(r ** 2 + (1 + c3 * math.exp(magnitude - 5)) ** 2)
    out = c0 + c1 * magnitude + c2 * np.log(term) + np.where(r > 50, c4 * np.log(np.maximum(r, 50) / 50), 0)
    return np.clip(out, 1.0, 10.0)


def shaking_radius_km(magnitude: float, depth_km: float, floor_mmi: float = 3.0) -> float:
    """Epicentral distance where predicted intensity falls to `floor_mmi` (bisection)."""
    lo, hi = 0.0, 3000.0
    for _ in range(50):
        mid = (lo + hi) / 2
        if mmi(magnitude, math.hypot(mid, depth_km)) > floor_mmi:
            lo = mid
        else:
            hi = mid
    return hi


# ── Wildfire ──────────────────────────────────────────────────────────────────

def ros_grass(wind_kmh: float, curing_pct: float = 90.0) -> float:
    """Cheney et al. (1998) natural pasture head-fire rate of spread, km/h."""
    phi = 1.12 / (1 + 59.2 * math.exp(-0.124 * (curing_pct - 50)))
    if wind_kmh < 5:
        return (0.054 + 0.269 * wind_kmh) * phi
    return (1.4 + 0.838 * (wind_kmh - 5) ** 0.844) * phi


def ffdi(temp_c: float, rh: float, wind_kmh: float, drought_factor: float = 10.0) -> float:
    """McArthur Mk5 Forest Fire Danger Index."""
    return 2 * math.exp(-0.45 + 0.987 * math.log(max(drought_factor, 1)) - 0.0345 * rh
                        + 0.0338 * temp_c + 0.0234 * wind_kmh)


def ros_forest(temp_c: float, rh: float, wind_kmh: float, drought_factor: float = 10.0,
               fuel_t_ha: float = 15.0) -> float:
    """McArthur Mk5 forest head-fire rate of spread, km/h."""
    return 0.0012 * ffdi(temp_c, rh, wind_kmh, drought_factor) * fuel_t_ha


def length_to_breadth(wind_kmh: float) -> float:
    """Alexander (1985) fire-shape ellipse length:breadth from 10 m wind (km/h)."""
    return 1.0 + 8.729 * (1 - math.exp(-0.030 * wind_kmh)) ** 2.155


# 16-direction stencil (8 neighbours + knight moves) to keep the fire shape round
_STENCIL = [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1),
            (-2, -1), (-2, 1), (2, -1), (2, 1), (-1, -2), (-1, 2), (1, -2), (1, 2)]


def fire_arrival(elev: np.ndarray, cell_m: float, ignition: tuple[int, int], weather: list[dict],
                 fuel: str = "grass", curing_pct: float = 90.0, drought_factor: float = 10.0,
                 fuel_t_ha: float = 15.0, max_hours: float | None = None) -> np.ndarray:
    """Hours after ignition at which fire reaches each cell (inf where it doesn't)."""
    ny, nx = elev.shape
    hours = max_hours or len(weather)
    # Per weather hour: head rate (m/h), ellipse eccentricity, direction the fire runs to
    steps = []
    for w in weather:
        if fuel == "forest":
            head = ros_forest(w["temp_c"], w["rh"], w["wind_kmh"], drought_factor, fuel_t_ha)
        else:
            head = ros_grass(w["wind_kmh"], curing_pct)
        lb = length_to_breadth(w["wind_kmh"])
        ecc = math.sqrt(max(0.0, 1 - 1 / lb ** 2))
        steps.append((head * 1000, ecc, math.radians((w["wind_from_deg"] + 180) % 360)))

    burnable = elev > 0
    flat = elev.ravel().tolist()
    ok = burnable.ravel().tolist()
    moves = []
    for di, dj in _STENCIL:
        dist = math.hypot(di, dj) * cell_m
        bearing = math.atan2(dj, -di)       # clockwise from north: east = +dj, north = -di
        moves.append((di, dj, dist, bearing))

    arrival = [math.inf] * (ny * nx)
    i0, j0 = ignition
    start = i0 * nx + j0
    arrival[start] = 0.0
    heap = [(0.0, start)]
    while heap:
        t, k = heapq.heappop(heap)
        if t > arrival[k] or t > hours:
            continue
        i, j = divmod(k, nx)
        head, ecc, to_dir = steps[min(int(t), len(steps) - 1)]
        z = flat[k]
        for di, dj, dist, bearing in moves:
            ii, jj = i + di, j + dj
            if not (0 <= ii < ny and 0 <= jj < nx):
                continue
            kk = ii * nx + jj
            if not ok[kk]:
                continue
            # Elliptical spread: full head rate downwind, (1-e)/(1+e) of it upwind
            rate = head * (1 - ecc) / (1 - ecc * math.cos(bearing - to_dir))
            slope_deg = math.degrees(math.atan2(flat[kk] - z, dist))
            rate *= min(6.0, max(0.25, math.exp(0.0693 * slope_deg)))
            nt = t + dist / max(rate, 1e-6)
            if nt < arrival[kk]:
                arrival[kk] = nt
                heapq.heappush(heap, (nt, kk))
    out = np.array(arrival, dtype=np.float64).reshape(ny, nx)
    out[out > hours] = np.inf
    return out


# ── Flood ─────────────────────────────────────────────────────────────────────

def snap_to_low(elev: np.ndarray, cell: tuple[int, int], radius: int = 4) -> tuple[int, int]:
    """Lowest cell near a clicked point, so the seed sits in the channel, not on its bank."""
    i, j = cell
    ny, nx = elev.shape
    i0, i1, j0, j1 = max(0, i - radius), min(ny, i + radius + 1), max(0, j - radius), min(nx, j + radius + 1)
    win = elev[i0:i1, j0:j1]
    a, b = np.unravel_index(np.argmin(win), win.shape)
    return i0 + int(a), j0 + int(b)


def fill_levels(elev: np.ndarray, seed: tuple[int, int]) -> np.ndarray:
    """
    For each cell, the lowest water surface elevation (m) at which it is connected to the
    seed under water: the minimax path elevation (priority flood, 8-connected).
    """
    ny, nx = elev.shape
    flat = elev.ravel().tolist()
    level = [math.inf] * (ny * nx)
    s = seed[0] * nx + seed[1]
    level[s] = flat[s]
    heap = [(flat[s], s)]
    nbrs = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]
    while heap:
        lv, k = heapq.heappop(heap)
        if lv > level[k]:
            continue
        i, j = divmod(k, nx)
        for di, dj in nbrs:
            ii, jj = i + di, j + dj
            if 0 <= ii < ny and 0 <= jj < nx:
                kk = ii * nx + jj
                nl = max(lv, flat[kk])
                if nl < level[kk]:
                    level[kk] = nl
                    heapq.heappush(heap, (nl, kk))
    return np.array(level, dtype=np.float64).reshape(ny, nx)


# ── Tropical cyclone ──────────────────────────────────────────────────────────
#
# Wind field: Holland (1980) radial profile, with the shape parameter B from
# Willoughby & Rahn (2004) and the radius of maximum wind from Willoughby et al.
# (2006), or fitted so the gale-force radius matches the advisory's. Forward motion
# adds up to half the storm's translation speed on the side where the winds blow
# along the track (right of track in the northern hemisphere). Inland decay of
# synthetic storms: Kaplan & DeMaria (1995).

GALE_MS = 17.5          # 34 kt: gale force, tropical-storm-force winds
HURRICANE_MS = 32.9     # 64 kt: hurricane / typhoon force
# Saffir-Simpson categories by 1-minute sustained wind (km/h); tropical storm below
CYCLONE_CATEGORIES = [(252, "Category 5"), (209, "Category 4"), (178, "Category 3"),
                      (154, "Category 2"), (119, "Category 1"), (63, "Tropical storm"),
                      (0, "Tropical depression")]


def cyclone_category(wind_kmh: float) -> str:
    for floor, name in CYCLONE_CATEGORIES:
        if wind_kmh >= floor:
            return name
    return "Tropical depression"


def holland_b(vmax_ms: float, lat: float) -> float:
    """Willoughby & Rahn (2004)."""
    return float(min(max(0.886 + 0.0177 * vmax_ms - 0.0094 * abs(lat), 1.0), 2.5))


def rmax_km(vmax_ms: float, lat: float) -> float:
    """Willoughby, Darling & Rahn (2006) radius of maximum wind."""
    return float(min(max(46.4 * math.exp(-0.0155 * vmax_ms + 0.0169 * abs(lat)), 8.0), 150.0))


def holland_shape(r_km, rm_km: float, b: float):
    """V(r)/Vmax of the Holland (1980) gradient-wind profile; 0 at the centre, 1 at Rmax."""
    r = np.maximum(np.asarray(r_km, dtype=np.float64), 1e-3)
    x = (rm_km / r) ** b
    return np.sqrt(x * np.exp(1.0 - x))


def fit_rmax(vmax_ms: float, r_gale_km: float, b: float, lat: float) -> float:
    """Rmax for which the profile drops to gale force at the observed gale radius."""
    if not r_gale_km or vmax_ms <= GALE_MS * 1.05:
        return rmax_km(vmax_ms, lat)
    lo, hi = 5.0, min(0.95 * r_gale_km, 200.0)
    if hi <= lo or vmax_ms * holland_shape(r_gale_km, hi, b) < GALE_MS:
        return rmax_km(vmax_ms, lat)      # even the widest eye can't reach: keep the default
    for _ in range(40):
        mid = (lo + hi) / 2
        if vmax_ms * holland_shape(r_gale_km, mid, b) < GALE_MS:
            lo = mid
        else:
            hi = mid
    return float(hi)


def wind_radius_km(vmax_ms: float, rm_km: float, b: float, threshold_ms: float) -> float:
    """Outer radius where the symmetric profile falls to threshold (0 if never reached)."""
    if vmax_ms < threshold_ms:
        return 0.0
    lo, hi = rm_km, 3000.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if vmax_ms * holland_shape(mid, rm_km, b) > threshold_ms:
            lo = mid
        else:
            hi = mid
    return float(hi)


def inland_decay(v0_ms: float, hours_over_land: float) -> float:
    """Kaplan & DeMaria (1995): V = Vb + (R·V0 − Vb)·exp(−αt), Vb 26.7 kt, R 0.9, α 0.095/h."""
    vb = 26.7 * 0.5144
    return float(vb + (0.9 * v0_ms - vb) * math.exp(-0.095 * hours_over_land)) if v0_ms > vb else v0_ms


def cyclone_wind(lons, lats, lon_c: float, lat_c: float, vmax_ms: float, rm_km: float, b: float,
                 ue_ms: float, vn_ms: float):
    """Surface wind speed (m/s) on a lon/lat grid for one storm position."""
    kx = 111.32 * np.cos(np.radians((lats + lat_c) / 2))
    dx = (lons - lon_c) * kx
    dy = (lats - lat_c) * 110.574
    r = np.hypot(dx, dy)
    r_safe = np.maximum(r, 1e-3)
    # Unit vector of the cyclonic tangential wind: anticlockwise in the north, clockwise in the south
    sign = 1.0 if lat_c >= 0 else -1.0
    tx, ty = -dy / r_safe * sign, dx / r_safe * sign
    vt = math.hypot(ue_ms, vn_ms)
    vs = max(vmax_ms - 0.5 * vt, 0.7 * vmax_ms)          # symmetric part, translation removed
    shape = holland_shape(r, rm_km, b)
    return shape * (vs + 0.5 * (ue_ms * tx + vn_ms * ty))


# ── Tsunami ───────────────────────────────────────────────────────────────────
#
# Travel time: least-time path over the sea at the shallow-water wave speed
# sqrt(g·depth) (Dijkstra, 8 neighbours), the method behind tsunami travel-time maps.
# Height on a coast: Abe's empirical relation for the local mean height,
# log10 H = Mw − log10 Δ − 5.55 (Δ in km), levelling off for distant coasts at
# log10 H = Mw − 9.0 (Abe's distant-tsunami form, B between 8.6 and 9.1 by region; the
# conservative end). Run-up can reach about twice H. Far away, the fault's orientation
# and islands that shield a coast matter more than distance, so far heights are rough.

G = 9.81
MIN_DEPTH_M = 10.0


def tsunami_arrival(elev: np.ndarray, dx_row_m: np.ndarray, dy_m: float, seed: tuple[int, int],
                    max_hours: float) -> np.ndarray:
    """Hours for the first wave to reach each sea cell (inf on land and beyond max_hours)."""
    ny, nx = elev.shape
    sea = elev < -2.0
    speed = np.sqrt(G * np.maximum(-elev, MIN_DEPTH_M)).astype(np.float64)
    out = np.full(ny * nx, np.inf)
    flat_sea = sea.ravel()
    flat_speed = speed.ravel()
    limit = max_hours * 3600.0
    s = seed[0] * nx + seed[1]
    out[s] = 0.0
    heap = [(0.0, s)]
    steps = [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)]
    while heap:
        t, k = heapq.heappop(heap)
        if t > out[k]:
            continue
        i, j = divmod(k, nx)
        dx = dx_row_m[i]
        for di, dj in steps:
            ii, jj = i + di, j + dj
            if ii < 0 or ii >= ny or jj < 0 or jj >= nx:
                continue
            kk = ii * nx + jj
            if not flat_sea[kk]:
                continue
            d = math.hypot(dx * dj, dy_m * di) if di and dj else (dy_m if di else dx)
            nt = t + 2 * d / (flat_speed[k] + flat_speed[kk])
            if nt < out[kk] and nt <= limit:
                out[kk] = nt
                heapq.heappush(heap, (nt, kk))
    return (out / 3600.0).reshape(ny, nx)


def tsunami_height_m(magnitude: float, dist_km: float) -> float:
    """Abe's local mean tsunami height on a coast at dist_km from the source."""
    local = 10 ** (magnitude - math.log10(max(dist_km, 50.0)) - 5.55)
    return float(max(local, 10 ** (magnitude - 9.0)))


# Threat levels used by the Pacific Tsunami Warning Center for forecast amplitudes
TSUNAMI_THREATS = [(3.0, "major", "Over 3 m: major tsunami"), (1.0, "tsunami", "1-3 m: tsunami waves"),
                   (0.3, "currents", "0.3-1 m: strong currents"), (0.0, "minor", "Under 0.3 m: minor")]


FAR_KM = 1000.0          # beyond this, heights are rough (shielding and directivity unseen)


def tsunami_threat(height_m: float) -> tuple[str, str]:
    for floor, key, words in TSUNAMI_THREATS:
        if height_m >= floor:
            return key, words
    return "minor", TSUNAMI_THREATS[-1][2]
