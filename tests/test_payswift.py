"""
tests.test_payswift
==================

Covers the money-movement layer without touching the real PaySwift sandbox, by
driving the sender/worker with a fake client that returns canned results:

  - reference: build/parse + prefix detection.
  - rate limiter: window enforcement + circuit breaker.
  - sender: the decision table (each PaySwift result -> SENT/RETRY/NEEDS_OPS),
    including the safety rule that a rate-limit trips the breaker and a
    permanent error goes to ops.
  - worker.drain_once: a COMMITTED result marks the row sent, records the payout
    id, flips the dispute to paid and writes a trace step; NEEDS_OPS raises an
    ops escalation; a transient result keeps the row pending with backoff.

A live end-to-end run against the real sandbox is exercised separately via
docker compose.
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.db import repo
from app.db.engine import init_db, make_engine
from app.payswift.client import PayoutResult, ResultKind
from app.payswift.ratelimit import InMemoryRateLimiter
from app.payswift.reference import (
    build_idempotency_key,
    build_reference,
    has_our_prefix,
    parse_reference,
)
from app.payswift.sender import SendAction, send_once
from app.payswift.worker import drain_once

# --- fakes -----------------------------------------------------------------


class FakeClient:
    """Returns queued PayoutResults; records the calls it received."""

    def __init__(self, results: list[PayoutResult]) -> None:
        self._results = list(results)
        self.calls: list[dict] = []

    def create_payout(self, **kwargs) -> PayoutResult:
        self.calls.append(kwargs)
        return self._results.pop(0)


class AlwaysBlockedLimiter(InMemoryRateLimiter):
    def acquire(self) -> bool:  # never allow a send
        return False


# --- reference --------------------------------------------------------------


def test_reference_roundtrip() -> None:
    ref = build_reference("R003", "R003:day=2026-09-20", date(2026, 9, 20))
    assert has_our_prefix(ref)
    fields = parse_reference(ref)
    assert fields["rider"] == "R003"
    assert fields["dispute"] == "R003:day=2026-09-20"
    assert fields["bd"] == "2026-09-20"
    assert not has_our_prefix("someone-elses-ref")


def test_idempotency_key_stable() -> None:
    a = build_idempotency_key("R003:day=2026-09-20")
    b = build_idempotency_key("R003:day=2026-09-20")
    c = build_idempotency_key("R003:day=2026-09-21")
    assert a == b and a != c and a.startswith("qd-")


# --- rate limiter -----------------------------------------------------------


def test_rate_limiter_window() -> None:
    rl = InMemoryRateLimiter(limit=3, window_s=100)
    assert [rl.acquire() for _ in range(4)] == [True, True, True, False]


def test_rate_limiter_breaker() -> None:
    rl = InMemoryRateLimiter(limit=10, window_s=100)
    rl.trip_breaker(60)
    assert rl.blocked_for() > 0
    assert rl.acquire() is False


# --- sender decision table --------------------------------------------------


def _send(kind: ResultKind, *, limiter=None, attempts=0):
    client = FakeClient(
        [PayoutResult(kind=kind, status_code=1, payout_id="pout_x", message=str(kind))]
    )
    limiter = limiter or InMemoryRateLimiter(limit=100, window_s=100)
    return send_once(
        client, limiter, rider_id="R003", amount=25, reference="r", idempotency_key="k",
        attempts=attempts,
    )


def test_sender_committed() -> None:
    out = _send(ResultKind.COMMITTED)
    assert out.action == SendAction.SENT and out.payout_id == "pout_x"


def test_sender_rate_limited_trips_breaker() -> None:
    out = _send(ResultKind.RATE_LIMITED)
    assert out.action == SendAction.RETRY and out.breaker_s >= 60


@pytest.mark.parametrize("kind", [ResultKind.TRANSIENT, ResultKind.UNKNOWN, ResultKind.IN_PROGRESS])
def test_sender_retryable(kind) -> None:
    out = _send(kind)
    assert out.action == SendAction.RETRY and out.delay_s > 0


@pytest.mark.parametrize("kind", [ResultKind.INVALID, ResultKind.KEY_CONFLICT])
def test_sender_permanent(kind) -> None:
    assert _send(kind).action == SendAction.NEEDS_OPS


def test_sender_gated_when_blocked_makes_no_call() -> None:
    client = FakeClient([])  # empty: a call would raise IndexError
    out = send_once(
        client, AlwaysBlockedLimiter(), rider_id="R003", amount=25, reference="r",
        idempotency_key="k", attempts=0,
    )
    assert out.action == SendAction.RETRY and out.attempted is False
    assert client.calls == []  # never hit PaySwift


# --- worker drain -----------------------------------------------------------


@pytest.fixture()
def session() -> Session:
    eng = make_engine("sqlite://")
    init_db(eng)
    with sessionmaker(bind=eng, expire_on_commit=False)() as s:
        yield s


def _queue_payout(session: Session, key: str = "k1") -> int:
    did = repo.create_dispute(
        session, rider_id="R003", scope="day", category="surge", day=date(2026, 9, 20), owed=25
    )
    repo.enqueue_payout(
        session, rider_id="R003", amount=25, reference="qd:v1;dispute=d", idempotency_key=key,
        dispute_id=did,
    )
    return did


def test_drain_committed_marks_sent_and_traces(session) -> None:
    _queue_payout(session)
    client = FakeClient([PayoutResult(ResultKind.COMMITTED, 201, payout_id="pout_1", amount=25)])
    limiter = InMemoryRateLimiter(limit=100, window_s=100)
    assert drain_once(session, client, limiter) == 1
    assert repo.claim_pending_outbox(session) == []  # no longer pending
    assert repo.open_disputes(session, "R003")[0]["status"] == "paid"
    trace = repo.get_trace(session, "R003")
    assert any(
        s["name"] == "payswift_payout" and s["output"]["payout_id"] == "pout_1" for s in trace
    )


def test_drain_needs_ops_raises_escalation(session) -> None:
    _queue_payout(session)
    client = FakeClient([PayoutResult(ResultKind.INVALID, 400, message="invalid_amount")])
    drain_once(session, client, InMemoryRateLimiter())
    pending = repo.list_pending(session)
    assert len(pending) == 1 and pending[0]["type"] == "escalation"


def test_drain_transient_keeps_pending_with_backoff(session) -> None:
    _queue_payout(session)
    client = FakeClient([PayoutResult(ResultKind.TRANSIENT, 503, message="service_unavailable")])
    drain_once(session, client, InMemoryRateLimiter())
    # Row is still pending but scheduled for the future, so not immediately due.
    assert repo.claim_pending_outbox(session) == []
    from sqlalchemy import select

    from app.db import schema

    row = session.execute(select(schema.outbox)).mappings().first()
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert row["next_attempt_at"] is not None
