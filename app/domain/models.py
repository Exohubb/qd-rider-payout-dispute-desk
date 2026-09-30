"""
app.domain.models
=================

Immutable typed records for the cleaned domain data. These are plain
dataclasses (frozen) rather than ORM rows so the whole domain layer stays free
of the database and is trivial to construct in tests.

  Rider        - one row of riders.csv (canonical id).
  Trip         - one CLEANED trip: distance already in km, IST day precomputed,
                 duplicates removed by the store.
  PayoutLine   - one row of payout_lines.csv (what the rider was actually paid).
  DataQualityFlag - a machine-readable note that a source row looked wrong
                 (metre distance, bad rider id, duplicate trip, penalty on a
                 non-rider-cancel, etc). These surface in the ops UI and let us
                 explain, not hide, dirty data.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

# Trip statuses as they appear in trips.csv.
STATUS_COMPLETED = "completed"
STATUS_CANCELLED_RIDER = "cancelled_by_rider"
STATUS_CANCELLED_CUSTOMER = "cancelled_by_customer"

# Payout line types as they appear in payout_lines.csv.
LINE_TRIP = "trip"
LINE_INCENTIVE = "daily_incentive"
LINE_PENALTY = "cancellation_penalty"


@dataclass(frozen=True, slots=True)
class Rider:
    rider_id: str
    name: str
    city: str
    joined_on: date


@dataclass(frozen=True, slots=True)
class Trip:
    trip_id: str
    rider_id: str
    started_at: datetime  # aware UTC
    day: date  # IST calendar day (precomputed)
    status: str
    distance_km: Decimal  # already unit-corrected
    surge_multiplier: Decimal

    @property
    def is_completed(self) -> bool:
        return self.status == STATUS_COMPLETED

    @property
    def is_rider_cancel(self) -> bool:
        return self.status == STATUS_CANCELLED_RIDER


@dataclass(frozen=True, slots=True)
class PayoutLine:
    line_id: str
    payout_date: date
    rider_id: str
    line_type: str
    trip_id: str | None
    amount: int  # rupees; penalties are negative


@dataclass(frozen=True, slots=True)
class DataQualityFlag:
    """A note that a source row looked wrong and how we handled it."""

    kind: str  # e.g. "metre_distance", "bad_rider_id", "duplicate_trip"
    rider_id: str | None
    trip_id: str | None
    detail: str
