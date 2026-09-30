"""
app.ops.actions
==============

The server-side effects of an ops decision, kept out of the route handlers so
they are easy to test.

  approve_pending: for an APPROVAL item, re-derive the payout from the dispute
      and queue it on the SAME idempotent outbox the agent uses (so the worker
      pays it, and a double-click or re-approval can never pay twice). For an
      ESCALATION item, approval just acknowledges/closes it. The pending item is
      marked approved.
  reject_pending: closes the item as rejected and marks the dispute rejected;
      no money moves.

Idempotency: the payout uses build_idempotency_key(dispute_key), identical to
the auto-pay path, so PaySwift collapses any duplicate to the original payout.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from app.db import repo
from app.payswift.reference import build_idempotency_key, build_reference


def approve_pending(session: Session, pending_id: int, *, by: str) -> dict[str, Any]:
    """Approve a pending item. Returns a small result dict for the UI."""
    item = repo.get_pending(session, pending_id)
    if item is None or item["status"] != "pending":
        return {"ok": False, "message": "Item not found or already resolved."}

    if item["type"] == "approval" and item.get("amount"):
        dispute = _dispute_for(session, item) or {}
        dispute_key = dispute.get("dispute_key") or f"{item['rider_id']}:pending={pending_id}"
        bd = dispute.get("day") or datetime.now(tz=UTC).date()
        repo.enqueue_payout(
            session,
            rider_id=item["rider_id"],
            amount=int(item["amount"]),
            reference=build_reference(item["rider_id"], dispute_key, bd),
            idempotency_key=build_idempotency_key(dispute_key),
            dispute_id=item.get("dispute_id"),
        )
        if item.get("dispute_id"):
            repo.update_dispute(session, item["dispute_id"], status="pending_payment")
        message = f"Approved: ₹{item['amount']} queued for payout."
    else:
        if item.get("dispute_id"):
            repo.update_dispute(session, item["dispute_id"], status="resolved")
        message = "Escalation resolved."

    repo.resolve_pending(session, pending_id, status="approved", resolved_by=by)
    repo.add_trace(
        session, item["rider_id"], "decision", "ops_approved",
        input={"pending_id": pending_id, "type": item["type"]},
        output={"amount": item.get("amount"), "by": by},
    )
    return {"ok": True, "message": message}


def reject_pending(session: Session, pending_id: int, *, by: str) -> dict[str, Any]:
    """Reject a pending item: close it, mark the dispute rejected, no payout."""
    item = repo.get_pending(session, pending_id)
    if item is None or item["status"] != "pending":
        return {"ok": False, "message": "Item not found or already resolved."}
    if item.get("dispute_id"):
        repo.update_dispute(session, item["dispute_id"], status="rejected")
    repo.resolve_pending(session, pending_id, status="rejected", resolved_by=by)
    repo.add_trace(
        session, item["rider_id"], "decision", "ops_rejected",
        input={"pending_id": pending_id, "type": item["type"]},
        output={"by": by},
    )
    return {"ok": True, "message": "Rejected."}


def _dispute_for(session: Session, item: dict[str, Any]) -> dict[str, Any] | None:
    if not item.get("dispute_id"):
        return None
    for d in repo.open_disputes(session, item["rider_id"]):
        if d["id"] == item["dispute_id"]:
            return d
    return None
