"""Cyclone and tsunami simulations: physics, GDACS track parsing and packaged runs (no network)."""
import base64
import math
import os
from datetime import datetime, timezone

import httpx
import numpy as np
import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

from sim import models, run, terrain, tracks  # noqa: E402


def decode(b64, grid):
    return np.frombuffer(base64.b64decode(b64), dtype="<f4").reshape(grid["ny"], grid["nx"])


# ── Cyclone physics ───────────────────────────────────────────────────────────

def test_holland_profile_peaks_at_rmax():
    r = np.array([1.0, 10.0, 30.0, 60.0, 200.0, 600.0])
    s = models.holland_shape(r, 30.0, 1.5)
    assert s[2] == pytest.approx(1.0)
    assert s[0] < s[1] < s[2] and s[2] > s[3] > s[4] > s[5] > 0


def test_rmax_is_fitted_to_the_gale_radius():
    b = models.holland_b(50.0, 20.0)
    rm = models.fit_rmax(50.0, 250.0, b, 20.0)
    assert 5 < rm < 200
    assert 50.0 * models.holland_shape(250.0, rm, b) == pytest.approx(models.GALE_MS, rel=1e-3)
    # No radius, or too weak to have one: the Willoughby default
    assert models.fit_rmax(50.0, None, b, 20.0) == pytest.approx(models.rmax_km(50.0, 20.0))
    assert models.fit_rmax(15.0, 100.0, b, 20.0) == pytest.approx(models.rmax_km(15.0, 20.0))
    assert models.wind_radius_km(50.0, rm, b, models.GALE_MS) == pytest.approx(250.0, rel=0.01)


@pytest.mark.parametrize("lat, stronger", [(20.0, "east"), (-20.0, "west")])
def test_forward_motion_strengthens_the_right_side_in_the_north(lat, stronger):
    # Storm moving north at 8 m/s; points 60 km east and west of the centre
    lon = np.array([60 / (111.32 * math.cos(math.radians(lat))), -60 / (111.32 * math.cos(math.radians(lat)))])
    w = models.cyclone_wind(lon, np.array([lat, lat]), 0.0, lat, 50.0, 40.0, 1.5, 0.0, 8.0)
    east, west = w
    assert (east > west) if stronger == "east" else (west > east)


def test_inland_decay_and_categories():
    v = [models.inland_decay(60.0, h) for h in (0, 6, 12, 48)]
    assert v[0] == pytest.approx(54.0) and v[0] > v[1] > v[2] > v[3] > 26.7 * 0.5144
    assert models.inland_decay(10.0, 12) == 10.0                    # already below the floor
    assert models.cyclone_category(260) == "Category 5"
    assert models.cyclone_category(120) == "Category 1"
    assert models.cyclone_category(80) == "Tropical storm"
    assert models.cyclone_category(40) == "Tropical depression"


# ── Tsunami physics ───────────────────────────────────────────────────────────

def test_tsunami_travel_time_matches_shallow_water_speed_and_wraps_round_land():
    elev = np.full((60, 120), -4000.0)
    dx = np.full(60, 10_000.0)
    t = models.tsunami_arrival(elev, dx, 10_000.0, (30, 10), max_hours=24)
    expected = 500_000 / math.sqrt(9.81 * 4000) / 3600                 # 50 cells east
    assert t[30, 60] == pytest.approx(expected, rel=1e-6)
    # A wall with a gap at the top: the wave behind it arrives later, land stays dry
    elev[5:, 40] = 100.0
    t2 = models.tsunami_arrival(elev, dx, 10_000.0, (30, 10), max_hours=24)
    assert np.isinf(t2[30, 40]) and t2[30, 60] > t[30, 60] * 1.2
    # Time limit
    t3 = models.tsunami_arrival(elev, dx, 10_000.0, (30, 10), max_hours=0.2)
    assert np.isinf(t3[30, 60]) and np.isfinite(t3[30, 11])


