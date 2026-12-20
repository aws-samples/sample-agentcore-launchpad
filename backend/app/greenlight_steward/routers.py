"""``/api/greenlight-steward`` — AWS Greenlight for Agents, run by the steward preset.

Off (``{"enabled": false}`` / 404) unless ``settings.greenlight_steward`` names an
installed plugin. A conversation has one scope: the refund lab (in its lab project) or
one gateway the workspace manages in Launchpad with a policy engine attached (opened
from the governance page). Conversations and changes are owner-bound by principal.
Authorization rows: ``app/core/route_policy.py``.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.assistant.principal import principal_of
from app.core.db import SessionLocal, get_db
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project
from app.models.greenlight import GreenlightChange, GreenlightConversation
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services.chat import sse_encode

from . import binding, changes, service

router = APIRouter(prefix="/api/greenlight-steward", tags=["greenlight-steward"])

GATEWAY_ID = r"^[a-zA-Z0-9][a-zA-Z0-9-]{0,99}$"


class ScopeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["refund_lab", "gateway"] = "refund_lab"
    gateway_id: str | None = Field(default=None, pattern=GATEWAY_ID)


class ConversationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: ScopeIn = Field(default_factory=ScopeIn)


class TurnIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(min_length=1, max_length=service.MAX_MESSAGE_CHARS)


class ConfirmIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str = Field(min_length=4, max_length=16, pattern=r"^\s*[A-Za-z0-9]{4,16}\s*$")


def _pending(db: Session, conversation_id: str) -> list[dict[str, Any]]:
    """The conversation's changes, newest first (the console shows them in this order,
    so a failed attempt never reads as newer than the card that ran after it)."""
    rows = (
        db.query(GreenlightChange)
        .filter(GreenlightChange.conversation_id == conversation_id)
        .order_by(GreenlightChange.created_at.desc(), GreenlightChange.id.desc())
        .all()
    )
    return [changes.projection(r, with_code=True) for r in rows]


def _scope_out(steward: binding.Steward) -> dict[str, Any]:
    return {
        "model_id": steward.model_id,
        "facts": steward.facts(),
        "preview": binding.availability(steward.account, steward.region, steward.config),
    }


@router.get("")
def status(
    request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """No AWS call: whether Greenlight is on here, whether the preset is installed, the
    preview's availability for this workspace, and the refund lab's scope if this
    project is the lab."""
    require_identity(request)
    if not binding.enabled():
        return {"enabled": False}
    from app.system_agents.presets import GREENLIGHT_STEWARD
    from app.system_agents.service import find_installed

    agent = find_installed(db, ws.id, GREENLIGHT_STEWARD)
    lab = binding.resolve(ws.context, current_project())
    cfg = binding.config()
    return {
        "enabled": True,
        "installed": bool(agent and agent.status == "active" and agent.arn),
        # whether the operator's plugin is the reviewed release (binding.PLUGIN_VERSION)
        "plugin": {**binding.plugin_check(cfg), "expected_version": binding.PLUGIN_VERSION,
                   "allow_unverified": cfg.allow_unverified_plugin} if cfg else None,
        "model_id": cfg.model_id if cfg else binding.DEFAULT_MODEL_ID,
        "preview": binding.availability(ws.context.account_id, ws.context.region, cfg),
        "refund_lab": _scope_out(lab) if lab else None,
    }


@router.get("/gateways/{gateway_id}")
def gateway_scope(
    gateway_id: str, request: Request, ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The scope Greenlight would act on for one managed gateway (live AgentCore read:
    GetGateway, its tags and targets), or the 404/409 naming what is missing."""
    require_identity(request)
    from app.services.agentcore.client import control_client

    return _scope_out(binding.resolve_gateway(ws.context, gateway_id, control_client(ws.context)))


