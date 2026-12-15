"""Workspace AWS Context discovery, governed Gateway targets and retrieval."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.billing_policy import CONTEXT_GATEWAY_ACTIONS, gate_action
from app.core.db import get_db
from app.core.project_scope import current_project
from app.models.ledger import Agent, AgentContextGateway
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import agent_access, aws_context
from app.services import context_gateway as gateways
from app.services.agentcore import context_target
from app.services.visibility import Viewer, require_viewer
from app.templates import agent_context_support

router = APIRouter(prefix="/api/aws-context", tags=["aws-context"])

AgentContextId = Annotated[
    str,
    Path(pattern=aws_context.AGENT_CONTEXT_ID_RE.pattern,
         max_length=aws_context.AGENT_CONTEXT_ID_MAX,
         description="an Agent Context id in this workspace's account and region"),
]


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(max_length=aws_context.MAX_MESSAGE_CHARS)


class PlaygroundRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    # the earlier turns of this playground conversation, oldest first
    history: list[Turn] = Field(default_factory=list, max_length=aws_context.MAX_MESSAGES - 1)
    # groups the turns of one conversation in AWS Context's traces
    session_id: str | None = Field(default=None, pattern=aws_context.SESSION_ID_RE.pattern)


@router.get("")
def list_agent_contexts(
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    admin = require_identity(request).is_admin
    policies = {row.context_id: row for row in db.query(AgentContextGateway)
                .filter_by(workspace_id=ws.id)}
    items = []
    for item in aws_context.list_agent_contexts(ws.context):
        row = policies.get(item["id"])
        if admin or gateways.visible(row, current_project()):
            if row:
                item["gateway"] = gateways.summary(row)
            items.append(item)
    return {
        "agent_contexts": items,
        "account_id": ws.context.account_id,
        "region": ws.context.region,
        "mcp_endpoint": aws_context.mcp_endpoint(ws.context.region),
    }


def bound_agents(
    db: Session, viewer: Viewer, workspace_id: str, agent_context_id: str,
) -> list[dict[str, Any]]:
    """The workspace's live agents bound to this Agent Context (ledger only); one the
    caller may not see keeps its place in the count, without id or name."""
    rows = (
        db.query(Agent)
        .filter(Agent.workspace_id == workspace_id, Agent.status != "deleted")
        .all()
    )
    hidden = agent_access.hidden_agent_ids(db, viewer, workspace_id)
    out = []
    for agent in rows:
        if agent_context_support.agent_context_id(agent.spec or {}) != agent_context_id:
            continue
        visible = agent.id not in hidden
        out.append({
            "id": agent.id if visible else None,
            "name": agent.name if visible else None,
            "method": agent.method,
            "via": (agent.spec.get("agent_context") or {}).get("via") or "direct",
            "status": agent.status,
            "tools": agent_context_support.opened_tools(agent.spec or {}),
        })
    return out


@router.get("/{agent_context_id}")
def get_agent_context(
    request: Request,
    agent_context_id: AgentContextId,
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """One Agent Context with its connections resolved, and the agents bound to it."""
    admin = require_identity(request).is_admin
    row = gateways.lookup(db, ws.id, agent_context_id)
    gateways.access(row, current_project(), admin=admin, read=True)
    detail = aws_context.get_agent_context(ws.context, agent_context_id)
    if row:
        detail["gateway"] = gateways.summary(row, admin=admin)
    if admin:
        detail["gateway_projects"] = gateways.projects(db, ws.id)
        detail["binding_count"] = len(gateways.references(db, ws.id, agent_context_id))
    return {"agent_context": {**detail, "agents": bound_agents(
        db, viewer, ws.id, agent_context_id)}}


@router.post("/{agent_context_id}/gateway")
def manage_gateway(
    agent_context_id: AgentContextId,
    change: gateways.Change,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Explicit, administrator-only changes to this context's shared Gateway."""
    gate_action(current_project(), change.action, CONTEXT_GATEWAY_ACTIONS)
    return gateways.manage(db, ws.context, agent_context_id, change)


@router.post("/{agent_context_id}/gateway/test")
def test_connection(
    agent_context_id: AgentContextId,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Discover the approved MCP catalog with workspace credentials, without retrieval."""
    row = gateways.lookup(db, ws.id, agent_context_id)
    gateways.access(row, current_project())
    context_target.require(row and row.settings.get("verified"), "Validate the target first")
    aws_context.active_detail(ws.context, agent_context_id)
    context_target.validate(ws.context, row, discover=True)
    return {"tools": row.settings["tools"], "gateway_id": row.gateway_id}


class SchemaRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=2048)
    table_id: str | None = Field(default=None, min_length=1, max_length=4096)
    storage_only: bool = False


@router.post("/{agent_context_id}/schema")
def browse_schema(
    agent_context_id: AgentContextId,
    req: SchemaRequest,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Discover connected tables and documents or expand one table's indexed columns."""
    row = gateways.lookup(db, ws.id, agent_context_id)
    gateways.access(row, current_project(), admin=require_identity(request).is_admin)
    if row:
        required = {"SearchAgentContext"}
        if req.table_id and not req.storage_only:
            required.add("TraverseAgentContext")
        gateways.require_tools(row, required)
    return aws_context.browse_schema(
        ws.context, agent_context_id, req.connection_id, req.table_id,
        storage_only=req.storage_only,
    )


@router.post("/{agent_context_id}/playground")
def playground(
    agent_context_id: AgentContextId,
    req: PlaygroundRequest,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> StreamingResponse:
    """Ask one question of an Agent Context (AgenticRetrieveStream); SSE events
    ``step`` / ``token`` / ``done`` / ``error`` (`services.aws_context`)."""
    row = gateways.lookup(db, ws.id, agent_context_id)
    gateways.access(row, current_project(), admin=require_identity(request).is_admin)
    if row:
        gateways.require_tools(row, {"AgenticRetrieveStream"})
    events = aws_context.stream(
        ws.context,
        agent_context_id=agent_context_id,
        query=req.query,
        history=[turn.model_dump() for turn in req.history],
        session_id=req.session_id,
        is_disconnected=request.is_disconnected,
    )
    return StreamingResponse(
        events,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
