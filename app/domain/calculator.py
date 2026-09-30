"""
app.domain.calculator
======================

The payout calculator. Given the cleaned store, it works out what a rider SHOULD
have been paid and lines that up against what they were ACTUALLY paid, producing
an itemised list of discrepancies. It states facts only; it does not decide
auto-pay vs approval vs escalation (that is step 3's policy engine).

Policy rules encoded here (from docs/policy.md):
  - Completed trip fare = round_half_up((25 + 6 * max(0, km - 2)) * surge).
  - Daily incentive of 150 for >= 12 completed trips in an IST day.
  - 10 penalty per rider cancellation; customer cancellations earn nothing.

Discrepancy model:
  Each item has a signed `delta = expected - paid` in whole rupees.
    delta > 0  -> the rider was underpaid (we may owe them).
    delta < 0  -> the rider was overpaid (per policy we never claw back; the
                  policy engine nets these within a day and flags to ops).
  Items are tagged by `kind` so replies and the ops UI can explain them.

The unit tests reproduce every known discrepancy in the dataset and every one of
the 24 sample-conversation expectations, so this file is the project's ground
truth for money.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from app.domain.models import (
    LINE_INCENTIVE,
    LINE_PENALTY,
    LINE_TRIP,
    Trip,
)
from app.domain.money import round_half_up
from app.domain.store import DisputeData

BASE_FARE = Decimal(25)
PER_KM_AFTER = Decimal(6)
FREE_KM = Decimal(2)
INCENTIVE_AMOUNT = 150
INCENTIVE_MIN_TRIPS = 12
CANCELLATION_PENALTY = 10  # positive magnitude; applied as a negative payout


# Discrepancy kinds (stable strings used in traces, replies and the ops UI).
KIND_SURGE_MISSING = "surge_missing"
KIND_TRIP_UNDERPAID = "trip_underpaid"
KIND_TRIP_MISSING = "trip_missing"
KIND_TRIP_OVERPAID = "trip_overpaid"
KIND_INCENTIVE_MISSING = "incentive_missing"
KIND_INCENTIVE_OVERPAID = "incentive_overpaid"
KIND_PENALTY_EXTRA = "penalty_extra"  # penalised more than once / wrongly
KIND_PENALTY_MISSING = "penalty_missing"  # rider cancel not penalised (overpaid rider)


def trip_fare(trip: Trip) -> int:
    """Expected fare for a completed trip, in whole rupees.

    Surge multiplies the WHOLE fare (base + distance) before rounding.
    """
    distance_component = PER_KM_AFTER * max(Decimal(0), trip.distance_km - FREE_KM)
    return round_half_up((BASE_FARE + distance_component) * trip.surge_multiplier)


@dataclass(frozen=True, slots=True)
class Discrepancy:
    """One difference between expected and actual pay for a rider-day."""

    kind: str
    trip_id: str | None
    expected: int
    paid: int
    surge: Decimal | None = None
    distance_km: Decimal | None = None

    @property
    def delta(self) -> int:
        """Signed rupees: positive means the rider was underpaid."""
        return self.expected - self.paid


@dataclass(frozen=True, slots=True)
class DayStatement:
    """Everything the calculator knows about one rider on one IST day."""

    rider_id: str
    day: date
    completed_count: int
    items: list[Discrepancy] = field(default_factory=list)

    def for_trip(self, trip_id: str) -> list[Discrepancy]:
        return [i for i in self.items if i.trip_id == trip_id]

    @property
    def total_delta(self) -> int:
        """Net of all items (underpaid minus overpaid) for the day."""
        return sum(i.delta for i in self.items)

    @property
    def underpaid_total(self) -> int:
        return sum(i.delta for i in self.items if i.delta > 0)

    @property
    def overpaid_total(self) -> int:
        return sum(-i.delta for i in self.items if i.delta < 0)


def _paid_for_trip(store: DisputeData, trip_id: str, line_type: str) -> int:
    return sum(
        line.amount for line in store.lines_for_trip(trip_id) if line.line_type == line_type
    )


def day_statement(store: DisputeData, rider_id: str, day: date) -> DayStatement:
    """Compute the full expected-vs-paid picture for a rider on an IST day.

    Only discrepancies are recorded as items; trips paid exactly right add
    nothing. The daily incentive is evaluated once for the whole day.
    """
    items: list[Discrepancy] = []
    completed = store.completed_on(rider_id, day)

    for trip in store.trips_on(rider_id, day):
        if trip.is_completed:
            expected = trip_fare(trip)
            paid = _paid_for_trip(store, trip.trip_id, LINE_TRIP)
            if paid == expected:
                continue
            if paid == 0:
                kind = KIND_TRIP_MISSING
            elif paid > expected:
                kind = KIND_TRIP_OVERPAID
            else:
                # Distinguish a pure missing-surge from other underpayment so
                # the reply can be specific ("surge nahi laga").
                base_only = round_half_up(
                    BASE_FARE + PER_KM_AFTER * max(Decimal(0), trip.distance_km - FREE_KM)
                )
                kind = (
                    KIND_SURGE_MISSING
                    if trip.surge_multiplier != 1 and paid == base_only
                    else KIND_TRIP_UNDERPAID
                )
            items.append(
                Discrepancy(
                    kind=kind,
                    trip_id=trip.trip_id,
                    expected=expected,
                    paid=paid,
                    surge=trip.surge_multiplier,
                    distance_km=trip.distance_km,
                )
            )
        elif trip.is_rider_cancel:
            # Expected: exactly one -10 penalty. Anything else is a discrepancy.
            paid = _paid_for_trip(store, trip.trip_id, LINE_PENALTY)  # negative or 0
            expected = -CANCELLATION_PENALTY
            if paid == expected:
                continue
            kind = KIND_PENALTY_EXTRA if paid < expected else KIND_PENALTY_MISSING
            items.append(
                Discrepancy(kind=kind, trip_id=trip.trip_id, expected=expected, paid=paid)
            )
        else:
            # Customer cancellation: earns nothing. Any payout/penalty is wrong.
            paid = sum(line.amount for line in store.lines_for_trip(trip.trip_id))
            if paid != 0:
                items.append(
                    Discrepancy(
                        kind=KIND_TRIP_OVERPAID if paid > 0 else KIND_PENALTY_EXTRA,
                        trip_id=trip.trip_id,
                        expected=0,
                        paid=paid,
                    )
                )

    # Daily incentive: evaluated once for the day.
    incentive_paid = sum(
        line.amount for line in store.lines_on(rider_id, day) if line.line_type == LINE_INCENTIVE
    )
    incentive_expected = INCENTIVE_AMOUNT if len(completed) >= INCENTIVE_MIN_TRIPS else 0
    if incentive_paid != incentive_expected:
        items.append(
            Discrepancy(
                kind=(
                    KIND_INCENTIVE_MISSING
                    if incentive_expected > incentive_paid
                    else KIND_INCENTIVE_OVERPAID
                ),
                trip_id=None,
                expected=incentive_expected,
                paid=incentive_paid,
            )
        )

    return DayStatement(
        rider_id=rider_id,
        day=day,
        completed_count=len(completed),
        items=items,
    )
