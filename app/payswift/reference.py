"""
app.payswift.reference
======================

The payout `reference` string that links a PaySwift payout to exactly one
dispute. PaySwift stores it verbatim, and reconciliation reads it back, so it is
our durable, human-readable idempotency anchor independent of our database.

Format (v1), semicolon-separated key=value:

    qd:v1;rider=R003;dispute=R003:day=2026-09-20;bd=2026-09-20

  rider    - canonical rider id
  dispute  - the dispute's natural key (stable across retries)
  bd       - business day (IST) the once-per-day rule was evaluated against

The Idempotency-Key sent to PaySwift is derived from the same dispute key, so a
retry of the same dispute always collides on PaySwift's side and never pays
twice. `has_our_prefix` lets reconciliation ignore payouts we did not create.
"""

from __future__ import annotations

import hashlib
from datetime import date

PREFIX = "qd:v1"


def build_reference(rider_id: str, dispute_key: str, business_day: date) -> str:
    """Compose the reference string stored on the PaySwift payout."""
    return f"{PREFIX};rider={rider_id};dispute={dispute_key};bd={business_day.isoformat()}"


def build_idempotency_key(dispute_key: str) -> str:
    """Deterministic Idempotency-Key for a dispute.

    A short, stable hash of the dispute key. Same dispute -> same key -> PaySwift
    replays the original payout instead of creating a new one.
    """
    digest = hashlib.sha256(dispute_key.encode()).hexdigest()[:24]
    return f"qd-{digest}"


def has_our_prefix(reference: str | None) -> bool:
    return bool(reference) and reference.startswith(PREFIX)  # type: ignore[union-attr]


def parse_reference(reference: str) -> dict[str, str]:
    """Parse a reference string back into its fields (best effort)."""
    parts = reference.split(";")
    out: dict[str, str] = {}
    for part in parts[1:]:  # skip the "qd:v1" tag
        if "=" in part:
            key, _, value = part.partition("=")
            out[key] = value
    return out
