"""Worldwide satellite fires: FIRMS area, batched ingest, retention, tiles, alert region."""
import os
from datetime import datetime, timedelta, timezone

import pytest

import ingest

NOW = datetime.now(timezone.utc)


# ── No database ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw, expected", [
    (None, "world"), ("", "world"), ("world", "world"), (" WORLD ", "world"),
    ("-125,52,-114,60", "-125,52,-114,60"), ("-125.5, 52, -114, 60.25", "-125.5,52,-114,60.25"),
])
def test_area(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("AOI_BBOX", raising=False)
    else:
        monkeypatch.setenv("AOI_BBOX", raw)
    assert ingest.area() == expected


def test_area_rejects_bad_bbox(monkeypatch):
    monkeypatch.setenv("AOI_BBOX", "1,2,3")
    with pytest.raises(ValueError):
        ingest.area()


def test_sources_default_and_override(monkeypatch):
    monkeypatch.delenv("FIRMS_SOURCES", raising=False)
    assert "VIIRS_NOAA21_NRT" in ingest.sources()
    monkeypatch.setenv("FIRMS_SOURCES", "MODIS_NRT, VIIRS_NOAA20_NRT")
    assert ingest.sources() == ["MODIS_NRT", "VIIRS_NOAA20_NRT"]


def test_parse_csv_viirs_and_modis():
    viirs = ("latitude,longitude,bright_ti4,scan,track,acq_date,acq_time,satellite,instrument,"
             "confidence,version,bright_ti5,frp,daynight\n"
             "7.1,20.5,330.1,0.4,0.4,2026-12-27,0105,N20,VIIRS,n,2.0NRT,290,14.5,N\n"
             "bad,row,,,,,,,,,,,,\n")
    rows = ingest.parse_csv(viirs, "VIIRS_NOAA20_NRT")
    assert len(rows) == 1
    r = rows[0]
    assert r["detected_at"] == datetime(2026, 12, 27, 1, 5, tzinfo=timezone.utc)
    assert r["frp"] == 14.5 and r["geom"] == "SRID=4326;POINT(20.5 7.1)"
    assert r["props"]["brightness"] == "330.1" and r["props"]["daynight"] == "N"


# ── Database ──────────────────────────────────────────────────────────────────

db_only = pytest.mark.skipif(os.environ.get("SITUAID_TEST_DB") != "1",
                             reason="set SITUAID_TEST_DB=1 to run DB tests")


@pytest.fixture
def db():
    from sqlalchemy import text
    from db import SessionLocal, engine, init_db
    init_db()
    with engine.begin() as c:
        c.execute(text("TRUNCATE events, alerts, fire_incidents, documents RESTART IDENTITY CASCADE"))
    with SessionLocal() as s:
        yield s


def _row(lon, lat, hours_ago, source="VIIRS_NOAA20_NRT", frp=20.0):
    return {"hazard": "fire", "geom": f"SRID=4326;POINT({lon} {lat})",
            "detected_at": NOW - timedelta(hours=hours_ago), "frp": frp, "confidence": "n",
            "source": source, "props": {}}


@db_only
def test_store_batches_and_skips_duplicates(db, monkeypatch):
    monkeypatch.setattr(ingest, "BATCH", 7)
    rows = [_row(10 + i * 0.01, 5, 2) for i in range(30)]
    assert len(ingest.store(db, rows)) == 30
    assert ingest.store(db, rows) == []          # same rows again: nothing new


@db_only
def test_ingest_world_skips_rows_already_stored(db, monkeypatch):
    calls = []

    def fake_fetch(client, key, source, where):
        calls.append(where)
        return [_row(30, 0, 40, source), _row(30.01, 0, 1, source)] if source == "MODIS_NRT" else []

    monkeypatch.setenv("FIRMS_MAP_KEY", "x")
    monkeypatch.delenv("AOI_BBOX", raising=False)
    monkeypatch.setattr(ingest, "_fetch_source", fake_fetch)
    assert len(ingest.ingest()) == 2
    assert set(calls) == {"world"}

    # Next cycle: the 40 h old row is older than newest − 12 h, so it is not sent again
    sent = []
    real_store = ingest.store
    monkeypatch.setattr(ingest, "store", lambda s, rows: sent.extend(rows) or real_store(s, rows))
    assert ingest.ingest() == []
    assert len(sent) == 1


@db_only
def test_purge_old_fires(db, monkeypatch):
    ingest.store(db, [_row(1, 1, 24 * 20), _row(2, 2, 24 * 3)])
    monkeypatch.setenv("FIRE_RETENTION_DAYS", "14")
    assert ingest.purge_old_fires() == 1
    monkeypatch.setenv("FIRE_RETENTION_DAYS", "0")      # 0 keeps everything
    assert ingest.purge_old_fires() == 0


@db_only
def test_fire_tiles_and_summary(db):
    import clustering
    import main
    from fastapi import HTTPException
    ingest.store(db, [_row(20.500, 7.100, 3), _row(20.002 + 0.5, 7.101, 3, frp=90), _row(-60, -10, 100)])
    clustering.assign_incidents()

    world = main.fire_tiles(0, 0, 0, hours=48, db=db).body
    assert world and b"fires" in world and b"incident_id" not in world   # grid cells, n + frp
    # Zoom 6 tile containing (20.5 E, 7.1 N): one point per detection with its attributes
    x = int((20.5 + 180) / 360 * 64)
    import math
    y = int((1 - math.asinh(math.tan(math.radians(7.1))) / math.pi) / 2 * 64)
    raw = main.fire_tiles(6, x, y, hours=48, db=db)
    assert b"incident_id" in raw.body and b"detected_at" in raw.body
    assert raw.media_type == "application/vnd.mapbox-vector-tile"
    assert main.fire_tiles(6, 0, 0, hours=48, db=db).body == b""        # empty ocean tile
    with pytest.raises(HTTPException):
        main.fire_tiles(3, 8, 0, hours=48, db=db)                         # x out of range

    s = main.fire_summary(hours=48, db=db)
    assert s["detections"] == 2 and s["fires"] == 1                      # 100 h old one excluded
    assert s["area"] in ("world", os.environ.get("AOI_BBOX", "world"))


@db_only
def test_alert_bbox_limits_fire_alerts(db, monkeypatch):
    import clustering
    from alerts import dispatcher
    ingest.store(db, [_row(-120, 55, 2, frp=500), _row(20, 7, 2, frp=900)])
    clustering.assign_incidents()

    monkeypatch.delenv("ALERT_BBOX", raising=False)
    assert len(dispatcher._qualifying_fires(db, 100, 24, 20)) == 2
    monkeypatch.setenv("ALERT_BBOX", "-125,52,-114,60")
    fires = dispatcher._qualifying_fires(db, 100, 24, 20)
    assert [round(f["lon"]) for f in fires] == [-120]
    monkeypatch.setenv("ALERT_BBOX", "nonsense")         # ignored, with a warning
    assert len(dispatcher._qualifying_fires(db, 100, 24, 20)) == 2


@db_only
def test_rag_embeds_only_strong_fires(db, monkeypatch):
    import rag
    ids = ingest.store(db, [_row(1, 1, 2, frp=20), _row(2, 2, 2, frp=150), _row(3, 3, 2, frp=400)])
    stored = []
    monkeypatch.setattr(rag, "store_document", lambda kind, body, ref_event_id=None: stored.append(ref_event_id))
    monkeypatch.setenv("RAG_FIRE_MIN_FRP", "100")
    monkeypatch.setenv("RAG_MAX_PER_CYCLE", "1")
    rag.embed_new_events(ids)
    assert stored == [ids[2]]                  # strongest first, capped at one
