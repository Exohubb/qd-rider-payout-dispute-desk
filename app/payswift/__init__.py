"""
app.payswift
============

Everything that talks to the PaySwift payouts sandbox, and the machinery that
makes those calls safe under PaySwift's deliberately unreliable behaviour.

  client      - the low-level HTTP client (POST /v1/payouts, GET /v1/payouts).
                Classifies every response into a small result type so callers
                never branch on raw status codes.
  ratelimit   - a Redis-backed token bucket + circuit breaker shared across the
                app and worker processes, so we stay under PaySwift's rate cap
                and back off hard when it blocks the account.
  reference   - builds/parses the structured payout `reference` string that ties
                a PaySwift payout back to one dispute (used for reconciliation).
  sender      - orchestrates a single payout attempt: rate-limit gate -> send
                with a fixed Idempotency-Key -> interpret the result.

Observed PaySwift behaviour we defend against (measured, see terminal-output
07-13): ~15% 503 (safe retry), ~10% 8s slow, ~5% 504 AFTER committing the
payout (retry only with the same key!), >30 POST/10s => 429 account_blocked for
60s, idempotency replay => 200 with the original payout.
"""
