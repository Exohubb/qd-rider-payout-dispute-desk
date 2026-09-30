"""
evals.scoring
=============

How a conversation's REAL end state is measured, using only the public interface
plus the PaySwift ledger - so the same scoring works against any implementation.

  - payout: the change in the PaySwift ledger for the rider while the case runs.
    We snapshot the rider's payout ids before, replay the turns, then poll the
    ledger until it stops changing (the worker pays asynchronously, and PaySwift
    is deliberately slow/flaky), and sum the NEW entries. This is the brief's
    "rupees that should reach the rider in PaySwift".
  - approval: NEW approval items for the rider in /ops/pending (by id).
  - escalation: whether a NEW escalation item appeared for the rider.
  - reply: facts are matched after normalising ₹/Rs/commas.
  - latency: each POST /messages must return within 10s (vendor retry window).

No-cross-rider check: the harness also confirms no OTHER rider's ledger changed
while a case ran.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

import httpx

# PaySwift is deliberately flaky (503/504/8s-slow) and the worker retries with
# backoff, so give a payout generous time to land before judging it missing.
LEDGER_STABLE_POLLS = 3       # consecutive unchanged polls => stable
LEDGER_POLL_INTERVAL = 0.7
LEDGER_TIMEOUT_S = 60.0       # worst case: several 503s + an 8s slow + backoff
OUR_PREFIX = "qd:v1"
MAX_REPLY_LATENCY_S = 10.0


@dataclass
class CaseResult:
    case_id: str
    passed: bool
    payout: int
    approval: int | None
    escalated: bool
    reasons: list[str] = field(default_factory=list)
    max_latency: float = 0.0


def rider_payouts(payswift_url: str, rider_id: str) -> list[dict]:
    """Our-prefixed ledger entries for a rider (empty on any error)."""
    try:
        resp = httpx.get(
            f"{payswift_url.rstrip('/')}/v1/payouts",
            params={"rider_id": rider_id},
            timeout=8.0,
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
    except httpx.HTTPError:
        return []
    return [p for p in data if str(p.get("reference", "")).startswith(OUR_PREFIX)]


def wait_for_stable_ledger(
    payswift_url: str,
    rider_id: str,
    baseline_ids: set[str],
    timeout_s: float = LEDGER_TIMEOUT_S,
    expect_payout: bool = False,
) -> list[dict]:
    """Poll the rider's ledger until the set of NEW payouts stops growing.

    When `expect_payout` is True we do NOT treat an empty ledger as "stable" -
    the worker may still be retrying a payout under PaySwift chaos/outage, so we
    keep polling until at least one payout appears (or the timeout). Otherwise a
    genuinely-zero case (explain/escalate) settles quickly.
    """
    deadline = time.time() + timeout_s
    stable = 0
    last_count = -1
    latest: list[dict] = []
    while time.time() < deadline:
        latest = [
            p for p in rider_payouts(payswift_url, rider_id)
            if p["payout_id"] not in baseline_ids
        ]
        if expect_payout and not latest:
            stable = 0  # keep waiting for the expected payout to land
        elif len(latest) == last_count:
            stable += 1
            if stable >= LEDGER_STABLE_POLLS:
                break
        else:
            stable = 0
        last_count = len(latest)
        time.sleep(LEDGER_POLL_INTERVAL)
    return latest


def pending_items(service_url: str) -> list[dict]:
    try:
        resp = httpx.get(f"{service_url.rstrip('/')}/ops/pending", timeout=8.0)
        resp.raise_for_status()
        return list(resp.json())
    except httpx.HTTPError:
        return []


def normalize(text: str) -> str:
    """Lower-case and strip currency/formatting so fact matching is robust."""
    return (
        text.lower()
        .replace("\u20b9", " ")
        .replace("rs.", " ")
        .replace("rs", " ")
        .replace(",", "")
    )


def reply_has_fact(replies: list[str], fact: str) -> bool:
    joined = normalize(" ".join(replies))
    return normalize(str(fact)) in joined
