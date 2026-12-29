"""
Elevation grids for simulations, anywhere on Earth, from the free AWS Terrain Tiles
(Mapzen "terrarium" encoding: metres = R*256 + G + B/256 - 32768; land from SRTM and
other DEMs, sea floor from GEBCO-class bathymetry). No key needed.

A Grid is a regular lon/lat raster around a centre: row 0 is the north edge,
column 0 the west edge, square cells of `cell_m` metres (in a local equirectangular
frame, so cells stay square at any latitude for the small areas simulated).
"""
import io
import math
import os
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass

import httpx
import numpy as np

TILE_URL = "https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{z}/{x}/{y}.png"
MAX_ZOOM = 12
M_PER_DEG_LAT = 110_574.0
M_PER_DEG_LON_EQ = 111_320.0

_cache: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
_cache_lock = threading.Lock()
_CACHE_TILES = 256


@dataclass
class Grid:
    lat: float
    lon: float
    nx: int
    ny: int
    cell_m: float

    @property
    def dlon(self) -> float:
        return self.cell_m / (M_PER_DEG_LON_EQ * math.cos(math.radians(self.lat)))

    @property
    def dlat(self) -> float:
        return self.cell_m / M_PER_DEG_LAT

    @property
    def west(self) -> float:
        return self.lon - self.nx / 2 * self.dlon

    @property
    def east(self) -> float:
        return self.lon + self.nx / 2 * self.dlon

    @property
    def north(self) -> float:
        return self.lat + self.ny / 2 * self.dlat

    @property
    def south(self) -> float:
        return self.lat - self.ny / 2 * self.dlat

    def centers(self) -> tuple[np.ndarray, np.ndarray]:
        """(lon, lat) of every cell centre, shape (ny, nx)."""
        lons = self.west + (np.arange(self.nx) + 0.5) * self.dlon
        lats = self.north - (np.arange(self.ny) + 0.5) * self.dlat
        return np.meshgrid(lons, lats)

    def index(self, lon: float, lat: float) -> tuple[int, int]:
        """(row, col) of the cell holding a point, clamped to the grid."""
        # Small tolerance: the grid centre sits exactly on a cell corner
        col = math.floor((lon - self.west) / self.dlon + 1e-9)
        row = math.floor((self.north - lat) / self.dlat + 1e-9)
        return min(max(row, 0), self.ny - 1), min(max(col, 0), self.nx - 1)

    def describe(self) -> dict:
        return {"west": self.west, "south": self.south, "east": self.east, "north": self.north,
                "nx": self.nx, "ny": self.ny, "cell_m": self.cell_m}

    @classmethod
    def around(cls, lon: float, lat: float, half_km: float, n: int) -> "Grid":
        lat = max(min(lat, 84.0), -84.0)
        return cls(lat=lat, lon=lon, nx=n, ny=n, cell_m=2 * half_km * 1000 / n)


def _zoom_for(cell_m: float, lat: float) -> int:
    """Coarsest zoom whose pixels are no larger than half a cell (or MAX_ZOOM)."""
    for z in range(0, MAX_ZOOM + 1):
        mpp = 156_543.03 * math.cos(math.radians(lat)) / 2 ** z
        if mpp <= cell_m / 2:
            return z
    return MAX_ZOOM


def _cache_dir() -> str:
    d = os.environ.get("TERRAIN_CACHE_DIR") or os.path.join(tempfile.gettempdir(), "situaid-terrain")
    os.makedirs(d, exist_ok=True)
    return d


def _decode(png: bytes) -> np.ndarray:
    from PIL import Image
    rgb = np.asarray(Image.open(io.BytesIO(png)).convert("RGB"), dtype=np.float32)
    return rgb[..., 0] * 256 + rgb[..., 1] + rgb[..., 2] / 256 - 32768


def _tile(client: httpx.Client, z: int, x: int, y: int) -> np.ndarray:
    key = (z, x, y)
    with _cache_lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
    path = os.path.join(_cache_dir(), f"{z}_{x}_{y}.png")
    if os.path.exists(path):
        with open(path, "rb") as f:
            png = f.read()
    else:
        r = client.get(TILE_URL.format(z=z, x=x, y=y))
        r.raise_for_status()
        png = r.content
        with open(path, "wb") as f:
            f.write(png)
    arr = _decode(png)
    with _cache_lock:
        _cache[key] = arr
        if len(_cache) > _CACHE_TILES:
            _cache.popitem(last=False)
    return arr


def elevation(grid: Grid, client: httpx.Client | None = None) -> np.ndarray:
    """Bilinear-sampled elevation (m, sea floor negative) at every cell centre."""
    lon, lat = grid.centers()
    return sample(lon, lat, _zoom_for(grid.cell_m, grid.lat), client)


def sample(lon, lat, z: int, client: httpx.Client | None = None) -> np.ndarray:
    """Bilinear-sampled elevation (m) at arbitrary points, from zoom-z tiles."""
    lon = np.asarray(lon, dtype=np.float64)
    lat = np.asarray(lat, dtype=np.float64)
    n = 2 ** z
    # Global pixel coordinates (Web Mercator) of each cell centre
    px = (lon + 180.0) / 360.0 * n * 256
    lat_r = np.radians(np.clip(lat, -85.05, 85.05))
    py = (1 - np.log(np.tan(lat_r) + 1 / np.cos(lat_r)) / math.pi) / 2 * n * 256
    px = np.mod(px - 0.5, n * 256)          # pixel centres sit at +0.5
    py = np.clip(py - 0.5, 0, n * 256 - 1.001)

    x0 = np.floor(px).astype(np.int64)
    y0 = np.floor(py).astype(np.int64)
    fx = (px - x0).astype(np.float32)
    fy = (py - y0).astype(np.float32)
    x1 = (x0 + 1) % (n * 256)
    y1 = np.minimum(y0 + 1, n * 256 - 1)

    own = client is None
    client = client or httpx.Client(timeout=30, headers={"User-Agent": "situAID/2.0 (simulation)"})
    try:
        # Every tile touched by any of the four bilinear neighbours
        pairs = np.concatenate([np.stack([(xs // 256).ravel(), (ys // 256).ravel()], axis=1)
                                for xs in (x0, x1) for ys in (y0, y1)])
        tiles = {(int(a), int(b)): _tile(client, z, int(a), int(b)) for a, b in np.unique(pairs, axis=0)}
    finally:
        if own:
            client.close()

    def sample(xs, ys):
        out = np.empty(xs.shape, dtype=np.float32)
        tx, ty = xs // 256, ys // 256
        for (a, b), arr in tiles.items():
            m = (tx == a) & (ty == b)
            if m.any():
                out[m] = arr[ys[m] % 256, xs[m] % 256]
        return out

    e00, e10 = sample(x0, y0), sample(x1, y0)
    e01, e11 = sample(x0, y1), sample(x1, y1)
    return (e00 * (1 - fx) * (1 - fy) + e10 * fx * (1 - fy)
            + e01 * (1 - fx) * fy + e11 * fx * fy).astype(np.float32)