def _steward_for(ws: WorkspaceScope, body: ScopeIn) -> binding.Steward:
    if body.kind == "gateway":
        if not body.gateway_id:
            raise AppError("greenlight_steward.bad_scope", "gateway_id is required",
                           status_code=422)
        from app.services.agentcore.client import control_client

        return binding.resolve_gateway(ws.context, body.gateway_id, control_client(ws.context))
    return binding.require(ws.context, current_project())


@router.post("/conversations")
def create_conversation(
    request: Request, body: ConversationIn | None = None, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    steward = _steward_for(ws, (body or ConversationIn()).scope)
    binding.require_usable(steward.account, steward.region, steward.config)
    service.installed_agent(db, ws.id)
    row = service.open_conversation(db, ws.id, steward, identity.username, principal_of(identity))
    return service.projection(row, [])


def _owned(db: Session, ws: WorkspaceScope, conversation_id: str, principal: str):
    return service.owned_conversation(db, ws.id, conversation_id, principal)


@router.get("/conversations/{conversation_id}")
def get_conversation(
    conversation_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require_enabled()
    row = _owned(db, ws, conversation_id, principal_of(identity))
    return service.projection(row, _pending(db, row.id))


@router.post("/conversations/{conversation_id}/turns")
def post_turn(
    conversation_id: str, body: TurnIn, request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
) -> StreamingResponse:
    identity = require_identity(request)
    binding.require_enabled()
    principal = principal_of(identity)
    session = SessionLocal()
    try:
        row = _owned(session, ws, conversation_id, principal)
        steward = service.conversation_steward(ws.context, current_project(), row)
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


def _change_and_steward(
    db: Session, ws: WorkspaceScope, change_id: str, principal: str
) -> tuple[GreenlightChange, GreenlightConversation, binding.Steward]:
    row, conversation = _change_and_conversation(db, ws, change_id, principal)
    steward = service.conversation_steward(ws.context, current_project(), conversation)
    return row, conversation, steward


def _change_and_conversation(
    db: Session, ws: WorkspaceScope, change_id: str, principal: str
) -> tuple[GreenlightChange, GreenlightConversation]:
    row = changes.owned(db, change_id, principal)
    conversation = db.get(GreenlightConversation, row.conversation_id)
    if conversation is None or conversation.workspace_id != ws.id:
        raise NotFoundError("greenlight change", change_id)
    return row, conversation


def authorize_confirm(request: Request, conversation: GreenlightConversation) -> None:
    """Who may confirm depends on what the change acts on. A managed gateway is
    workspace-shared infrastructure: ``infra``, as Gateway governance's own policy
    writes (an administrator once the workspace holds several projects). The refund
    lab's gateway is bound to its lab project: that project's ``project.write`` (the
    route's ``perm:project.use`` already put the caller inside the lab project)."""
    from app.core.route_policy import INFRA, require_infra
    from app.routers.auth import require_permission

    if conversation.scope_kind == "refund_lab":
        require_permission(request, "project.write")
    else:
        require_infra(request, INFRA)


@router.get("/changes/{change_id}")
def get_change(
    change_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require_enabled()
    row = changes.owned(db, change_id, principal_of(identity))
    changes.expire(db, row)
    changes.settle_stale(db, row)
    return changes.projection(row, with_code=True)


@router.post("/changes/{change_id}/confirm")
def confirm_change(
    change_id: str, body: ConfirmIn, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The user's confirmation: the one way a gated plugin command runs."""
    identity = require_identity(request)
    binding.require_enabled()
    principal = principal_of(identity)
    # authorize first: the scope's live GetGateway runs only for someone who may confirm
    _, conversation = _change_and_conversation(db, ws, change_id, principal)
    authorize_confirm(request, conversation)
    _, _, steward = _change_and_steward(db, ws, change_id, principal)
    row = changes.confirm(db, steward, change_id, principal, identity.username, body.code)
    return changes.projection(row, with_code=False)


@router.post("/changes/{change_id}/reject")
def reject_change(
    change_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require_enabled()
    row = changes.reject(db, change_id, principal_of(identity), identity.username)
    return changes.projection(row, with_code=False)
