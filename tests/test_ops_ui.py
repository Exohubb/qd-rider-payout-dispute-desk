"""
tests.test_ops_ui
================

Tests the ops console: basic-auth protection, the pages render, and approve /
reject actually do the right thing (approving an approval queues a payout on the
outbox; rejecting closes it with no payout). Also confirms the machine-readable
endpoints the grader uses stay open (no auth on /ops/pending, /trace, /health).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.db import schema
from app.db.engine import session_scope
from app.main import create_app

AUTH = ("ops", "change-me")  # defaults from config when env not set


@pytest.fixture(scope="module")
def client():
    app = create_app()
    with TestClient(app) as c:
        yield c


def _reset() -> None:
    with session_scope() as s:
        for table in (
            schema.trace_steps, schema.outbox, schema.pending_items,
            schema.disputes, schema.turns, schema.messages, schema.autopay_usage,
        ):
            s.execute(delete(table))


def _raise_approval(client: TestClient) -> None:
    # R016 five missing trips -> a ₹425 approval item.
    client.post(
        "/messages",
        json={
            "message_id": "wamid.OPS1",
            "rider_id": "R016",
            "text": "19 sept ke 5 orders ka paisa hi nahi aaya",
            "received_at": "2026-09-22T11:30:00+05:30",
        },
    )


def test_open_endpoints_need_no_auth(client) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/ops/pending").status_code == 200
    assert client.get("/trace/R016").status_code == 200


def test_ops_ui_requires_auth(client) -> None:
    assert client.get("/ops").status_code == 401
    assert client.get("/ops", auth=("ops", "wrong")).status_code == 401
    assert client.get("/ops", auth=AUTH).status_code == 200


def test_rider_page_renders(client) -> None:
    _reset()
    _raise_approval(client)
    resp = client.get("/ops/rider/R016", auth=AUTH)
    assert resp.status_code == 200
    assert "R016" in resp.text
    assert "trace" in resp.text.lower()


def test_approve_queues_payout(client) -> None:
    _reset()
    _raise_approval(client)
    pending = client.get("/ops/pending").json()
    assert len(pending) == 1 and pending[0]["type"] == "approval"
    pid = pending[0]["id"]

    resp = client.post(f"/ops/approve/{pid}", auth=AUTH)
    assert resp.status_code == 200 and "queued" in resp.text.lower()

    # A payout for ₹425 is now on the outbox, and the item is resolved.
    with session_scope() as s:
        amounts = s.execute(
            select(schema.outbox.c.amount).where(schema.outbox.c.rider_id == "R016")
        ).scalars().all()
    assert amounts == [425]
    assert client.get("/ops/pending").json() == []


def test_reject_closes_without_payout(client) -> None:
    _reset()
    _raise_approval(client)
    pid = client.get("/ops/pending").json()[0]["id"]

    resp = client.post(f"/ops/reject/{pid}", auth=AUTH)
    assert resp.status_code == 200 and "reject" in resp.text.lower()

    with session_scope() as s:
        amounts = s.execute(
            select(schema.outbox.c.amount).where(schema.outbox.c.rider_id == "R016")
        ).scalars().all()
    assert amounts == []  # no payout queued
    assert client.get("/ops/pending").json() == []


def test_approve_is_idempotent(client) -> None:
    _reset()
    _raise_approval(client)
    pid = client.get("/ops/pending").json()[0]["id"]
    client.post(f"/ops/approve/{pid}", auth=AUTH)
    # Approving again (already resolved) must not create a second payout.
    client.post(f"/ops/approve/{pid}", auth=AUTH)
    with session_scope() as s:
        amounts = s.execute(
            select(schema.outbox.c.amount).where(schema.outbox.c.rider_id == "R016")
        ).scalars().all()
    assert amounts == [425]
