"""History backfill and queries against PostGIS, with USGS/GDACS served by a MockTransport."""
import os
from datetime import date, datetime, timedelta, timezone

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql://unused/unused")

import httpx  # noqa: E402

pytestmark = pytest.mark.skipif(os.environ.get("SITUAID_TEST_DB") != "1",
                                reason="set SITUAID_TEST_DB=1 to run DB tests")


def usgs_eq(eid, mag, when, lon=30.0, lat=40.0, place="10 km N of X, Turkey"):
    t = int(when.timestamp() * 1000)
    return {"type": "Feature", "id": eid, "geometry": {"type": "Point", "coordinates": [lon, lat, 10]},
            "properties": {"mag": mag, "place": place, "time": t, "updated": t, "type": "earthquake",
                           "title": f"M {mag} - {place}", "alert": None, "tsunami": 0, "magType": "mww"}}


def gdacs_ev(etype, eid, when, alert="Green", country="Pakistan", lon=70.0, lat=30.0):
    s = when.strftime("%Y-%m-%dT%H:%M:%S")
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"eventtype": etype, "eventid": eid, "episodeid": 1, "name": f"{etype} {eid}",
                           "alertlevel": alert, "country": country, "fromdate": s, "todate": s,
                           "iscurrent": "false", "datemodified": s,
                           "severitydata": {"severity": 1.0, "severitytext": "x", "severityunit": ""},
                           "url": {"report": "r", "geometry": "g"}, "affectedcountries": []}}


class Archive:
    """Fake USGS FDSN + GDACS window API over an in-memory event list."""

    def __init__(self, quakes, gdacs, gdacs_cap=100):
        self.quakes, self.gdacs, self.cap = quakes, gdacs, gdacs_cap
        self.calls = []

    def handler(self, request: httpx.Request):
        q = request.url.params
        self.calls.append(str(request.url))
        if "fdsnws" in str(request.url):
            s, e = q["starttime"], q["endtime"]
            mag = float(q["minmagnitude"])
            feats = [f for f in self.quakes
                     if s <= datetime.fromtimestamp(f["properties"]["time"] / 1000, timezone.utc).date().isoformat() < e
                     and f["properties"]["mag"] >= mag]
            return httpx.Response(200, json={"type": "FeatureCollection", "features": feats})
        etype = q["eventlist"]
        levels = q["alertlevel"].lower().split(";")
        s, e = q["fromDate"], q["toDate"]     # inclusive window
        feats = [f for f in self.gdacs if f["properties"]["eventtype"] == etype
                 and f["properties"]["alertlevel"].lower() in levels
                 and s <= f["properties"]["fromdate"][:10] <= e]
        return httpx.Response(200, json={"type": "FeatureCollection", "features": feats[: self.cap]})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


@pytest.fixture
def db(monkeypatch):
    from sqlalchemy import text
    from db import SessionLocal, engine, init_db
    import history
    init_db()
    with engine.begin() as c:
        c.execute(text("TRUNCATE events, alerts, fire_incidents, documents, hazard_events, "
                       "backfill_progress, countries RESTART IDENTITY CASCADE"))
    monkeypatch.setenv("HISTORY_START_YEAR", "2023")
    monkeypatch.setattr(history, "REQUEST_DELAY_S", 0)
    monkeypatch.setenv("COUNTRIES_URL", "")          # never download boundaries in tests
    with SessionLocal() as s:
        yield s


TODAY = date(2025, 3, 15)


def dt(y, m, d):
    return datetime(y, m, d, 12, tzinfo=timezone.utc)


