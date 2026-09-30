"""
app.db.engine
=============

Engine + session creation, schema bootstrap and reference-data loading.

  make_engine(url)     - build a SQLAlchemy Engine. For sqlite:// (unit tests)
                         a shared in-memory connection is used so every session
                         sees the same schema and rows.
  init_db(engine)      - create all tables from the metadata (idempotent). The
                         database is recreated on each `compose up`, so this
                         replaces a migration step.
  load_reference_data  - upsert the cleaned domain store (riders/trips/payout
                         lines/quality flags) into the DB. Safe to run repeatedly.
  session_scope()      - context manager giving a transactional session.

The default engine/session used by the app and worker are created lazily from
app.config so importing this module never opens a connection (keeps tests and
CI that don't touch the DB fast).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, delete, insert, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import schema
from app.domain.store import DisputeData


def make_engine(url: str | None = None) -> Engine:
    """Create an Engine. sqlite:// gets a shared in-memory pool for tests."""
    url = url or settings.database_url
    if url.startswith("sqlite"):
        return create_engine(
            url,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    # Postgres: modest pool; pre-ping so stale connections are recycled.
    return create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)


def init_db(engine: Engine) -> None:
    """Create all tables if they do not already exist."""
    schema.metadata.create_all(engine)


def load_reference_data(engine: Engine, store: DisputeData) -> None:
    """Load the cleaned CSV data into the reference tables (replace-all).

    Idempotent: clears and rewrites the reference tables, so a container restart
    or a re-run leaves the DB matching the current cleaned store exactly.
    """
    with engine.begin() as conn:
        # Order matters only cosmetically; there are no hard FKs between these.
        conn.execute(delete(schema.data_quality_flags))
        conn.execute(delete(schema.payout_lines))
        conn.execute(delete(schema.trips))
        conn.execute(delete(schema.riders))

        if store.riders:
            conn.execute(
                insert(schema.riders),
                [
                    {
                        "rider_id": r.rider_id,
                        "name": r.name,
                        "city": r.city,
                        "joined_on": r.joined_on,
                    }
                    for r in store.riders.values()
                ],
            )
        if store.trips_by_id:
            conn.execute(
                insert(schema.trips),
                [
                    {
                        "trip_id": t.trip_id,
                        "rider_id": t.rider_id,
                        "started_at": t.started_at,
                        "ist_day": t.day,
                        "status": t.status,
                        "distance_km": t.distance_km,
                        "surge_multiplier": t.surge_multiplier,
                    }
                    for t in store.trips_by_id.values()
                ],
            )

        lines = [
            line
            for by_day in store._lines_by_rider_day.values()
            for line in by_day
        ]
        if lines:
            conn.execute(
                insert(schema.payout_lines),
                [
                    {
                        "line_id": ln.line_id,
                        "payout_date": ln.payout_date,
                        "rider_id": ln.rider_id,
                        "line_type": ln.line_type,
                        "trip_id": ln.trip_id,
                        "amount": ln.amount,
                    }
                    for ln in lines
                ],
            )
        if store.flags:
            conn.execute(
                insert(schema.data_quality_flags),
                [
                    {
                        "kind": f.kind,
                        "rider_id": f.rider_id,
                        "trip_id": f.trip_id,
                        "detail": f.detail,
                    }
                    for f in store.flags
                ],
            )


def reference_counts(engine: Engine) -> dict[str, int]:
    """Row counts of the reference tables (used by /health and diagnostics)."""
    with engine.connect() as conn:
        return {
            "riders": _count(conn, schema.riders),
            "trips": _count(conn, schema.trips),
            "payout_lines": _count(conn, schema.payout_lines),
            "data_quality_flags": _count(conn, schema.data_quality_flags),
        }


def _count(conn: object, table: object) -> int:
    from sqlalchemy import Connection, func
    from sqlalchemy.sql.selectable import FromClause

    assert isinstance(conn, Connection)
    assert isinstance(table, FromClause)
    return int(conn.execute(select(func.count()).select_from(table)).scalar_one())


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    """The process-wide engine built from configured settings."""
    return make_engine()


@lru_cache(maxsize=1)
def get_sessionmaker() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional session: commit on success, rollback on error."""
    factory = get_sessionmaker()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
