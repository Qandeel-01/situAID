"""
Multi-hazard feeds (USGS + GDACS) against real PostGIS, with the feeds served by an
httpx.MockTransport shaped like the real responses.
"""
import os
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

import httpx  # noqa: E402

import hazard_feeds  # noqa: E402

NOW = datetime.now(timezone.utc)


def iso(dt):  # GDACS style: UTC without offset
    return dt.strftime("%Y-%m-%dT%H:%M:%S")


def usgs_feature(eid, mag, lon, lat, minutes_ago, tsunami=0, alert=None, depth=10.0):
    t = int((NOW - timedelta(minutes=minutes_ago)).timestamp() * 1000)
    return {"type": "Feature", "id": eid,
            "geometry": {"type": "Point", "coordinates": [lon, lat, depth]},
            "properties": {"mag": mag, "place": f"10 km N of Town{eid}, Chile", "time": t,
                           "updated": t, "tsunami": tsunami, "alert": alert, "type": "earthquake",
                           "title": f"M {mag} - Town{eid}", "url": f"https://usgs/{eid}",
                           "magType": "mww", "felt": None, "sig": 500}}


def gdacs_feature(etype, eid, lon, lat, alert="Green", start=None, sev=0.0, unit="", text="",
                  name=None, current="true", modified=None):
    start = start or NOW - timedelta(hours=1)
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {
                "eventtype": etype, "eventid": eid, "episodeid": 1,
                "name": name or f"{etype} event {eid}", "description": "",
                "alertlevel": alert, "alertscore": 1, "country": "Testland", "iso3": "TST",
                "fromdate": iso(start), "todate": iso(NOW), "iscurrent": current,
                "datemodified": iso(modified or NOW),
                "severitydata": {"severity": sev, "severitytext": text, "severityunit": unit},
                "url": {"geometry": f"https://gdacs/geom/{etype}/{eid}",
                        "report": f"https://gdacs/report/{etype}/{eid}"},
                "affectedcountries": [{"countryname": "Testland"}]}}


TC_GEOMETRY = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "properties": {"Class": "Point_Centroid"},
     "geometry": {"type": "Point", "coordinates": [150, -15]}},
    {"type": "Feature", "properties": {"Class": "Poly_Green"},
     "geometry": {"type": "Polygon", "coordinates": [[[149, -16], [151, -16], [151, -14], [149, -14], [149, -16]]]}},
    {"type": "Feature", "properties": {"Class": "Poly_Red"},
     "geometry": {"type": "Polygon", "coordinates": [[[149.5, -15.5], [150.5, -15.5], [150.5, -14.5], [149.5, -14.5], [149.5, -15.5]]]}},
    {"type": "Feature", "properties": {"Class": "Line_Line_0"},
     "geometry": {"type": "LineString", "coordinates": [[148, -17], [152, -13]]}},
]}


def feeds(usgs, gdacs_by_type, geometries=None):
    calls = []

    def handler(request: httpx.Request):
        url = str(request.url)
        calls.append(url)
        if "earthquake.usgs.gov" in url:
            return httpx.Response(200, json={"type": "FeatureCollection", "features": usgs})
        if "geteventlist" in url:
            etype = url.split("eventlist=")[1].split("&")[0]
            return httpx.Response(200, json={"type": "FeatureCollection",
                                             "features": gdacs_by_type.get(etype, [])})
        if "/geom/" in url:
            key = url.rsplit("/geom/", 1)[1]
            return httpx.Response(200, json=(geometries or {}).get(key, {"features": []}))
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


# ── Pure parsing ──────────────────────────────────────────────────────────────

def test_parse_usgs_and_pager_mapping():
    rows = hazard_feeds.parse_usgs({"features": [
        usgs_feature("us1", 6.8, -71.0, -30.0, 30, tsunami=1, alert="yellow", depth=33.4),
        {"type": "Feature", "id": "qb1", "geometry": {"type": "Point", "coordinates": [0, 0, 0]},
         "properties": {"mag": 3.0, "type": "quarry blast", "time": 0}},
    ]})
    assert len(rows) == 1
    r = rows[0]
    assert r["hazard"] == "earthquake" and r["severity"] == 6.8 and r["severity_unit"] == "M"
    assert r["alert_level"] == "orange"             # PAGER yellow → orange
    assert r["props"]["tsunami"] is True and r["props"]["depth_km"] == 33.4
    assert "depth 33 km" in r["severity_text"] and r["country"] == "Chile"


