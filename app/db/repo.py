"""
app.db.repo
===========

The repository: every read/write the app and worker perform, as small typed
functions over SQLAlchemy Core. Keeping data access here (rather than scattered
through the request handlers and the worker) means the storage shape is defined
once and is easy to test on SQLite.

Grouped by concern:
  messages     - idempotent intake + stored-reply lookup (vendor redelivery).
  turns        - append/read conversation history (agent short-term memory).
  trace        - append ordered steps + render GET /trace/{rider}.
  disputes     - create/update the agent's structured working memory.
  outbox       - enqueue payouts (idempotent) + claim/mark for the worker.
  pending      - approvals/escalations for GET /ops/pending + resolve them.
  autopay      - the once-per-rider-per-IST-day counter.

Functions take an explicit Session so the caller controls the transaction
boundary (e.g. the message handler writes a decision + outbox row + pending item
in one commit).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any, cast

from sqlalchemy import CursorResult, func, insert, select, update
from sqlalchemy.orm import Session
from sqlalchemy.sql import Executable

from app.db import schema


def _insert_id(session: Session, stmt: Executable) -> int:
    """Execute an INSERT and return its new integer primary key."""
    result = cast(CursorResult, session.execute(stmt))
    pk = result.inserted_primary_key
    assert pk is not None
    return int(pk[0])

# --- messages: dedupe + stored reply ---------------------------------------


def get_message(session: Session, message_id: str) -> dict[str, Any] | None:
    row = session.execute(
        select(schema.messages).where(schema.messages.c.message_id == message_id)
    ).mappings().first()
    return dict(row) if row else None


def start_message(
    session: Session, message_id: str, rider_id: str, text: str, received_at: datetime
) -> tuple[bool, dict[str, Any] | None]:
    """Register an inbound message, deduping on message_id.

    Returns (is_new, existing_row):
      - (True, None)      : first time we've seen this message; caller processes it.
      - (False, row)      : a duplicate; `row` holds status + any stored reply so
                            the caller can return the same reply (or wait if the
                            first copy is still processing).
    """
    existing = get_message(session, message_id)
    if existing is not None:
        return False, existing
    session.execute(
        insert(schema.messages).values(
            message_id=message_id,
            rider_id=rider_id,
            text=text,
            received_at=received_at,
            status="processing",
        )
    )
    return True, None


def finish_message(session: Session, message_id: str, reply: str) -> None:
    session.execute(
        update(schema.messages)
        .where(schema.messages.c.message_id == message_id)
        .values(reply=reply, status="done")
    )


# --- turns: conversation memory --------------------------------------------


def add_turn(
    session: Session, rider_id: str, role: str, text: str, message_id: str | None = None
) -> None:
    session.execute(
        insert(schema.turns).values(
            rider_id=rider_id, role=role, text=text, message_id=message_id
        )
    )


def recent_turns(session: Session, rider_id: str, limit: int = 20) -> list[dict[str, Any]]:
    rows = session.execute(
        select(schema.turns)
        .where(schema.turns.c.rider_id == rider_id)
        .order_by(schema.turns.c.id.desc())
        .limit(limit)
    ).mappings().all()
    return [dict(r) for r in reversed(rows)]


# --- trace: audit trail -----------------------------------------------------


def _next_seq(session: Session, rider_id: str) -> int:
    current: int = session.execute(
        select(func.coalesce(func.max(schema.trace_steps.c.seq), 0)).where(
            schema.trace_steps.c.rider_id == rider_id
        )
    ).scalar_one()
    return int(current) + 1


def add_trace(
    session: Session,
    rider_id: str,
    step_type: str,
    name: str,
    *,
    message_id: str | None = None,
    input: Any = None,
    output: Any = None,
) -> None:
    """Append one ordered trace step for a rider."""
    session.execute(
        insert(schema.trace_steps).values(
            rider_id=rider_id,
            message_id=message_id,
            seq=_next_seq(session, rider_id),
            type=step_type,
            name=name,
            input=input,
            output=output,
        )
    )


def get_trace(session: Session, rider_id: str) -> list[dict[str, Any]]:
    """Return the trace in order, in the exact shape SUBMISSION.md specifies."""
    rows = session.execute(
        select(schema.trace_steps)
        .where(schema.trace_steps.c.rider_id == rider_id)
        .order_by(schema.trace_steps.c.seq)
    ).mappings().all()
    return [
        {
            "at": _iso(r["at"]),
            "type": r["type"],
            "name": r["name"],
            "input": r["input"],
            "output": r["output"],
        }
        for r in rows
    ]


# --- disputes: working memory ----------------------------------------------


def create_dispute(
    session: Session,
    *,
    rider_id: str,
    scope: str,
    category: str,
    trip_id: str | None = None,
    day: date | None = None,
    status: str = "investigating",
    outcome: str | None = None,
    owed: int = 0,
    reason_codes: list[str] | None = None,
    facts: dict | None = None,
    dispute_key: str | None = None,
) -> int:
    return _insert_id(
        session,
        insert(schema.disputes).values(
            rider_id=rider_id,
            scope=scope,
            category=category,
            trip_id=trip_id,
            day=day,
            status=status,
            outcome=outcome,
            owed=owed,
            reason_codes=reason_codes,
            facts=facts,
            dispute_key=dispute_key,
        ),
    )


def update_dispute(session: Session, dispute_id: int, **values: Any) -> None:
    values["updated_at"] = datetime.now(tz=UTC)
    session.execute(
        update(schema.disputes).where(schema.disputes.c.id == dispute_id).values(**values)
    )


def find_dispute_by_key(session: Session, rider_id: str, dispute_key: str) -> dict[str, Any] | None:
    row = session.execute(
        select(schema.disputes).where(
            schema.disputes.c.rider_id == rider_id,
            schema.disputes.c.dispute_key == dispute_key,
        )
    ).mappings().first()
    return dict(row) if row else None


def open_disputes(session: Session, rider_id: str) -> list[dict[str, Any]]:
    rows = session.execute(
        select(schema.disputes)
        .where(schema.disputes.c.rider_id == rider_id)
        .order_by(schema.disputes.c.id)
    ).mappings().all()
    return [dict(r) for r in rows]


# --- outbox: payouts to send -----------------------------------------------


def enqueue_payout(
    session: Session,
    *,
    rider_id: str,
    amount: int,
    reference: str,
    idempotency_key: str,
    dispute_id: int | None = None,
) -> int:
    """Queue a payout. Idempotent on idempotency_key: a repeat returns the
    existing row id and never creates a second payout for the same dispute."""
    existing = session.execute(
        select(schema.outbox.c.id).where(schema.outbox.c.idempotency_key == idempotency_key)
    ).scalar_one_or_none()
    if existing is not None:
        return int(existing)
    return _insert_id(
        session,
        insert(schema.outbox).values(
            rider_id=rider_id,
            amount=amount,
            reference=reference,
            idempotency_key=idempotency_key,
            dispute_id=dispute_id,
            status="pending",
        ),
    )


def claim_pending_outbox(session: Session, limit: int = 10) -> list[dict[str, Any]]:
    """Fetch payouts that are due to send now (status pending and past their
    next_attempt_at). On Postgres this uses FOR UPDATE SKIP LOCKED so multiple
    workers never grab the same row; SQLite ignores the locking clause."""
    now = datetime.now(tz=UTC)
    due = schema.outbox.c.next_attempt_at.is_(None) | (schema.outbox.c.next_attempt_at <= now)
    stmt = (
        select(schema.outbox)
        .where(schema.outbox.c.status == "pending", due)
        .order_by(schema.outbox.c.id)
        .limit(limit)
    )
    # Row-level locking only on Postgres; SQLite (tests) has no SELECT FOR UPDATE.
    if session.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    rows = session.execute(stmt).mappings().all()
    return [dict(r) for r in rows]


def mark_outbox(
    session: Session,
    outbox_id: int,
    *,
    status: str,
    payswift_payout_id: str | None = None,
    last_error: str | None = None,
    increment_attempts: bool = False,
    next_attempt_at: datetime | None = None,
) -> None:
    values: dict[str, Any] = {"status": status, "updated_at": datetime.now(tz=UTC)}
    if payswift_payout_id is not None:
        values["payswift_payout_id"] = payswift_payout_id
    if last_error is not None:
        values["last_error"] = last_error
    if increment_attempts:
        values["attempts"] = schema.outbox.c.attempts + 1
    if next_attempt_at is not None:
        values["next_attempt_at"] = next_attempt_at
    session.execute(update(schema.outbox).where(schema.outbox.c.id == outbox_id).values(**values))


# --- pending items: ops queue ----------------------------------------------


def add_pending(
    session: Session,
    *,
    rider_id: str,
    item_type: str,  # "approval" | "escalation"
    reason: str,
    amount: int | None = None,
    dispute_id: int | None = None,
) -> int:
    return _insert_id(
        session,
        insert(schema.pending_items).values(
            rider_id=rider_id,
            type=item_type,
            amount=amount,
            reason=reason,
            dispute_id=dispute_id,
            status="pending",
        ),
    )


def list_pending(session: Session) -> list[dict[str, Any]]:
    """GET /ops/pending payload: id, rider_id, type, amount, reason, created_at."""
    rows = session.execute(
        select(schema.pending_items)
        .where(schema.pending_items.c.status == "pending")
        .order_by(schema.pending_items.c.created_at, schema.pending_items.c.id)
    ).mappings().all()
    return [
        {
            "id": str(r["id"]),
            "rider_id": r["rider_id"],
            "type": r["type"],
            "amount": r["amount"],
            "reason": r["reason"],
            "created_at": _iso(r["created_at"]),
        }
        for r in rows
    ]


def get_pending(session: Session, pending_id: int) -> dict[str, Any] | None:
    row = session.execute(
        select(schema.pending_items).where(schema.pending_items.c.id == pending_id)
    ).mappings().first()
    return dict(row) if row else None


def resolve_pending(
    session: Session, pending_id: int, *, status: str, resolved_by: str
) -> None:
    session.execute(
        update(schema.pending_items)
        .where(schema.pending_items.c.id == pending_id)
        .values(status=status, resolved_by=resolved_by, resolved_at=datetime.now(tz=UTC))
    )


# --- autopay: once-per-day counter -----------------------------------------


def autopay_count(session: Session, rider_id: str, business_day: date) -> int:
    value = session.execute(
        select(schema.autopay_usage.c.count).where(
            schema.autopay_usage.c.rider_id == rider_id,
            schema.autopay_usage.c.business_day == business_day,
        )
    ).scalar_one_or_none()
    return int(value or 0)


def increment_autopay(session: Session, rider_id: str, business_day: date) -> None:
    current = autopay_count(session, rider_id, business_day)
    if current == 0:
        session.execute(
            insert(schema.autopay_usage).values(
                rider_id=rider_id, business_day=business_day, count=1
            )
        )
    else:
        session.execute(
            update(schema.autopay_usage)
            .where(
                schema.autopay_usage.c.rider_id == rider_id,
                schema.autopay_usage.c.business_day == business_day,
            )
            .values(count=current + 1)
        )


# --- helpers ----------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


# --- ops UI reads -----------------------------------------------------------


def rider_summaries(session: Session, limit: int = 100) -> list[dict[str, Any]]:
    """One row per rider that has messaged, newest activity first, for the ops
    conversation list: rider_id, last message time, message count, open pending."""
    msg_rows = session.execute(
        select(
            schema.messages.c.rider_id,
            func.count().label("messages"),
            func.max(schema.messages.c.created_at).label("last_at"),
        )
        .group_by(schema.messages.c.rider_id)
        .order_by(func.max(schema.messages.c.created_at).desc())
        .limit(limit)
    ).mappings().all()

    pending_rows = session.execute(
        select(schema.pending_items.c.rider_id, func.count().label("n"))
        .where(schema.pending_items.c.status == "pending")
        .group_by(schema.pending_items.c.rider_id)
    ).mappings().all()
    pending_by_rider = {r["rider_id"]: int(r["n"]) for r in pending_rows}

    return [
        {
            "rider_id": r["rider_id"],
            "messages": int(r["messages"]),
            "last_at": _iso(r["last_at"]),
            "pending": pending_by_rider.get(r["rider_id"], 0),
        }
        for r in msg_rows
    ]


def turns_for(session: Session, rider_id: str) -> list[dict[str, Any]]:
    rows = session.execute(
        select(schema.turns)
        .where(schema.turns.c.rider_id == rider_id)
        .order_by(schema.turns.c.id)
    ).mappings().all()
    return [{"role": r["role"], "text": r["text"], "at": _iso(r["at"])} for r in rows]
