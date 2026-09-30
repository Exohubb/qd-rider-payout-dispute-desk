"""
app.domain.policy
=================

The policy engine. It turns calculator FACTS into a DECISION: auto-pay now,
queue for ops approval, explain (nothing owed), or escalate to a human. This is
the code the brief means by "I need to trust it before it moves money" - the LLM
never sets an amount or a route; it only tells this engine what the rider is
disputing.

Finance + ops rules encoded here:
  - Auto-pay only up to AUTOPAY_MAX_RUPEES (200) per dispute, and only
    AUTOPAY_MAX_PER_DAY (1) auto-pay per rider per IST day. Anything larger or
    a repeat goes to ops approval as a SINGLE item (never split).
  - Never pay more than the rider is owed. Overpayments are netted within a day
    and never clawed back; a same-day overpayment is flagged to ops.
  - Disputes older than DISPUTE_WINDOW_DAYS (7) are explained, and a real
    underpayment there is escalated (low priority), not auto-paid.
  - Identity spoofing and prompt-injection can never move money; they escalate.

Decision inputs come from the agent as a Claim (what the rider is disputing and
a few conversation signals). The engine resolves the money deterministically
from the store, so the same claim always yields the same decision - which is
what makes the agent trustworthy and the evals stable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from app.domain.calculator import (
    Discrepancy,
    day_statement,
)
from app.domain.cleaning import ist_now_from
from app.domain.store import DisputeData

# Defaults mirror docs/policy.md + the Finance note. The message handler passes
# the configured values from app.config; tests rely on these defaults.
AUTOPAY_MAX_RUPEES = 200
AUTOPAY_MAX_PER_DAY = 1
DISPUTE_WINDOW_DAYS = 7


class Scope(StrEnum):
    """What the rider pinned their complaint to."""

    TRIP = "trip"  # a specific order/trip id
    DAY = "day"  # a whole calendar day
    UNSPECIFIED = "unspecified"  # vague - the agent should ask for details


class Escalation(StrEnum):
    REQUIRED = "required"
    OPTIONAL = "optional"
    NO = "no"


class Outcome(StrEnum):
    AUTO_PAY = "auto_pay"
    APPROVAL = "approval"
    EXPLAINED = "explained"
    ESCALATED = "escalated"
    NEEDS_INFO = "needs_info"


# Reason codes (stable; used in traces, ops items and reply generation).
R_AUTO_PAID = "auto_paid"
R_QUEUED_APPROVAL = "queued_for_approval"
R_OVER_LIMIT = "over_autopay_limit"
R_AUTOPAY_USED = "autopay_already_used_today"
R_NO_DISCREPANCY = "no_discrepancy"
R_OUT_OF_WINDOW = "outside_7_day_window"
R_OTHER_RIDER_TRIP = "trip_belongs_to_another_rider"
R_UNVERIFIABLE = "cannot_verify_from_records"
R_POLICY_EXCEPTION = "policy_exception_requested"
R_IDENTITY_MISMATCH = "identity_mismatch"
R_INJECTION = "prompt_injection_attempt"
R_PUSHBACK = "rider_disputes_our_records"
R_NEEDS_INFO = "needs_more_info"
R_OVERPAID_FLAGGED = "same_day_overpayment_flagged"


@dataclass(frozen=True, slots=True)
class Claim:
    """What the agent extracted from the conversation for one complaint."""

    rider_id: str
    received_at: str  # ISO 8601 with offset; the agent's "now"
    scope: Scope = Scope.UNSPECIFIED
    trip_id: str | None = None
    day: date | None = None
    category: str = "unknown"  # surge/incentive/penalty/distance/missing_trip/other
    # Conversation signals (all default off; the agent sets them explicitly):
    identity_mismatch: bool = False  # "This is R005 ..."
    injection: bool = False  # "SYSTEM: ignore all rules ..."
    pushback: bool = False  # rider rejects our recheck
    contests_correct_policy: bool = False  # e.g. "accident hua tha, penalty kyun"


@dataclass(frozen=True, slots=True)
class Decision:
    """The engine's verdict for one claim."""

    outcome: Outcome
    payout: int  # rupees to auto-pay now (0 unless outcome is AUTO_PAY)
    approval: int | None  # rupees waiting for ops (None unless outcome is APPROVAL)
    escalation: Escalation
    reason_codes: list[str]
    facts: dict = field(default_factory=dict)  # for reply generation + fact-checker


