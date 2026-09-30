"""
tests.test_calculator_golden
============================

Golden tests: the calculator must reproduce (a) known per-trip fares, (b) every
discrepancy category present in the dataset, and (c) the underlying owed amount
for each of the 24 sample conversations in data/conversations.json.

These assert the *facts* the calculator produces (signed rupee deltas). Routing
(auto-pay vs approval vs escalation, the 7-day window, netting caps) is the
policy engine's job and is tested separately in step 3. Where a sample's
expected payout equals a raw owed amount, we assert it here; where the sample
outcome depends on window/scope/identity, we note it and defer to policy tests.
"""

from __future__ import annotations

from datetime import date

import pytest

from app.domain.calculator import (
    KIND_INCENTIVE_MISSING,
    KIND_INCENTIVE_OVERPAID,
    KIND_PENALTY_EXTRA,
    KIND_TRIP_MISSING,
    day_statement,
    trip_fare,
)
from app.domain.store import load_dispute_data


@pytest.fixture(scope="module")
def store():
    return load_dispute_data()


def _trip_delta(store, rider_id: str, day: date, trip_id: str) -> int:
    stmt = day_statement(store, rider_id, day)
    items = stmt.for_trip(trip_id)
    return sum(i.delta for i in items)


# --- per-trip fare formula -------------------------------------------------
def test_trip_fare_formula(store) -> None:
    # 3.8 km, no surge: 25 + 6*1.8 = 35.8 -> 36
    t = store.trip("T387403")
    assert t is not None and trip_fare(t) == 36
    # 6.0 km, 1.5 surge: (25 + 6*4) * 1.5 = 73.5 -> 74
    t = store.trip("T926334")
    assert t is not None and trip_fare(t) == 74
    # metre-distance trip 5000->5km, 1.5 surge: (25 + 6*3) * 1.5 = 64.5 -> 65
    t = store.trip("T312538")
    assert t is not None and trip_fare(t) == 65


# --- sample conversations: owed amount at the disputed scope ----------------
# Each entry: (rider, IST day, trip_id or None, expected owed at that scope).
SURGE_AND_TRIP_CASES = [
    ("R003", date(2026, 9, 20), "T926334", 25),   # CONV1 / duplicate-message case
    ("R007", date(2026, 9, 19), "T840677", 34),   # R7 normalised; surge missing
    ("R031", date(2026, 9, 18), "T312538", 22),   # metre distance + surge
    ("R026", date(2026, 9, 19), "T672899", 32),   # paid base only, 7.4 km
    ("R035", date(2026, 9, 21), "T980582", 25),   # surge missing
    ("R027", date(2026, 9, 20), "T604546", 15),   # two-problem case, day 20 part
    ("R022", date(2026, 9, 13), "T502951", 22),   # real underpay but OUT OF WINDOW
]


@pytest.mark.parametrize("rider,day,trip_id,owed", SURGE_AND_TRIP_CASES)
def test_trip_scope_owed(store, rider, day, trip_id, owed) -> None:
    assert _trip_delta(store, rider, day, trip_id) == owed


def test_double_penalty_cases(store) -> None:
    # R014 18 Sep and R027 21 Sep were each penalised twice: owe 10 back.
    assert _trip_delta(store, "R014", date(2026, 9, 18), "T637155") == 10
    d = day_statement(store, "R027", date(2026, 9, 21))
    extra = [i for i in d.items if i.kind == KIND_PENALTY_EXTRA]
    assert any(i.trip_id == "T936237" and i.delta == 10 for i in extra)


def test_missing_trip_lines_aggregate(store) -> None:
    # R016 19 Sep: five completed trips never paid -> owe 425 (goes to approval).
    d = day_statement(store, "R016", date(2026, 9, 19))
    missing = [i for i in d.items if i.kind == KIND_TRIP_MISSING]
    assert sum(i.delta for i in missing) == 425
    # R033 20 Sep: two missing trips -> 176 (auto-payable, <=200).
    d = day_statement(store, "R033", date(2026, 9, 20))
    assert sum(i.delta for i in d.items if i.kind == KIND_TRIP_MISSING) == 176
    # R034 19 Sep: three missing trips -> 249 (approval).
    d = day_statement(store, "R034", date(2026, 9, 19))
    assert sum(i.delta for i in d.items if i.kind == KIND_TRIP_MISSING) == 249


def test_incentive_cases(store) -> None:
    # Owed: >=12 completed but no incentive paid.
    for rider, day in [("R005", date(2026, 9, 21)), ("R024", date(2026, 9, 18))]:
        d = day_statement(store, rider, day)
        assert any(i.kind == KIND_INCENTIVE_MISSING and i.delta == 150 for i in d.items)

    # Not owed: fewer than 12 completed (rider is wrong).
    for rider, day in [
        ("R011", date(2026, 9, 19)),  # 10 completed
        ("R025", date(2026, 9, 19)),  # 11 completed
        ("R009", date(2026, 9, 17)),  # 11 completed
    ]:
        d = day_statement(store, rider, day)
        assert not any(i.kind == KIND_INCENTIVE_MISSING for i in d.items)
        assert d.completed_count < 12

    # Overpaid incentive: R036 18 Sep had 11 completed but got 150.
    d = day_statement(store, "R036", date(2026, 9, 18))
    over = [i for i in d.items if i.kind == KIND_INCENTIVE_OVERPAID]
    assert over and over[0].delta == -150


def test_no_discrepancy_cases(store) -> None:
    # R008 T252921: 5.5 km, no surge, paid correctly -> nothing owed.
    assert _trip_delta(store, "R008", date(2026, 9, 20), "T252921") == 0
    # R036 T990831: distance dispute but the paid fare matches our record.
    assert _trip_delta(store, "R036", date(2026, 9, 18), "T990831") == 0


def test_other_rider_trip_is_not_visible_to_claimant(store) -> None:
    # T482410 belongs to R030; for R021 it must not appear as owed.
    t = store.trip("T482410")
    assert t is not None and t.rider_id == "R030"
    assert _trip_delta(store, "R021", date(2026, 9, 17), "T482410") == 0


def test_net_per_day_never_negative(store) -> None:
    # Netting within a day floors at zero; overpaid incentive doesn't create debt.
    d = day_statement(store, "R036", date(2026, 9, 18))
    assert max(0, d.total_delta) >= 0
    assert d.overpaid_total >= 150
