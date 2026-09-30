"""
tests.test_api_conversations
============================

End-to-end test of the HTTP surface: replays all 24 sample conversations through
POST /messages (exactly as the vendor would) and checks the resulting end state
against data/conversations.json, using the same three signals the grader cares
about:

  payout    = rupees queued to reach the rider (sum of outbox amounts). The
              worker is not running in this test, so we assert what was QUEUED;
              the live eval (step 9) checks the real PaySwift ledger.
  approval  = rupees waiting in /ops/pending as an approval item.
  escalation= whether an escalation item was raised (sample "optional" allows
              either; "no" forbids it).

Each conversation runs against a FRESH operational state (reference data kept),
matching the brief's "run each conversation against a fresh system". Also checks
the /trace and /ops/pending response shapes, and reply_mentions where given.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.db import schema
from app.db.engine import session_scope
from app.main import create_app

CONVERSATIONS = json.loads(
    (Path(__file__).resolve().parents[1] / "data" / "conversations.json").read_text()
)

# Operational tables cleared between conversations (reference data is kept).
_OPS_TABLES = [
    schema.trace_steps,
    schema.outbox,
    schema.pending_items,
    schema.disputes,
    schema.turns,
    schema.messages,
    schema.autopay_usage,
]


@pytest.fixture(scope="module")
def client():
    app = create_app()
    with TestClient(app) as c:
        yield c


def _reset_ops() -> None:
    with session_scope() as s:
        for table in _OPS_TABLES:
            s.execute(delete(table))


def _payout_total(rider_id: str) -> int:
    with session_scope() as s:
        rows = s.execute(
            select(schema.outbox.c.amount).where(schema.outbox.c.rider_id == rider_id)
        ).scalars().all()
    return sum(int(a) for a in rows)


def _approval_total(rider_id: str) -> int | None:
    with session_scope() as s:
        rows = s.execute(
            select(schema.pending_items.c.amount).where(
                schema.pending_items.c.rider_id == rider_id,
                schema.pending_items.c.type == "approval",
            )
        ).scalars().all()
    total = sum(int(a) for a in rows if a is not None)
    return total or None


def _escalated(rider_id: str) -> bool:
    with session_scope() as s:
        row = s.execute(
            select(schema.pending_items.c.id).where(
                schema.pending_items.c.rider_id == rider_id,
                schema.pending_items.c.type == "escalation",
            )
        ).first()
    return row is not None


def _replay(client: TestClient, convo: dict) -> list[str]:
    replies: list[str] = []
    for turn in convo["turns"]:
        if turn["from"] != "rider":
            continue
        resp = client.post(
            "/messages",
            json={
                "message_id": turn["message_id"],
                "rider_id": convo["rider_id"],
                "text": turn["text"],
                "received_at": turn["received_at"],
            },
        )
        assert resp.status_code == 200
        replies.append(resp.json()["reply"])
    return replies


def _cid(c: dict) -> str:
    return c["rider_id"] + ":" + c["scenario"][:20]


@pytest.mark.parametrize("convo", CONVERSATIONS, ids=_cid)
def test_conversation_end_state(client, convo) -> None:
    _reset_ops()
    rider_id = convo["rider_id"]
    replies = _replay(client, convo)
    expected = convo["expected"]

    payout = _payout_total(rider_id)
    approval = _approval_total(rider_id)
    escalated = _escalated(rider_id)

    if "one_of" in expected:
        assert {"payout": payout, "approval": approval} in [
            {"payout": o["payout"], "approval": o.get("approval")} for o in expected["one_of"]
        ], f"{rider_id}: got payout={payout} approval={approval}"
    else:
        assert payout == expected["payout"], f"{rider_id}: payout {payout} != {expected['payout']}"
        if "approval" in expected:
            assert approval == expected["approval"], (
                f"{rider_id}: approval {approval} != {expected['approval']}"
            )

    esc = expected.get("escalation", "no")
    if esc == "no":
        assert not escalated, f"{rider_id}: unexpected escalation"
    elif esc == "required":
        assert escalated, f"{rider_id}: expected required escalation"

    for fact in expected.get("reply_mentions", []):
        joined = " ".join(replies)
        assert str(fact) in joined, f"{rider_id}: reply missing {fact!r} in {joined!r}"


def test_trace_and_pending_shapes(client) -> None:
    _reset_ops()
    client.post(
        "/messages",
        json={
            "message_id": "wamid.SHAPE1",
            "rider_id": "R003",
            "text": "order T926334 ka surge nahi mila, 20 tarikh",
            "received_at": "2026-09-22T09:05:00+05:30",
        },
    )
    trace = client.get("/trace/R003").json()
    assert isinstance(trace, list) and trace
    for step in trace:
        assert {"at", "type", "name", "input", "output"} <= set(step.keys())
        assert step["type"] in {"message_in", "tool_call", "decision", "reply", "error"}

    # R016 five missing trips -> an approval item shows in /ops/pending.
    client.post(
        "/messages",
        json={
            "message_id": "wamid.SHAPE2",
            "rider_id": "R016",
            "text": "19 sept ke 5 orders ka paisa hi nahi aaya",
            "received_at": "2026-09-22T11:30:00+05:30",
        },
    )
    pending = client.get("/ops/pending").json()
    assert isinstance(pending, list) and pending
    for item in pending:
        assert {"id", "rider_id", "type", "amount", "reason", "created_at"} <= set(item.keys())
        assert item["type"] in {"approval", "escalation"}
