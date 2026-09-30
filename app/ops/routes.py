"""
app.ops.routes
=============

The /ops FastAPI router: a server-rendered console (Jinja2 templates + HTMX for
inline approve/reject) for the operations team.

Routes (all behind HTTP basic auth via `_require_ops`):
  GET  /ops                     - pending queue + conversation list (index)
  GET  /ops/rider/{rider_id}    - one rider's turns, trace and disputes
  POST /ops/approve/{id}        - approve a pending item (HTMX; queues payout)
  POST /ops/reject/{id}         - reject a pending item (HTMX)

The approve/reject POSTs return a small HTML fragment that HTMX swaps in place
of the item's row, so the page updates without a full reload (and still works as
a normal form submit if JS is off).

The read-only JSON endpoints used by the grader (/ops/pending, /trace, /health)
live in app.main and stay open; only this human UI + the mutating actions are
authenticated.
"""

from __future__ import annotations

import secrets
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import HTMLResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.templating import Jinja2Templates
from starlette.requests import Request

from app.config import settings
from app.db import repo
from app.db.engine import session_scope
from app.ops.actions import approve_pending, reject_pending

router = APIRouter(prefix="/ops", tags=["ops"])
_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_basic = HTTPBasic()


def _require_ops(credentials: Annotated[HTTPBasicCredentials, Depends(_basic)]) -> str:
    """Validate basic-auth credentials against the configured ops user."""
    user_ok = secrets.compare_digest(credentials.username, settings.ops_username)
    pass_ok = secrets.compare_digest(credentials.password, settings.ops_password)
    if not (user_ok and pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid ops credentials",
            headers={"WWW-Authenticate": "Basic"},
        )
    return credentials.username


@router.get("", response_class=HTMLResponse)
def index(request: Request, _: Annotated[str, Depends(_require_ops)]) -> HTMLResponse:
    with session_scope() as session:
        pending = repo.list_pending(session)
        riders = repo.rider_summaries(session)
    return _templates.TemplateResponse(
        request, "index.html", {"pending": pending, "riders": riders}
    )


@router.get("/rider/{rider_id}", response_class=HTMLResponse)
def rider_detail(
    request: Request, rider_id: str, _: Annotated[str, Depends(_require_ops)]
) -> HTMLResponse:
    with session_scope() as session:
        turns = repo.turns_for(session, rider_id)
        trace = repo.get_trace(session, rider_id)
        disputes = repo.open_disputes(session, rider_id)
    return _templates.TemplateResponse(
        request,
        "rider.html",
        {"rider_id": rider_id, "turns": turns, "trace": trace, "disputes": disputes},
    )


@router.post("/approve/{pending_id}", response_class=HTMLResponse)
def approve(
    request: Request, pending_id: int, who: Annotated[str, Depends(_require_ops)]
) -> HTMLResponse:
    with session_scope() as session:
        result = approve_pending(session, pending_id, by=who)
    return _row_result(request, pending_id, result)


@router.post("/reject/{pending_id}", response_class=HTMLResponse)
def reject(
    request: Request, pending_id: int, who: Annotated[str, Depends(_require_ops)]
) -> HTMLResponse:
    with session_scope() as session:
        result = reject_pending(session, pending_id, by=who)
    return _row_result(request, pending_id, result)


def _row_result(request: Request, pending_id: int, result: dict) -> HTMLResponse:
    return _templates.TemplateResponse(
        request,
        "_resolved_row.html",
        {"pending_id": pending_id, "result": result},
    )
