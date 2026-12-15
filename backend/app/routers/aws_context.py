"""AWS Context (`/api/aws-context`): the workspace's Agent Contexts and a streaming
playground. Thin HTTP shell over `services.aws_context`.

Read-only by design (design Q7): Agent Contexts, their connections and curation are
created and managed in the AWS console. Every call uses the workspace's own
credentials in its own account and region (ADR 0003 — no member token is involved),
so any member of the workspace sees every Agent Context there (Q18). The playground
runs an AgenticRetrieveStream, which AWS bills, so it is billable against the
caller's project budget (`core/billing_policy.py`).
"""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Path, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.models.ledger import Agent
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import agent_access, aws_context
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
def list_agent_contexts(ws: WorkspaceScope = Depends(require_workspace)) -> dict[str, Any]:
    """Every Agent Context in the workspace's account and region."""
    return {
        "agent_contexts": aws_context.list_agent_contexts(ws.context),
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
            "tools": agent_context_support.opened_tools(agent.spec or {}),
        })
    return out


@router.get("/{agent_context_id}")
def get_agent_context(
    agent_context_id: AgentContextId,
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """One Agent Context with its connections resolved, and the agents bound to it."""
    detail = aws_context.get_agent_context(ws.context, agent_context_id)
    return {"agent_context": {**detail, "agents": bound_agents(
        db, viewer, ws.id, agent_context_id)}}


class SchemaRequest(BaseModel):
    connection_id: str = Field(min_length=1, max_length=2048)
    table_id: str | None = Field(default=None, min_length=1, max_length=4096)
    storage_only: bool = False


@router.post("/{agent_context_id}/schema")
def browse_schema(
    agent_context_id: AgentContextId,
    req: SchemaRequest,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Discover connected tables and documents or expand one table's indexed columns."""
    return aws_context.browse_schema(
        ws.context, agent_context_id, req.connection_id, req.table_id,
        storage_only=req.storage_only,
    )


@router.post("/{agent_context_id}/playground")
def playground(
    agent_context_id: AgentContextId,
    req: PlaygroundRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
) -> StreamingResponse:
    """Ask one question of an Agent Context (AgenticRetrieveStream); SSE events
    ``step`` / ``token`` / ``done`` / ``error`` (`services.aws_context`)."""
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
