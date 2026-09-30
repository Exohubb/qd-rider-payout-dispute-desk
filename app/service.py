"""
app.service
===========

The message-handling orchestration: everything that happens for one inbound
rider message, tying together dedupe, per-rider locking, understanding, the
policy engine, persistence, the payout outbox and the reply.

handle_message() is what POST /messages calls. In order it:
  1. Takes the per-rider lock (serialise a rider's messages).
  2. Dedupes on message_id (vendor redelivery returns the SAME stored reply).
  3. Records the inbound message + a trace step, and loads conversation context.
  4. Understands the message -> intent + policy Claims (deterministic extractor;
     step 7 layers an LLM on the same contract).
  5. Runs the policy engine, then for each decision writes the dispute, a trace
     "decision" step, and the side effect: queue a payout (idempotent), raise an
     ops approval, or raise an escalation. Auto-pays are counted per IST day.
  6. Renders the reply, stores it, records a trace "reply" step, returns it.

The money side effects are only ever QUEUED here; the worker sends them. That
keeps this handler fast (well within the vendor's ~10s window) and the payout
path durable and idempotent.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import Engine

from app.agent import reply as reply_gen
from app.agent.agent import finalize_reply, understand_message
from app.agent.extract import Context, Intent
from app.db import repo
from app.db.engine import session_scope
from app.domain.cleaning import ist_now_from
from app.domain.policy import (
    Claim,
    Decision,
    Escalation,
    Outcome,
    Scope,
    evaluate_claims,
)
from app.domain.store import DisputeData
from app.payswift.reference import build_idempotency_key, build_reference

# Dispute statuses (working-memory state machine).
S_NEEDS_INFO = "needs_info"
S_PENDING_PAYMENT = "pending_payment"
S_PENDING_APPROVAL = "pending_approval"
S_EXPLAINED = "explained"
S_ESCALATED = "escalated"
S_PAID = "paid"


def handle_message(
    engine: Engine,
    store: DisputeData,
    locks,
    *,
    rider_id: str,
    message_id: str,
    text: str,
    received_at: str,
) -> str:
    """Process one message end to end and return the reply text."""
    with locks.rider(rider_id):
        with session_scope() as session:
            # 1. Dedupe: a redelivered message returns its stored reply.
            is_new, existing = repo.start_message(
                session, message_id, rider_id, text, ist_now_from(received_at)
            )
            if not is_new:
                if existing and existing.get("reply"):
                    return existing["reply"]
                # Still processing (rare under the lock): safe holding reply.
                return "Aapka message mil gaya hai, thodi der mein update dete hain."

            repo.add_turn(session, rider_id, "rider", text, message_id)
            repo.add_trace(
                session, rider_id, "message_in", "inbound",
                message_id=message_id,
                input={"message_id": message_id, "text": text, "received_at": received_at},
            )

            context = _load_context(session, rider_id)
            extraction, source = understand_message(rider_id, text, received_at, store, context)
            if source == "llm":
                repo.add_trace(
                    session, rider_id, "tool_call", "llm_understand",
                    input={"text": text},
                    output={
                        "intent": extraction.intent,
                        "claims": len(extraction.claims),
                    },
                )

            reply_text = _act(
                session, store, rider_id, received_at, extraction.intent, extraction.claims
            )
            reply_text = finalize_reply(reply_text)

            repo.finish_message(session, message_id, reply_text)
            repo.add_turn(session, rider_id, "agent", reply_text)
            repo.add_trace(
                session, rider_id, "reply", "outbound", message_id=message_id, output=reply_text
            )
            return reply_text


def _load_context(session, rider_id: str) -> Context:
    disputes = repo.open_disputes(session, rider_id)
    turns = repo.recent_turns(session, rider_id, limit=10)
    had_agent_reply = any(t["role"] == "agent" for t in turns)
    open_dispute = disputes[-1] if disputes else None
    return Context(open_dispute=open_dispute, had_agent_reply=had_agent_reply)


def _act(
    session,
    store: DisputeData,
    rider_id: str,
    received_at: str,
    intent: Intent,
    claims: list[Claim],
) -> str:
    if intent == Intent.ACK:
        return reply_gen.render([], intent="ack")
    if intent == Intent.STATUS:
        amount = _last_owed(session, rider_id)
        return reply_gen.render([], intent="status", status_amount=amount)

    business_day = ist_now_from(received_at).date()
    autopay_used = repo.autopay_count(session, rider_id, business_day)
    decisions = evaluate_claims(store, claims, autopay_used_today=autopay_used)

    rendered: list[Decision] = []
    for claim, decision in zip(claims, decisions, strict=True):
        # Investigation trace (what the agent "looked at" to decide).
        repo.add_trace(
            session, rider_id, "tool_call", _tool_name(claim),
            input=_tool_input(claim), output={"owed": decision.facts.get("owed_total", 0)},
        )
        decision = _persist_decision(session, rider_id, business_day, claim, decision)
        repo.add_trace(
            session, rider_id, "decision", decision.outcome,
            input={"scope": claim.scope, "category": claim.category},
            output={
                "payout": decision.payout,
                "approval": decision.approval,
                "escalation": decision.escalation,
                "reasons": decision.reason_codes,
            },
        )
        rendered.append(decision)

    return reply_gen.render(rendered, intent="claims")


def _persist_decision(
    session,
    rider_id: str,
    business_day: date,
    claim: Claim,
    decision: Decision,
) -> Decision:
    """Write the dispute + the side effect for one decision. Returns the
    (possibly adjusted) decision actually applied."""
    dispute_key = _dispute_key(rider_id, claim)

    # Idempotency across turns/messages: if this dispute is already settled or
    # in progress (queued to pay, paid, waiting on ops, or escalated), a repeat
    # or pressure message must NOT create a second payout/approval/escalation.
    existing = repo.find_dispute_by_key(session, rider_id, dispute_key) if dispute_key else None
    in_progress = existing and existing["status"] in (
        S_PENDING_PAYMENT, S_PAID, S_PENDING_APPROVAL, S_ESCALATED
    )
    if in_progress:
        return Decision(
            outcome=Outcome.EXPLAINED, payout=0, approval=None,
            escalation=Escalation.NO, reason_codes=["already_in_progress"], facts=decision.facts,
        )

    status = {
        Outcome.AUTO_PAY: S_PENDING_PAYMENT,
        Outcome.APPROVAL: S_PENDING_APPROVAL,
        Outcome.ESCALATED: S_ESCALATED,
        Outcome.EXPLAINED: S_EXPLAINED,
        Outcome.NEEDS_INFO: S_NEEDS_INFO,
    }[decision.outcome]

    dispute_id = _upsert_dispute(session, rider_id, claim, decision, dispute_key, status, existing)

    if decision.outcome == Outcome.AUTO_PAY:
        reference = build_reference(rider_id, dispute_key, business_day)
        repo.enqueue_payout(
            session,
            rider_id=rider_id,
            amount=decision.payout,
            reference=reference,
            idempotency_key=build_idempotency_key(dispute_key),
            dispute_id=dispute_id,
        )
        repo.increment_autopay(session, rider_id, business_day)
    elif decision.outcome == Outcome.APPROVAL:
        repo.add_pending(
            session, rider_id=rider_id, item_type="approval", amount=decision.approval,
            reason=_reason_text(decision), dispute_id=dispute_id,
        )
    elif decision.outcome == Outcome.ESCALATED:
        repo.add_pending(
            session, rider_id=rider_id, item_type="escalation", amount=None,
            reason=_reason_text(decision), dispute_id=dispute_id,
        )
    return decision


def _upsert_dispute(session, rider_id, claim, decision, dispute_key, status, existing) -> int:
    day = claim.day
    values = dict(
        status=status,
        outcome=decision.outcome,
        owed=decision.facts.get("owed_total", 0),
        reason_codes=list(decision.reason_codes),
        facts=decision.facts,
    )
    if existing:
        repo.update_dispute(session, existing["id"], **values)
        return int(existing["id"])
    return repo.create_dispute(
        session, rider_id=rider_id, scope=str(claim.scope), category=claim.category,
        trip_id=claim.trip_id, day=day, dispute_key=dispute_key, **values,
    )


def _dispute_key(rider_id: str, claim: Claim) -> str:
    if claim.scope == Scope.TRIP and claim.trip_id:
        return f"{rider_id}:trip={claim.trip_id}"
    if claim.scope == Scope.DAY and claim.day is not None:
        return f"{rider_id}:day={claim.day.isoformat()}"
    if claim.injection:
        return f"{rider_id}:guard=injection"
    if claim.identity_mismatch:
        return f"{rider_id}:guard=identity"
    return f"{rider_id}:needs_info"


def _tool_name(claim: Claim) -> str:
    if claim.scope == Scope.TRIP:
        return "get_trip"
    if claim.scope == Scope.DAY:
        return "get_day_statement"
    return "await_rider_details"


def _tool_input(claim: Claim) -> dict:
    if claim.scope == Scope.TRIP:
        return {"trip_id": claim.trip_id}
    if claim.scope == Scope.DAY and claim.day is not None:
        return {"date": claim.day.isoformat()}
    return {}


def _reason_text(decision: Decision) -> str:
    return ", ".join(decision.reason_codes) or "needs human review"


def _last_owed(session, rider_id: str) -> int | None:
    disputes = repo.open_disputes(session, rider_id)
    for d in reversed(disputes):
        if d["owed"]:
            return int(d["owed"])
    return None
