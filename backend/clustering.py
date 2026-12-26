"""
Fire clustering: group FIRMS pixels into fire incidents.

FIRMS reports one row per satellite pixel (375 m VIIRS, 1 km MODIS), so a single
wildfire shows up as dozens of detections from several satellites. Alerts, the map
and the agent should all reason about *fires*, not pixels.

assign_incidents() runs after every ingest:

1. Run ST_ClusterDBSCAN over every fire pixel detected in the last
   CLUSTER_WINDOW_HOURS. minpoints=1, so every pixel lands in some cluster and
   pixels chain together when each is within CLUSTER_EPS_KM of the next.
2. Map clusters to stable incident ids. A cluster that holds already-assigned
   pixels keeps that incident's id, so a fire seen on Monday keeps its id when
   Tuesday's pixels arrive. When a cluster touches several existing incidents
   (two fires grew together) they are merged into the lowest id. A cluster of
   only new pixels becomes a new incident.
3. Refresh each touched incident's stats (extent, max FRP, first/last seen).

Distances: DBSCAN needs a single metric eps, but degrees of longitude shrink
towards the poles. Clustering on (lon·cos(lat), lat) makes one unit ≈ 111.32 km
everywhere, which is accurate to well under 1 % at these few-km scales. The
antimeridian is not handled (a fire straddling ±180° would split in two).
"""
import logging
import os

from sqlalchemy import text

from db import SessionLocal

log = logging.getLogger(__name__)

KM_PER_DEGREE = 111.32
_LOCK_KEY = 0x51740001  # arbitrary, unique to fire clustering


def _eps_km() -> float:
    return float(os.environ.get("CLUSTER_EPS_KM", "1.5"))


def _window_hours() -> int:
    return int(os.environ.get("CLUSTER_WINDOW_HOURS", "48"))


class _UnionFind:
    def __init__(self):
        self.parent: dict = {}

    def find(self, x):
        self.parent.setdefault(x, x)
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def plan_incidents(pairs: list[tuple[int, int | None]]):
    """
    Pure planning step (no DB), separated out so it can be unit-tested.

    pairs: distinct (cluster_id, incident_id) rows from DBSCAN; incident_id is
    None for pixels not yet assigned.

    Returns (components, n_new) where components is a list of dicts:
        {"clusters": set[int], "incidents": set[int], "has_new": bool}
    for every component that needs a write: one with new pixels, or one that
    joins several existing incidents. Components are built with union-find so a
    single incident whose pixels fell into two DBSCAN clusters (because the
    pixel linking them aged out of the window) still resolves to one keeper.
    """
    uf = _UnionFind()
    has_new_cluster: set[int] = set()
    for cid, inc in pairs:
        uf.find(("c", cid))
        if inc is None:
            has_new_cluster.add(cid)
        else:
            uf.union(("c", cid), ("i", inc))

    groups: dict = {}
    for node in list(uf.parent):
        root = uf.find(node)
        g = groups.setdefault(root, {"clusters": set(), "incidents": set(), "has_new": False})
        kind, val = node
        if kind == "c":
            g["clusters"].add(val)
            if val in has_new_cluster:
                g["has_new"] = True
        else:
            g["incidents"].add(val)

    components = [g for g in groups.values() if g["has_new"] or len(g["incidents"]) > 1]
    n_new = sum(1 for g in components if not g["incidents"])
    return components, n_new


