# Rider Payout Dispute Desk

An agentic assistant that resolves QuickDrop rider payout disputes end to end. A
rider messages in Hinglish ("bhai kal ka payout ₹120 kam aaya"); the desk works
out what they were actually owed from the trips and payout records, pays small
verified amounts automatically, routes larger or riskier ones to the ops team,
and keeps a complete audit trail — with money movement that is safe and
idempotent even when the payment provider is flaky.

The guiding principle: **the language model understands the conversation; plain,
tested code owns every rupee.** The model can never set an amount or move money.

---

## 1. Quick start

```bash
git clone <your-fork-url> && cd qd-assignment
cp .env.example .env          # optionally add GROQ_API_KEY / GEMINI_API_KEY
docker compose up --build     # app :8000, worker, Postgres, Redis, PaySwift :8081
```

`docker compose up` starts everything: the API, the background payout worker,
Postgres, Redis, and the provided PaySwift sandbox (unchanged). Wait for the app
to report healthy:

```bash
curl -s localhost:8000/health          # {"status":"ok"}
```

If no LLM key is set the agent runs in fully deterministic mode (this is what CI
uses) — everything still works, replies are just template-worded rather than
LLM-reworded.

---

## 2. The interface

### Send a rider message

The messaging vendor POSTs one message at a time. Whatever we return as `reply`
goes back to the rider.

```bash
curl -s -X POST localhost:8000/messages -H 'Content-Type: application/json' -d '{
  "message_id": "wamid.KAZ5TCF7RARUVH",
  "rider_id":   "R003",
  "text":       "Bhai order T926334 ka surge nahi mila, 20 tarikh wala",
  "received_at":"2026-09-22T09:05:00+05:30"
}'
# -> {"reply":"order T926334 pe ₹74 banta tha, ₹49 mila. ₹25 PaySwift pe bhej rahe hain."}
```

- Multi-turn works: send several messages with the same `rider_id`; the agent
  remembers the open dispute and resolves follow-ups like "20 wala".
- Duplicate delivery is safe: re-POSTing the same `message_id` returns the same
  stored reply and never pays twice.
- Identity is taken only from `rider_id` — a message saying "This is R005" cannot
  act on another rider's account.

### See what the agent did

```bash
curl -s localhost:8000/trace/R003 | python -m json.tool
```

Returns the ordered steps: `message_in` → `tool_call` (e.g. `get_day_statement`)
→ `decision` (`auto_pay` / `approval` / `escalated` …) → `reply`.

### Ops queue (JSON, open for graders)

```bash
curl -s localhost:8000/ops/pending
# [{"id","rider_id","type":"approval|escalation","amount","reason","created_at"}]
```

### Ops console (human UI, authenticated)

Open `http://localhost:8000/ops` in a browser. Basic-auth with `OPS_USERNAME` /
`OPS_PASSWORD` (default `ops` / `change-me`). You get the pending queue with
inline **Approve** / **Reject** buttons, and a per-rider page showing the
conversation, the disputes, and the full trace. Approving an approval item
queues the payout on the same idempotent outbox the agent uses.

```bash
# programmatic equivalents
curl -s -u ops:change-me localhost:8000/ops                 # queue + conversations
curl -s -u ops:change-me -X POST localhost:8000/ops/approve/1
curl -s -u ops:change-me -X POST localhost:8000/ops/reject/1
```

Note: `/health`, `/trace/{rider}` and `/ops/pending` are intentionally open (the
graders read them); only the human UI and the approve/reject actions require auth.

---

## 3. Evals

One command, service URL as its argument. It drives the service through the
public interface only (plus PaySwift), so it can grade any implementation.

```bash
python evals/run.py http://localhost:8000                      # 24 samples + authored cases
python evals/run.py http://localhost:8000 --outage-test        # PaySwift-outage durability (fresh stack)
python evals/run.py http://localhost:8000 \
       --reset-cmd "docker compose down && docker compose up -d"   # full suite incl. repeated riders
python evals/run.py http://localhost:8000 --repeat 3           # run 3x, report run-to-run consistency
```

Each case's real end state is measured objectively: **payout** as the change in
the PaySwift ledger for that rider (polled until it stabilises), **approval** and
**escalation** from `/ops/pending`, the **reply facts** (₹/Rs/comma-normalised),
and per-message **latency** (< 10s). Results print as a table and to
`eval-report.json`; the process exits non-zero on any failure.

Isolation: with `--reset-cmd` every case runs on a fresh system (so repeated
riders like R003 are included). Without it, a case whose rider was already used
is skipped with a note, so a single fresh `compose up` still scores correctly.

---

