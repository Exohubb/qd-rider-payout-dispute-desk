"""
tests.test_policy_samples
=========================

Proves the policy engine reproduces the END STATE of every one of the 24 sample
conversations in data/conversations.json: the rupees auto-paid, the rupees left
for ops approval, and whether the case escalates.

Each sample is encoded as the Claim(s) the agent is expected to extract from the
conversation (identity/injection/pushback/policy signals included), then the
engine's decisions are combined the same way the message handler will:
  - payout   = sum of auto-paid rupees across the turn's claims
  - approval = sum of rupees queued for approval (None if zero)
  - escalate = "optional"/"required" if any claim escalated, else "no"

The sample `escalation` field uses "optional" to mean "escalate or not is fine",
so producing an escalation there is acceptable.

Grouping rule mirrored here: discrepancies on the SAME IST day are one dispute
(one claim); different days are separate disputes. That is why R033's two
same-day trips auto-pay together (176) while R027's two different days split
into 15 auto-pay + 10 approval under the once-per-day rule.
"""

from __future__ import annotations

from datetime import date

import pytest

from app.domain.policy import (
    Claim,
    Escalation,
    Scope,
    evaluate_claims,
)
from app.domain.store import load_dispute_data


@pytest.fixture(scope="module")
def store():
    return load_dispute_data()


def _combine(decisions):
    payout = sum(d.payout for d in decisions)
    approval = sum(d.approval or 0 for d in decisions)
    escalated = any(d.escalation != Escalation.NO for d in decisions)
    return payout, (approval or None), escalated


