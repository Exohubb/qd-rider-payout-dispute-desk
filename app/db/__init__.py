"""
app.db
======

Persistence layer for the dispute desk.

  schema     - SQLAlchemy Core table definitions (one MetaData for the whole
               app). Portable types (generic JSON, Numeric) so the same schema
               runs on Postgres in production and SQLite in unit tests.
  engine     - engine + session factory, schema creation, and reference-data
               loading on startup. The DB is recreated on each `compose up`, so
               we create the schema from metadata rather than running Alembic.
  repo       - the repository: all reads/writes the app and worker perform
               (messages + dedupe, conversation turns, trace steps, disputes,
               the payout outbox, ops pending items, and the once-per-day
               auto-pay counter).

Design choice: the cleaned CSV data (riders/trips/payout_lines) is loaded into
Postgres for the ops UI and durability, but the money maths still runs against
the in-memory domain store for speed and determinism. The DB is the record of
what the AGENT did; the domain store is the record of what SHOULD have happened.
"""
