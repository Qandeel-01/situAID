"""
Disaster history, worldwide: a one-time, resumable backfill of the USGS and GDACS
archives into hazard_events, and the queries behind the History dashboard, the
/history API and the agent's history tools.

Backfill (runs in the background at startup when HISTORY_BACKFILL is on):
- USGS earthquakes of at least HISTORY_USGS_MIN_MAG (default 5.0), one request
  per year through the FDSN event API (limit 20,000 per request; M5+ is about
  1,500-2,500 a year).
- GDACS events of every type, one request per month. GDACS returns at most 100
  events per request, so a full window is split in half until it isn't.
Each finished window is recorded in backfill_progress, so a restart resumes
where it stopped instead of starting over. USGS runs first so GDACS earthquakes
can be matched to it.

Counting rules, so recent weeks (live feeds) and past years count the same way:
- earthquakes of at least HISTORY_USGS_MIN_MAG only (the live feed holds M4.5+);
- GDACS wildfires at Orange/Red only (the live feed holds Green ones too).
"""
import logging
import os
import re
import time
from datetime import date, datetime, timedelta, timezone

import httpx
from sqlalchemy import text

from db import SessionLocal
import countries
import hazard_feeds as feeds

log = logging.getLogger(__name__)

FDSN = (
    "https://earthquake.usgs.gov/fdsnws/event/1/query?format=geojson&eventtype=earthquake"
    "&starttime={start}&endtime={end}&minmagnitude={mag}&orderby=time-asc&limit=20000"
)
GDACS_WINDOW = (
    "https://www.gdacs.org/gdacsapi/api/Events/geteventlist/SEARCH"
    "?eventlist={type}&alertlevel={levels}&fromDate={start}&toDate={end}"
)
# GDACS lists hundreds of earthquakes a month, all already in the USGS archive; what
# GDACS adds is the alert level, so only its Orange/Red earthquakes are fetched.
# Its Green wildfires number hundreds a month (often over 100 a day, past the page
# cap) and the satellite layer covers small fires better, so wildfires are Orange/Red
# only too, and history counts only those (see _filters).
GDACS_LEVELS = {"EQ": "orange;red", "WF": "orange;red"}
GDACS_PAGE_CAP = 100
REQUEST_DELAY_S = 0.5      # be polite to both services

HAZARD_ORDER = ("earthquake", "cyclone", "flood", "volcano", "drought", "wildfire")
COVERAGE_SHARE = 0.25     # a year counts as "recorded" from 25% of the type's peak year
ALERT_RANK_SQL = "CASE alert_level WHEN 'red' THEN 3 WHEN 'orange' THEN 2 WHEN 'green' THEN 1 ELSE 0 END"


def start_year() -> int:
    return int(os.environ.get("HISTORY_START_YEAR", "2015"))


def eq_min_mag() -> float:
    return float(os.environ.get("HISTORY_USGS_MIN_MAG", "5.0"))


# ── Backfill ──────────────────────────────────────────────────────────────────

_status: dict = {"running": False, "windows_total": 0, "windows_done": 0,
                 "events": 0, "failed": 0, "current": None, "finished_at": None, "error": None}


def status() -> dict:
    s = dict(_status)
    s["percent"] = round(100 * s["windows_done"] / s["windows_total"], 1) if s["windows_total"] else None
    s["start_year"] = start_year()
    s["earthquake_min_magnitude"] = eq_min_mag()
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in s.items()}


def _months(first: date, last: date):
    d = first.replace(day=1)
    while d <= last:
        nxt = (d.replace(day=28) + timedelta(days=4)).replace(day=1)
        yield d, min(nxt, last + timedelta(days=1))
        d = nxt


def _years(first_year: int, last: date):
    for y in range(first_year, last.year + 1):
        yield date(y, 1, 1), min(date(y + 1, 1, 1), last + timedelta(days=1))


def _done_windows(db, source: str, kind: str) -> set:
    rows = db.execute(text(
        "SELECT window_start FROM backfill_progress WHERE source = :s AND kind = :k"
        " AND (confirmed OR events > 0)"
    ), {"s": source, "k": kind}).all()
    return {r[0] for r in rows}


def _mark_done(db, source, kind, start, end, n):
    db.execute(text("""
        INSERT INTO backfill_progress (source, kind, window_start, window_end, events, confirmed)
        VALUES (:s, :k, :ws, :we, :n, true)
        ON CONFLICT (source, kind, window_start)
        DO UPDATE SET events = :n, done_at = NOW(), confirmed = true
    """), {"s": source, "k": kind, "ws": start, "we": end, "n": n})


