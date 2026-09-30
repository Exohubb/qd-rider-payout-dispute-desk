"""
app.db.schema
=============

All database tables, defined with SQLAlchemy Core under one MetaData object.

Two groups of tables:

  Reference (loaded from the cleaned domain store at startup; read-mostly):
    riders, trips, payout_lines, data_quality_flags.

  Operational (written as the agent works):
    messages          - every inbound rider message; PK is the vendor's
                        message_id so a redelivery is deduped and the stored
                        reply is returned instead of paying twice.
    turns             - ordered conversation history (rider + agent) per rider,
                        the agent's short-term memory.
    disputes          - the agent's structured working memory: one row per
                        complaint with a status (needs_info -> ... -> paid/
                        approval/explained/escalated) and the resolved facts.
    trace_steps       - the ordered audit trail powering GET /trace/{rider}.
    outbox            - payouts to send to PaySwift, with a fixed idempotency
                        key so retries never double-pay.
    pending_items     - approvals + escalations powering GET /ops/pending.
    autopay_usage     - per-rider-per-IST-day count enforcing "one auto-pay
                        per rider per day".

Types are portable (generic JSON, Numeric) so the identical schema runs on
Postgres (production) and SQLite (unit tests).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
)

metadata = MetaData()


def _utcnow() -> datetime:
    return datetime.now(UTC)


# --- Reference data --------------------------------------------------------

riders = Table(
    "riders",
    metadata,
    Column("rider_id", String, primary_key=True),
    Column("name", String, nullable=False),
    Column("city", String, nullable=False),
    Column("joined_on", Date, nullable=False),
)

trips = Table(
    "trips",
    metadata,
    Column("trip_id", String, primary_key=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("ist_day", Date, index=True, nullable=False),
    Column("status", String, nullable=False),
    Column("distance_km", Numeric, nullable=False),
    Column("surge_multiplier", Numeric, nullable=False),
)

payout_lines = Table(
    "payout_lines",
    metadata,
    Column("line_id", String, primary_key=True),
    Column("payout_date", Date, index=True, nullable=False),
    Column("rider_id", String, index=True, nullable=False),
    Column("line_type", String, nullable=False),
    Column("trip_id", String, index=True, nullable=True),
    Column("amount", Integer, nullable=False),
)

data_quality_flags = Table(
    "data_quality_flags",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("kind", String, nullable=False),
    Column("rider_id", String, index=True, nullable=True),
    Column("trip_id", String, nullable=True),
    Column("detail", Text, nullable=False),
)


# --- Operational -----------------------------------------------------------

messages = Table(
    "messages",
    metadata,
    # PK is the vendor's wamid so re-delivery is idempotent.
    Column("message_id", String, primary_key=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("text", Text, nullable=False),
    Column("received_at", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    # Reply + processing state so a duplicate returns the SAME reply.
    Column("reply", Text, nullable=True),
    # pending -> processing -> done ; used to serialise duplicate deliveries.
    Column("status", String, default="pending", nullable=False),
)

turns = Table(
    "turns",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("role", String, nullable=False),  # "rider" | "agent"
    Column("message_id", String, nullable=True),
    Column("text", Text, nullable=False),
    Column("at", DateTime(timezone=True), default=_utcnow, nullable=False),
)

disputes = Table(
    "disputes",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("scope", String, nullable=False),  # trip | day | unspecified
    Column("trip_id", String, nullable=True),
    Column("day", Date, nullable=True),
    Column("category", String, nullable=False),
    # needs_info | investigating | paid | pending_approval | explained | escalated
    Column("status", String, default="investigating", nullable=False),
    Column("outcome", String, nullable=True),
    Column("owed", Integer, default=0, nullable=False),
    Column("reason_codes", JSON, nullable=True),
    Column("facts", JSON, nullable=True),
    # A stable natural key ("R003:day=2026-09-20") to dedupe repeat disputes.
    Column("dispute_key", String, index=True, nullable=True),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    Column("updated_at", DateTime(timezone=True), default=_utcnow, nullable=False),
)

trace_steps = Table(
    "trace_steps",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("message_id", String, nullable=True),
    Column("seq", Integer, nullable=False),  # global order per rider
    Column("at", DateTime(timezone=True), default=_utcnow, nullable=False),
    # message_in | tool_call | decision | reply | error
    Column("type", String, nullable=False),
    Column("name", String, nullable=False),
    Column("input", JSON, nullable=True),
    Column("output", JSON, nullable=True),
)

outbox = Table(
    "outbox",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("dispute_id", Integer, ForeignKey("disputes.id"), nullable=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("amount", Integer, nullable=False),  # whole rupees, 1..10000
    Column("reference", String, nullable=False),
    # Fixed per dispute so PaySwift retries are idempotent and never double-pay.
    Column("idempotency_key", String, unique=True, nullable=False),
    # pending -> sending -> sent | failed | needs_ops
    Column("status", String, default="pending", index=True, nullable=False),
    Column("attempts", Integer, default=0, nullable=False),
    # Earliest time the worker may (re)try this row; drives backoff scheduling.
    Column("next_attempt_at", DateTime(timezone=True), nullable=True),
    Column("payswift_payout_id", String, nullable=True),
    Column("last_error", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    Column("updated_at", DateTime(timezone=True), default=_utcnow, nullable=False),
)

pending_items = Table(
    "pending_items",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("rider_id", String, index=True, nullable=False),
    Column("type", String, nullable=False),  # approval | escalation
    Column("amount", Integer, nullable=True),  # rupees for approvals, else null
    Column("reason", Text, nullable=False),
    Column("dispute_id", Integer, ForeignKey("disputes.id"), nullable=True),
    # pending -> approved | rejected
    Column("status", String, default="pending", index=True, nullable=False),
    Column("created_at", DateTime(timezone=True), default=_utcnow, nullable=False),
    Column("resolved_at", DateTime(timezone=True), nullable=True),
    Column("resolved_by", String, nullable=True),
    Column("is_autopay_after_approval", Boolean, default=False, nullable=False),
)

autopay_usage = Table(
    "autopay_usage",
    metadata,
    Column("rider_id", String, primary_key=True),
    Column("business_day", Date, primary_key=True),
    Column("count", Integer, default=0, nullable=False),
)
