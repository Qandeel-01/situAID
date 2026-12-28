"""Impact of a disaster: zones, people (WorldPop rasters), facilities (Overpass), cache, ranking."""
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

import impact

NOW = datetime.now(timezone.utc)


@pytest.fixture
def pop_dir(tmp_path, monkeypatch):
    """A fake country 'TST' covering 0-10 E, 0-10 N: one person per 0.1° cell, no data west of 1 E."""
    import rasterio
    from rasterio.transform import from_origin
    data = np.ones((100, 100), dtype="float32")
    data[:, :10] = -99999
    with rasterio.open(tmp_path / "TST.tif", "w", driver="GTiff", width=100, height=100, count=1,
                       dtype="float32", crs="EPSG:4326", nodata=-99999,
                       transform=from_origin(0, 10, 0.1, 0.1)) as ds:
        ds.write(data, 1)
    monkeypatch.setenv("POP_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(impact, "_missing", set())
    return tmp_path


# ── No database ───────────────────────────────────────────────────────────────

def test_people_in_sums_cells_and_skips_nodata(pop_dir):
    total, by_iso, missing = impact.people_in(box(2, 2, 4, 4), ["TST"])
    assert total == 400 and by_iso == {"TST": 400} and missing == []
    assert impact.people_in(box(0, 0, 1, 1), ["TST"])[0] == 0        # all nodata
    assert impact.people_in(box(50, 50, 51, 51), ["TST"])[0] == 0    # off the raster


def test_missing_raster_is_remembered(pop_dir, monkeypatch):
    calls = []

    class Resp:
        status_code = 404
        def __enter__(self): return self
        def __exit__(self, *a): return False

    monkeypatch.setattr(impact.httpx, "stream", lambda *a, **k: calls.append(a[1]) or Resp())
    assert impact.raster_path("XXX") is None
    assert impact.raster_path("XXX") is None
    assert len(calls) == 1 and "XXX/xxx_ppp_2020" in calls[0]
    total, _, missing = impact.people_in(box(2, 2, 4, 4), ["TST", "XXX"])
    assert total == 400 and missing == ["XXX"]
    impact.raster_path("SDS")                               # Natural Earth code, ISO is SSD
    assert "SSD/ssd_ppp_2020" in calls[-1]


def test_poly_filters_one_per_part_and_simplified():
    circle = Point(10, 20).buffer(1, quad_segs=200)                 # 800 vertices
    fs = impact._poly_filters(MultiPolygon([circle, box(0, 0, 1, 1)]), max_vertices=100)
    assert len(fs) == 2
    assert fs[1].startswith('(poly:"') and len(fs[1][7:-2].split()) == 8      # 4 lat/lon pairs
    assert 6 <= len(fs[0][7:-2].split()) <= 2 * 100                            # <= 100 vertices


def overpass_client(elements=None, status=200, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={"elements": elements})
    return httpx.Client(transport=httpx.MockTransport(handler))


ELEMENTS = [
    {"type": "node", "lat": 2.5, "lon": 2.5, "tags": {"amenity": "hospital", "name": "Central Hospital"}},
    {"type": "way", "center": {"lat": 3, "lon": 3}, "tags": {"amenity": "hospital", "name": "Zeta Hospital",
                                                             "name:en": "Alpha General"}},
    {"type": "node", "lat": 2.6, "lon": 2.6, "tags": {"amenity": "clinic", "name": "Small Clinic"}},
    {"type": "node", "lat": 9, "lon": 9, "tags": {"amenity": "hospital", "name": "Outside"}},
    {"type": "way", "center": {"lat": 3.5, "lon": 3.5},
     "tags": {"power": "plant", "name": "River Dam", "plant:source": "hydro",
              "plant:output:electricity": "120 MW"}},
    {"type": "node", "lat": 2.2, "lon": 3.8, "tags": {"aeroway": "aerodrome", "iata": "TST", "name": "Test Intl"}},
    {"type": "count", "tags": {"total": "17"}},
    {"type": "count", "tags": {"total": "4"}},
    {"type": "count", "tags": {"total": "1"}},
]


def test_facilities_counts_names_and_zone_filter():
    seen = []
    out = impact.facilities(box(2, 2, 4, 4), 50_000, overpass_client(ELEMENTS, seen=seen))
    counts = {c["key"]: c["count"] for c in out["counts"]}
    assert counts == {"health": 3, "education": 17, "emergency": 4, "power": 1, "water": 1, "airports": 1}
    assert [h["name"] for h in out["named"]["hospitals"]] == ["Alpha General", "Central Hospital"]
    assert out["named"]["power_plants"][0] == {"name": "River Dam", "lon": 3.5, "lat": 3.5,
                                               "source": "hydro", "output": "120 MW"}
    assert out["named"]["airports"][0]["iata"] == "TST"
    assert len(seen) == 1                                    # one request for everything
    q = seen[0].content.decode()
    assert "out+count" in q or "out%20count" in q or "out count" in q


def test_facilities_skips_huge_areas_and_reports_failures(monkeypatch):
    monkeypatch.setenv("IMPACT_FACILITY_MAX_KM2", "1000")
    out = impact.facilities(box(2, 2, 4, 4), 5000, overpass_client(ELEMENTS))
    assert out["skipped"] and "too large" in out["note"]

    monkeypatch.setenv("IMPACT_FACILITY_MAX_KM2", "150000")
    monkeypatch.setenv("OVERPASS_URLS", "https://a.example/api,https://b.example/api")
    monkeypatch.setattr(impact.time, "sleep", lambda s: None)
    seen = []
    out = impact.facilities(box(2, 2, 4, 4), 5000, overpass_client(status=429, seen=seen))
    assert out["error"] and len(seen) == 4                   # both mirrors, two rounds
    assert {r.url.host for r in seen} == {"a.example", "b.example"}


# ── Database ──────────────────────────────────────────────────────────────────

db_only = pytest.mark.skipif(os.environ.get("SITUAID_TEST_DB") != "1",
                             reason="set SITUAID_TEST_DB=1 to run DB tests")


@pytest.fixture
def db(pop_dir):
    from sqlalchemy import text
    import countries
    from db import SessionLocal, engine, init_db
    init_db()
    with engine.begin() as c:
        c.execute(text("TRUNCATE events, alerts, fire_incidents, documents, hazard_events, impacts, "
                       "countries RESTART IDENTITY CASCADE"))
    with SessionLocal() as s:
        countries.load_geojson(s, {"features": [{
            "properties": {"ADM0_A3": "TST", "NAME": "Testland", "FORMAL_EN": "Republic of Testland"},
            "geometry": json.loads(json.dumps(box(0, 0, 10, 10).__geo_interface__))}]})
        yield s


def add_event(db, hazard, lon, lat, footprint=None, severity=None, props=None, alert="orange",
              days_ago=1, current=True):
    from sqlalchemy import text
    return db.execute(text("""
        INSERT INTO hazard_events (source, source_id, hazard, title, alert_level, severity, started_at,
                                   is_current, centroid, footprint, props)
        VALUES ('gdacs', :sid, :hazard, :title, :alert, :sev, :start, :cur,
                ST_SetSRID(ST_MakePoint(:lon, :lat), 4326),
                ST_SetSRID(ST_GeomFromGeoJSON(:fp), 4326), CAST(:props AS jsonb))
        RETURNING id
    """), {"sid": f"{hazard}-{lon}-{lat}", "hazard": hazard, "title": f"Test {hazard}", "alert": alert,
           "sev": severity, "start": NOW - timedelta(days=days_ago), "cur": current, "lon": lon, "lat": lat,
           "fp": json.dumps(footprint.__geo_interface__) if footprint is not None else None,
           "props": json.dumps(props or {})}).scalar()


@db_only
def test_flood_footprint_people_and_cache(db, monkeypatch):
    hid = add_event(db, "flood", 3, 3, footprint=box(2, 2, 4, 4))
    db.commit()
    r = impact.impact(db, "hazard", hid)
    assert r["people"]["total"] == 400
    assert r["people"]["by_country"] == [{"code": "TST", "name": "Testland", "people": 400}]
    assert r["zone"]["label"] == "GDACS alert area" and 48_000 < r["zone"]["area_km2"] < 50_000
    assert r["facilities"] is None and r["people"]["note"] is None

    # Second call is served from the cache; asking for facilities adds them without recounting people
    monkeypatch.setattr(impact, "people_in", lambda *a: pytest.fail("people recounted"))
    assert impact.impact(db, "hazard", hid)["people"]["total"] == 400
    r2 = impact.impact(db, "hazard", hid, with_facilities=True, client=overpass_client(ELEMENTS))
    assert r2["facilities"]["counts"][0]["count"] == 3
    r3 = impact.impact(db, "hazard", hid, with_facilities=True,
                       client=overpass_client(status=500))      # fresh facilities: no lookup
    assert r3["facilities"]["counts"][0]["count"] == 3


@db_only
def test_changed_zone_is_recomputed(db):
    from sqlalchemy import text
    hid = add_event(db, "flood", 3, 3, footprint=box(2, 2, 4, 4))
    db.commit()
    assert impact.impact(db, "hazard", hid)["people"]["total"] == 400
    db.execute(text("UPDATE hazard_events SET footprint = ST_MakeEnvelope(2, 2, 3, 3, 4326) WHERE id = :i"),
               {"i": hid})
    db.commit()
    assert impact.impact(db, "hazard", hid)["people"]["total"] == 100


@db_only
def test_earthquake_bands_and_radius_fallback(db):
    from sim.models import shaking_radius_km
    eq = add_event(db, "earthquake", 5, 5, severity=7.0, props={"depth_km": 10})
    volcano = add_event(db, "volcano", 5, 5)
    db.commit()
    r = impact.impact(db, "hazard", eq)
    bands = r["people"]["bands"]
    assert [b["label"] for b in bands] == ["VIII+", "VII", "VI"]
    assert bands[2]["radius_km"] == round(shaking_radius_km(7.0, 10, 6), 1)
    assert bands[0]["radius_km"] < bands[1]["radius_km"] < bands[2]["radius_km"]
    assert sum(b["people"] for b in bands) == r["people"]["total"] > 0
    assert "intensity VI+" in r["zone"]["label"]

    v = impact.impact(db, "hazard", volcano)
    assert v["zone"]["label"] == "Within 30 km (no footprint published)"
    assert 2_700 < v["zone"]["area_km2"] < 2_900                  # pi * 30²


@db_only
def test_fire_zone_and_api(db):
    import clustering
    import ingest
    import main
    from fastapi import HTTPException
    ingest.store(db, [{"hazard": "fire", "geom": "SRID=4326;POINT(5 5)", "detected_at": NOW - timedelta(hours=2),
                       "frp": 80.0, "confidence": "n", "source": "VIIRS_NOAA20_NRT", "props": {}}])
    clustering.assign_incidents()
    from sqlalchemy import text
    fid = db.execute(text("SELECT id FROM fire_incidents")).scalar()
    r = main.get_impact("fire", fid, facilities=False, db=db)
    assert r["zone"]["label"] == "Fire area plus 5 km" and 75 < r["zone"]["area_km2"] < 100   # outline (pixel) + 5 km
    with pytest.raises(HTTPException) as e:
        main.get_impact("comet", 1, facilities=False, db=db)
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        main.get_impact("hazard", 999, facilities=False, db=db)
    assert e.value.status_code == 404


@db_only
def test_refresh_ranking_and_hazard_rows(db, monkeypatch):
    import hazards
    small = add_event(db, "flood", 3, 3, footprint=box(2, 2, 3, 3), alert="green")
    broad = add_event(db, "drought", 5, 5, footprint=box(0, 0, 10, 10), alert="red")
    old = add_event(db, "flood", 6, 6, footprint=box(6, 6, 7, 7), current=False)
    db.commit()
    assert impact.refresh_current(db) == 2                      # the ended event is skipped
    assert impact.refresh_current(db) == 0                      # nothing new

    rk = impact.ranking(db, days=7, limit=10)
    assert [r["id"] for r in rk] == [small, broad]              # broad area last despite more people
    assert rk[1]["broad_area"] and rk[1]["people_total"] == 9000 and not rk[0]["broad_area"]
    assert "upper bound" in impact.impact(db, "hazard", broad)["people"]["note"]

    rows = {r["id"]: r for r in hazards.query_hazards(db, hazards=["flood", "drought"], days=30, current_only=False)}
    assert rows[small]["people_affected"] == 100 and rows[old]["people_affected"] is None
    assert rows[broad]["people_upper_bound"] and not rows[small]["people_upper_bound"]


@db_only
def test_disaster_impact_tool(db, monkeypatch):
    from agent import tools
    hid = add_event(db, "flood", 3, 3, footprint=box(2, 2, 4, 4))
    db.commit()
    real = impact.facilities
    monkeypatch.setattr(impact, "facilities", lambda g, a, c=None: real(g, a, overpass_client(ELEMENTS)))
    out = tools.disaster_impact(str(hid))
    assert out["people_in_zone"] == 400 and out["by_country"] == [("Testland", 400)]
    assert out["facilities"]["Hospitals & clinics"] == 3 and "Central Hospital" in out["hospitals"]
    assert out["airports"] == ["Test Intl (TST)"]
    assert out["_geojson"]["features"][0]["properties"]["people"] == 400
    assert "error" in tools.disaster_impact("firms-abc")
    assert "error" in tools.disaster_impact("12345")
