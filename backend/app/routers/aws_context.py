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

from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import aws_context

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


@router.get("/{agent_context_id}")
def get_agent_context(
    agent_context_id: AgentContextId, ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """One Agent Context with its connections resolved."""
    return {"agent_context": aws_context.get_agent_context(ws.context, agent_context_id)}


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