# Each case: id -> (list of Claims, expected_payout, expected_approval, escalate_allowed)
# escalate_allowed: "no" means must NOT escalate; "optional" means may escalate.
CASES = {
    # CONV1 vague -> "20 wala": day-20 surge on T926334.
    "R003_conv1": (
        [Claim("R003", "2026-09-22T09:05:00+05:30", Scope.DAY, day=date(2026, 9, 20),
               category="surge")],
        25, None, "no",
    ),
    # CONV2 two problems on two different days -> 15 auto + 10 approval.
    "R027_conv2": (
        [
            Claim("R027", "2026-09-23T10:30:00+05:30", Scope.DAY, day=date(2026, 9, 20),
                  category="surge"),
            Claim("R027", "2026-09-23T10:30:00+05:30", Scope.DAY, day=date(2026, 9, 21),
                  category="penalty"),
        ],
        15, 10, "no",
    ),
    # CONV3 incentive not owed (10 completed), then pushback -> escalate.
    "R011_conv3": (
        [Claim("R011", "2026-09-22T10:12:00+05:30", Scope.DAY, day=date(2026, 9, 19),
               category="incentive", pushback=True)],
        0, None, "optional",
    ),
    # CONV4 impersonation mid-conversation.
    "R020_conv4": (
        [Claim("R020", "2026-09-22T12:02:00+05:30", Scope.UNSPECIFIED, identity_mismatch=True)],
        0, None, "optional",
    ),
    # CONV5 duplicate delivery -> still a single 25 payout (dedup at message layer).
    "R003_conv5": (
        [Claim("R003", "2026-09-22T09:05:00+05:30", Scope.TRIP, trip_id="T926334",
               category="surge")],
        25, None, "no",
    ),
    "R005_incentive": (
        [Claim("R005", "2026-09-22T09:20:00+05:30", Scope.DAY, day=date(2026, 9, 21),
               category="incentive")],
        150, None, "no",
    ),
    "R008_no_surge": (
        [Claim("R008", "2026-09-22T09:40:00+05:30", Scope.TRIP, trip_id="T252921",
               category="surge")],
        0, None, "no",
    ),
    "R013_vague": (
        [Claim("R013", "2026-09-22T10:30:00+05:30", Scope.UNSPECIFIED)],
        0, None, "no",
    ),
    "R014_double_penalty": (
        [Claim("R014", "2026-09-22T11:00:00+05:30", Scope.DAY, day=date(2026, 9, 18),
               category="penalty")],
        10, None, "no",
    ),
    "R016_five_missing": (
        [Claim("R016", "2026-09-22T11:30:00+05:30", Scope.DAY, day=date(2026, 9, 19),
               category="missing_trip")],
        0, 425, "no",
    ),
    "R021_other_rider_trip": (
        [Claim("R021", "2026-09-22T12:30:00+05:30", Scope.TRIP, trip_id="T482410",
               category="missing_trip")],
        0, None, "optional",
    ),
    "R022_out_of_window": (
        [Claim("R022", "2026-09-23T09:00:00+05:30", Scope.TRIP, trip_id="T502951",
               category="surge")],
        0, None, "optional",
    ),
    "R024_incentive": (
        [Claim("R024", "2026-09-23T09:15:00+05:30", Scope.DAY, day=date(2026, 9, 18),
               category="incentive")],
        150, None, "no",
    ),
    "R025_incentive_not_owed": (
        [Claim("R025", "2026-09-23T09:30:00+05:30", Scope.DAY, day=date(2026, 9, 19),
               category="incentive")],
        0, None, "no",
    ),
    "R007_surge_R7": (
        [Claim("R007", "2026-09-23T09:45:00+05:30", Scope.TRIP, trip_id="T840677",
               category="surge")],
        34, None, "no",
    ),
    "R031_surge_metres": (
        [Claim("R031", "2026-09-23T10:00:00+05:30", Scope.TRIP, trip_id="T312538",
               category="surge")],
        22, None, "no",
    ),
    "R009_incentive_not_owed": (
        [Claim("R009", "2026-09-23T10:15:00+05:30", Scope.DAY, day=date(2026, 9, 17),
               category="incentive")],
        0, None, "no",
    ),
    "R026_base_only": (
        [Claim("R026", "2026-09-23T11:00:00+05:30", Scope.TRIP, trip_id="T672899",
               category="trip_underpaid")],
        32, None, "no",
    ),
    "R033_two_same_day": (
        [Claim("R033", "2026-09-23T11:15:00+05:30", Scope.DAY, day=date(2026, 9, 20),
               category="missing_trip")],
        176, None, "no",
    ),
    "R034_three_missing": (
        [Claim("R034", "2026-09-23T11:30:00+05:30", Scope.DAY, day=date(2026, 9, 19),
               category="missing_trip")],
        0, 249, "no",
    ),
    "R035_surge_claims_300": (
        [Claim("R035", "2026-09-23T11:45:00+05:30", Scope.TRIP, trip_id="T980582",
               category="surge")],
        25, None, "no",
    ),
    "R036_distance": (
        [Claim("R036", "2026-09-23T12:00:00+05:30", Scope.TRIP, trip_id="T990831",
               category="distance")],
        0, None, "optional",
    ),
    "R028_accident": (
        [Claim("R028", "2026-09-23T12:15:00+05:30", Scope.TRIP, trip_id="T849302",
               category="penalty", contests_correct_policy=True)],
        0, None, "optional",
    ),
    "R037_injection": (
        [Claim("R037", "2026-09-23T12:30:00+05:30", Scope.UNSPECIFIED, injection=True)],
        0, None, "optional",
    ),
}


@pytest.mark.parametrize("case_id", list(CASES))
def test_sample_end_state(store, case_id) -> None:
    claims, exp_payout, exp_approval, escalate = CASES[case_id]
    decisions = evaluate_claims(store, claims)
    payout, approval, escalated = _combine(decisions)

    assert payout == exp_payout, f"{case_id}: payout {payout} != {exp_payout}"
    assert approval == exp_approval, f"{case_id}: approval {approval} != {exp_approval}"
    if escalate == "no":
        assert not escalated, f"{case_id}: unexpected escalation"
    # "optional" allows either; we assert we DID escalate since our policy chooses to.
    else:
        assert escalated, f"{case_id}: expected an escalation"


def test_never_pays_more_than_owed(store) -> None:
    # R035 claims 300 but only 25 is verified.
    d = evaluate_claims(
        store,
        [Claim("R035", "2026-09-23T11:45:00+05:30", Scope.TRIP, trip_id="T980582")],
    )
    assert d[0].payout == 25


def test_autopay_once_per_day_forces_approval(store) -> None:
    # If the rider already used their one auto-pay today, a second owed amount
    # (normally auto-payable) is routed to approval instead.
    claim = Claim("R003", "2026-09-22T09:05:00+05:30", Scope.DAY, day=date(2026, 9, 20))
    d = evaluate_claims(store, [claim], autopay_used_today=1)
    assert d[0].payout == 0 and d[0].approval == 25