def assign_incidents() -> list[int]:
    """Cluster recent fire pixels into incidents. Returns the ids of incidents that changed."""
    eps_deg = _eps_km() / KM_PER_DEGREE

    with SessionLocal() as db:
        # Serialize clustering across processes/connections: two concurrent runs
        # would both allocate new incidents for the same unassigned pixels.
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _LOCK_KEY})
        db.execute(text("""
            CREATE TEMP TABLE _clu ON COMMIT DROP AS
            SELECT
                id,
                incident_id,
                ST_ClusterDBSCAN(
                    ST_MakePoint(ST_X(geom) * cos(radians(ST_Y(geom))), ST_Y(geom)),
                    eps := :eps, minpoints := 1
                ) OVER () AS cid
            FROM events
            WHERE hazard = 'fire'
              AND detected_at >= NOW() - make_interval(hours => :hours)
        """), {"eps": eps_deg, "hours": _window_hours()})

        pairs = db.execute(text(
            "SELECT DISTINCT cid, incident_id FROM _clu"
        )).all()
        components, n_new = plan_incidents([(r[0], r[1]) for r in pairs])
        if not components:
            db.commit()
            return []

        new_ids = [r[0] for r in db.execute(text(
            "SELECT nextval(pg_get_serial_sequence('fire_incidents', 'id')) "
            "FROM generate_series(1, :n)"
        ), {"n": n_new}).all()] if n_new else []

        cluster_map: list[dict] = []   # cid → keeper
        merge_map: list[dict] = []     # old incident → keeper
        new_iter = iter(new_ids)
        keepers: list[int] = []
        for comp in components:
            if comp["incidents"]:
                keeper = min(comp["incidents"])
            else:
                keeper = next(new_iter)
                db.execute(text("""
                    INSERT INTO fire_incidents (id, first_seen, last_seen, pixel_count)
                    VALUES (:id, NOW(), NOW(), 0)
                """), {"id": keeper})
            keepers.append(keeper)
            cluster_map.extend({"cid": c, "keeper": keeper} for c in comp["clusters"])
            merge_map.extend(
                {"old": i, "keeper": keeper} for i in comp["incidents"] if i != keeper
            )

        db.execute(text("CREATE TEMP TABLE _cmap (cid INT, keeper INT) ON COMMIT DROP"))
        db.execute(text("INSERT INTO _cmap VALUES (:cid, :keeper)"), cluster_map)

        if merge_map:
            db.execute(text("CREATE TEMP TABLE _mmap (old INT, keeper INT) ON COMMIT DROP"))
            db.execute(text("INSERT INTO _mmap VALUES (:old, :keeper)"), merge_map)
            # An incident that was already alerted keeps that status after a merge,
            # so a merge never causes a second alert for the same fire.
            db.execute(text("""
                UPDATE fire_incidents k
                SET alerted_at = LEAST(k.alerted_at, x.alerted_at)
                FROM (
                    SELECT m.keeper, MIN(o.alerted_at) AS alerted_at
                    FROM _mmap m JOIN fire_incidents o ON o.id = m.old
                    GROUP BY m.keeper
                ) x
                WHERE k.id = x.keeper
            """))
            db.execute(text("""
                UPDATE fire_incidents o SET merged_into = m.keeper, updated_at = NOW()
                FROM _mmap m WHERE o.id = m.old
            """))
            # Move every pixel of a merged incident, including ones older than the window
            db.execute(text("""
                UPDATE events e SET incident_id = m.keeper
                FROM _mmap m WHERE e.incident_id = m.old
            """))

        db.execute(text("""
            UPDATE events e SET incident_id = m.keeper
            FROM _clu c JOIN _cmap m ON m.cid = c.cid
            WHERE e.id = c.id AND c.incident_id IS NULL
        """))

        db.execute(text("""
            UPDATE fire_incidents fi SET
                first_seen       = s.first_seen,
                last_seen        = s.last_seen,
                pixel_count      = s.pixel_count,
                max_frp          = s.max_frp,
                max_frp_event_id = s.max_frp_event_id,
                centroid         = s.centroid,
                hull             = s.hull,
                updated_at       = NOW()
            FROM (
                SELECT
                    incident_id,
                    MIN(detected_at) AS first_seen,
                    MAX(detected_at) AS last_seen,
                    COUNT(*)         AS pixel_count,
                    MAX(frp)         AS max_frp,
                    (ARRAY_AGG(id ORDER BY frp DESC NULLS LAST))[1] AS max_frp_event_id,
                    ST_Centroid(ST_Collect(geom))   AS centroid,
                    -- Buffer by one VIIRS pixel so a 1–2 pixel fire is still an area
                    ST_Buffer(ST_ConvexHull(ST_Collect(geom))::geography, 375)::geometry AS hull
                FROM events
                WHERE incident_id = ANY(:ids)
                GROUP BY incident_id
            ) s
            WHERE fi.id = s.incident_id
        """), {"ids": keepers})

        db.commit()

    log.info(
        "Clustering: %d incident(s) updated (%d new, %d merged)",
        len(keepers), n_new, len(merge_map),
    )
    return keepers
