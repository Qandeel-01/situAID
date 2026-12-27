"""Simulation physics and packaging; terrain and weather are faked, so no network."""
import base64
import math
import os

import numpy as np
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

from sim import models, run, terrain  # noqa: E402


def decode(b64, grid):
    return np.frombuffer(base64.b64decode(b64), dtype="<f4").reshape(grid["ny"], grid["nx"])


# ── Earthquake ────────────────────────────────────────────────────────────────

def test_mmi_falls_with_distance_and_rises_with_magnitude():
    near, far = models.mmi(7.0, [20.0, 100.0])
    assert 7.5 < near < 8.5 and 5.0 < far < 6.0          # AWW2012: about VIII at 20 km for M7
    assert models.mmi(6.0, 20.0) < models.mmi(7.0, 20.0)
    r = models.shaking_radius_km(7.0, 10, floor_mmi=4.0)
    assert abs(float(models.mmi(7.0, math.hypot(r, 10))) - 4.0) < 0.01


# ── Wildfire ──────────────────────────────────────────────────────────────────

def test_grass_rate_is_continuous_and_rises_with_wind():
    assert abs(models.ros_grass(4.999, 100) - models.ros_grass(5.0, 100)) < 0.01
    assert models.ros_grass(40, 100) > models.ros_grass(10, 100) > models.ros_grass(0, 100)
    assert models.ros_grass(30, 60) < models.ros_grass(30, 100)          # green grass is slower
    assert 30 < models.ffdi(30, 20, 30, 10) < 40                          # "very high" day
    assert models.length_to_breadth(0) == 1.0 and 3.5 < models.length_to_breadth(30) < 4.2


def wx(hours, wind, frm=270.0):
    return [{"wind_kmh": wind, "wind_from_deg": frm, "temp_c": 30, "rh": 20}] * hours


def test_fire_is_round_without_wind_and_runs_downwind_with_it():
    elev = np.full((81, 81), 100.0, dtype=np.float32)
    calm = models.fire_arrival(elev, 100.0, (40, 40), wx(6, 0.0))
    # Same time east and west, north and south
    assert calm[40, 60] == pytest.approx(calm[40, 20], rel=0.02)
    assert calm[20, 40] == pytest.approx(calm[60, 40], rel=0.02)
    windy = models.fire_arrival(elev, 100.0, (40, 40), wx(6, 30.0, frm=270.0))   # westerly: runs east
    assert windy[40, 60] < windy[40, 20] / 5
    assert windy[40, 60] < calm[40, 60]


def test_fire_runs_faster_upslope_and_stops_at_the_sea():
    x = np.arange(81, dtype=np.float32)
    ramp = np.tile(x * 1.5 + 10, (81, 1))             # rises eastward, ~8.5° slope at 10 m cells
    t = models.fire_arrival(ramp, 10.0, (40, 40), wx(12, 0.0))
    assert t[40, 60] < t[40, 20]
    island = np.full((41, 41), -5.0, dtype=np.float32)
    island[10:31, 10:31] = 20.0
    t = models.fire_arrival(island, 100.0, (20, 20), wx(48, 40.0))
    assert np.isinf(t[5, 5]) and np.isinf(t[20, 35]) and np.isfinite(t[20, 30])


# ── Flood ─────────────────────────────────────────────────────────────────────

def test_ridges_hold_water_back():
    elev = np.full((30, 30), 10.0, dtype=np.float32)
    elev[:, 15] = 25.0                                  # a ridge
    elev[5, 5] = 0.5                                    # seed in a low spot west of it
    lv = models.fill_levels(elev, (5, 5))
    assert lv[5, 5] == pytest.approx(0.5)
    assert lv[20, 10] == pytest.approx(10.0)            # west plain floods once water tops 10 m
    assert lv[20, 25] == pytest.approx(25.0)            # east only after it tops the ridge
    assert models.snap_to_low(elev, (7, 7)) == (5, 5)


# ── Terrain decoding ──────────────────────────────────────────────────────────

def test_terrarium_decoding_and_sampling(monkeypatch):
    # A fake tile: elevation = 1000 + 2 * column
    cols = np.arange(256, dtype=np.float32)
    tile = np.tile(1000 + 2 * cols, (256, 1))
    monkeypatch.setattr(terrain, "_tile", lambda client, z, x, y: tile)
    g = terrain.Grid.around(10.0, 0.0, 5.0, 20)
    e = terrain.elevation(g, client=object())
    assert e.shape == (20, 20)
    assert np.all(np.diff(e[10]) > 0)                    # rises eastward like the fake tile
    from PIL import Image
    import io
    img = Image.new("RGB", (1, 1), (128, 10, 128))       # 128*256 + 10 + 0.5 - 32768 = 10.5 m
    buf = io.BytesIO(); img.save(buf, "PNG")
    assert terrain._decode(buf.getvalue())[0, 0] == pytest.approx(10.5)


# ── Packaged runs (fake terrain/weather; no DB) ───────────────────────────────

@pytest.fixture
def fake_world(monkeypatch):
    def elevation(grid, client=None):
        lon, lat = grid.centers()
        return (50 + 2000 * (lat - 39.0)).astype(np.float32)         # rises northward
    monkeypatch.setattr(terrain, "elevation", elevation)
    monkeypatch.setattr(run.weather, "hourly", lambda lat, lon, hours, client=None: None)
    run._results.clear()


def test_packaged_wildfire_and_flood(fake_world):
    r = run.wildfire(None, 20.0, 40.0, hours=6, fuel="grass", wind_kmh=30, wind_from_deg=180, n=60)
    field = decode(r["field"], r["grid"])
    g = r["grid"]
    i = int((g["north"] - 40.0) / (g["north"] - g["south"]) * g["ny"])
    j = int((20.0 - g["west"]) / (g["east"] - g["west"]) * g["nx"])
    assert field[i, j] == 0.0 and r["summary"]["area_km2"] > 0
    assert (g["north"] + g["south"]) / 2 > 40.0            # domain shifted downwind (wind from S)
    assert r["summary"]["area_by_hour_km2"] == sorted(r["summary"]["area_by_hour_km2"])
    assert "set by user" in r["params"]["weather_source"]
    assert (field[field != run.NODATA] <= 6).all()

    f = run.flood(None, 20.0, 40.0, max_rise_m=5, half_km=5, n=40)
    lvl = decode(f["field"], f["grid"])
    flooded = lvl != run.NODATA
    assert flooded.any() and (lvl[flooded] <= 5).all()
    assert flooded[-1].sum() >= flooded[0].sum()          # low (south) ground floods first


def test_packaged_earthquake(fake_world):
    r = run.earthquake(None, 20.0, 40.0, 6.5, 10, n=40)
    m = decode(r["field"], r["grid"])
    assert m.max() == pytest.approx(r["summary"]["max_mmi"], abs=0.05)
    assert m[20, 20] > m[0, 0]
    assert r["timeline"]["end"] > 0