class FetchFailed(Exception):
    """A feed request failed: the window must stay unmarked so the next run retries it."""


def _fetch_gdacs_window(client, etype: str, start: date, end: date, depth: int = 0) -> list[dict]:
    """
    All GDACS events of one type starting in [start, end), splitting full pages.
    Raises FetchFailed if any request failed (an empty month returns []).
    """
    time.sleep(REQUEST_DELAY_S)
    levels = GDACS_LEVELS.get(etype, "green;orange;red")
    fc = feeds._get(client, GDACS_WINDOW.format(type=etype, levels=levels,
                                                start=start, end=end - timedelta(days=1)))
    if fc is None:
        raise FetchFailed(f"GDACS {etype} {start:%Y-%m-%d}")
    rows = feeds.parse_gdacs(fc)
    if len(fc.get("features", [])) >= GDACS_PAGE_CAP and (end - start).days > 1 and depth < 8:
        mid = start + (end - start) / 2
        return (_fetch_gdacs_window(client, etype, start, mid, depth + 1)
                + _fetch_gdacs_window(client, etype, mid, end, depth + 1))
    return rows


def backfill(client: httpx.Client | None = None, today: date | None = None) -> dict:
    """Run (or resume) the history backfill. Safe to call repeatedly."""
    own = client is None
    client = client or httpx.Client(headers={"User-Agent": feeds.USER_AGENT})
    today = today or datetime.now(timezone.utc).date()
    # The current month/year is refetched each run (it is still filling up)
    current_month, current_year = today.replace(day=1), date(today.year, 1, 1)
    first = date(start_year(), 1, 1)
    usgs_windows = list(_years(start_year(), today))
    gdacs_windows = [(t, w) for t in feeds.GDACS_TYPES for w in _months(first, today)]
    _status.update(running=True, windows_total=len(usgs_windows) + len(gdacs_windows),
                   windows_done=0, events=0, failed=0, error=None, finished_at=None)
    try:
        with SessionLocal() as db:
            countries.ensure_loaded(db)
            done = _done_windows(db, "usgs", "earthquake")
            for ws, we in usgs_windows:
                if ws in done and ws != current_year:
                    _status["windows_done"] += 1
                    continue
                _status["current"] = f"USGS earthquakes {ws.year}"
                time.sleep(REQUEST_DELAY_S)
                fc = feeds._get(client, FDSN.format(start=ws, end=we, mag=eq_min_mag()))
                if fc is None:
                    _status["failed"] += 1
                    continue          # leave unmarked: retried next run
                rows = list({r["source_id"]: r for r in feeds.parse_usgs(fc)}.values())
                for i in range(0, len(rows), 2000):
                    feeds._upsert(db, rows[i:i + 2000])
                _mark_done(db, "usgs", "earthquake", ws, we, len(rows))
                db.commit()
                countries.tag_events(db)
                _status["windows_done"] += 1
                _status["events"] += len(rows)

            done_gdacs = {k: _done_windows(db, "gdacs", k) for k in feeds.GDACS_TYPES.values()}
            for etype, (ws, we) in gdacs_windows:
                kind = feeds.GDACS_TYPES[etype]
                if ws in done_gdacs[kind] and ws != current_month:
                    _status["windows_done"] += 1
                    continue
                _status["current"] = f"GDACS {kind} {ws:%Y-%m}"
                try:
                    rows = _fetch_gdacs_window(client, etype, ws, we)
                except FetchFailed as exc:
                    log.warning("History: %s failed, retried next run", exc)
                    _status["failed"] += 1
                    continue
                if etype == "EQ":
                    rows = feeds._merge_gdacs_earthquakes(db, rows)
                rows = list({r["source_id"]: r for r in rows}.values())
                feeds._upsert(db, rows)
                _mark_done(db, "gdacs", kind, ws, we, len(rows))
                db.commit()
                countries.tag_events(db)
                _status["windows_done"] += 1
                _status["events"] += len(rows)
    except Exception as exc:
        _status["error"] = str(exc)
        log.exception("History backfill failed")
        raise
    finally:
        _status.update(running=False, current=None, finished_at=datetime.now(timezone.utc))
        if own:
            client.close()
    log.info("History backfill: %d windows, %d events", _status["windows_done"], _status["events"])
    return status()


