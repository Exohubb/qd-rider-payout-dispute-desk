"""
app.payswift.client
===================

Low-level HTTP client for the PaySwift sandbox. Its whole job is to turn the
provider's many response shapes into ONE small, safe result type so the sender
and worker never branch on raw status codes or guess whether money moved.

Result classification (measured behaviour, terminal-output 07-13):

  201 Created / 200 (idempotent replay)      -> COMMITTED  (money moved once)
  400 invalid_amount/rider/json              -> INVALID    (permanent; ops)
  409 idempotency_key_reused                 -> KEY_CONFLICT (permanent; ops)
  409 request_in_progress                    -> IN_PROGRESS (retry shortly)
  429 account_blocked                        -> RATE_LIMITED (back off ~60s)
  503 service_unavailable                    -> TRANSIENT   (safe retry)
  504 gateway_timeout                        -> UNKNOWN     (MAY have committed;
  network timeout / connection error         -> UNKNOWN      retry SAME key only)

The critical safety rule: an UNKNOWN result may already have moved money, so it
must only ever be retried with the SAME Idempotency-Key. That is enforced by the
sender/worker, which always reuse the dispute's fixed key.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from app.config import settings


class ResultKind(StrEnum):
    COMMITTED = "committed"  # payout exists at PaySwift (created or replayed)
    INVALID = "invalid"  # permanent client error; do not retry, send to ops
    KEY_CONFLICT = "key_conflict"  # idempotency key reused with a different body
    IN_PROGRESS = "in_progress"  # same key still processing; retry shortly
    RATE_LIMITED = "rate_limited"  # account temporarily blocked; back off
    TRANSIENT = "transient"  # 503; safe to retry
    UNKNOWN = "unknown"  # 504/timeout; MAY have committed; retry same key


@dataclass(frozen=True, slots=True)
class PayoutResult:
    kind: ResultKind
    status_code: int | None
    payout_id: str | None = None
    amount: int | None = None
    reference: str | None = None
    message: str | None = None
    raw: dict[str, Any] | None = None

    @property
    def committed(self) -> bool:
        return self.kind == ResultKind.COMMITTED

    @property
    def retryable(self) -> bool:
        return self.kind in (
            ResultKind.TRANSIENT,
            ResultKind.UNKNOWN,
            ResultKind.IN_PROGRESS,
        )


class PaySwiftClient:
    """Thin sync HTTP wrapper around the PaySwift payouts API."""

    def __init__(self, base_url: str | None = None, timeout_seconds: float = 12.0) -> None:
        self.base_url = (base_url or settings.payswift_base_url).rstrip("/")
        # Read timeout must exceed PaySwift's ~8s slow path so a slow-but-OK
        # response is not misread as a timeout; connect timeout stays short.
        self._timeout = httpx.Timeout(timeout_seconds, connect=5.0)

    def create_payout(
        self, *, rider_id: str, amount: int, reference: str, idempotency_key: str
    ) -> PayoutResult:
        """POST a payout. Always pass a fixed Idempotency-Key so retries are safe."""
        try:
            resp = httpx.post(
                f"{self.base_url}/v1/payouts",
                json={"rider_id": rider_id, "amount": amount, "reference": reference},
                headers={"Idempotency-Key": idempotency_key},
                timeout=self._timeout,
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            # No response at all: the request MAY have committed. Treat as UNKNOWN
            # so the caller retries with the same key rather than paying again.
            return PayoutResult(kind=ResultKind.UNKNOWN, status_code=None, message=str(exc))

        return self._classify(resp)

    def list_payouts(self, rider_id: str | None = None) -> list[dict[str, Any]]:
        """GET the ledger (optionally filtered). Used for reconciliation.

        GETs are not rate-limited by PaySwift, so this is always safe to call.
        """
        params = {"rider_id": rider_id} if rider_id else None
        resp = httpx.get(f"{self.base_url}/v1/payouts", params=params, timeout=self._timeout)
        resp.raise_for_status()
        return list(resp.json().get("data", []))

    def health(self) -> bool:
        try:
            resp = httpx.get(f"{self.base_url}/health", timeout=5.0)
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def _classify(self, resp: httpx.Response) -> PayoutResult:
        code = resp.status_code
        try:
            body = resp.json()
        except ValueError:
            body = {}

        if code in (200, 201):
            return PayoutResult(
                kind=ResultKind.COMMITTED,
                status_code=code,
                payout_id=body.get("payout_id"),
                amount=body.get("amount"),
                reference=body.get("reference"),
                raw=body,
            )

        error = body.get("error")
        if code == 429:
            return PayoutResult(ResultKind.RATE_LIMITED, code, message=error, raw=body)
        if code == 503:
            return PayoutResult(ResultKind.TRANSIENT, code, message=error, raw=body)
        if code == 504:
            return PayoutResult(ResultKind.UNKNOWN, code, message=error, raw=body)
        if code == 409:
            if error == "request_in_progress":
                return PayoutResult(ResultKind.IN_PROGRESS, code, message=error, raw=body)
            return PayoutResult(ResultKind.KEY_CONFLICT, code, message=error, raw=body)
        if code == 400:
            return PayoutResult(ResultKind.INVALID, code, message=error, raw=body)

        # Any other 5xx is transient; any other 4xx is permanent.
        kind = ResultKind.TRANSIENT if 500 <= code < 600 else ResultKind.INVALID
        return PayoutResult(kind, code, message=error, raw=body)
