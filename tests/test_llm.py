"""
tests.test_llm
=============

Unit tests for the LLM layer's PURE logic (no network): the reply fact-checker,
the JSON-to-Claims mapping, and the "weak extraction" detection that triggers
the deterministic fallback. These guarantee the safety-critical behaviour - a
rephrase can never invent a number, and the LLM's structured output maps to the
exact same Claim contract the policy engine expects - without calling a model.
"""

from __future__ import annotations

from datetime import date

from app.agent.agent import _is_weak
from app.agent.extract import Extraction, Intent
from app.domain.policy import Claim, Scope
from app.domain.store import load_dispute_data
from app.llm.rephrase import _is_fact_safe
from app.llm.understand import _parse_dates, _to_extraction

STORE = load_dispute_data()


# --- reply fact-checker -----------------------------------------------------


def test_fact_safe_allows_same_facts() -> None:
    template = "order T926334 pe ₹74 banta tha, ₹49 mila. ₹25 bhej rahe hain."
    ok = "Bhai T926334 pe ₹74 banta tha par ₹49 mila; ₹25 bhej rahe hain."
    assert _is_fact_safe(ok, template)


def test_fact_safe_rejects_new_number() -> None:
    template = "₹25 bhej rahe hain."
    assert not _is_fact_safe("₹250 bhej rahe hain.", template)  # invented amount


def test_fact_safe_rejects_dropped_trip() -> None:
    template = "order T926334 pe ₹25 bhej rahe hain."
    assert not _is_fact_safe("₹25 bhej rahe hain.", template)  # trip id lost


# --- JSON -> Claims mapping --------------------------------------------------


def test_to_extraction_injection() -> None:
    ext = _to_extraction("R003", "2026-09-22T09:00:00+05:30", STORE, {"injection": True})
    assert ext.claims[0].injection


def test_to_extraction_identity() -> None:
    ext = _to_extraction(
        "R020", "2026-09-22T12:00:00+05:30", STORE, {"identity_mismatch": True}
    )
    assert ext.claims[0].identity_mismatch


def test_to_extraction_trip_claim() -> None:
    ext = _to_extraction(
        "R003", "2026-09-22T09:05:00+05:30", STORE,
        {"intent": "claims", "trip_ids": ["T926334"], "category": "surge"},
    )
    assert ext.claims[0].scope == Scope.TRIP
    assert ext.claims[0].trip_id == "T926334"


def test_to_extraction_day_claim() -> None:
    ext = _to_extraction(
        "R003", "2026-09-22T09:05:00+05:30", STORE,
        {"intent": "claims", "dates": ["2026-09-20"], "category": "surge"},
    )
    assert ext.claims[0].scope == Scope.DAY
    assert ext.claims[0].day == date(2026, 9, 20)


def test_to_extraction_ack_and_status() -> None:
    when = "2026-09-22T09:00:00+05:30"
    assert _to_extraction("R003", when, STORE, {"intent": "ack"}).intent == Intent.ACK
    assert _to_extraction("R003", when, STORE, {"intent": "status"}).intent == Intent.STATUS


def test_parse_dates_skips_invalid() -> None:
    assert _parse_dates(["2026-09-20", "kal", "not-a-date"]) == [date(2026, 9, 20)]


# --- weak-extraction detection (fallback trigger) ---------------------------


def test_is_weak_true_for_vague() -> None:
    ext = Extraction(Intent.CLAIMS, [Claim("R003", "t", scope=Scope.UNSPECIFIED)])
    assert _is_weak(ext)


def test_is_weak_false_for_concrete_or_guard() -> None:
    concrete = Extraction(
        Intent.CLAIMS, [Claim("R003", "t", scope=Scope.DAY, day=date(2026, 9, 20))]
    )
    guard = Extraction(Intent.CLAIMS, [Claim("R003", "t", scope=Scope.UNSPECIFIED, injection=True)])
    assert not _is_weak(concrete)
    assert not _is_weak(guard)
    assert not _is_weak(Extraction(Intent.ACK))