def test_backfill_splits_full_pages_and_resumes(db):
    import history
    from sqlalchemy import text
    quakes = [usgs_eq(f"us{y}{i}", 5.0 + (i % 3), dt(y, 1 + i % 12, 10)) for y in (2023, 2024) for i in range(30)]
    quakes.append(usgs_eq("small", 4.6, dt(2024, 5, 5)))         # below the archive threshold
    # 130 floods in June 2024 > GDACS page cap of 100: the month must be split
    floods = [gdacs_ev("FL", 1000 + i, dt(2024, 6, 1) + timedelta(hours=5 * i)) for i in range(130)]
    cyclone = [gdacs_ev("TC", 5, dt(2023, 9, 1), alert="Red", country="Bangladesh")]
    arch = Archive(quakes, floods + cyclone)

    st = history.backfill(arch.client(), today=TODAY)
    assert st["windows_done"] == st["windows_total"] and st["percent"] == 100.0
    n = lambda h: db.execute(text("SELECT COUNT(*) FROM hazard_events WHERE hazard = :h"), {"h": h}).scalar()
    assert n("earthquake") == 60 and n("flood") == 130 and n("cyclone") == 1

    # Resume: only the current year (USGS) and current month (GDACS) are fetched again
    before = len(arch.calls)
    history.backfill(arch.client(), today=TODAY)
    again = arch.calls[before:]
    assert sum("fdsnws" in c for c in again) == 1
    assert all("2025-03-01" in c for c in again if "gdacs" in c)


def test_backfill_fetches_only_orange_red_gdacs_earthquakes(db):
    import history
    from sqlalchemy import text
    ev = [gdacs_ev("EQ", 1, dt(2024, 2, 1), alert="Green"), gdacs_ev("EQ", 2, dt(2024, 2, 2), alert="Orange")]
    ev[0]["properties"]["severitydata"] = ev[1]["properties"]["severitydata"] = \
        {"severity": 6.5, "severitytext": "Magnitude 6.5M", "severityunit": "M"}
    arch = Archive([], ev)
    history.backfill(arch.client(), today=TODAY)
    assert all("alertlevel=orange;red" in c for c in arch.calls
               if "eventlist=EQ" in c or "eventlist=WF" in c)
    assert db.execute(text("SELECT COUNT(*) FROM hazard_events WHERE hazard='earthquake'")).scalar() == 1


def test_summary_counts_filters_and_magnitude(db):
    import history
    quakes = [usgs_eq("a", 5.2, dt(2023, 3, 1)), usgs_eq("b", 6.4, dt(2024, 7, 1)),
              usgs_eq("c", 7.1, dt(2024, 8, 1), place="Coast of Japan")]
    ev = [gdacs_ev("FL", 1, dt(2023, 7, 1)), gdacs_ev("FL", 2, dt(2024, 7, 1), alert="Orange"),
          gdacs_ev("FL", 3, dt(2024, 8, 1), country="India")]
    history.backfill(Archive(quakes, ev).client(), today=TODAY)

    rows = history.summary(db, "year")
    by = {(r["period"][:4], r["hazard"]): r for r in rows}
    assert by[("2023", "earthquake")]["count"] == 1 and by[("2024", "earthquake")]["count"] == 2
    assert by[("2024", "flood")]["count"] == 2 and by[("2024", "flood")]["orange"] == 1

    # Green GDACS wildfires (from the live feed) are not counted
    from hazard_feeds import _upsert, parse_gdacs
    _upsert(db, parse_gdacs({"features": [gdacs_ev("WF", 7, dt(2024, 7, 1)),
                                          gdacs_ev("WF", 8, dt(2024, 7, 2), alert="Orange")]}))
    db.commit()
    assert sum(r["count"] for r in history.summary(db, "year", hazards=["wildfire"])) == 1

    pak = history.summary(db, "year", country="Pakistan", hazards=["flood"])
    assert sum(r["count"] for r in pak) == 2
    m6 = history.summary(db, "year", hazards=["earthquake"], min_magnitude=6)
    assert sum(r["count"] for r in m6) == 2
    top = history.events(db, "severity", 5, hazards=["earthquake"])
    assert top[0]["severity"] == 7.1


def test_anomalies_flag_unusual_activity(db):
    import history
    now = datetime(2025, 3, 15, tzinfo=timezone.utc)
    # Same 30-day window: 1 flood in each of 2023 and 2024, 6 this year → "high"
    ev = [gdacs_ev("FL", 10, dt(2023, 3, 1)), gdacs_ev("FL", 11, dt(2024, 3, 1))]
    ev += [gdacs_ev("FL", 20 + i, dt(2025, 2, 20) + timedelta(days=i)) for i in range(6)]
    history.backfill(Archive([], ev).client(), today=TODAY)
    res = {r["hazard"]: r for r in history.anomalies(db, 30, today=now)}
    f = res["flood"]
    assert (f["current"], f["average"], f["years_compared"], f["status"]) == (6, 1.0, 2, "high")
    assert f["by_year"] == {"2025": 6, "2024": 1, "2023": 1}
    assert res["cyclone"]["status"] == "normal"


