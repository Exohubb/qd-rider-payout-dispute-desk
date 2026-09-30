"""
tests.test_domain_cleaning
==========================

Locks down the data-cleaning behaviour that everything else depends on. If any
of these regress, the money maths silently goes wrong, so they are asserted
explicitly against the real CSVs in data/.

Covers: rider-id normalisation, metre->km distance conversion, IST day
bucketing, exact-duplicate trip removal, and the half-up rounding helper.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from app.domain.cleaning import clean_distance_km, ist_day, normalize_rider_id
from app.domain.money import round_half_up
from app.domain.store import load_dispute_data


def test_normalize_rider_id() -> None:
    assert normalize_rider_id("R7") == "R007"
    assert normalize_rider_id("r19") == "R019"
    assert normalize_rider_id("R003") == "R003"
    assert normalize_rider_id("  R040 ") == "R040"


def test_metre_distance_conversion() -> None:
    km, was_metres = clean_distance_km("5000")
    assert (km, was_metres) == (Decimal(5), True)
    km, was_metres = clean_distance_km("6.5")
    assert (km, was_metres) == (Decimal("6.5"), False)


def test_ist_day_crosses_utc_midnight() -> None:
    # 18:45Z is 00:15 IST next day.
    assert ist_day("2026-09-13T18:45:00Z") == date(2026, 9, 14)
    assert ist_day("2026-09-20T07:27:00Z") == date(2026, 9, 20)


def test_round_half_up() -> None:
    assert round_half_up(Decimal("64.5")) == 65  # float round() would give 64
    assert round_half_up(Decimal("35.8")) == 36
    assert round_half_up(Decimal("49.0")) == 49


def test_store_loads_and_cleans() -> None:
    store = load_dispute_data()
    # R7 / r19 got merged into canonical ids; the odd raw ids are gone.
    assert "R007" in store.riders
    assert "R019" in store.riders
    ids = {t.rider_id for t in store.trips_by_id.values()}
    assert "R7" not in ids and "r19" not in ids

    # 10 exact-duplicate trip pairs were dropped.
    dup_flags = [f for f in store.flags if f.kind == "duplicate_trip"]
    assert len(dup_flags) == 10

    # Metre distances were flagged and converted (Pune riders).
    metre_flags = [f for f in store.flags if f.kind == "metre_distance"]
    assert len(metre_flags) > 0
    # A converted trip now has a sane km distance.
    t = store.trip("T312538")
    assert t is not None and t.distance_km == Decimal(5)
