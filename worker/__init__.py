"""
worker
======

Background worker process that lives in its own container but shares the app
image and codebase.

Responsibilities (built in the PaySwift step):
  - Drain the payout outbox: send queued payouts to PaySwift with a fixed
    idempotency key so retries never double-pay.
  - Apply the retry policy for PaySwift's failure modes (503 / 504 / slow /
    429 account-block) using a Redis-backed token bucket and circuit breaker.
  - Reconcile our record of payouts against the PaySwift ledger.

Keeping this out of the request path means /messages can answer within the
vendor's ~10s window while money movement happens durably in the background.
"""