# ── Queries ───────────────────────────────────────────────────────────────────

def _filters(hazards=None, start=None, end=None, country=None, bbox=None, min_alert=None,
             min_magnitude=None, db=None):
    """WHERE clause + params shared by every history query."""
    from hazards import ALERT_LEVELS, HAZARD_TYPES
    hz = [h for h in (hazards or HAZARD_TYPES) if h in HAZARD_TYPES] or list(HAZARD_TYPES)
    where = ["hazard = ANY(:hazards)",
             "NOT (hazard = 'earthquake' AND COALESCE(severity, 0) < :eq_min)",
             "NOT (hazard = 'wildfire' AND COALESCE(alert_level, 'green') NOT IN ('orange', 'red'))"]
    # Never below the archive's own threshold, or recent weeks would count more small quakes
    params = {"hazards": hz, "eq_min": max(eq_min_mag(), float(min_magnitude or 0))}
    if start:
        where.append("started_at >= :start")
        params["start"] = start
    if end:
        where.append("started_at < :end")
        params["end"] = end
    if country:
        # In or within ~50 km of the country's boundary (countries.py), or named by the
        # feed as a whole list item: GDACS lists affected countries ("Pakistan, India"),
        # USGS puts the country last in "place". Whole items, so "Niger" isn't "Nigeria".
        codes = countries.codes_for(db, country) if db is not None else []
        item = r"(^|[,;/]\s*)" + re.escape(country.strip()) + r"\s*($|[,;/])"
        where.append("(country ~* :country_re OR props->>'place' ~* :country_re"
                     + (" OR country_codes && CAST(:codes AS text[])" if codes else "") + ")")
        params["country_re"] = item
        if codes:
            params["codes"] = codes
    if bbox:
        where.append("ST_Intersects(COALESCE(footprint, centroid), ST_MakeEnvelope(:w, :s, :e, :n, 4326))")
        params.update(w=bbox[0], s=bbox[1], e=bbox[2], n=bbox[3])
    if min_alert in ALERT_LEVELS:
        where.append(f"{ALERT_RANK_SQL} >= :min_rank")
        params["min_rank"] = ALERT_LEVELS.index(min_alert) + 1
    return " AND ".join(where), params


def summary(db, group: str = "year", **filters) -> list[dict]:
    """Counts per period and hazard type, with Orange/Red counts."""
    trunc = {"year": "year", "month": "month", "week": "week"}.get(group, "year")
    where, params = _filters(db=db, **filters)
    rows = db.execute(text(f"""
        SELECT date_trunc('{trunc}', started_at AT TIME ZONE 'UTC')::date AS period,
               hazard,
               COUNT(*) AS count,
               COUNT(*) FILTER (WHERE alert_level = 'orange') AS orange,
               COUNT(*) FILTER (WHERE alert_level = 'red') AS red
        FROM hazard_events
        WHERE {where}
        GROUP BY 1, 2
        ORDER BY 1, 2
    """), params).mappings().all()
    return [{"period": r["period"].isoformat(), "hazard": r["hazard"], "count": int(r["count"]),
             "orange": int(r["orange"]), "red": int(r["red"])} for r in rows]


def events(db, order: str = "severity", limit: int = 500, **filters) -> list[dict]:
    """
    Events in a range, newest first or most severe first. Severity units differ by
    type (magnitude, km/h, km², ha), so "most severe" ranks within each type (alert
    level, then severity) and takes the worst of each type in turn.
    """
    where, params = _filters(db=db, **filters)
    params["limit"] = min(int(limit), 5000)
    severe = f"{ALERT_RANK_SQL} DESC, severity DESC NULLS LAST, started_at DESC"
    if order == "severity":
        order_sql = f"rn, {ALERT_RANK_SQL} DESC, array_position(CAST(:type_order AS text[]), hazard::text)"
        params["type_order"] = list(HAZARD_ORDER)
    else:
        order_sql = "started_at DESC"
    rows = db.execute(text(f"""
        SELECT * FROM (
            SELECT id, source, source_id, hazard, title, alert_level, severity, severity_unit,
                   severity_text, country, started_at, ended_at, url, props,
                   ST_X(centroid) AS lon, ST_Y(centroid) AS lat,
                   ROW_NUMBER() OVER (PARTITION BY hazard ORDER BY {severe}) AS rn
            FROM hazard_events
            WHERE {where}
        ) t
        ORDER BY {order_sql}
        LIMIT :limit
    """), params).mappings().all()
    return [dict(r) for r in rows]


