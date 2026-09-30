"""
tests.conftest
==============

Shared pytest setup. The most important thing it does runs at IMPORT time,
before any app module is imported: it points the service at an in-memory SQLite
database via DATABASE_URL. That lets the full app (including startup, which
creates the schema and loads reference data) run in CI and locally without a
live Postgres, while production still uses Postgres from the assembled URL.

SQLite here uses a single shared connection (StaticPool, configured in
app.db.engine), so schema and rows created at startup are visible to requests.
"""

from __future__ import annotations

import os

# Must be set before app.config is imported anywhere.
os.environ.setdefault("DATABASE_URL", "sqlite://")
# Keep the agent in deterministic mode during tests (no external LLM calls).
os.environ.setdefault("GROQ_API_KEY", "")
os.environ.setdefault("GEMINI_API_KEY", "")
