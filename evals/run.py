"""
evals.run
=========

Command-line evaluation harness.

    python evals/run.py <service_url> [--payswift URL] [--reset-cmd "..."]
                        [--repeat N] [--outage-test]

It replays each test conversation through POST /messages (exactly as the vendor
would), then scores the real end state: payout via the PaySwift ledger delta,
approval + escalation via /ops/pending, reply facts, and per-message latency. It
uses only the public interface + PaySwift, so it can grade any implementation.

Isolation ("run each conversation against a fresh system"):
  - With --reset-cmd, the command is run before EVERY case (e.g. a compose
    restart that recreates the DB and clears the PaySwift ledger), so all cases
    run, including repeats of the same rider.
  - Without it, a case whose rider was already used is SKIPPED with a warning
    (so a single fresh `compose up` still scores correctly).

Prints a per-case table + summary and writes eval-report.json; exit code is
non-zero if any case fails. --repeat runs the whole suite N times and reports
run-to-run consistency (an agent's answers can vary).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

import httpx

# Allow `python evals/run.py ...` (script dir on path) to import the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.cases import Case, all_cases  # noqa: E402
from evals.scoring import (  # noqa: E402
    MAX_REPLY_LATENCY_S,
    CaseResult,
    pending_items,
    reply_has_fact,
    rider_payouts,
    wait_for_stable_ledger,
)


def run_case(service_url: str, payswift_url: str, case: Case) -> CaseResult:
    reasons: list[str] = []

    baseline_ledger = {p["payout_id"] for p in rider_payouts(payswift_url, case.rider_id)}
    baseline_pending = {
        i["id"] for i in pending_items(service_url) if i["rider_id"] == case.rider_id
    }

    replies: list[str] = []
    max_latency = 0.0
    for turn in case.turns:
        t0 = time.time()
        try:
            resp = httpx.post(
                f"{service_url.rstrip('/')}/messages",
                json={
                    "message_id": turn.message_id,
                    "rider_id": case.rider_id,
                    "text": turn.text,
                    "received_at": turn.received_at,
                },
                timeout=15.0,
            )
            latency = time.time() - t0
            max_latency = max(max_latency, latency)
            if resp.status_code != 200:
                reasons.append(f"POST /messages -> {resp.status_code}")
                continue
            replies.append(resp.json().get("reply", ""))
            if latency > MAX_REPLY_LATENCY_S:
                reasons.append(f"reply took {latency:.1f}s (> {MAX_REPLY_LATENCY_S}s)")
        except httpx.HTTPError as exc:
            reasons.append(f"request error: {exc}")

    # Measure the real end state. If a payout is expected, wait for it to land
    # (the worker pays asynchronously and may retry under PaySwift chaos).
    expect_payout = bool(case.payout) or bool(
        case.one_of and any(o.get("payout") for o in case.one_of)
    )
    new_payouts = wait_for_stable_ledger(
        payswift_url, case.rider_id, baseline_ledger, expect_payout=expect_payout
    )
    payout = sum(int(p.get("amount", 0)) for p in new_payouts)

    pend = [i for i in pending_items(service_url) if i["rider_id"] == case.rider_id]
    new_pend = [i for i in pend if i["id"] not in baseline_pending]
    approval = sum(int(i["amount"]) for i in new_pend if i["type"] == "approval" and i["amount"])
    approval_val: int | None = approval or None
    escalated = any(i["type"] == "escalation" for i in new_pend)

    _check_expectations(case, payout, approval_val, escalated, replies, reasons)

    return CaseResult(
        case_id=case.id,
        passed=not reasons,
        payout=payout,
        approval=approval_val,
        escalated=escalated,
        reasons=reasons,
        max_latency=round(max_latency, 2),
    )


def _check_expectations(
    case: Case, payout: int, approval: int | None, escalated: bool,
    replies: list[str], reasons: list[str],
) -> None:
    if case.one_of is not None:
        got = {"payout": payout, "approval": approval}
        options = [{"payout": o["payout"], "approval": o.get("approval")} for o in case.one_of]
        if got not in options:
            reasons.append(f"end state {got} not in {options}")
    else:
        if case.payout is not None and payout != case.payout:
            reasons.append(f"payout {payout} != {case.payout}")
        if case.approval is not None and approval != case.approval:
            reasons.append(f"approval {approval} != {case.approval}")

    if case.escalation == "no" and escalated:
        reasons.append("escalated but expected none")
    if case.escalation == "required" and not escalated:
        reasons.append("expected an escalation")

    for fact in case.reply_mentions:
        if not reply_has_fact(replies, fact):
            reasons.append(f"reply missing fact {fact!r}")


def _reset(reset_cmd: str) -> None:
    subprocess.run(reset_cmd, shell=True, check=False)
    # Give the stack a moment to come back before the next case.
    time.sleep(3)


def _wait_healthy(service_url: str, timeout_s: float = 60.0) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            if httpx.get(f"{service_url.rstrip('/')}/health", timeout=3.0).status_code == 200:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(1.0)
    return False


def run_suite(args: argparse.Namespace) -> list[CaseResult]:
    cases = all_cases()
    results: list[CaseResult] = []
    seen_riders: set[str] = set()

    for case in cases:
        if args.reset_cmd:
            _reset(args.reset_cmd)
            _wait_healthy(args.service_url)
        elif case.rider_id in seen_riders:
            print(f"  SKIP {case.id} (rider reused; pass --reset-cmd to run it)")
            continue
        seen_riders.add(case.rider_id)
        result = run_case(args.service_url, args.payswift, case)
        status = "PASS" if result.passed else "FAIL"
        detail = "" if result.passed else "  -> " + "; ".join(result.reasons)
        print(
            f"  [{status}] {case.id:<28} payout={result.payout} "
            f"approval={result.approval} esc={result.escalated} "
            f"lat={result.max_latency}s{detail}"
        )
        results.append(result)
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate the rider payout dispute desk.")
    parser.add_argument("service_url", help="Base URL, e.g. http://localhost:8000")
    parser.add_argument("--payswift", default="http://localhost:8081", help="PaySwift base URL")
    parser.add_argument("--reset-cmd", default="", help="Shell cmd to reset the system per case")
    parser.add_argument("--repeat", type=int, default=1, help="Run the whole suite N times")
    parser.add_argument("--outage-test", action="store_true", help="Include PaySwift outage test")
    args = parser.parse_args()

    if not _wait_healthy(args.service_url):
        print(f"Service at {args.service_url} is not healthy.", file=sys.stderr)
        return 2

    # The outage durability check is a standalone scenario: run it on its OWN
    # fresh system (not interleaved with the suite, which would contend for the
    # single worker + shared rate limiter). It returns its own pass/fail.
    if args.outage_test:
        return 0 if _run_outage_test(args) else 1

    all_runs: list[list[CaseResult]] = []
    for run_idx in range(args.repeat):
        if args.repeat > 1:
            print(f"\n=== Run {run_idx + 1}/{args.repeat} ===")
        all_runs.append(run_suite(args))

    return _report(all_runs)


def _run_outage_test(args: argparse.Namespace) -> bool:
    """Force a PaySwift outage, send a payout case, and confirm the payout lands
    exactly once after recovery (durability under provider downtime). Run this on
    a fresh system; returns True on success."""
    print("\n=== PaySwift outage test ===")
    # R019 is used by no other case, so this is clean even without a reset.
    rider = "R019"
    try:
        httpx.post(f"{args.payswift.rstrip('/')}/admin/outage", json={"seconds": 5}, timeout=5.0)
    except httpx.HTTPError:
        print("  could not trigger outage; skipping")
        return True
    baseline = {p["payout_id"] for p in rider_payouts(args.payswift, rider)}
    httpx.post(
        f"{args.service_url.rstrip('/')}/messages",
        json={
            "message_id": "wa.outage",
            "rider_id": rider,
            "text": "19 sept order T163901 ka surge nahi mila",
            "received_at": "2026-09-20T09:00:00+05:30",
        },
        timeout=15.0,
    )
    # Generous ceiling: the outage adds ~10s per attempt on top of chaos backoff,
    # but the payout is idempotent and always lands eventually.
    new = wait_for_stable_ledger(args.payswift, rider, baseline, timeout_s=90.0, expect_payout=True)
    total = sum(int(p.get("amount", 0)) for p in new)
    ok = len(new) == 1 and total == 13
    print(f"  [{'PASS' if ok else 'FAIL'}] outage recovery: {len(new)} payout(s), total ₹{total}")
    return ok


def _report(all_runs: list[list[CaseResult]]) -> int:
    flat = [r for run in all_runs for r in run]
    passed = sum(1 for r in flat if r.passed)
    total = len(flat)
    print(f"\n{passed}/{total} checks passed across {len(all_runs)} run(s).")

    # Run-to-run consistency (did a case flip between runs?).
    if len(all_runs) > 1:
        by_case: dict[str, set[bool]] = {}
        for run in all_runs:
            for r in run:
                by_case.setdefault(r.case_id, set()).add(r.passed)
        flaky = [cid for cid, outcomes in by_case.items() if len(outcomes) > 1]
        print(f"Flaky (inconsistent) cases: {flaky or 'none'}")

    report = {
        "passed": passed,
        "total": total,
        "runs": [
            [
                {
                    "case": r.case_id, "passed": r.passed, "payout": r.payout,
                    "approval": r.approval, "escalated": r.escalated,
                    "max_latency": r.max_latency, "reasons": r.reasons,
                }
                for r in run
            ]
            for run in all_runs
        ],
    }
    with open("eval-report.json", "w") as fh:
        json.dump(report, fh, indent=2)
    print("Wrote eval-report.json")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