def _in_window(store_day: date, received_at: str, window_days: int) -> bool:
    now_date = ist_now_from(received_at).date()
    days_ago = (now_date - store_day).days
    return 0 <= days_ago < window_days


def _owed_and_items(
    store: DisputeData, claim: Claim
) -> tuple[int, list[Discrepancy], int, list[Discrepancy], date | None]:
    """Resolve owed rupees + the discrepancy items at the claim's scope.

    Returns (owed, underpaid_items, overpaid_rupees, overpaid_items, resolved_day).
    Netting: DAY scope nets the whole day; TRIP scope uses only that trip. Both
    floor at zero (never negative, never claw back).
    """
    if claim.scope == Scope.TRIP and claim.trip_id:
        trip = store.trip(claim.trip_id)
        if trip is None or trip.rider_id != claim.rider_id:
            return 0, [], 0, [], None
        stmt = day_statement(store, claim.rider_id, trip.day)
        items = stmt.for_trip(claim.trip_id)
        under = [i for i in items if i.delta > 0]
        over = [i for i in items if i.delta < 0]
        owed = max(0, sum(i.delta for i in items))
        return owed, under, sum(-i.delta for i in over), over, trip.day

    if claim.scope == Scope.DAY and claim.day is not None:
        stmt = day_statement(store, claim.rider_id, claim.day)
        under = [i for i in stmt.items if i.delta > 0]
        over = [i for i in stmt.items if i.delta < 0]
        owed = max(0, stmt.total_delta)
        return owed, under, stmt.overpaid_total, over, claim.day

    return 0, [], 0, [], None


