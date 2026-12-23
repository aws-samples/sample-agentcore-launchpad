"""``/api/greenlight-steward`` — AWS Greenlight for Agents, run by the steward preset.

Off (``{"enabled": false}`` / 404) unless ``settings.greenlight_steward`` names an
installed plugin. A conversation has one scope: the refund lab (in its lab project) or
one gateway the workspace manages in Launchpad with a policy engine attached (opened
from the governance page). Conversations and changes are owner-bound by principal.
Authorization rows: ``app/core/route_policy.py``.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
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

from . import binding, changes, history, isolation, service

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


def _restricted(request: Request, cfg: binding.StewardConfig | None) -> bool:
    """Whether ``admin_only`` keeps this caller out of the steward."""
    return bool(cfg and cfg.admin_only and not require_identity(request).is_admin)


def require_access(request: Request) -> None:
    """``greenlight_steward.admin_only``: every steward route but the status is for
    administrators (on top of the route's ``perm:project.use``). Off by default."""
    if _restricted(request, binding.config()):
        raise AppError(
            "greenlight_steward.admin_only",
            "Only administrators may use Greenlight on this console.",
            status_code=403,
        )


# every route that opens, reads, continues or confirms; the status says so instead
ACCESS = [Depends(require_access)]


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
    cfg = binding.config()
    if _restricted(request, cfg):
        return {"enabled": True, "restricted": True}
    from app.system_agents.presets import GREENLIGHT_STEWARD
    from app.system_agents.service import find_installed

    agent = find_installed(db, ws.id, GREENLIGHT_STEWARD)
    lab = binding.resolve(ws.context, current_project())
    return {
        "enabled": True,
        "installed": bool(agent and agent.status == "active" and agent.arn),
        # whether the operator's plugin is the reviewed release (binding.PLUGIN_VERSION)
        "plugin": {**binding.plugin_check(cfg), "expected_version": binding.PLUGIN_VERSION,
                   "allow_unverified": cfg.allow_unverified_plugin} if cfg else None,
        "model_id": binding.model_id(cfg),
        "preview": binding.availability(ws.context.account_id, ws.context.region, cfg),
        # whether the plugin runs sandboxed with narrowed credentials, and verifies
        "isolation": isolation.state(cfg, ws.context.region),
        "admin_only": bool(cfg and cfg.admin_only),
        "refund_lab": _scope_out(lab) if lab else None,
    }


@router.get("/gateways/{gateway_id}", dependencies=ACCESS)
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


def _scope_key(kind: str, gateway_id: str | None) -> tuple[str, str]:
    """The ledger's (kind, ref) of a scope named by query: a gateway's id, or the lab."""
    if kind == "gateway":
        if not gateway_id:
            raise AppError("greenlight_steward.bad_scope", "gateway_id is required",
                           status_code=422)
        return "gateway", gateway_id
    return "refund_lab", ""


@router.get("/conversations", dependencies=ACCESS)
def list_conversations(
    request: Request, kind: Literal["refund_lab", "gateway"] = "refund_lab",
    gateway_id: str | None = Query(default=None, pattern=GATEWAY_ID),
    db: Session = Depends(get_db), ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The history of one scope: every conversation on this gateway (the current
    project's), newest activity first, each with who started it, its derived status and
    whether the caller may continue it; ``resume`` names the one the page reopens when
    the URL names none. No AWS call beyond the cached Memory check (``memory``)."""
    identity = require_identity(request)
    binding.require_enabled()
    scope_kind, scope_ref = _scope_key(kind, gateway_id)
    out = history.list_conversations(db, ws.id, scope_kind, scope_ref, principal_of(identity))
    out["memory"] = service.memory_state(db, ws.context)
    return out


@router.get("/changes", dependencies=ACCESS)
def list_changes(
    request: Request, kind: Literal["refund_lab", "gateway"] = "refund_lab",
    gateway_id: str | None = Query(default=None, pattern=GATEWAY_ID),
    db: Session = Depends(get_db), ws: WorkspaceScope = Depends(require_workspace),
) -> list[dict[str, Any]]:
    """Every change on one scope, newest first, each with the conversation that produced
    it (the page's "all changes on this gateway" tab)."""
    identity = require_identity(request)
    binding.require_enabled()
    scope_kind, scope_ref = _scope_key(kind, gateway_id)
    return history.scope_changes(db, ws.id, scope_kind, scope_ref, principal_of(identity))


@router.post("/conversations", dependencies=ACCESS)
def create_conversation(
    request: Request, body: ConversationIn | None = None, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    steward = _steward_for(ws, (body or ConversationIn()).scope)
    binding.require_usable(steward.account, steward.region, steward.config)
    isolation.require_ready(steward.config, steward.region)
    service.installed_agent(db, ws.id)
    principal = principal_of(identity)
    row = service.open_conversation(db, ws.id, steward, identity.username, principal)
    return service.projection(db, row, principal)


def _owned(db: Session, ws: WorkspaceScope, conversation_id: str, principal: str):
    return service.owned_conversation(db, ws.id, conversation_id, principal)


@router.get("/conversations/{conversation_id}", dependencies=ACCESS)
def get_conversation(
    conversation_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require_enabled()
    principal = principal_of(identity)
    # anyone who may use the steward here reads it; only its owner writes (the
    # projection says which: ``read_only`` and its reason)
    row = service.visible_conversation(db, ws.id, conversation_id)
    return service.projection(db, row, principal)


@router.delete("/conversations/{conversation_id}", dependencies=ACCESS)
def delete_conversation(
    conversation_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Delete one's own conversation and its Memory events; its change cards and the
    audit records stay."""
    identity = require_identity(request)
    binding.require_enabled()
    row = _owned(db, ws, conversation_id, principal_of(identity))
    return history.delete_conversation(db, row, ws.context)


@router.post("/conversations/{conversation_id}/turns", dependencies=ACCESS)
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
        # a read-only conversation (its gateway started over) is refused here as a 409,
        # before any stream opens
        history.require_writable(row, principal)
        steward = service.conversation_steward(ws.context, current_project(), row)
        isolation.require_ready(steward.config, steward.region)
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
    if (conversation is None or conversation.workspace_id != ws.id
            or conversation.deleting_at is not None):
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


@router.get("/changes/{change_id}", dependencies=ACCESS)
def get_change(
    change_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require_enabled()
    principal = principal_of(identity)
    row = db.get(GreenlightChange, change_id)
    if row is None or row.workspace_id != ws.id:
        raise NotFoundError("greenlight change", change_id)
    changes.expire(db, row)
    changes.settle_stale(db, row)
    # anyone who reads the conversation reads its cards; the one-time code is the owner's
    return changes.projection(row, with_code=row.owner_principal == principal)


@router.post("/changes/{change_id}/confirm", dependencies=ACCESS)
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
    if conversation.reset_at is not None:  # the gateway started over: nothing runs from here
        history.require_writable(conversation, principal)
    _, _, steward = _change_and_steward(db, ws, change_id, principal)
    # before the change leaves `pending`: a sandbox that does not verify runs nothing
    isolation.require_ready(steward.config, steward.region)
    row = changes.confirm(db, steward, change_id, principal, identity.username, body.code)
    history.touch(conversation)
    db.commit()
    return changes.projection(row, with_code=False)


@router.post("/changes/{change_id}/reject", dependencies=ACCESS)
def reject_change(
    change_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    identity = require_identity(request)
    binding.require_enabled()
    row = changes.reject(db, change_id, principal_of(identity), identity.username)
    conversation = db.get(GreenlightConversation, row.conversation_id)
    if conversation is not None:
        history.touch(conversation)
        db.commit()
    return changes.projection(row, with_code=False)
