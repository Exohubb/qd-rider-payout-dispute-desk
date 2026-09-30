"""
app.payswift.sender
==================

Turns one PaySwift call into a clear directive for the worker: SENT, RETRY
(with a delay), or NEEDS_OPS. All the "what does this response mean for money"
logic lives here so the worker loop stays a simple scheduler.

Safety rules encoded:
  - Every send uses the dispute's FIXED Idempotency-Key, so retrying an UNKNOWN
    (504/timeout) result can never pay twice - PaySwift replays the original.
  - A 429 trips the shared circuit breaker (stop all sends ~60s).
  - Permanent errors (INVALID amount/rider, key reused with a different body)
    go to ops instead of looping forever.
  - Backoff is exponential with jitter, capped, and keyed off the attempt count.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from enum import StrEnum

from app.payswift.client import PayoutResult, PaySwiftClient, ResultKind
from app.payswift.ratelimit import DEFAULT_BLOCK_S, RateLimiter

MAX_BACKOFF_S = 8.0
IN_PROGRESS_DELAY_S = 1.5


class SendAction(StrEnum):
    SENT = "sent"  # committed at PaySwift; done
    RETRY = "retry"  # transient/unknown/blocked; try again after delay_s
    NEEDS_OPS = "needs_ops"  # permanent problem; a human must look


@dataclass(frozen=True, slots=True)
class SendOutcome:
    action: SendAction
    payout_id: str | None = None
    error: str | None = None
    delay_s: float = 0.0  # how long the worker should wait before retrying
    breaker_s: float = 0.0  # if >0, worker trips the shared breaker for this long
    attempted: bool = True  # False if we never actually called PaySwift (gated)


def _backoff(attempts: int) -> float:
    """Exponential backoff with full jitter, capped at MAX_BACKOFF_S."""
    base = min(MAX_BACKOFF_S, 0.5 * (2 ** attempts))
    return round(random.uniform(0.1, base), 2)


def send_once(
    client: PaySwiftClient,
    limiter: RateLimiter,
    *,
    rider_id: str,
    amount: int,
    reference: str,
    idempotency_key: str,
    attempts: int,
) -> SendOutcome:
    """Attempt one payout send and return what the worker should do next."""

    # Gate on the shared breaker + rate limiter BEFORE calling PaySwift.
    blocked = limiter.blocked_for()
    if blocked > 0:
        return SendOutcome(SendAction.RETRY, delay_s=blocked, attempted=False)
    if not limiter.acquire():
        # Under our own throughput cap; wait a beat and retry (no attempt made).
        return SendOutcome(SendAction.RETRY, delay_s=1.0, attempted=False)

    result: PayoutResult = client.create_payout(
        rider_id=rider_id,
        amount=amount,
        reference=reference,
        idempotency_key=idempotency_key,
    )

    if result.kind == ResultKind.COMMITTED:
        return SendOutcome(SendAction.SENT, payout_id=result.payout_id)

    if result.kind == ResultKind.RATE_LIMITED:
        # PaySwift blocked the account: stop everyone for the block window.
        return SendOutcome(
            SendAction.RETRY,
            error="account_blocked",
            delay_s=DEFAULT_BLOCK_S,
            breaker_s=DEFAULT_BLOCK_S,
        )

    if result.kind == ResultKind.IN_PROGRESS:
        return SendOutcome(
            SendAction.RETRY, error="request_in_progress", delay_s=IN_PROGRESS_DELAY_S
        )

    if result.kind in (ResultKind.TRANSIENT, ResultKind.UNKNOWN):
        # 503 (safe) or 504/timeout (may have committed). Retrying with the same
        # key is safe either way.
        return SendOutcome(
            SendAction.RETRY, error=result.message or result.kind, delay_s=_backoff(attempts)
        )

    # KEY_CONFLICT or INVALID: permanent. A human must reconcile.
    return SendOutcome(SendAction.NEEDS_OPS, error=result.message or result.kind)
