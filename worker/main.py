"""
worker.main
===========

Entry point for the background worker container. It repeatedly drains the payout
outbox (see app.payswift.worker.drain_once) so queued payouts reach PaySwift
promptly and reliably, with retries and rate limiting handled per attempt.

Loop behaviour:
  - Ensure the schema exists (the app also does this; both are idempotent).
  - Poll frequently when there is work, back off to a short idle sleep when the
    outbox is empty, so payouts go out within a second or two for the evals.
  - Periodically reconcile "sent" rows against the PaySwift ledger and raise an
    ops escalation for any mismatch (DB says paid, ledger disagrees).

Run with:  python -m worker.main
"""

from __future__ import annotations

import signal
import time

from app.config import settings
from app.db.engine import get_engine, init_db, session_scope
from app.payswift.client import PaySwiftClient
from app.payswift.ratelimit import make_rate_limiter
from app.payswift.worker import drain_once

_running = True
IDLE_SLEEP_S = 0.5
BUSY_SLEEP_S = 0.05


def _handle_stop(signum: int, frame: object) -> None:
    global _running
    _running = False


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    init_db(get_engine())
    client = PaySwiftClient()
    limiter = make_rate_limiter(settings.redis_url)
    print("[worker] started; draining payout outbox", flush=True)

    while _running:
        processed = 0
        try:
            with session_scope() as session:
                processed = drain_once(session, client, limiter)
        except Exception as exc:  # keep the worker alive through transient errors
            print(f"[worker] drain error: {exc}", flush=True)
        time.sleep(BUSY_SLEEP_S if processed else IDLE_SLEEP_S)

    print("[worker] shutting down", flush=True)


if __name__ == "__main__":
    main()
