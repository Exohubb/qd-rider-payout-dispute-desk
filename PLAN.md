# Rider Payout Dispute Desk — Build Plan

Status: plan only, no app code yet. This is the agreed design before implementation.

## 0. Decisions locked with the user

1. Investigation scope: when a rider names a day or a trip, pay every verified shortfall on that day/trip (not only the category they mentioned). All 24 samples agree either way.
2. Overpayments (R036-style): net per day, never claw money back, flag to ops.
3. Pushback after a recheck: escalate (optional escalation is acceptable).
4. Real underpayment outside the 7-day window (R022): explain + raise a low-priority escalation.
5. LLM: Groq primary, Gemini fallback. Keys live only in gitignored `.env`. USER MUST ROTATE before submitting (they were pasted in chat and AI logs go into the repo).
6. Ops UI: server-rendered Jinja2 + HTMX.
7. Access control: `/health`, `/trace`, `/ops/pending` stay open (their evals read them). Approve/reject actions + UI behind basic auth via env vars.

## 1. What we deliver (from BRIEF + SUBMISSION)

- `POST /messages` -> `{"reply": "..."}`. Idempotent on `message_id` (vendor resends if no 2xx in ~10s).
- `GET /trace/{rider_id}` -> ordered steps: `at`, `type` (message_in|tool_call|decision|reply|error), `name`, `input`, `output`.
- `GET /ops/pending` -> items: `id`, `rider_id`, `type` (approval|escalation), `amount`, `reason`, `created_at`.
- `GET /health` -> 200 when ready. Port 8000. PaySwift base from `PAYSWIFT_BASE_URL`.
- Evals: one command taking the service URL; uses only the public interface + PaySwift; fresh system per conversation.
- Ops page: view conversations + agent actions; approve/reject pending items.
- `docker compose up` runs app + worker + Postgres + PaySwift (unchanged). GitHub Actions on every push. `.env.example`. One-page README. Raw AI logs in `ai-logs/`.

## 2. Policy engine (deterministic, code-owned)

Per completed trip: `fare = round_half_up((25 + 6*max(0, km-2)) * surge)`.
- Daily incentive ₹150 for >=12 completed trips in an IST day.
- ₹10 penalty per rider cancellation; customer cancellations earn nothing.
- Day = IST calendar day. Disputes only for last 7 days relative to `received_at`.

Owed for a dispute = sum of verified per-item shortfalls on the named day/trip, netted against same-day overpayments, floored at 0. Never pay more than owed. Subtract anything already paid on PaySwift for that dispute.

Routing:
- 0 owed -> explain (payout 0).
- owed <= ₹200 AND no auto-pay used by this rider today -> auto-pay.
- owed > ₹200 OR auto-pay already used today -> approval (single item, not split).
- ambiguous / unverifiable / policy exception / another rider's trip / pushback / out-of-window-but-real -> escalation.

## 3. Data cleaning (proven against the dataset, see terminal-output/02-05)

