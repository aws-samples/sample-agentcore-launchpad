"""``/api/greenlight-steward`` — the refund lab's Greenlight steward.

Every route answers 404 unless the current project is the configured refund lab and
the operator installed the plugin (``binding.require``). Conversations and changes are
owner-bound by principal. Authorization rows: ``app/core/route_policy.py``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.assistant.principal import principal_of
from app.core.db import SessionLocal, get_db
from app.core.errors import AppError
from app.core.project_scope import current_project
from app.models.greenlight import GreenlightChange
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services.chat import sse_encode

from . import binding, changes, service

router = APIRouter(prefix="/api/greenlight-steward", tags=["greenlight-steward"])


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=service.MAX_MESSAGE_CHARS)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=4, max_length=16)


def _pending(db: Session, conversation_id: str) -> list[dict[str, Any]]:
    rows = (
        db.query(GreenlightChange)
        .filter(GreenlightChange.conversation_id == conversation_id)
        .order_by(GreenlightChange.created_at)
        .all()
    )
    return [changes.projection(r, with_code=True) for r in rows]


@router.get("")
def status(
    request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    require_identity(request)
    steward = binding.resolve(ws.context, current_project())
    if steward is None:
        return {"enabled": False}
    from app.system_agents.presets import GREENLIGHT_STEWARD
    from app.system_agents.service import find_installed

    agent = find_installed(db, ws.id, GREENLIGHT_STEWARD)
    return {
        "enabled": True,
        "installed": bool(agent and agent.status == "active" and agent.arn),
        "model_id": steward.model_id,
        "facts": steward.facts(),
    }


@router.post("/conversations")
def create_conversation(
    request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    steward = binding.require(ws.context, current_project())
    service.installed_agent(db, ws.id)
    row = service.open_conversation(db, ws.id, steward, identity.username, principal_of(identity))
    return service.projection(row, [])


@router.get("/conversations/{conversation_id}")
def get_conversation(
    conversation_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require(ws.context, current_project())
    row = service.owned_conversation(db, ws.id, conversation_id, principal_of(identity))
    return service.projection(row, _pending(db, row.id))


@router.post("/conversations/{conversation_id}/turns")
def post_turn(
    conversation_id: str, body: TurnIn, request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
) -> StreamingResponse:
    identity = require_identity(request)
    steward = binding.require(ws.context, current_project())
    principal = principal_of(identity)
    session = SessionLocal()
    try:
        row = service.owned_conversation(session, ws.id, conversation_id, principal)
        service.installed_agent(session, ws.id)
    except Exception:
        session.close()
        raise

    def generate():
        try:
            for event in service.run_turn(session, ws.context, steward, row, body.message):
                yield sse_encode(event)
        except AppError as exc:
            yield sse_encode({"event": "error", "data": {"code": exc.code,
                                                        "message": exc.message}})
        finally:
            session.close()

    return StreamingResponse(
        generate(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/changes/{change_id}")
def get_change(
    change_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require(ws.context, current_project())
    row = changes.owned(db, change_id, principal_of(identity))
    changes.expire(db, row)
    return changes.projection(row, with_code=True)


@router.post("/changes/{change_id}/confirm")
def confirm_change(
    change_id: str, body: ConfirmIn, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The learner's confirmation: the one way a gated plugin command runs."""
    identity = require_identity(request)
    steward = binding.require(ws.context, current_project())
    row = changes.confirm(db, steward, change_id, principal_of(identity), identity.username,
                          body.code)
    return changes.projection(row, with_code=False)


@router.post("/changes/{change_id}/reject")
def reject_change(
    change_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require(ws.context, current_project())
    row = changes.reject(db, change_id, principal_of(identity), identity.username)
    return changes.projection(row, with_code=False)
