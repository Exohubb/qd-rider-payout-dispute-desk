"""
app.payswift.reconcile
======================

Reconciliation against the PaySwift ledger, which the brief names as the source
of truth ("We reconcile against PaySwift, not against your database").

Two uses:
  - our_payouts(client, rider_id): the payouts WE created for a rider, keyed by
    dispute (read from the reference prefix). Used to answer "kab tak aayega?"
    and to compute the real paid-out total for a rider.
  - find_missing(session, client, rider_id): outbox rows we marked "sent" that
    are NOT in the ledger - a genuine mismatch that must go to a human rather
    than be silently re-paid.

GET requests are not rate-limited by PaySwift, so reconciliation is always safe
to run.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import schema
from app.payswift.client import PaySwiftClient
from app.payswift.reference import has_our_prefix, parse_reference


def our_payouts(client: PaySwiftClient, rider_id: str) -> list[dict[str, Any]]:
    """Ledger payouts for a rider that carry OUR reference prefix."""
    return [p for p in client.list_payouts(rider_id) if has_our_prefix(p.get("reference"))]


def paid_total(client: PaySwiftClient, rider_id: str) -> int:
    """Total rupees actually paid to a rider by us, from the ledger."""
    return sum(int(p.get("amount", 0)) for p in our_payouts(client, rider_id))


def dispute_keys_paid(client: PaySwiftClient, rider_id: str) -> set[str]:
    """The set of dispute keys already paid for a rider, per the ledger."""
    keys: set[str] = set()
    for p in our_payouts(client, rider_id):
        fields = parse_reference(p.get("reference", ""))
        if "dispute" in fields:
            keys.add(fields["dispute"])
    return keys


def find_missing(session: Session, client: PaySwiftClient, rider_id: str) -> list[dict[str, Any]]:
    """Outbox rows marked 'sent' whose reference is absent from the ledger.

    A non-empty result means our DB and PaySwift disagree; the caller escalates
    rather than paying again.
    """
    sent_rows = session.execute(
        select(schema.outbox).where(
            schema.outbox.c.rider_id == rider_id, schema.outbox.c.status == "sent"
        )
    ).mappings().all()
    ledger_refs = {p.get("reference") for p in our_payouts(client, rider_id)}
    return [dict(r) for r in sent_rows if r["reference"] not in ledger_refs]
