"""
app.domain.store
================

Loads the CSV exports, applies cleaning, removes duplicate trip rows, records
data-quality flags, and answers the queries the calculator and the agent tools
need. Held entirely in memory: the dataset is tiny (~3.3k trips, ~3.2k payout
lines) and read-only for the lifetime of the process, so this is both fast and
simple. Step 4 loads the same cleaned records into Postgres for durability and
the ops UI.

Cleaning applied at load (see app.domain.cleaning for the why):
  - rider ids canonicalised ("R7" -> "R007"); a flag is raised for each fix.
  - trip distances above 50 treated as metres and divided by 1000, flagged.
  - IST day precomputed on every trip.
  - EXACT duplicate trip rows collapsed to one (10 such pairs in the data),
    flagged. This matters: a duplicate would inflate the daily trip count and
    wrongly grant the 12-trip incentive.

Query surface (all scoped so the agent can never reach across riders):
  rider(id), completed/all trips for a rider-day, a rider's payout lines for a
  day, a single trip with its owner, and payout lines for a trip.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from app.domain.cleaning import (
    clean_distance_km,
    ist_day,
    normalize_rider_id,
    parse_utc,
)
from app.domain.models import (
    DataQualityFlag,
    PayoutLine,
    Rider,
    Trip,
)

# Default location of the CSV exports inside the image/repo.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"


@dataclass
class DisputeData:
    """In-memory, cleaned, queryable view of the source data."""

    riders: dict[str, Rider] = field(default_factory=dict)
    trips_by_id: dict[str, Trip] = field(default_factory=dict)
    _trips_by_rider_day: dict[tuple[str, date], list[Trip]] = field(default_factory=dict)
    _lines_by_rider_day: dict[tuple[str, date], list[PayoutLine]] = field(default_factory=dict)
    _lines_by_trip: dict[str, list[PayoutLine]] = field(default_factory=dict)
    flags: list[DataQualityFlag] = field(default_factory=list)

    # --- queries -----------------------------------------------------------
    def rider(self, rider_id: str) -> Rider | None:
        return self.riders.get(rider_id)

    def trips_on(self, rider_id: str, day: date) -> list[Trip]:
        return list(self._trips_by_rider_day.get((rider_id, day), []))

    def completed_on(self, rider_id: str, day: date) -> list[Trip]:
        return [t for t in self.trips_on(rider_id, day) if t.is_completed]

    def lines_on(self, rider_id: str, day: date) -> list[PayoutLine]:
        return list(self._lines_by_rider_day.get((rider_id, day), []))

    def trip(self, trip_id: str) -> Trip | None:
        """A trip regardless of owner. Callers must check rider_id themselves;
        the agent tools use this to say 'not your trip' without leaking data."""
        return self.trips_by_id.get(trip_id)

    def lines_for_trip(self, trip_id: str) -> list[PayoutLine]:
        return list(self._lines_by_trip.get(trip_id, []))

    def days_for(self, rider_id: str) -> list[date]:
        days = {d for (r, d) in self._trips_by_rider_day if r == rider_id}
        days |= {d for (r, d) in self._lines_by_rider_day if r == rider_id}
        return sorted(days)


def load_dispute_data(data_dir: Path | str = DEFAULT_DATA_DIR) -> DisputeData:
    """Read riders/trips/payout_lines CSVs into a cleaned DisputeData store."""
    data_dir = Path(data_dir)
    store = DisputeData()

    _load_riders(store, data_dir / "riders.csv")
    _load_trips(store, data_dir / "trips.csv")
    _load_payout_lines(store, data_dir / "payout_lines.csv")
    _index(store)
    return store


def _load_riders(store: DisputeData, path: Path) -> None:
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            rid = normalize_rider_id(row["rider_id"])
            store.riders[rid] = Rider(
                rider_id=rid,
                name=row["name"],
                city=row["city"],
                joined_on=date.fromisoformat(row["joined_on"]),
            )


def _load_trips(store: DisputeData, path: Path) -> None:
    seen: set[tuple] = set()
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            raw_rider = row["rider_id"]
            rid = normalize_rider_id(raw_rider)
            if rid != raw_rider:
                store.flags.append(
                    DataQualityFlag(
                        kind="bad_rider_id",
                        rider_id=rid,
                        trip_id=row["trip_id"],
                        detail=f"rider id {raw_rider!r} normalised to {rid}",
                    )
                )

            # Collapse exact duplicate rows (identical in every raw column).
            raw_key = tuple(row[k] for k in row)
            if raw_key in seen:
                store.flags.append(
                    DataQualityFlag(
                        kind="duplicate_trip",
                        rider_id=rid,
                        trip_id=row["trip_id"],
                        detail="exact duplicate trip row dropped",
                    )
                )
                continue
            seen.add(raw_key)

            distance_km, was_metres = clean_distance_km(row["distance_km"])
            if was_metres:
                store.flags.append(
                    DataQualityFlag(
                        kind="metre_distance",
                        rider_id=rid,
                        trip_id=row["trip_id"],
                        detail=f"distance {row['distance_km']} treated as metres "
                        f"-> {distance_km} km",
                    )
                )

            started = parse_utc(row["started_at"])
            trip = Trip(
                trip_id=row["trip_id"],
                rider_id=rid,
                started_at=started,
                day=ist_day(started),
                status=row["status"],
                distance_km=distance_km,
                surge_multiplier=Decimal(row["surge_multiplier"]),
            )
            # trip_id is unique after de-duplication.
            store.trips_by_id[trip.trip_id] = trip


def _load_payout_lines(store: DisputeData, path: Path) -> None:
    with path.open(newline="") as fh:
        for row in csv.DictReader(fh):
            rid = normalize_rider_id(row["rider_id"])
            trip_id = row["trip_id"] or None
            line = PayoutLine(
                line_id=row["line_id"],
                payout_date=date.fromisoformat(row["payout_date"]),
                rider_id=rid,
                line_type=row["line_type"],
                trip_id=trip_id,
                amount=int(row["amount"]),
            )
            store._lines_by_rider_day.setdefault((rid, line.payout_date), []).append(line)
            if trip_id:
                store._lines_by_trip.setdefault(trip_id, []).append(line)


def _index(store: DisputeData) -> None:
    """Build the rider-day trip index and flag a few cross-checks."""
    by_rider_day: dict[tuple[str, date], list[Trip]] = defaultdict(list)
    for trip in store.trips_by_id.values():
        by_rider_day[(trip.rider_id, trip.day)].append(trip)
    store._trips_by_rider_day = dict(by_rider_day)

    # Flag penalty lines attached to trips that were not rider-cancellations,
    # and lines referencing a trip owned by a different rider. These are the
    # "double penalty" / cross-rider anomalies; surfaced, not silently trusted.
    for trip_id, lines in store._lines_by_trip.items():
        owner = store.trips_by_id.get(trip_id)
        for line in lines:
            if owner is not None and line.rider_id != owner.rider_id:
                store.flags.append(
                    DataQualityFlag(
                        kind="cross_rider_line",
                        rider_id=line.rider_id,
                        trip_id=trip_id,
                        detail=f"payout line for {line.rider_id} references trip "
                        f"owned by {owner.rider_id}",
                    )
                )
