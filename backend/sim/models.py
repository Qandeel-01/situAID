"""
The physics of the three simulations, as pure functions on numpy grids.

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
