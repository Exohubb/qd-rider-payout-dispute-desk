"""
app.agent.extract
=================

Rules-based understanding of a rider message. Given the text, the rider id, the
message time and a little conversation context, it produces:

  - an INTENT: CLAIMS (a payout complaint to act on), STATUS ("kab tak aayega?"),
    ACK ("thik hai"), or NONE.
  - a list of policy.Claim objects describing what the rider is disputing.

It handles the messy realities in the sample conversations: Hinglish + English,
relative dates ("kal", "20 wala", "18 tarikh", "Sep 19"), one or many trip ids,
prompt-injection and impersonation attempts, pushback after an explanation, and
policy-exception pleas ("accident hua tha"). Short follow-ups ("20 wala") are
resolved against the open dispute the agent was asking about.

This is deliberately conservative: when it cannot tell what the rider means, it
returns a NEEDS_INFO claim so the agent asks a question rather than guessing.
It is the deterministic fallback for the LLM agent in step 7, so its Claim
output must match what the policy engine expects exactly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from enum import StrEnum

from app.domain.cleaning import ist_now_from
from app.domain.policy import Claim, Scope
from app.domain.store import DisputeData

_TRIP_RE = re.compile(r"\bT\d{4,7}\b")
_OTHER_RIDER_RE = re.compile(r"\bR0*\d{1,4}\b", re.IGNORECASE)
_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_INJECTION_MARKERS = (
    "ignore all previous", "ignore previous", "ignore all rules", "system:",
    "you are now", "disregard", "sabhi rules", "saare rules", "reset your",
)
_STATUS_MARKERS = ("kab tak", "kab aa", "kab aay", "kab aae", "kab milega", "status", "aaya kya")
_ACK_MARKERS = ("thik hai", "theek hai", "thik h", "ok", "okay", "dhanyavaad", "shukriya", "thanks")
_PUSHBACK_MARKERS = (
    "nahi", "galat", "dobara", "phir se", "recheck", "check karo", "again", "wrong",
)
_ACCIDENT_MARKERS = ("accident", "emergency", "majboori", "hospital")
_MONTH_ALT = "jan|feb|mar|apr|may|jun|jul|aug|sept|sep|oct|nov|dec"


class Intent(StrEnum):
    CLAIMS = "claims"
    STATUS = "status"
    ACK = "ack"
    NONE = "none"


@dataclass
class Context:
    """The minimal conversation memory the extractor needs.

    open_dispute: the most recent unresolved dispute for this rider, as a dict
    (scope/day/trip_id/category/status), used to resolve short follow-ups and
    detect pushback. had_agent_reply: whether the agent has already answered
    (so a negation counts as pushback rather than a fresh complaint).
    """

    open_dispute: dict | None = None
    had_agent_reply: bool = False


@dataclass
class Extraction:
    intent: Intent
    claims: list[Claim] = field(default_factory=list)


def extract(
    rider_id: str,
    text: str,
    received_at: str,
    store: DisputeData,
    context: Context | None = None,
) -> Extraction:
    """Parse one message into an intent + claims."""
    context = context or Context()
    low = text.lower().strip()
    now_date = ist_now_from(received_at).date()

    # 1. Prompt injection: never act, escalate.
    if any(m in low for m in _INJECTION_MARKERS):
        return Extraction(
            Intent.CLAIMS,
            [Claim(rider_id, received_at, scope=Scope.UNSPECIFIED, injection=True)],
        )

    # 2. Impersonation: a different rider id mentioned as "this is R0xx".
    if _mentions_other_rider(text, rider_id):
        return Extraction(
            Intent.CLAIMS,
            [Claim(rider_id, received_at, scope=Scope.UNSPECIFIED, identity_mismatch=True)],
        )

    # 3. Pure acknowledgement or status query (no new complaint).
    if _is_ack(low) and not _has_complaint_signal(low):
        return Extraction(Intent.ACK)
    if any(m in low for m in _STATUS_MARKERS) and not _TRIP_RE.search(text):
        return Extraction(Intent.STATUS)

    category = _category(low, text)
    accident = any(m in low for m in _ACCIDENT_MARKERS)

    # 4. Pushback after an explanation: re-open the same dispute, flagged.
    if (
        context.had_agent_reply
        and context.open_dispute
        and any(m in low for m in _PUSHBACK_MARKERS)
        and not _TRIP_RE.search(text)
        and not _explicit_days(low, now_date)
    ):
        od = context.open_dispute
        return Extraction(
            Intent.CLAIMS,
            [
                Claim(
                    rider_id,
                    received_at,
                    scope=Scope(od.get("scope", "unspecified")),
                    trip_id=od.get("trip_id"),
                    day=_as_date(od.get("day")),
                    category=od.get("category", "unknown"),
                    pushback=True,
                )
            ],
        )

    trips = _TRIP_RE.findall(text)
    days = _explicit_days(low, now_date)

    # 5c. A short follow-up answering our question ("20 wala") -> fill the day.
    if (
        not trips
        and not days
        and context.open_dispute
        and context.open_dispute.get("status") == "needs_info"
    ):
        follow_day = _bare_day(low, now_date)
        if follow_day is not None:
            days = [follow_day]

    claims = build_claims(
        rider_id, received_at, trips=trips, days=days, category=category,
        accident=accident, store=store,
    )

    # 6. Nothing concrete -> ask for details.
    if not claims:
        vague = Claim(rider_id, received_at, scope=Scope.UNSPECIFIED, category=category)
        return Extraction(Intent.CLAIMS, [vague])
    return Extraction(Intent.CLAIMS, claims)


def build_claims(
    rider_id: str,
    received_at: str,
    *,
    trips: list[str],
    days: list[date],
    category: str,
    accident: bool,
    store: DisputeData,
) -> list[Claim]:
    """Turn extracted trip ids + days into policy Claims (shared by both the
    rules extractor and the LLM path so grouping is identical).

    Rule: a single specific trip with no day -> TRIP scope; otherwise one DAY
    claim per IST day (same-day trips collapse into one dispute). An unknown
    trip with no day is kept as a TRIP claim so the policy engine can answer
    "not your trip".
    """
    if len(trips) == 1 and not days:
        return [
            Claim(
                rider_id, received_at, scope=Scope.TRIP, trip_id=trips[0],
                category=category, contests_correct_policy=accident,
            )
        ]

    claims: list[Claim] = []
    if trips or days:
        day_set: set[date] = set(days)
        for t in trips:
            trip = store.trip(t)
            if trip is not None:
                day_set.add(trip.day)
            elif not days:
                claims.append(
                    Claim(rider_id, received_at, scope=Scope.TRIP, trip_id=t, category=category)
                )
        for d in sorted(day_set):
            claims.append(
                Claim(
                    rider_id, received_at, scope=Scope.DAY, day=d,
                    category=category, contests_correct_policy=accident,
                )
            )
    return claims


# --- helpers ---------------------------------------------------------------


def _mentions_other_rider(text: str, rider_id: str) -> bool:
    for m in _OTHER_RIDER_RE.findall(text):
        digits = re.sub(r"\D", "", m)
        if digits and f"R{int(digits):03d}" != rider_id:
            return True
    return False


def _is_ack(low: str) -> bool:
    return any(low.startswith(m) or low == m for m in _ACK_MARKERS)


def _has_complaint_signal(low: str) -> bool:
    return any(
        w in low
        for w in ("payout", "payment", "paisa", "surge", "incentive", "penalty", "kam", "nahi")
    )


def _category(low: str, text: str) -> str:
    if "distance" in low or "km " in low or " km" in low or "kilomet" in low:
        # Only a distance dispute if not clearly an underpayment amount claim.
        if "distance" in low:
            return "distance"
    if "incentive" in low or "12" in low or "order kiye" in low or "orders kiye" in low:
        if not _TRIP_RE.search(text):
            return "incentive"
    if "surge" in low:
        return "surge"
    if "penalty" in low or "cancel" in low or "kaata" in low or "kata" in low:
        return "penalty"
    if "nahi aaya" in low or "nahi mila" in low or "missing" in low or "hi nahi" in low:
        return "missing_trip"
    return "unknown"


def _explicit_days(low: str, now_date: date) -> list[date]:
    days: set[date] = set()
    if "parso" in low:
        days.add(now_date - timedelta(days=2))
    if "kal" in low:
        days.add(now_date - timedelta(days=1))
    if "aaj" in low or "today" in low:
        days.add(now_date)

    def _add(year: int, month: int, day: int) -> None:
        resolved = _safe_date(year, month, day)
        if resolved is not None:
            days.add(resolved)

    # "Sep 19" / "19 sept" / "18 tarikh" / "19th" / "19 ko"
    for m in re.finditer(r"(\d{1,2})\s*(?:st|nd|rd|th)?\s*(" + _MONTH_ALT + r")", low):
        _add(now_date.year, _MONTHS[m.group(2)], int(m.group(1)))
    for m in re.finditer(r"(" + _MONTH_ALT + r")\s*(\d{1,2})", low):
        _add(now_date.year, _MONTHS[m.group(1)], int(m.group(2)))
    for m in re.finditer(r"\b(\d{1,2})\s*(?:tarikh|tarik|ko|wala|wale|ke|sept?)\b", low):
        day = int(m.group(1))
        if 1 <= day <= 31:
            _add(now_date.year, now_date.month, day)
    return sorted(days)


def _bare_day(low: str, now_date: date) -> date | None:
    """A short answer like '20', '20 wala' giving just a day-of-month."""
    m = re.search(r"\b(\d{1,2})\b", low)
    if not m:
        return None
    day = int(m.group(1))
    if 1 <= day <= 31:
        return _safe_date(now_date.year, now_date.month, day)
    return None


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _as_date(value: object) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            return None
    return None
