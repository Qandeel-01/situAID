"""
Integration tests against a real PostGIS + pgvector database.

Run with a throwaway DB (tables are truncated):
    SITUAID_TEST_DB=1 DATABASE_URL=postgresql://situaid:situaid@localhost:55432/situaid pytest tests
"""
import math
import os
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("SITUAID_TEST_DB") != "1", reason="set SITUAID_TEST_DB=1 to run DB tests"
)

if os.environ.get("SITUAID_TEST_DB") == "1":
    from sqlalchemy import text

    import clustering
    from alerts import dispatcher
    from db import SessionLocal, engine, init_db

NOW = datetime.now(timezone.utc)


def km_east(lat, lon, km):
    return lat, lon + km / (111.32 * math.cos(math.radians(lat)))


def add_fire(db, lat, lon, frp, hours_ago=4.0, source="VIIRS_SNPP_NRT"):
    return db.execute(text("""
        INSERT INTO events (hazard, geom, detected_at, frp, confidence, source, props)
        VALUES ('fire', ST_SetSRID(ST_MakePoint(:lon, :lat), 4326), :t, :frp, 'n', :src, '{}')
        RETURNING id
    """), {"lat": lat, "lon": lon, "t": NOW - timedelta(hours=hours_ago),
           "frp": frp, "src": source}).scalar()


@pytest.fixture
def db(monkeypatch):
    init_db()
    init_db()  # must be idempotent
    with engine.begin() as c:
        c.execute(text("TRUNCATE events, alerts, fire_incidents, documents, hazard_events "
                       "RESTART IDENTITY CASCADE"))
    monkeypatch.setattr(dispatcher, "_reverse_geocode", lambda lon, lat: "Testville")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    sent = []
    import alerts.telegram as tg
    monkeypatch.setattr(tg, "send_message", lambda msg: sent.append(msg) or None)
    with SessionLocal() as s:
        yield s, sent


def incidents(s):
    return s.execute(text(
        "SELECT id, pixel_count, max_frp, merged_into, alerted_at FROM fire_incidents ORDER BY id"
    )).mappings().all()


def test_pixels_cluster_into_fires_and_alert_once(db):
    s, sent = db
    lat, lon = 50.0, 10.0
    for i in range(10):                       # fire A: chain of pixels 0.5 km apart
        add_fire(s, *km_east(lat, lon, 0.5 * i), frp=250 if i == 5 else 30)
    for i in range(3):                        # fire B: 20 km away, weak
        add_fire(s, *km_east(lat, lon, 20 + 0.4 * i), frp=20)
    add_fire(s, *km_east(lat, lon, 60), frp=10)   # lone pixel
    s.commit()

    clustering.assign_incidents()
    inc = sorted(incidents(s), key=lambda r: -r["pixel_count"])
    assert [r["pixel_count"] for r in inc] == [10, 3, 1]
    assert {r[0] for r in s.execute(text("SELECT ST_GeometryType(hull) FROM fire_incidents"))} == {"ST_Polygon"}
    assert inc[0]["max_frp"] == 250

    # Detected 4 h ago: the old 2 h detected_at window would have dropped this.
    dispatcher.dispatch()
    assert len(sent) == 1 and "250 MW" in sent[0] and "10 satellite detections" in sent[0]
    dispatcher.dispatch()
    assert len(sent) == 1, "same fire must not alert twice"
    s.expire_all()
    a = s.execute(text("SELECT event_id, incident_id FROM alerts")).mappings().all()
    assert len(a) == 1 and a[0]["incident_id"] == inc[0]["id"]

    # Re-running with no new pixels changes nothing
    assert clustering.assign_incidents() == []


def test_growing_fires_merge_without_realerting(db):
    s, sent = db
    lat, lon = 50.0, 10.0
    add_fire(s, *km_east(lat, lon, 0), frp=300)
    add_fire(s, *km_east(lat, lon, 5), frp=200)
    s.commit()
    clustering.assign_incidents()
    dispatcher.dispatch()
    assert len(sent) == 2

    # Next cycle: pixels fill the gap, joining the two fires
    for km in (1.2, 2.4, 3.6):
        add_fire(s, *km_east(lat, lon, km), frp=50, hours_ago=1)
    s.commit()
    clustering.assign_incidents()
    s.expire_all()
    inc = incidents(s)  # ordered by id; the lower id is kept on merge
    keeper, merged = inc[0], inc[1]
    assert merged["merged_into"] == keeper["id"]
    assert keeper["pixel_count"] == 5 and keeper["alerted_at"] is not None
    assert s.execute(text(
        "SELECT COUNT(DISTINCT incident_id) FROM events WHERE hazard='fire'"
    )).scalar() == 1
    dispatcher.dispatch()
    assert len(sent) == 2