def test_anomalies_skip_years_before_a_type_was_recorded(db):
    import history
    now = datetime(2025, 3, 15, tzinfo=timezone.utc)
    # Volcanoes recorded from 2024 only (nothing in 2023): 2023 must not pull the average down
    ev = [gdacs_ev("VO", 100 + i, dt(2024, 1 + i, 5)) for i in range(8)]
    ev += [gdacs_ev("VO", 200, dt(2024, 3, 1)), gdacs_ev("VO", 201, dt(2025, 3, 1))]
    ev += [gdacs_ev("FL", 300, dt(2023, 6, 1))]       # gives the archive a 2023
    history.backfill(Archive([], ev).client(), today=TODAY)
    v = {r["hazard"]: r for r in history.anomalies(db, 30, today=now)}["volcano"]
    assert v["recorded_since"] == 2024 and v["years_compared"] == 1
    assert v["by_year"] == {"2025": 1, "2024": 2}


def test_most_severe_ranks_within_each_type(db):
    import history
    quakes = [usgs_eq("big", 8.8, dt(2024, 7, 1)), usgs_eq("small", 6.0, dt(2024, 7, 2))]
    for q in quakes:
        q["properties"]["alert"] = "red"
    drought = gdacs_ev("DR", 1, dt(2024, 5, 1), alert="Red")
    drought["properties"]["severitydata"] = {"severity": 150000, "severitytext": "km2", "severityunit": "km2"}
    history.backfill(Archive(quakes, [drought]).client(), today=TODAY)
    top = history.events(db, "severity", 3)
    # Worst of each type first (quake before drought by type order), then the next quake
    assert [(e["hazard"], e["severity"]) for e in top] == [
        ("earthquake", 8.8), ("drought", 150000), ("earthquake", 6.0)]


def test_agent_history_tools(db):
    import history
    from agent.agent import _execute_tool
    ev = [gdacs_ev("TC", 1, dt(2023, 5, 1), alert="Red", country="Bangladesh"),
          gdacs_ev("TC", 2, dt(2024, 10, 1), alert="Orange", country="Bangladesh, India")]
    history.backfill(Archive([], ev).client(), today=TODAY)
    out = _execute_tool("history_search", {"hazards": ["cyclone"], "country": "Bangladesh",
                                           "start_date": "2015-01-01"}, [])
    assert out["totals_by_type"]["cyclone"] == {"count": 2, "orange": 1, "red": 1}
    assert out["counts_by_period"] == {"2023": {"cyclone": 1}, "2024": {"cyclone": 1}}
    assert out["most_severe"][0]["alert_level"] == "red"
    cmp = _execute_tool("compare_to_normal", {"days": 30, "hazards": ["cyclone"]}, [])
    assert cmp["by_type"][0]["hazard"] == "cyclone"


def test_country_filter_uses_boundaries_and_whole_names(db):
    import countries
    import history
    # A square "Turkey" (36-42N, 26-45E) and "Niger"; real files come from Natural Earth
    box = lambda w, s_, e, n: {"type": "Polygon", "coordinates": [[[w, s_], [e, s_], [e, n], [w, n], [w, s_]]]}
    countries.load_geojson(db, {"features": [
        {"properties": {"ADM0_A3": "TUR", "NAME": "Turkey", "FORMAL_EN": "Republic of Turkey"},
         "geometry": box(26, 36, 45, 42)},
        {"properties": {"ADM0_A3": "NER", "NAME": "Niger"}, "geometry": box(0, 12, 15, 23)},
    ]})
    quakes = [
        # USGS names the 2023 sequence without the country
        usgs_eq("pazarcik", 7.8, dt(2023, 2, 6), lon=37.0, lat=37.2,
                place="Pazarcik earthquake, Kahramanmaras earthquake sequence"),
        usgs_eq("offshore", 6.0, dt(2023, 3, 1), lon=25.8, lat=38.5, place="Aegean Sea"),   # ~20 km off
        usgs_eq("far", 6.0, dt(2023, 3, 2), lon=20.0, lat=38.5, place="Ionian Sea"),
    ]
    floods = [gdacs_ev("FL", 1, dt(2023, 8, 1), country="Nigeria", lon=8, lat=9),
              gdacs_ev("FL", 2, dt(2023, 8, 2), country="Niger, Nigeria", lon=8, lat=13)]
    history.backfill(Archive(quakes, floods).client(), today=TODAY)

    tr = history.events(db, "severity", 10, country="Türkiye")
    assert sorted(e["source_id"] for e in tr) == ["offshore", "pazarcik"]
    ne = history.events(db, "severity", 10, country="niger")
    assert [e["title"] for e in ne] == ["FL 2"]


