"""
evals
=====

The evaluation harness for the dispute-desk agent. It talks to a running service
ONLY through the public interface (POST /messages, GET /trace, GET /ops/pending)
plus the PaySwift ledger, so the exact same harness can grade any team's
implementation, not just this one.

  cases   - the test conversations: the 24 provided samples plus authored edge
            cases (boundaries, injection, impersonation, duplicate delivery,
            PaySwift outage).
  scoring - how a conversation's real end state is measured: payout as the
            change in the PaySwift ledger for that rider (polled until stable),
            approval + escalation from /ops/pending, reply facts, latency.
  run     - the CLI entry point: `python evals/run.py <service_url>`.
"""
