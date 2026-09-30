"""
tests.test_health
==================

Smoke test for the skeleton: the app builds and /health reports ready.

This is deliberately tiny; it exists so CI has something green to run from the
first commit and so regressions in app construction are caught immediately.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app


def test_health_ok() -> None:
    app = create_app()
    with TestClient(app) as client:  # triggers startup -> readiness
        resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