def test_distance_is_metric_at_high_latitude(db):
    s, _ = db
    lat, lon = 60.0, 10.0
    # 1.2 km apart east-west at 60°N: one fire (eps 1.5 km). In raw degrees this
    # gap would look like 2.4 km and split the fire.
    add_fire(s, *km_east(lat, lon, 0), frp=10)
    add_fire(s, *km_east(lat, lon, 1.2), frp=10)
    # 2 km further: a separate fire
    add_fire(s, *km_east(lat, lon, 3.2), frp=10)
    s.commit()
    clustering.assign_incidents()
    assert sorted(r["pixel_count"] for r in incidents(s)) == [1, 2]


def test_stale_fires_do_not_alert(db):
    s, sent = db
    add_fire(s, 50.0, 10.0, frp=500, hours_ago=40)   # in clustering window, too old to alert
    s.commit()
    clustering.assign_incidents()
    dispatcher.dispatch()
    assert sent == []


def test_flood_alerts_by_ingest_time(db):
    s, sent = db
    # A flood detected via chat for a date a month ago, stored just now
    s.execute(text("""
        INSERT INTO events (hazard, geom, detected_at, source, props)
        VALUES ('flood', ST_Buffer(ST_SetSRID(ST_MakePoint(72, 34), 4326), 0.05),
                :t, 'sentinel1_gee', '{"area_km2": 42.5}')
    """), {"t": NOW - timedelta(days=30)})
    s.commit()
    dispatcher.dispatch()
    assert len(sent) == 1 and "42.5 km²" in sent[0]
    dispatcher.dispatch()
    assert len(sent) == 1


def test_failed_telegram_send_is_retried(db, monkeypatch):
    s, _ = db
    add_fire(s, 50.0, 10.0, frp=400)
    s.commit()
    clustering.assign_incidents()

    import alerts.telegram as tg
    monkeypatch.setattr(tg, "send_message", lambda msg: False)
    dispatcher.dispatch()
    assert s.execute(text("SELECT COUNT(*) FROM alerts")).scalar() == 0

    ok = []
    monkeypatch.setattr(tg, "send_message", lambda msg: ok.append(msg) or True)
    dispatcher.dispatch()
    assert len(ok) == 1
    assert s.execute(text("SELECT COUNT(*) FROM alerts")).scalar() == 1


def test_upgrade_from_old_schema_backfills_ingested_at(db):
    s, _ = db
    s.close()
    with engine.begin() as c:
        c.execute(text("ALTER TABLE events DROP COLUMN ingested_at, DROP COLUMN incident_id"))
        c.execute(text("ALTER TABLE alerts DROP COLUMN incident_id"))
        c.execute(text("""
            INSERT INTO events (hazard, geom, detected_at, source, props)
            VALUES ('fire', ST_SetSRID(ST_MakePoint(1, 1), 4326),
                    NOW() - INTERVAL '10 days', 'MODIS_NRT', '{}')
        """))
    init_db()
    with engine.connect() as c:
        row = c.execute(text("SELECT ingested_at = detected_at FROM events")).scalar()
        assert row is True
        c.execute(text("SELECT incident_id FROM events"))
        c.execute(text("SELECT incident_id FROM alerts"))


def test_stats_endpoint(db):
    s, _ = db
    import main
    lat, lon = 50.0, 10.0
    for i in range(4):                                   # one fire, 4 pixels, 3 h ago
        add_fire(s, *km_east(lat, lon, 0.5 * i), frp=40 + 30 * i, hours_ago=3)
    add_fire(s, 10.0, 20.0, frp=15, hours_ago=3)         # a second, separate fire
    add_fire(s, 30.0, 40.0, frp=500, hours_ago=24 * 10)  # outside the 7-day window
    s.commit()
    clustering.assign_incidents()

    r = main.get_stats(days=7, db=s)
    k = r["kpis"]
    assert k["detections_24h"] == 5
    assert k["active_fires_24h"] == 2 and k["new_fires_24h"] == 2
    assert r["strongest_fire"]["max_frp"] == 130 and r["strongest_fire"]["detections"] == 4
    assert len(r["daily"]) == 7
    assert r["daily"][-1]["date"] == NOW.date().isoformat()   # NOW is UTC; the last day is today
    assert sum(d["detections"] for d in r["daily"]) == 5   # the 10-day-old pixel is excluded
    assert sum(d["new_fires"] for d in r["daily"]) == 2


def test_stats_endpoint_empty_db(db):
    s, _ = db
    import main
    r = main.get_stats(days=3, db=s)
    assert r["strongest_fire"] is None
    assert [d["detections"] for d in r["daily"]] == [0, 0, 0]