class FlakyArchive(Archive):
    """GDACS as it really behaves: 204 for an empty month, plus failures on demand."""

    def __init__(self, *a, fail=(), **k):
        super().__init__(*a, **k)
        self.fail = set(fail)          # (eventlist, fromDate) pairs that answer 503

    def handler(self, request):
        q = request.url.params
        if "gdacs" in str(request.url) and (q["eventlist"], q["fromDate"]) in self.fail:
            self.calls.append(str(request.url))
            return httpx.Response(503, text="busy")
        r = super().handler(request)
        if "gdacs" in str(request.url) and not r.json()["features"]:
            return httpx.Response(204)
        return r


def test_failed_gdacs_month_is_retried_and_empty_month_is_not(db):
    import history
    from sqlalchemy import text
    floods = [gdacs_ev("FL", 7, dt(2024, 2, 10)), gdacs_ev("FL", 8, dt(2024, 4, 10))]
    arch = FlakyArchive([], floods, fail={("FL", "2024-02-01")})

    st = history.backfill(arch.client(), today=TODAY)
    assert st["failed"] == 1 and st["percent"] < 100 and st["error"] is None
    n = lambda: db.execute(text("SELECT COUNT(*) FROM hazard_events WHERE hazard = 'flood'")).scalar()
    assert n() == 1                                   # April stored, February failed
    # 204 months count as done (empty), the failed month does not
    marked = db.execute(text("SELECT COUNT(*) FROM backfill_progress WHERE source = 'gdacs' "
                             "AND kind = 'flood' AND window_start = '2024-02-01'")).scalar()
    assert marked == 0

    arch.fail.clear()
    before = len(arch.calls)
    st = history.backfill(arch.client(), today=TODAY)
    again = [c for c in arch.calls[before:] if "gdacs" in c]
    assert st["failed"] == 0 and st["percent"] == 100.0 and n() == 2
    assert {c.split("fromDate=")[1][:10] for c in again} == {"2024-02-01", "2025-03-01"}


def test_unconfirmed_empty_months_are_fetched_once_more(db):
    import history
    from sqlalchemy import text
    arch = FlakyArchive([], [gdacs_ev("FL", 9, dt(2023, 5, 10))])
    history.backfill(arch.client(), today=TODAY)
    # Simulate rows written before this fix: May 2023 recorded empty, unconfirmed
    db.execute(text("DELETE FROM hazard_events"))
    db.execute(text("UPDATE backfill_progress SET events = 0, confirmed = false "
                    "WHERE kind = 'flood' AND window_start = '2023-05-01'"))
    db.commit()
    before = len(arch.calls)
    history.backfill(arch.client(), today=TODAY)
    assert any("eventlist=FL" in c and "2023-05-01" in c for c in arch.calls[before:])
    assert db.execute(text("SELECT COUNT(*) FROM hazard_events WHERE hazard = 'flood'")).scalar() == 1
    before = len(arch.calls)                          # now confirmed: not fetched again
    history.backfill(arch.client(), today=TODAY)
    assert not any("2023-05-01" in c for c in arch.calls[before:])


def test_feed_get_treats_204_as_empty():
    import hazard_feeds as feeds
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(204)))
    assert feeds._get(c, "https://www.gdacs.org/x") == {"type": "FeatureCollection", "features": []}
    c = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")))
    assert feeds._get(c, "https://www.gdacs.org/x") is None