def test_tsunami_height_and_threats():
    near, mid, far = (models.tsunami_height_m(9.0, d) for d in (100, 1000, 8000))
    assert near > mid >= far
    assert near == pytest.approx(10 ** (9.0 - 2 - 5.55))
    assert far == pytest.approx(10 ** (9.0 - 9.0))                    # distant floor
    assert models.tsunami_height_m(9.0, 1) == models.tsunami_height_m(9.0, 50)   # clamp near source
    assert models.tsunami_threat(4)[0] == "major"
    assert models.tsunami_threat(1.5)[0] == "tsunami"
    assert models.tsunami_threat(0.5)[0] == "currents"
    assert models.tsunami_threat(0.1)[0] == "minor"


# ── GDACS tracks ──────────────────────────────────────────────────────────────

def item(when, lat, lon, wind, actual=True, radii=(60, 60, 0, 0), pressure="980"):
    return {"advisory_datetime": when, "latitude": str(lat), "longitude": str(lon), "wind_speed": str(wind),
            "pressure": pressure, "actual": "True" if actual else "False", "storm_status": ["Hurricane"],
            **{f"windrad_nm_34kt_{q}": str(r) for q, r in zip(("ne", "se", "sw", "nw"), radii)}}


TIMELINE = {"channel": {"item": [
    item("02 Sep 2019 06:00", 20.0, -70.0, 40.0),
    item("01 Sep 2019 18:00", 19.0, -69.0, 30.0, radii=(0, 0, 0, 0)),
    item("02 Sep 2019 18:00", 21.0, -71.0, 50.0, actual=False),
    item("02 Sep 2019 18:00", 21.2, -71.2, 52.0),                     # observed beats forecast
    item("03 Sep 2019 06:00", 22.0, -72.0, 45.0, actual=False),
    {"advisory_datetime": "garbage"},
]}}


def test_parse_timeline_orders_dedupes_and_converts():
    pts = tracks.parse_timeline(TIMELINE)
    assert [p["time"].hour for p in pts] == [18, 6, 18, 6]
    assert pts[0]["time"] == datetime(2019, 9, 1, 18, tzinfo=timezone.utc)
    assert pts[0]["r_gale_km"] is None and pts[1]["r_gale_km"] == pytest.approx(60 * 1.852, abs=0.1)
    assert pts[2]["wind_ms"] == 52.0 and not pts[2]["forecast"]
    assert pts[3]["forecast"]
    single = tracks.parse_timeline({"channel": {"item": item("02 Sep 2019 06:00", 20, -70, 40)}})
    assert len(single) == 1


def test_gdacs_track_follows_the_timeline_link():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        if "geteventdata" in str(request.url):
            eid = request.url.params["eventid"]
            impacts = [] if eid == "2" else [{"resource": {"timeline": "https://gdacs.example/timeline?id=9"}}]
            return httpx.Response(200, json={"properties": {"name": "Tropical Cyclone TEST-19", "impacts": impacts}})
        return httpx.Response(200, json=TIMELINE)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    tracks._cache.clear()
    tr = tracks.gdacs_track(1, client)
    assert tr["name"] == "Tropical Cyclone TEST-19" and len(tr["points"]) == 4
    assert seen[-1] == "https://gdacs.example/timeline?id=9"
    with pytest.raises(ValueError):
        tracks.gdacs_track(2, client)


def test_synthetic_track_passes_the_point():
    tr = tracks.synthetic_track(90.0, 22.0, 0.0, 20.0, 200.0, hours=48)
    pts = tr["points"]
    mid = min(pts, key=lambda p: abs(p["lat"] - 22.0))
    assert mid["lon"] == pytest.approx(90.0) and mid["lat"] == pytest.approx(22.0, abs=0.01)
    assert pts[-1]["lat"] > pts[0]["lat"]                              # heading north
    assert all(p["wind_ms"] == pytest.approx(200 / 3.6) for p in pts) and tr["synthetic"]
    k = pts.index(mid)
    assert (mid["time"] - pts[0]["time"]).total_seconds() / 3600 == pytest.approx(0.6 * 48, abs=3)


# ── Packaged runs (fake terrain, fake places) ─────────────────────────────────

