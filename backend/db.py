import os
from sqlalchemy import (
    Boolean, Column, DateTime, Float, Integer, Text, UniqueConstraint,
    create_engine, text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from geoalchemy2 import Geometry

DATABASE_URL = os.environ["DATABASE_URL"]

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


class Base(DeclarativeBase):
    pass


class Event(Base):
    __tablename__ = "events"

    id = Column(Integer, primary_key=True)
    hazard = Column(Text, nullable=False)
    geom = Column(Geometry("GEOMETRY", srid=4326), nullable=False)
    detected_at = Column(DateTime(timezone=True), nullable=False)
    frp = Column(Float)
    confidence = Column(Text)
    source = Column(Text, nullable=False)
    props = Column(JSONB, default={})
    # When the row reached our database. FIRMS NRT data lands ~3 h after the
    # satellite pass, so "new" must be judged by this, never by detected_at.
    ingested_at = Column(DateTime(timezone=True), nullable=False, server_default=text("NOW()"))
    # Fire pixels are grouped into incidents (see clustering.py); NULL for floods.
    incident_id = Column(Integer, index=True)

    __table_args__ = (
        UniqueConstraint("source", "geom", "detected_at", name="uq_event_source_geom_time"),
    )


class FireIncident(Base):
    """One real-world fire: a spatial cluster of FIRMS pixels, stable across ingest cycles."""
    __tablename__ = "fire_incidents"

    id = Column(Integer, primary_key=True)
    first_seen = Column(DateTime(timezone=True), nullable=False)
    last_seen = Column(DateTime(timezone=True), nullable=False)
    pixel_count = Column(Integer, nullable=False, default=0)
    max_frp = Column(Float)
    max_frp_event_id = Column(Integer)
    centroid = Column(Geometry("POINT", srid=4326))
    hull = Column(Geometry("GEOMETRY", srid=4326))
    # Set when this incident was absorbed into another one (two fires grew together)
    merged_into = Column(Integer)
    alerted_at = Column(DateTime(timezone=True))
    updated_at = Column(DateTime(timezone=True), server_default=text("NOW()"))


class HazardEvent(Base):
    """
    One disaster from an external feed (USGS earthquakes, GDACS multi-hazard alerts).
    Upserted every feed cycle on (source, source_id); FIRMS fires live in
    events/fire_incidents instead.
    """
    __tablename__ = "hazard_events"

    id = Column(Integer, primary_key=True)
    source = Column(Text, nullable=False)          # usgs | gdacs
    source_id = Column(Text, nullable=False)
    hazard = Column(Text, nullable=False)          # earthquake | cyclone | flood | volcano | drought | wildfire
    title = Column(Text, nullable=False)
    alert_level = Column(Text)                     # green | orange | red (GDACS); NULL if none
    severity = Column(Float)
    severity_unit = Column(Text)
    severity_text = Column(Text)
    country = Column(Text)
    started_at = Column(DateTime(timezone=True), nullable=False)
    ended_at = Column(DateTime(timezone=True))
    source_updated_at = Column(DateTime(timezone=True))
    is_current = Column(Boolean, nullable=False, default=True)
    centroid = Column(Geometry("POINT", srid=4326), nullable=False)
    footprint = Column(Geometry("GEOMETRY", srid=4326))
    url = Column(Text)
    props = Column(JSONB, default={})
    first_ingested_at = Column(DateTime(timezone=True), nullable=False, server_default=text("NOW()"))
    last_ingested_at = Column(DateTime(timezone=True), nullable=False, server_default=text("NOW()"))
    alerted_at = Column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("source", "source_id", name="uq_hazard_source_id"),
    )


class Alert(Base):
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer)          # NULL for alerts about hazard_events
    sent_at = Column(DateTime(timezone=True), server_default=text("NOW()"))
    channel = Column(Text, nullable=False)
    message = Column(Text, nullable=False)
    incident_id = Column(Integer)
    hazard_event_id = Column(Integer)   # set for alerts about hazard_events

    __table_args__ = (
        UniqueConstraint("event_id", "channel", name="uq_alert_event_channel"),
    )


