"""Whether an agent answers outside callers (share links, IM channels, ``/v1``).

``GET /api/agents/{id}/external-entry`` tells every member of the project the state and why.
``POST …/allow`` and ``…/revoke`` are the administrators': allowing lets people without an
account talk to an agent that can run commands with its role (data, a steward does not).
``GET /api/external-entries`` lists the current project's agents that had an entry and do
not answer it, for the agent list."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import NotFoundError
from app.core.project_scope import current_project
from app.models.ledger import Agent
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import agent_access, external_entry, steward, visibility
from app.services.visibility import Viewer, require_viewer

router = APIRouter(
    prefix="/api", tags=["external-entry"],
    dependencies=[Depends(agent_access.require_path_ids_visible)],
)


class AllowIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # `seen` of the state the administrator looked at
    seen: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=500)


def _agent_in(db: Session, ws: WorkspaceScope, agent_id: str) -> Agent:
    agent = db.get(Agent, agent_id)
    if agent is None or agent.workspace_id != ws.id or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    return agent


def _out(db: Session, request: Request, viewer: Viewer, agent: Agent) -> dict[str, Any]:
    identity = require_identity(request)
    admin = identity.is_admin and not steward.is_steward(identity)
    project = current_project()

    def can_see(other: Agent) -> bool:
        if admin:
            return True
        return (other.project_id is not None and other.project_id == project
                and visibility.sees(viewer, db, other.created_by))

    return external_entry.describe(db, agent, can_see=can_see, is_admin=admin)


@router.get("/agents/{agent_id}/external-entry")
def external_entry_state(
    agent_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace), viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return _out(db, request, viewer, _agent_in(db, ws, agent_id))


@router.post("/agents/{agent_id}/external-entry/allow")
def allow_external_entry(
    agent_id: str, req: AllowIn, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace), viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, agent_id)
    identity = require_identity(request)
    external_entry.allow(db, agent, seen=req.seen, note=req.note, actor=identity.username,
                         actor_user_id=identity.user_id)
    db.commit()
    return _out(db, request, viewer, agent)


@router.post("/agents/{agent_id}/external-entry/revoke")
def revoke_external_entry(
    agent_id: str, request: Request, db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace), viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, agent_id)
    identity = require_identity(request)
    external_entry.revoke(db, agent, actor=identity.username, actor_user_id=identity.user_id)
    db.commit()
    return _out(db, request, viewer, agent)


@router.get("/external-entries")
def paused_external_entries(
    db: Session = Depends(get_db), ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    project = current_project()
    rows = external_entry.paused_agents(db, ws.id, project_id=project) if project else []
    return {"paused": [agent.id for agent, _found, _entries in rows
                       if visibility.sees(viewer, db, agent.created_by)]}
