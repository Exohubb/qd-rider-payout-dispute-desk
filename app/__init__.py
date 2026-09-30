"""
app
===

The Rider Payout Dispute Desk application package.

Layout (built out across the plan's steps):
  app.config        - typed settings loaded from environment variables
  app.main          - FastAPI app factory + HTTP endpoints
  app.db            - engine/session wiring and schema
  app.data          - CSV loading + cleaning + data-quality flags
  app.policy        - deterministic payout policy engine (owns all amounts)
  app.agent         - the guarded, tool-using LLM agent + fallbacks
  app.payswift      - PaySwift client, outbox, idempotency, rate limiting
  app.ops           - server-rendered ops UI

The guiding rule: the LLM understands language and drafts replies; plain code
owns every rupee decision and every call that moves money.
"""

__version__ = "0.1.0"
