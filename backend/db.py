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

    __table_args__ = (
        UniqueConstraint("source", "geom", "detected_at", name="uq_event_source_geom_time"),
    )


class Alert(Base):
    __tablename__ = "alerts"

    id = Column(Integer, primary_key=True)
    event_id = Column(Integer, nullable=False)
    sent_at = Column(DateTime(timezone=True), server_default=text("NOW()"))
    channel = Column(Text, nullable=False)
    message = Column(Text, nullable=False)

    __table_args__ = (
        UniqueConstraint("event_id", "channel", name="uq_alert_event_channel"),
    )


def init_db() -> None:
    # Extensions
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.commit()

    # ORM-managed tables (events, alerts)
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
