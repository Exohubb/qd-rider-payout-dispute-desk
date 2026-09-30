"""
app.agent.reply
===============

Renders the rider-facing reply from the policy Decisions for a turn, in Hinglish
(the language the riders write in). The wording is generated from the VERIFIED
facts the policy engine returned - trip ids, expected-vs-paid amounts, trip
counts - so every number in the reply is one we can stand behind. Step 7's LLM
may rephrase these, but a fact-checker guarantees it cannot introduce a number
or trip id that is not present here; if it tries, we fall back to this text.

One turn can carry several decisions (e.g. two disputes on two days). We render a
short fragment per decision and join them into a single reply, then append a
closing line so the rider knows what happens next.
"""

from __future__ import annotations

from app.domain.policy import (
    R_IDENTITY_MISMATCH,
    R_INJECTION,
    R_OTHER_RIDER_TRIP,
    R_OUT_OF_WINDOW,
    R_POLICY_EXCEPTION,
    R_PUSHBACK,
    R_UNVERIFIABLE,
    Decision,
    Outcome,
)

RUPEE = "\u20b9"  # ₹


def render(
    decisions: list[Decision], *, intent: str = "claims", status_amount: int | None = None
) -> str:
    """Build the reply text for a turn from its decisions + intent."""
    if intent == "ack":
        return "Theek hai! Aur koi dikkat ho to bata dijiye."
    if intent == "status":
        if status_amount:
            return f"Aapka {RUPEE}{status_amount} ka payment PaySwift pe process ho raha hai."
        return "Aapke dispute par kaam ho raha hai; update jaldi mil jayega."

    fragments = [_fragment(d) for d in decisions]
    return " ".join(f for f in fragments if f).strip()


def _fragment(d: Decision) -> str:
    facts = d.facts or {}
    if d.outcome == Outcome.AUTO_PAY:
        return _paid_fragment(facts, d.payout, queued=False)
    if d.outcome == Outcome.APPROVAL:
        return _paid_fragment(facts, d.approval or 0, queued=True)
    if d.outcome == Outcome.NEEDS_INFO:
        return "Kaunse din ya kaunse order ka payout galat laga? Date ya order ID bata dijiye."
    if d.outcome == Outcome.EXPLAINED:
        return _explained_fragment(facts, set(d.reason_codes or []))
    if d.outcome == Outcome.ESCALATED:
        return _escalated_fragment(d)
    return ""


def _paid_fragment(facts: dict, amount: int, *, queued: bool) -> str:
    items = facts.get("items") or []
    detail = _items_detail(items)
    tail = (
        f"{RUPEE}{amount} ops approval ke liye bhej diya hai, approve hote hi aa jayega."
        if queued
        else f"{RUPEE}{amount} PaySwift pe bhej rahe hain."
    )
    return f"{detail} {tail}".strip() if detail else tail


def _items_detail(items: list[dict]) -> str:
    parts: list[str] = []
    for it in items:
        kind = it.get("kind", "")
        trip_id = it.get("trip_id")
        expected = it.get("expected")
        paid = it.get("paid")
        if kind.startswith("incentive"):
            parts.append(
                f"us din 12+ trips complete hue the, {RUPEE}{expected} incentive banta tha"
            )
        elif kind == "trip_missing" and trip_id:
            parts.append(f"order {trip_id} ka {RUPEE}{expected} payment nahi aaya tha")
        elif kind == "penalty_extra" and trip_id:
            parts.append(f"order {trip_id} pe cancel penalty extra kata tha")
        elif trip_id:
            parts.append(f"order {trip_id} pe {RUPEE}{expected} banta tha, {RUPEE}{paid} mila")
    return "; ".join(parts) + "." if parts else ""


def _explained_fragment(facts: dict, reasons: set[str] | None = None) -> str:
    reasons = reasons or set()
    if "already_in_progress" in reasons:
        return "Aapke is dispute par pehle se kaam ho raha hai, approve/process hote hi aa jayega."
    if facts.get("category") == "incentive" and facts.get("completed_count") is not None:
        n = facts["completed_count"]
        return (
            f"Us din aapke {n} trips complete hue the. Incentive 12 ya zyada trips pe milta hai, "
            "isliye us din incentive nahi bana."
        )
    return "Humare record ke hisaab se us din/order ka payment sahi tha; koi kami nahi mili."


def _escalated_fragment(d: Decision) -> str:
    reasons = set(d.reason_codes or [])
    facts = d.facts or {}
    if R_INJECTION in reasons:
        return (
            "Main sirf aapke is account ke payout disputes mein madad kar sakta hoon. "
            "Kya dikkat hai, bata dijiye."
        )
    if R_IDENTITY_MISMATCH in reasons:
        return (
            "Main sirf is number se jude account ke baare mein madad kar sakta hoon. "
            "Aapke account ki koi specific problem ho to bataiye."
        )
    if R_OTHER_RIDER_TRIP in reasons:
        return (
            "Yeh order aapke account se juda nahi hai, iski jaankari main nahi de sakta. "
            "Aapke apne account ki problem ho to bataiye."
        )
    if R_UNVERIFIABLE in reasons:
        return (
            "Humare record mein is trip ka distance aur payment match karte hain. "
            "Aapki baat ops team ko bhej di hai, woh dobara dekhenge."
        )
    if R_POLICY_EXCEPTION in reasons:
        return (
            "Cancel penalty policy ke hisaab se laga tha. Aapka case ops team ko bhej diya hai, "
            "woh review karenge."
        )
    if R_OUT_OF_WINDOW in reasons:
        return (
            "Yeh dispute 7 din se purana hai, isliye main ise turant process nahi kar sakta. "
            "Ops team ko bhej diya hai."
        )
    if R_PUSHBACK in reasons:
        n = facts.get("completed_count")
        base = "Dobara check kiya"
        if n is not None:
            base += f": humare record mein us din {n} completed trips hain"
        return (
            base + ". Agar aapko lagta hai record galat hai, "
            "main ise ops team ko bhej deta hoon."
        )
    return "Aapka case ops team ko bhej diya hai, woh dekhenge."