@pytest.fixture
def coast(monkeypatch):
    """Sea west of 90 E (4 km deep), land east of it; places on and off the coast."""
    def elevation(grid, client=None):
        lon, lat = grid.centers()
        return np.where(lon < 90.0, -4000.0, 50.0).astype(np.float32)

    def sample(lon, lat, z, client=None):
        return np.where(np.asarray(lon) < 90.0, -4000.0, 50.0).astype(np.float32)

    towns = [{"name": "Shoreton", "country": "T", "pop": 200_000, "kind": "c", "lon": 90.05, "lat": 21.0},
             {"name": "Hilltown", "country": "T", "pop": 90_000, "kind": "c", "lon": 91.5, "lat": 21.0},
             {"name": "Far Bay", "country": "T", "pop": 50_000, "kind": "c", "lon": 90.05, "lat": 30.0}]
    monkeypatch.setattr(terrain, "elevation", elevation)
    monkeypatch.setattr(terrain, "sample", sample)
    monkeypatch.setattr(run, "_places_wrapped", lambda db, grid, min_pop: [t for t in towns if t["pop"] >= min_pop])
    run._results.clear()


def test_what_if_cyclone_makes_landfall_and_weakens(coast):
    tr = tracks.synthetic_track(90.0, 21.0, 90.0, 15.0, 220.0, hours=36)       # heading east onto the coast
    r = run.cyclone(None, tr, n=80)
    s = r["summary"]
    assert len(s["landfalls"]) == 1 and s["landfalls"][0]["lon"] < 90.0
    winds = [p["wind_kmh"] for p in r["track"]]
    assert winds[0] == 220 and winds[-1] < 150                      # inland decay
    by = {p["name"]: p for p in r["places"]}
    assert by["Shoreton"]["peak_kmh"] > by["Hilltown"]["peak_kmh"] >= 63
    assert "Far Bay" not in by                                        # 1,000 km away: no gales
    assert by["Shoreton"]["gale_h"] < by["Hilltown"]["gale_h"]
    peak = decode(r["field"], r["grid"])
    arrival = decode(r["arrival"], r["grid"])
    assert peak.max() > 200 and (arrival[arrival != run.NODATA] <= r["timeline"]["end"]).all()
    assert s["forecast_from_h"] is None and not any(p["forecast"] for p in r["track"])


def test_real_track_marks_the_forecast(coast):
    pts = tracks.parse_timeline(TIMELINE)
    for p in pts:                                    # move the storm onto the fake coast
        p["lon"] += 159.0
    r = run.cyclone(None, {"name": "TEST", "source": "GDACS advisories (test)", "points": pts}, n=60)
    assert r["summary"]["forecast_from_h"] == pytest.approx(24.0)
    assert r["track"][-1]["forecast"] and not r["track"][0]["forecast"]
    assert any("official forecast" in a for a in r["assumptions"])


def test_tsunami_reaches_the_coast_and_skips_inland_towns(coast):
    r = run.tsunami(None, 85.0, 21.0, 8.5, 20, hours=4, n=80)
    by = {p["name"]: p for p in r["places"]}
    assert "Hilltown" not in by                                       # 155 km inland
    shore = by["Shoreton"]
    expected = 5 * 111.32 * math.cos(math.radians(21)) * 1000 / math.sqrt(9.81 * 4000) / 3600
    assert shore["arrival_h"] == pytest.approx(expected, rel=0.25)
    assert shore["height_m"] == pytest.approx(models.tsunami_height_m(8.5, shore["dist_km"]), rel=0.01)
    assert r["summary"]["first_arrival"]["name"] == "Shoreton"
    arr = decode(r["field"], r["grid"])
    assert (arr[arr != run.NODATA] <= 4).all()

    with pytest.raises(ValueError):
        run.tsunami(None, 95.0, 21.0, 8.5, 20, hours=4, n=80)        # far inland


def test_endpoints_validate(monkeypatch):
    import main
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        main.simulate_cyclone(hazard_id=None, event_id=None, lat=None, lon=None, heading_deg=0, speed_kmh=10,
                              wind_kmh=150, hours=48, db=None)
    assert e.value.status_code == 422

    def boom(eid, client=None):
        raise httpx.ConnectError("down")
    from sim import tracks as tr_mod
    monkeypatch.setattr(tr_mod, "gdacs_track", boom)
    with pytest.raises(HTTPException) as e:
        main.simulate_cyclone(hazard_id=None, event_id=5, lat=None, lon=None, heading_deg=0, speed_kmh=10,
                              wind_kmh=150, hours=48, db=None)
    assert e.value.status_code == 502