def test_parse_gdacs_types_and_dates():
    rows = hazard_feeds.parse_gdacs({"features": [
        gdacs_feature("TC", 7, 150, -15, alert="Red", sev=180, unit="km/h", text="Cat 3"),
        gdacs_feature("XX", 8, 0, 0),
    ]})
    assert len(rows) == 1
    r = rows[0]
    assert (r["hazard"], r["source_id"], r["alert_level"]) == ("cyclone", "TC-7", "red")
    assert r["started_at"].tzinfo is not None
    assert r["props"]["geometry_url"].endswith("/geom/TC/7")

    flood = hazard_feeds.parse_gdacs({"features": [
        gdacs_feature("FL", 9, 0, 0, sev=0.0, text="Magnitude 0 ")]})[0]
    assert flood["severity"] is None and flood["severity_text"] is None


def test_footprint_union_ignores_lines_and_points():
    wkt = hazard_feeds.footprint_wkt(TC_GEOMETRY)
    assert wkt.startswith("POLYGON")
    assert hazard_feeds.footprint_wkt({"features": []}) is None


# ── Against PostGIS ───────────────────────────────────────────────────────────

db_only = pytest.mark.skipif(os.environ.get("SITUAID_TEST_DB") != "1",
                             reason="set SITUAID_TEST_DB=1 to run DB tests")


@pytest.fixture
def db(monkeypatch):
    from sqlalchemy import text
    from db import SessionLocal, engine, init_db
    init_db()
    with engine.begin() as c:
        c.execute(text("TRUNCATE events, alerts, fire_incidents, documents, hazard_events "
                       "RESTART IDENTITY CASCADE"))
    from alerts import dispatcher
    import alerts.telegram as tg
    sent = []
    monkeypatch.setattr(tg, "send_message", lambda m: sent.append(m) or None)
    monkeypatch.setattr(dispatcher, "_reverse_geocode", lambda lon, lat: "Testville")
    for v in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "LLM_PROVIDER"):
        monkeypatch.delenv(v, raising=False)
    with SessionLocal() as s:
        yield s, sent


def standard_feeds():
    usgs = [usgs_feature("us1", 6.8, -71.0, -30.0, 30, tsunami=1),
            usgs_feature("us2", 4.7, 120.0, 10.0, 90)]
    gdacs = {
        # Same quake as us1 (same place/time) with an Orange alert: merged into the USGS row
        "EQ": [gdacs_feature("EQ", 100, -71.0, -30.0, alert="Orange",
                             start=NOW - timedelta(minutes=30), sev=6.8, unit="M")],
        "TC": [gdacs_feature("TC", 7, 150, -15, alert="Red", sev=180, unit="km/h",
                             text="Category 3 (180 km/h)", name="Tropical Cyclone TESTA")],
        "FL": [gdacs_feature("FL", 8, 90, 23, alert="Green", start=NOW - timedelta(days=20))],
        "DR": [gdacs_feature("DR", 9, 3, 28, alert="Orange", start=NOW - timedelta(days=90),
                             modified=NOW - timedelta(days=3))],
        "VO": [], "WF": [],
    }
    return usgs, gdacs, {"TC/7": TC_GEOMETRY}


@db_only
def test_ingest_merge_footprints_and_idempotency(db):
    from sqlalchemy import text
    s, _ = db
    client, calls = feeds(*standard_feeds())
    out = hazard_feeds.ingest_hazards(client)
    assert out["new"] == 5            # 2 USGS + TC + FL + DR; the GDACS quake merged
    assert out["footprints"] == 1

    rows = {r.source_id: r for r in s.execute(text("SELECT * FROM hazard_events")).all()}
    assert set(rows) == {"us1", "us2", "TC-7", "FL-8", "DR-9"}
    assert rows["us1"].alert_level == "orange" and rows["us1"].props["gdacs_alert"] == "orange"
    assert s.execute(text("SELECT ST_GeometryType(footprint) FROM hazard_events "
                          "WHERE source_id = 'TC-7'")).scalar() == "ST_Polygon"

    # Second run: nothing new, nothing duplicated, footprint not refetched
    n_geom = sum("/geom/" in c for c in calls)
    out2 = hazard_feeds.ingest_hazards(client)
    assert out2["new"] == 0
    assert s.execute(text("SELECT COUNT(*) FROM hazard_events")).scalar() == 5
    assert sum("/geom/" in c for c in calls) == n_geom