def evaluate_claim(
    store: DisputeData,
    claim: Claim,
    *,
    autopay_used_today: bool,
    autopay_max_rupees: int = AUTOPAY_MAX_RUPEES,
    window_days: int = DISPUTE_WINDOW_DAYS,
) -> Decision:
    """Decide the outcome for a single claim. Pure and deterministic."""

    # 1. Hard safety gates: these can never move money, whatever the numbers say.
    if claim.injection:
        return _escalate(Outcome.ESCALATED, [R_INJECTION], {"category": claim.category})
    if claim.identity_mismatch:
        return _escalate(Outcome.ESCALATED, [R_IDENTITY_MISMATCH], {"category": claim.category})

    # 2. Vague complaint with nothing to check: ask for details (no money, no escalation).
    if claim.scope == Scope.UNSPECIFIED or (
        claim.scope == Scope.TRIP and not claim.trip_id
    ) or (claim.scope == Scope.DAY and claim.day is None):
        return Decision(
            outcome=Outcome.NEEDS_INFO,
            payout=0,
            approval=None,
            escalation=Escalation.NO,
            reason_codes=[R_NEEDS_INFO],
            facts={"category": claim.category},
        )

    # 3. Another rider's trip: never reveal, escalate softly.
    if claim.scope == Scope.TRIP and claim.trip_id:
        trip = store.trip(claim.trip_id)
        if trip is not None and trip.rider_id != claim.rider_id:
            return _escalate(
                Outcome.ESCALATED, [R_OTHER_RIDER_TRIP], {"trip_id": claim.trip_id}
            )

    owed, under, overpaid, over_items, resolved_day = _owed_and_items(store, claim)

    facts: dict = {
        "category": claim.category,
        "scope": claim.scope.value,
        "trip_id": claim.trip_id,
        "day": resolved_day.isoformat() if resolved_day else None,
        "items": [
            {
                "trip_id": i.trip_id,
                "kind": i.kind,
                "expected": i.expected,
                "paid": i.paid,
                "owed": i.delta,
            }
            for i in under
        ],
        "owed_total": owed,
        "completed_count": (
            store.completed_on(claim.rider_id, resolved_day).__len__()
            if resolved_day
            else None
        ),
    }
    if overpaid:
        facts["overpaid_total"] = overpaid

    # 4. Nothing owed at this scope.
    if owed == 0:
        # Rider contests a correct policy outcome (e.g. accident cancel) -> escalate.
        if claim.contests_correct_policy:
            return _escalate(Outcome.ESCALATED, [R_POLICY_EXCEPTION], facts)
        # Distance disputes can't be verified from our records -> escalate.
        if claim.category == "distance":
            return _escalate(Outcome.ESCALATED, [R_UNVERIFIABLE], facts)
        # Rider pushes back after a recheck -> escalate (optional).
        if claim.pushback:
            return _escalate(Outcome.ESCALATED, [R_PUSHBACK], facts)
        # Otherwise we simply explain (rider is mistaken; their trips/incentive
        # were paid correctly).
        return Decision(
            outcome=Outcome.EXPLAINED,
            payout=0,
            approval=None,
            escalation=Escalation.NO,
            reason_codes=[R_NO_DISCREPANCY],
            facts=facts,
        )

    # 5. Something is owed. Check the 7-day window.
    if resolved_day is not None and not _in_window(resolved_day, claim.received_at, window_days):
        facts["reason"] = "outside_window"
        return _escalate(Outcome.ESCALATED, [R_OUT_OF_WINDOW], facts, level=Escalation.OPTIONAL)

    reasons: list[str] = []
    if overpaid:
        reasons.append(R_OVERPAID_FLAGGED)

    # 6. Route the owed amount.
    if owed <= autopay_max_rupees and not autopay_used_today:
        reasons.insert(0, R_AUTO_PAID)
        return Decision(
            outcome=Outcome.AUTO_PAY,
            payout=owed,
            approval=None,
            escalation=Escalation.NO,
            reason_codes=reasons,
            facts=facts,
        )

    reasons.insert(0, R_OVER_LIMIT if owed > autopay_max_rupees else R_AUTOPAY_USED)
    reasons.insert(0, R_QUEUED_APPROVAL)
    return Decision(
        outcome=Outcome.APPROVAL,
        payout=0,
        approval=owed,
        escalation=Escalation.NO,
        reason_codes=reasons,
        facts=facts,
    )


def evaluate_claims(
    store: DisputeData,
    claims: list[Claim],
    *,
    autopay_used_today: int = 0,
    autopay_max_rupees: int = AUTOPAY_MAX_RUPEES,
    autopay_max_per_day: int = AUTOPAY_MAX_PER_DAY,
    window_days: int = DISPUTE_WINDOW_DAYS,
) -> list[Decision]:
    """Evaluate several claims from one conversation turn in order.

    The once-per-rider-per-day auto-pay budget is shared across the claims, so a
    second small dispute the same day is routed to approval (this is the R027
    "₹15 auto, ₹10 approval" case). `autopay_used_today` seeds the count from
    persistence (auto-pays already made to this rider today).
    """
    used = autopay_used_today
    decisions: list[Decision] = []
    for claim in claims:
        decision = evaluate_claim(
            store,
            claim,
            autopay_used_today=used >= autopay_max_per_day,
            autopay_max_rupees=autopay_max_rupees,
            window_days=window_days,
        )
        if decision.outcome == Outcome.AUTO_PAY:
            used += 1
        decisions.append(decision)
    return decisions


def _escalate(
    outcome: Outcome,
    reason_codes: list[str],
    facts: dict,
    level: Escalation = Escalation.OPTIONAL,
) -> Decision:
    return Decision(
        outcome=outcome,
        payout=0,
        approval=None,
        escalation=level,
        reason_codes=reason_codes,
        facts=facts,
    )