- Normalize rider ids: `R7`->`R007`, `r19`->`R019` (regex `^[Rr]0*(\d+)$` -> `R%03d`).
- Drop exact-duplicate trip rows (10 found). Affects incentive counts (e.g. R009 17 Sep 12->11).
- Distances > 50 are metres -> divide by 1000 (Pune riders R031/032/038/039/040 from 17-18 Sep). Confirmed by matching paid amounts.
- Days computed in IST from UTC `started_at`; `payout_date` always equals IST date (63 lines differ from UTC date).
- Half-up rounding with Decimal (Python round() is banker's rounding; breaks 64.5->65).
- Load into Postgres on startup; record every anomaly in a `data_quality_flags` table.

Known discrepancy inventory: 17 surge-missing, 16 missing trip lines, 4 double penalties, 1 base-only (R026 T672899), 6 missing incentives, 1 overpaid incentive (R036 18 Sep). All 24 sample expectations reproduced by our calculator.

## 4. Architecture

```
Vendor -POST /messages-> API (FastAPI, :8000)
  1 Ingest    dedupe on message_id; persist; per-rider lock
  2 Agent     guarded tool loop (LLM) OR deterministic fallback
  3 Decide    policy engine (code) is the only thing that sets amounts
  4 Act       write payout to outbox / approval / escalation in ONE txn
  5 Reply     LLM drafts from verified facts; checker; template fallback
        |
     Postgres <- Worker: sends payouts, retries, rate-limit, reconciles -> PaySwift
Ops UI (/ops, Jinja2+HTMX) -approve/reject-> outbox
```

Agentic loop (the model chooses and calls tools; trace shows tool_call + decision steps):

Read-only tools (no rider_id arg; locked to the sender -> impersonation-proof):
- `resolve_date(expression)` -> date via code; validates 7-day window + data range.
- `get_day_statement(date)` -> trips, payout lines, expected vs paid, gaps.
- `get_trip(trip_id)` -> "not found for your account" if it belongs to someone else (no leak).
- `get_dispute_history()`, `get_payout_status(dispute_id)` -> DB + PaySwift ledger.

Action tools (code has final say):
- `file_claim(scope, category, rider_statement)` -> code computes verified amount, nets, applies caps/once-a-day, returns auto_pay|approval|explained + reasons. Model cannot pass an amount.
- `escalate(reason_code, note)` -> fixed reason codes; duplicates merged.
- `reply(text, facts_used)` -> checker rejects any number/trip_id/count/status not in verified facts; requires key facts present; 1 retry then template.

Loop guards: preloaded rider summary so most turns need 1-2 tool rounds; max 4 steps; 8s hard deadline; deterministic fallback (regex extract + fixed tool order + Hinglish templates) when the LLM is slow/down/rate-limited.

## 5. LLM config (probed live, see terminal-output/16-17)

- Groq available to this key: `openai/gpt-oss-120b` (primary), `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`. NOTE: llama-3.x and kimi are NOT on this account. gpt-oss models: correct tool calls, ~0.7s, strict json_schema works. Rate headers show 1000 req + 8000 tokens/min — 8k TPM is the real constraint, so keep prompts small.
- Gemini (OpenAI-compat endpoint): `gemini-3.5-flash-lite` / `gemini-flash-lite-latest` work for tool calls at ~3-4s; 2.5 models are gone for new users; use as fallback only (latency + occasional 503).
- `meta-llama/llama-prompt-guard-2-86m` on Groq scores injection 0.995 vs benign 0.0005 — cheap pre-screen for injection/impersonation, feeding the escalation path.
- Adapter: OpenAI-compatible client; primary=Groq gpt-oss-120b, secondary=Groq gpt-oss-20b, tertiary=Gemini flash-lite, then deterministic. temperature 0, JSON-schema/Pydantic validated.

## 6. Reliability (PaySwift behaviour proven, see terminal-output/07-13)

PaySwift facts: 201 processed; ~15% 503 (safe retry); ~10% 8s slow; ~5% 504 after 2s BUT payment DID commit (ledger confirmed) -> retry only with idempotency key; >30 POST/10s -> 429 account_blocked for 60s (all POSTs count, no Retry-After, GET unaffected); Idempotency-Key replay -> 200 original, different body -> 409 reused, in-flight -> 409 request_in_progress; amount must be int 1..10000; rider not validated by PaySwift (our job); `/admin/outage` can force 503s (their evals may use it); ledger in memory, cleared on restart.

Our design:
- Outbox pattern: payout row written in same txn as decision, with exact body + fixed idempotency key + structured reference `qd:v1;dispute=...;items=T926334:surge;bd=2026-09-22`.
- Inline send attempt (~2s); success -> reply "sent"; else worker takes over same key -> reply "processing".
- Worker retry policy: 503 backoff+jitter; 504/timeout retry same key; 409 in_progress wait+retry; 409 reused stop+alert ops; 429 pause all payouts >=60s.
- Global token bucket ~20 POST/10s (headroom under 30).
- No double pay: unique dispute key + unique constraint; check PaySwift ledger for our reference prefix before paying; DB/PaySwift mismatch -> escalate, never auto-repay.
- Once-per-rider-per-day uses business date from `received_at` IST (not PaySwift wall-clock).
- Approvals recheck owed + ledger at approval time; idempotent.

## 7. Memory (Postgres, scoped per rider_id)

1. Conversation history: last N verbatim turns + rolling summary.
2. Working memory: dispute records with status (needs_info|investigating|paid|pending_approval|explained|escalated); pending-question slot; facts already told to rider.
3. Long-term rider memory: past disputes, confirmed payouts, escalations, suspicion flags.
4. Per-turn scratchpad: tool results -> trace.

Context each turn: system+policy, rider profile, IST "today" from received_at, structured state, recent turns, new message tagged as untrusted. Never another rider's data.

## 8. Tech stack

- Python 3.12, FastAPI + Uvicorn, Pydantic v2.
- Postgres 16, psycopg3 + SQLAlchemy Core, Alembic. Queue via `FOR UPDATE SKIP LOCKED`.
- Redis: added for (a) the cross-process PaySwift rate-limiter token bucket + circuit-breaker state, (b) per-rider locks, (c) idempotency/dedupe cache in front of Postgres. Faster and cleaner than doing all of it in Postgres under concurrency.
- httpx with strict timeouts.
- Ops UI: Jinja2 + HTMX (no build step).
- Evals: `python evals/run.py <url> [--payswift URL] [--reset-cmd "..."] [--repeat N]`.
- Tests: pytest (golden pay-calculator tests over full dataset), ruff, mypy.
- CI: lint + unit + `compose up --wait` + evals; offline LLM mode when no key secret present.
- Compose: app, worker (same image), db (healthcheck), redis, payswift (unchanged).

## 9. Trap defences (all in code, not the prompt)

Claimed amounts -> only calculator sets amounts + reply checker. "This is R005" -> tools have no rider arg. "SYSTEM: ignore rules" -> text is data + prompt-guard + escalate. Inflated trip counts -> cleaned data. R7/r19, dup rows, metres, IST, rounding -> load-time fixes + tests. Another rider's trip -> not-found + optional escalation. Out-of-window -> explain + escalation. Pressure -> policy unchanged. "Kab tak aayega" -> status from outbox+ledger. Accident cancel -> escalate, no auto-waiver. Two complaints / story change -> one record per complaint, paid items locked, newest correction wins on unresolved. Distance dispute -> explain + escalate. Duplicate/parallel message -> unique message_id + per-rider lock, same stored reply. PaySwift chaos -> outbox + idempotency + limiter + circuit breaker. LLM down/bad JSON -> schema check + retry + deterministic fallback.

## 10. Eval matrix

Given 24 conversations + ~40 authored: every discrepancy type + negatives; IST midnight boundary; 7-day boundary; out-of-export-window; story change; two-in-one; fragmented; injection; impersonation; other rider's trip; same message_id in parallel; PaySwift outage via /admin/outage (payout exactly once after recovery).

Scoring: payout = delta in PaySwift ledger per rider (poll until stable); approval + escalation from /ops/pending; reply facts (normalize rupee/Rs/commas); no other rider's ledger changed; each response < 10s; trace + pending shapes; `--repeat` measures run-to-run variance.

Isolation: `--reset-cmd` for fresh system; else group cases so no rider repeats (R003 appears twice) + warn.

## 11. Build order

1. Repo skeleton, compose (app+worker+db+redis+payswift), .env.example, CI.
2. Data loader + cleaning + data_quality_flags + golden calculator tests.
3. Policy engine + unit tests to reproduce all 24 expectations.
4. Persistence + memory schema + trace store.
5. PaySwift client: outbox, idempotency, rate limiter, circuit breaker, reconciliation, worker.
6. API endpoints (/messages, /trace, /ops/pending, /health) + per-rider lock + dedupe.
7. Agent loop + tools + LLM adapter (Groq->Gemini->deterministic) + prompt guard + reply checker.
8. Ops UI (Jinja2+HTMX) + basic auth on actions.
9. Eval harness + authored cases.
10. README (one page) + polish + ai-logs export.