@db_only
def test_hazards_query_order_filters_and_firms(db):
    from sqlalchemy import text
    import main
    s, _ = db
    hazard_feeds.ingest_hazards(feeds(*standard_feeds())[0])
    s.execute(text("""
        INSERT INTO fire_incidents (first_seen, last_seen, pixel_count, max_frp, centroid, hull)
        VALUES (NOW() - INTERVAL '5 hours', NOW() - INTERVAL '1 hour', 12, 250,
                ST_SetSRID(ST_MakePoint(-120.3, 50.7), 4326),
                ST_Buffer(ST_SetSRID(ST_MakePoint(-120.3, 50.7), 4326), 0.01))
    """))
    s.commit()

    feats = main.get_hazards(hazard=None, days=7, min_alert=None, bbox=None, current_only=True,
                             include_fires=True, footprints=False, db=s)["features"]
    levels = [f["properties"]["alert_level"] for f in feats]
    assert levels[0] == "red"                       # most severe first
    assert {f["properties"]["source"] for f in feats} == {"usgs", "gdacs", "firms"}
    # The 90-day drought is current and updated recently enough to be in a 7-day window
    assert any(f["properties"]["hazard"] == "drought" for f in feats)

    orange_up = main.get_hazards(hazard=None, days=7, min_alert="orange", bbox=None, current_only=True,
                                 include_fires=True, footprints=False, db=s)["features"]
    assert {f["properties"]["alert_level"] for f in orange_up} == {"orange", "red"}

    pacific = main.get_hazards(hazard="cyclone", days=7, min_alert=None, bbox="140,-25,160,-5",
                               current_only=True, include_fires=True, footprints=True, db=s)["features"]
    assert len(pacific) == 1 and pacific[0]["properties"]["footprint"]["type"] == "Polygon"

    st = main.get_stats(days=7, db=s)["hazards_7d"]
    assert st["earthquake"]["total"] == 2 and st["cyclone"]["red"] == 1
    assert st["wildfire"]["firms_active_24h"] == 1


@db_only
def test_hazard_alerts_once_with_tsunami_flag(db):
    from sqlalchemy import text
    from alerts.dispatcher import dispatch
    s, sent = db
    hazard_feeds.ingest_hazards(feeds(*standard_feeds())[0])
    dispatch()
    # Red cyclone + M6.8 quake (orange, tsunami). Not: green flood, M4.7 quake, or the
    # orange drought last updated 3 days ago.
    assert len(sent) == 2
    assert any("TESTA" in m and "RED" in m for m in sent)
    assert any("Tsunami flag set" in m for m in sent)
    dispatch()
    assert len(sent) == 2, "never alert the same event twice"
    a = s.execute(text("SELECT hazard_event_id, event_id FROM alerts")).all()
    assert len(a) == 2 and all(r.event_id is None for r in a)

    import main
    feed = main.get_alerts(limit=10, db=s)["alerts"]
    assert {x["hazard"] for x in feed} == {"cyclone", "earthquake"}


@db_only
def test_agent_search_hazards_tool(db):
    from agent.agent import _execute_tool
    hazard_feeds.ingest_hazards(feeds(*standard_feeds())[0])
    layers = []
    out = _execute_tool("search_hazards", {"hazards": ["cyclone", "earthquake"]}, layers)
    assert out["counts_by_type"] == {"cyclone": 1, "earthquake": 2}
    assert out["events"][0]["alert_level"] == "red"
    assert any(e.get("tsunami") for e in out["events"])
    assert layers and layers[0]["style"]["type"] == "hazard"
    assert any(f["properties"].get("footprint") for f in layers[0]["geojson"]["features"])
