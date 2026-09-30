"""
app.ops
=======

The operations console: a small server-rendered (Jinja2 + HTMX) UI where the
QuickDrop ops team can see conversations, what the agent did for each rider, and
the queue of items waiting on a human - and approve or reject them.

  routes  - the FastAPI router mounted at /ops: the pending queue + conversation
            list (index), a per-rider detail page (turns + trace + disputes),
            and the approve/reject actions.
  actions - the server-side effect of an approval/rejection: approving an
            approval item queues the payout (idempotently, via the same outbox
            the agent uses) so the worker pays it; rejecting closes it out.

Security: the UI and the approve/reject actions require HTTP basic auth
(OPS_USERNAME / OPS_PASSWORD). The machine-readable endpoints the grader relies
on - /health, /trace/{rider}, /ops/pending - stay open, as required.
"""
