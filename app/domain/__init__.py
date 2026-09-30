"""
app.domain
==========

The pure-Python domain core of the dispute desk: no database, no network, no
framework. Everything here is deterministic and unit-testable in isolation, and
it is the ONLY place that decides what a rider should have been paid.

Modules:
  money       - exact half-up rupee rounding (never use float round()).
  cleaning    - normalises the messy source data (rider ids, metre distances,
                IST calendar days, duplicate trip rows).
  models      - immutable typed records: Rider, Trip, PayoutLine, plus the
                DataQualityFlag we raise when the source data looks wrong.
  store       - loads the CSVs, applies cleaning, and answers per-rider /
                per-day / per-trip queries.
  calculator  - the payout calculator: expected fare per trip, the daily
                incentive rule, penalties, and a full "day statement" that
                lines up expected vs actually-paid and surfaces the gaps.

Step 3's policy engine sits on top of this to decide auto-pay vs approval vs
escalation; step 4 loads the same cleaned store into Postgres.
"""
