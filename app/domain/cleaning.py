"""
app.domain.cleaning
===================

Normalises the deliberately-messy source exports into clean, comparable values.
Each function is small, pure and independently tested. These are the traps we
proved against the real data (see terminal-output/02-05) and exactly how we
neutralise each one.

Traps handled here:
  1. Rider id casing/padding: trips.csv contains "R7" (38 trips) and "r19"
     (26 trips) while payout_lines.csv uses "R007"/"R019". We canonicalise to
     "R%03d" so a rider's trips and payments actually line up.
  2. Distance unit glitch: some Pune-rider rows record distance in METRES
     (e.g. 5000) instead of km. Dividing those by 1000 makes the computed fare
     match what was actually paid. We treat any value > 50 as metres (the
     largest legitimate km in the set is ~13).
  3. Calendar day: started_at is UTC ("...Z") but "day" means the IST calendar
     day, and payout_date is always the IST date. We convert before bucketing.

The metre threshold and rules are intentionally explicit so a reviewer can see
and challenge them.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.domain.money import to_decimal

IST = timezone(timedelta(hours=5, minutes=30))

# Distances above this (km) are assumed to be metres and divided by 1000.
# The largest genuine km distance observed is ~13, so 50 is a safe cutoff.
METRE_THRESHOLD_KM = Decimal(50)

_RIDER_RE = re.compile(r"^[Rr]0*(\d+)$")


def normalize_rider_id(raw: str) -> str:
    """Canonicalise a rider id to the R### form.

    "R7" -> "R007", "r19" -> "R019", "R003" -> "R003". Whitespace is trimmed.
    Raises ValueError on anything that is not a rider id, so bad input fails
    loudly at load time rather than silently mismatching later.
    """
    match = _RIDER_RE.match(raw.strip())
    if not match:
        raise ValueError(f"unrecognised rider id: {raw!r}")
    return f"R{int(match.group(1)):03d}"


def clean_distance_km(raw: str | Decimal) -> tuple[Decimal, bool]:
    """Return (distance_in_km, was_metres).

    Values above METRE_THRESHOLD_KM are interpreted as metres and converted.
    The boolean lets the loader raise a data-quality flag for the conversion.
    """
    value = to_decimal(raw)
    if value > METRE_THRESHOLD_KM:
        return value / Decimal(1000), True
    return value, False


def parse_utc(ts: str) -> datetime:
    """Parse an ISO timestamp (trailing 'Z' or explicit offset) as aware UTC."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def ist_day(ts: str | datetime) -> date:
    """The IST calendar day for a timestamp given in UTC.

    "Day" in the policy is the IST calendar day; payout_date always matches this.
    """
    dt = parse_utc(ts) if isinstance(ts, str) else ts
    return dt.astimezone(IST).date()


def ist_now_from(received_at: str) -> datetime:
    """Interpret a rider message's received_at as the agent's 'now' in IST.

    received_at arrives with an explicit +05:30 offset already; we just make it
    IST-aware so date maths ("kal", the 7-day window) are consistent.
    """
    return parse_utc(received_at).astimezone(IST)
