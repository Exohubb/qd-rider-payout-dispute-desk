"""
app.domain.money
================

Exact rupee arithmetic.

The policy says: "Round each trip to the nearest rupee, 0.5 rounds up." Python's
built-in round() uses banker's rounding (round-half-to-even), so round(64.5)
gives 64, not 65. That single difference breaks real cases in the dataset (e.g.
the Pune metre-distance trips), so we never use float rounding for money.

Everything monetary flows through Decimal + ROUND_HALF_UP here and comes out as
a whole int rupee, which is also exactly what PaySwift accepts.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal


def round_half_up(value: Decimal) -> int:
    """Round a Decimal to the nearest whole rupee, halves going up.

    >>> round_half_up(Decimal("64.5"))
    65
    >>> round_half_up(Decimal("35.8"))
    36
    >>> round_half_up(Decimal("49.0"))
    49
    """
    return int(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_decimal(value: str | int | float | Decimal) -> Decimal:
    """Parse a value into a Decimal without going through binary float.

    Strings are used directly (so "1.5" is exact); floats are stringified first
    to avoid inheriting float representation error.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)
