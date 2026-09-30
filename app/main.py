"""
app.main
========

FastAPI application factory and HTTP surface for the dispute desk.

This module wires the app together and (as later steps land) mounts the four
required endpoints:

    POST /messages        - the vendor delivers one rider message; returns {"reply": ...}
    GET  /trace/{rider}   - ordered list of everything the agent did for a rider
    GET  /ops/pending     - approvals + escalations waiting for a human
    GET  /health          - 200 once the service is ready (used by compose + grader)

Startup sequence (lifespan): load + clean the CSV data into the in-memory
domain store, create the DB schema, load the reference data into Postgres, then
mark the service ready. /health reflects real readiness (DB reachable + data
loaded), so compose and the grader only send traffic once we can serve it.

The remaining routes (/messages, /trace, /ops/pending) are added in their build
steps; the domain store and DB engine are stashed on app.state for them to use.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import text

from app import __version__
from app.config import settings
from app.db import repo
from app.db.engine import get_engine, init_db, load_reference_data, reference_counts, session_scope
from app.domain.cleaning import normalize_rider_id
from app.domain.store import load_dispute_data
from app.locks import make_rider_locks
from app.ops.routes import router as ops_router
from app.service import handle_message

# Readiness flag, flipped True once startup completes successfully.
_ready = False


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Load data, build the schema, seed reference tables, then go ready."""
    global _ready

    # 1. Load + clean the CSV exports into the in-memory domain store.
    store = load_dispute_data()
    app.state.store = store

    # 2. Create the schema and seed reference data (idempotent).
    engine = get_engine()
    init_db(engine)
    load_reference_data(engine, store)
    app.state.engine = engine
    app.state.reference_counts = reference_counts(engine)

    # Per-rider locks (Redis in prod, in-process fallback).
    app.state.locks = make_rider_locks(settings.redis_url)

    _ready = True
    yield
    _ready = False


class MessageIn(BaseModel):
    """Inbound vendor payload for POST /messages."""

    message_id: str
    rider_id: str
    text: str
    received_at: str


def create_app() -> FastAPI:
    """Build and return the FastAPI application."""
    app = FastAPI(
        title="Rider Payout Dispute Desk",
        version=__version__,
        summary="Agentic assistant that resolves QuickDrop rider payout disputes.",
        lifespan=_lifespan,
    )

    @app.get("/health")
    async def health() -> JSONResponse:
        """Readiness probe: 200 only when startup finished and the DB answers."""
        if not _ready:
            return JSONResponse({"status": "starting"}, status_code=503)
        try:
            engine = app.state.engine
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception as exc:  # pragma: no cover - defensive
            return JSONResponse({"status": "degraded", "error": str(exc)}, status_code=503)
        return JSONResponse({"status": "ok"}, status_code=200)

    @app.post("/messages")
    async def messages(msg: MessageIn) -> dict[str, str]:
        """Handle one inbound rider message; return {"reply": ...}.

        Identity is taken ONLY from the payload rider_id (canonicalised); the
        message text is never trusted to change who the rider is.
        """
        try:
            rider_id = normalize_rider_id(msg.rider_id)
        except ValueError:
            rider_id = msg.rider_id
        reply = handle_message(
            app.state.engine,
            app.state.store,
            app.state.locks,
            rider_id=rider_id,
            message_id=msg.message_id,
            text=msg.text,
            received_at=msg.received_at,
        )
        return {"reply": reply}

    @app.get("/trace/{rider_id}")
    async def trace(rider_id: str) -> list[dict]:
        """Ordered list of everything the agent did for this rider."""
        try:
            rider_id = normalize_rider_id(rider_id)
        except ValueError:
            pass
        with session_scope() as session:
            return repo.get_trace(session, rider_id)

    @app.get("/ops/pending")
    async def ops_pending() -> list[dict]:
        """Approvals + escalations waiting for a human."""
        with session_scope() as session:
            return repo.list_pending(session)

    # The authenticated human ops console (HTML). /ops/pending above stays open.
    app.include_router(ops_router)

    return app


app = create_app()