def coverage(db) -> dict:
    """First and last year with data, and backfill progress per source."""
    r = db.execute(text("SELECT MIN(started_at), MAX(started_at), COUNT(*) FROM hazard_events")).first()
    return {
        "first_event": r[0].isoformat() if r[0] else None,
        "last_event": r[1].isoformat() if r[1] else None,
        "events": int(r[2]),
        "start_year": start_year(),
        "earthquake_min_magnitude": eq_min_mag(),
        "recorded_since": coverage_start(db),
    }


def coverage_start(db, before_year: int | None = None) -> dict:
    """
    First year each type was really recorded, worldwide: the first full year with at
    least COVERAGE_SHARE of the type's busiest year. GDACS added volcanoes (2018),
    wildfires (2021) and most floods (2019) later than earthquakes and cyclones, so
    earlier years would look falsely calm.
    """
    where, params = _filters(db=db)
    params["before"] = before_year or datetime.now(timezone.utc).year
    rows = db.execute(text(f"""
        SELECT hazard, EXTRACT(YEAR FROM started_at AT TIME ZONE 'UTC')::int AS yr, COUNT(*) AS n
        FROM hazard_events
        WHERE {where} AND EXTRACT(YEAR FROM started_at AT TIME ZONE 'UTC') < :before
        GROUP BY 1, 2
    """), params).all()
    years: dict = {}
    for hazard, yr, n in rows:
        years.setdefault(hazard, {})[yr] = n
    out = {}
    for hazard, by in years.items():
        peak = max(by.values())
        out[hazard] = min(y for y, n in by.items() if n >= COVERAGE_SHARE * peak)
    return out


def anomalies(db, days: int = 30, today: datetime | None = None, **filters) -> list[dict]:
    """
    "Is this normal?": events in the last `days` vs the same calendar window in each
    earlier year since HISTORY_START_YEAR, per hazard type.

    Flagged "high" when the count is at least 1.5x the average and at least 2 above
    it, "low" when at most half the average (and the average is at least 2).
    """
    now = today or datetime.now(timezone.utc)
    first_year = start_year()
    windows = [(now - timedelta(days=days), now, now.year)]
    for y in range(now.year - 1, first_year - 1, -1):
        try:
            end = now.replace(year=y)
        except ValueError:             # 29 February
            end = now.replace(year=y, day=28)
        windows.append((end - timedelta(days=days), end, y))

    where, params = _filters(db=db, **{k: v for k, v in filters.items() if k not in ("start", "end")})
    cases = " ".join(
        f"WHEN started_at >= :ws{i} AND started_at < :we{i} THEN {y}"
        for i, (_, _, y) in enumerate(windows)
    )
    for i, (ws, we, _) in enumerate(windows):
        params[f"ws{i}"], params[f"we{i}"] = ws, we
    params["oldest"] = windows[-1][0]
    rows = db.execute(text(f"""
        SELECT hazard, (CASE {cases} END) AS yr, COUNT(*) AS n
        FROM hazard_events
        WHERE {where} AND started_at >= :oldest
        GROUP BY 1, 2
    """), params).all()

    counts: dict = {}
    for hazard, yr, n in rows:
        if yr is not None:
            counts.setdefault(hazard, {})[int(yr)] = int(n)

    first_recorded = coverage_start(db, now.year)
    out = []
    for hazard in sorted(set(params["hazards"])):
        # Only years in which the source already recorded this type
        since = first_recorded.get(hazard, first_year)
        past_years = [y for _, _, y in windows[1:] if y >= since]
        by_year = counts.get(hazard, {})
        current = by_year.get(now.year, 0)
        past = [by_year.get(y, 0) for y in past_years]
        avg = sum(past) / len(past) if past else 0.0
        status = "normal"
        if past and current >= 1.5 * avg and current - avg >= 2:
            status = "high"
        elif past and avg >= 2 and current <= 0.5 * avg:
            status = "low"
        out.append({
            "hazard": hazard,
            "days": days,
            "current": current,
            "average": round(avg, 1),
            "max": max(past) if past else None,
            "years_compared": len(past),
            "recorded_since": since,
            "ratio": round(current / avg, 2) if avg else None,
            "status": status,
            "by_year": {str(y): by_year.get(y, 0) for y in [now.year] + past_years},
        })
    return out
