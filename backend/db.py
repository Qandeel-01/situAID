import os
from sqlalchemy import (
    Column, DateTime, Float, Integer, Text, UniqueConstraint,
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


class Alert(Base):
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, nullable=False)
    sent_at = Column(DateTime(timezone=True), server_default=text("NOW()"))
    channel = Column(Text, nullable=False)
    message = Column(Text, nullable=False)
    incident_id = Column(Integer)

    __table_args__ = (
        UniqueConstraint("event_id", "channel", name="uq_alert_event_channel"),
    )


def init_db() -> None:
    # Extensions
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.commit()

    # ORM-managed tables (events, alerts, fire_incidents)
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