def init_db() -> None:
    # Extensions
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.commit()

    # ORM-managed tables (events, alerts, fire_incidents, hazard_events)
    Base.metadata.create_all(bind=engine)

    with engine.connect() as conn:
        # Widen events.geom from POINT → any geometry (idempotent)
        conn.execute(text("""
            DO $$ BEGIN
                ALTER TABLE events
                    ALTER COLUMN geom
                    TYPE geometry(Geometry,4326)
                    USING geom::geometry(Geometry,4326);
            EXCEPTION WHEN OTHERS THEN NULL;
            END $$;
        """))

        # Columns added after the first release — upgrade existing databases in place.
        # Backfill ingested_at from detected_at so old rows don't look freshly ingested.
        conn.execute(text("""
            DO $$ BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'events' AND column_name = 'ingested_at'
                ) THEN
                    ALTER TABLE events ADD COLUMN ingested_at TIMESTAMPTZ;
                    UPDATE events SET ingested_at = detected_at;
                    ALTER TABLE events
                        ALTER COLUMN ingested_at SET DEFAULT NOW(),
                        ALTER COLUMN ingested_at SET NOT NULL;
                END IF;
            END $$;
        """))
        conn.execute(text("ALTER TABLE events ADD COLUMN IF NOT EXISTS incident_id INT"))
        conn.execute(text("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS incident_id INT"))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_events_incident_id ON events (incident_id)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_events_hazard_detected_at ON events (hazard, detected_at)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_events_ingested_at ON events (ingested_at)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_hazard_events_started ON hazard_events (hazard, started_at)"
        ))
        # Resumable history backfill: one row per fetched window
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS backfill_progress (
                source       TEXT NOT NULL,
                kind         TEXT NOT NULL,
                window_start DATE NOT NULL,
                window_end   DATE NOT NULL,
                events       INT  NOT NULL DEFAULT 0,
                done_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (source, kind, window_start)
            )
        """))
        # Cached impact of a disaster: people (and facilities) in its impact zone
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS impacts (
                key          TEXT PRIMARY KEY,
                zone_hash    TEXT NOT NULL,
                people_total BIGINT,
                result       JSONB NOT NULL,
                computed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """))
        # Windows marked before failed GDACS requests were told apart from empty
        # months are unconfirmed: an empty one among them is fetched once more.
        conn.execute(text(
            "ALTER TABLE backfill_progress ADD COLUMN IF NOT EXISTS confirmed BOOLEAN NOT NULL DEFAULT false"
        ))
        # Country boundaries (countries.py) and the countries each event touches
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS countries (
                adm0_a3 TEXT PRIMARY KEY,
                name    TEXT NOT NULL,
                names   TEXT[] NOT NULL,
                geom    GEOMETRY(MULTIPOLYGON, 4326) NOT NULL
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_countries_geom ON countries USING GIST (geom)"))
        # Populated places for simulation exposure (sim/places.py)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS places (
                id      SERIAL PRIMARY KEY,
                name    TEXT NOT NULL,
                country TEXT,
                pop     INT NOT NULL DEFAULT 0,
                kind    TEXT,
                geom    GEOMETRY(POINT, 4326) NOT NULL
            )
        """))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_places_geom ON places USING GIST (geom)"))
        # Not in the ORM model on purpose: upserts never touch it; countries.tag_events fills it
        conn.execute(text("ALTER TABLE hazard_events ADD COLUMN IF NOT EXISTS country_codes TEXT[]"))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_hazard_events_countries ON hazard_events USING GIN (country_codes)"
        ))
        conn.execute(text("ALTER TABLE alerts ADD COLUMN IF NOT EXISTS hazard_event_id INT"))
        conn.execute(text("ALTER TABLE alerts ALTER COLUMN event_id DROP NOT NULL"))
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_alert_hazard_channel "
            "ON alerts (hazard_event_id, channel) WHERE hazard_event_id IS NOT NULL"
        ))

        # Documents table: uses VECTOR(384) so must be created with raw SQL
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS documents (
                id          SERIAL PRIMARY KEY,
                kind        TEXT NOT NULL,
                ref_event_id INT REFERENCES events(id) ON DELETE SET NULL,
                geom        GEOMETRY(Geometry,4326),
                text        TEXT NOT NULL,
                embedding   VECTOR(384) NOT NULL,
                created_at  TIMESTAMPTZ DEFAULT NOW()
            )
        """))
        conn.commit()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