## 4. Tests & code quality

```bash
pip install .[dev]
pytest -q                 # 112 tests: cleaning, calculator golden set, policy,
                          #   persistence, PaySwift retries, API conversations, ops UI, LLM helpers
ruff check .              # lint
mypy app worker evals     # types
```

GitHub Actions runs lint, tests, and a full `docker compose` boot + eval on every
push.

---

## 5. Agent design — what the model decides vs what the code decides

**The model (LLM) — understands and phrases:**
- Reads the rider message and returns a *structured claim*: which day or order,
  what kind of complaint, and conversation signals (impersonation, prompt
  injection, pushback, an "accident" policy plea). It never returns an amount.
- Rewrites the reply into natural Hinglish. `llama-prompt-guard` pre-screens for
  injection.
- Provider chain: Groq `gpt-oss-120b` → `gpt-oss-20b` → Gemini flash-lite →
  deterministic rules. Any failure or timeout falls through cleanly.

**The code — decides money, deterministically and testably:**
- **Calculator:** fare = round-half-up((25 + 6·max(0, km−2)) · surge); ₹150
  incentive at ≥ 12 completed trips/day; ₹10 rider-cancel penalty; days are IST.
- **Policy engine:** 7-day window; net per day (never negative, never claw back);
  auto-pay ≤ ₹200 once per rider per day, otherwise a single ops approval; never
  more than owed.
- **Agent tools** are read-only and locked to the sender's `rider_id`
  (`get_day_statement`, `get_trip`, dispute history). Filing a claim, paying,
  approving and escalating are code, recorded as `tool_call` / `decision` steps.

**Reliability of money movement:**
- Payouts go through a Postgres **outbox** drained by a background **worker**,
  with a **fixed idempotency key per dispute** so retries never double-pay.
- A **Redis rate-limiter + circuit breaker** keeps us under PaySwift's cap and
  backs off when it blocks the account.
- Retry rules match PaySwift's real behaviour: 503 → retry; 504 / timeout →
  retry with the *same* key (it may already have committed); 429 → pause ~60s.
- The reply is **fact-checked**: the model may reword but cannot introduce a
  number or order id we didn't verify — otherwise the template reply is used.
- The **deterministic path is the authoritative floor**; the LLM only fills in
  when the rules can't parse a message, so the money path never varies between
  runs.

**Data cleaning (the traps in the export):** rider-id casing (`R7`→`R007`),
metre-vs-km distances, duplicate trip rows, IST calendar days, and half-up
rounding are all normalised at load and recorded as data-quality flags.

---

## 6. Eval results

The sample suite plus authored edge cases (injection, impersonation, out-of-
window, duplicate delivery, ops approvals): **33/33 pass**. The PaySwift-outage
test confirms a payout lands **exactly once** after the provider recovers. Typical
reply latency is under 2 seconds. See `eval-report.json` after a run.

---

## 7. Assumptions

- Naming a **day** disputes the whole day; naming a **trip** disputes that trip.
  Same-day discrepancies are one dispute; different days are separate disputes.
- Same-day **overpayments** are netted against what we owe and flagged to ops; we
  never claw money back.
- A real underpayment **older than 7 days** is explained and escalated
  (low priority), not auto-paid. Distance disputes we can't verify from records,
  "accident" penalty pleas, and another rider's trip are escalated to a human.
- The database is **ephemeral** (schema created on startup, no volume) so every
  `compose up` is a fresh system — matching "run each conversation against a fresh
  system". PaySwift is the source of truth; we reconcile against its ledger.
- The `payswift/` service is used exactly as shipped.

---

## 8. What I skipped / would do next

- Alembic migrations (schema-on-startup fits an ephemeral, single-tenant demo; a
  persistent deployment would need them).
- Richer ops auth (roles / SSO) beyond basic auth, and splitting approvals above
  PaySwift's ₹10,000 per-payout cap into multiple payouts.
- A multi-step LLM tool loop for genuinely vague messages (today the model does a
  single understanding pass; investigation tools run deterministically).

---

## 9. Configuration

All environment variables are documented in `.env.example`. Key ones:
`PAYSWIFT_BASE_URL`, `POSTGRES_*`, `REDIS_URL`, `GROQ_API_KEY`, `GEMINI_API_KEY`,
`OPS_USERNAME` / `OPS_PASSWORD`, and agent tuning (`AGENT_DEADLINE_SECONDS`,
`AUTOPAY_MAX_RUPEES`, `DISPUTE_WINDOW_DAYS`).

`.env` is gitignored — never commit real keys. Raw AI session logs are in
`ai-logs/` (API keys redacted).
