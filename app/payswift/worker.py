"""
app.payswift.worker
==================

The outbox drain: the durable step that actually moves money. Kept out of the
request path so /messages can answer within the vendor's ~10s window while
payouts complete reliably in the background.

drain_once() claims due payout rows and, for each, runs a single send attempt
via app.payswift.sender and records the result:
  - SENT      -> mark the row sent, stamp the PaySwift payout id, mark the
                dispute paid, and add a trace step for the rider.
  - RETRY     -> bump attempts, schedule next_attempt_at, (trip the shared
                breaker on a 429), leave the row pending.
  - NEEDS_OPS -> mark the row needs_ops and raise an ops escalation so a human
                reconciles (permanent PaySwift error / key conflict).

This function is deliberately synchronous and transactional per call so it is
easy to unit-test with a fake client, and safe to run from a simple loop
(worker.main) or on demand (tests).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.orm import Session

from app.db import repo
from app.payswift.client import PaySwiftClient
from app.payswift.ratelimit import RateLimiter
from app.payswift.sender import SendAction, send_once


def drain_once(
    session: Session,
    client: PaySwiftClient,
    limiter: RateLimiter,
    *,
    limit: int = 10,
) -> int:
    """Process up to `limit` due outbox rows. Returns how many were touched."""
    rows = repo.claim_pending_outbox(session, limit=limit)
    for row in rows:
        _process_row(session, client, limiter, row)
    return len(rows)


def _process_row(
    session: Session, client: PaySwiftClient, limiter: RateLimiter, row: dict
) -> None:
    outcome = send_once(
        client,
        limiter,
        rider_id=row["rider_id"],
        amount=row["amount"],
        reference=row["reference"],
        idempotency_key=row["idempotency_key"],
        attempts=row["attempts"],
    )

    if outcome.action == SendAction.SENT:
        repo.mark_outbox(
            session,
            row["id"],
            status="sent",
            payswift_payout_id=outcome.payout_id,
            increment_attempts=outcome.attempted,
        )
        if row.get("dispute_id"):
            repo.update_dispute(session, row["dispute_id"], status="paid")
        repo.add_trace(
            session,
            row["rider_id"],
            "tool_call",
            "payswift_payout",
            input={"amount": row["amount"], "reference": row["reference"]},
            output={"payout_id": outcome.payout_id, "status": "processed"},
        )
        return

    if outcome.action == SendAction.NEEDS_OPS:
        repo.mark_outbox(
            session, row["id"], status="needs_ops", last_error=outcome.error,
            increment_attempts=outcome.attempted,
        )
        repo.add_pending(
            session,
            rider_id=row["rider_id"],
            item_type="escalation",
            reason=f"payout could not be completed ({outcome.error}); manual review",
            dispute_id=row.get("dispute_id"),
        )
        repo.add_trace(
            session,
            row["rider_id"],
            "error",
            "payswift_payout_failed",
            input={"amount": row["amount"], "reference": row["reference"]},
            output={"error": outcome.error},
        )
        return

    # RETRY: schedule the next attempt and optionally trip the shared breaker.
    if outcome.breaker_s > 0:
        limiter.trip_breaker(outcome.breaker_s)
    next_at = datetime.now(tz=UTC) + timedelta(seconds=max(0.0, outcome.delay_s))
    repo.mark_outbox(
        session,
        row["id"],
        status="pending",
        last_error=outcome.error,
        increment_attempts=outcome.attempted,
        next_attempt_at=next_at,
    )
