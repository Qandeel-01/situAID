"""
Country boundaries (Natural Earth 1:50m admin-0, public domain) for country filters.

Feed text is not enough to tell which country an event is in: USGS titles some
events by name only ("Pazarcik earthquake, Kahramanmaras earthquake sequence" for
the 2023 Turkey quake), and offshore quakes name the sea. So each hazard event is
tagged with the countries its centroid lies in or within COUNTRY_TOLERANCE_DEG
(about 50 km) of, and its footprint touches. Loaded once, on first use.
"""
import json
import logging
import os

import httpx
from sqlalchemy import text

log = logging.getLogger(__name__)

NE_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/"
          "ne_50m_admin_0_countries.geojson")
COUNTRY_TOLERANCE_DEG = 0.5

NAME_FIELDS = ("NAME", "NAME_LONG", "ADMIN", "NAME_EN", "FORMAL_EN", "NAME_ALT", "NAME_CIAWF",
               "NAME_SORT", "ADM0_A3", "ISO_A3", "ISO_A2", "BRK_NAME", "GEOUNIT", "SUBUNIT")
# Common names Natural Earth doesn't carry
ALIASES = {
    "TUR": ["Türkiye", "Turkiye"], "USA": ["US", "USA", "America", "United States of America"],
    "GBR": ["UK", "Britain", "Great Britain", "England"], "COD": ["DRC", "DR Congo", "Congo-Kinshasa"],
    "COG": ["Congo-Brazzaville"], "MMR": ["Burma"], "CZE": ["Czech Republic"], "SWZ": ["Swaziland"],
    "MKD": ["Macedonia"], "CPV": ["Cape Verde"], "TLS": ["East Timor"], "KOR": ["South Korea"],
    "PRK": ["North Korea"], "IRN": ["Iran"], "RUS": ["Russia"], "SYR": ["Syria"], "VNM": ["Vietnam"],
    "LAO": ["Laos"], "BOL": ["Bolivia"], "VEN": ["Venezuela"], "TZA": ["Tanzania"],
}


def loaded(db) -> bool:
    return bool(db.execute(text("SELECT EXISTS (SELECT 1 FROM countries)")).scalar())


def load_geojson(db, fc: dict) -> int:
    n = 0
    for f in fc.get("features", []):
        p = f.get("properties") or {}
        code = p.get("ADM0_A3")
        if not code or not f.get("geometry"):
            continue
        names = {str(p[k]).strip() for k in NAME_FIELDS if p.get(k) not in (None, "", "-99", -99)}
        names.update(ALIASES.get(code, []))
        db.execute(text("""
            INSERT INTO countries (adm0_a3, name, names, geom)
            VALUES (:code, :name, :names,
                    ST_Multi(ST_MakeValid(ST_SetSRID(ST_GeomFromGeoJSON(:geom), 4326))))
            ON CONFLICT (adm0_a3) DO UPDATE SET name = EXCLUDED.name, names = EXCLUDED.names,
                                                geom = EXCLUDED.geom
        """), {"code": code, "name": p.get("NAME") or code, "names": sorted(names),
               "geom": json.dumps(f["geometry"])})
        n += 1
    db.commit()
    return n


def ensure_loaded(db, client: httpx.Client | None = None) -> bool:
    """Download the boundaries once. Returns whether they are available."""
    if loaded(db):
        return True
    url = os.environ.get("COUNTRIES_URL", NE_URL)   # set it empty to never download
    if not url:
        return False
    own = client is None
    client = client or httpx.Client(timeout=60, follow_redirects=True)
    try:
        r = client.get(url)
        r.raise_for_status()
        n = load_geojson(db, r.json())
        log.info("Loaded %d country boundaries", n)
        return n > 0
    except Exception as exc:
        log.warning("Country boundaries not loaded (%s); country filters use feed text only", exc)
        db.rollback()
        return False
    finally:
        if own:
            client.close()


def tag_events(db, retag: bool = False) -> int:
    """Set hazard_events.country_codes where it isn't set yet (or for all rows with retag)."""
    if not loaded(db):
        return 0
    r = db.execute(text(f"""
        UPDATE hazard_events h
        SET country_codes = COALESCE((
            SELECT array_agg(c.adm0_a3 ORDER BY c.adm0_a3)
            FROM countries c
            WHERE ST_DWithin(c.geom, h.centroid, :tol)
               OR (h.footprint IS NOT NULL AND ST_Intersects(c.geom, h.footprint))
        ), '{{}}')
        {"" if retag else "WHERE h.country_codes IS NULL"}
    """), {"tol": COUNTRY_TOLERANCE_DEG})
    db.commit()
    return r.rowcount


def codes_for(db, name: str) -> list[str]:
    """Country codes whose name (any variant, any case) equals `name`."""
    if not name or not loaded(db):
        return []
    rows = db.execute(text("""
        SELECT adm0_a3 FROM countries
        WHERE lower(:n) = ANY(SELECT lower(x) FROM unnest(names) x)
    """), {"n": name.strip()}).all()
    return [r[0] for r in rows]
