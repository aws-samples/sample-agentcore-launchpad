"""Agent Context access policy, administrator operations and agent binding."""

import threading
import uuid
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent, AgentContextGateway
from app.models.projects import Project, ProjectWorkspace
from app.services import aws_context
from app.services.agentcore import context_target as aws
from app.services.workspace import WorkspaceContext
from app.templates import agent_context_support as support

_locks: dict[tuple[str, str], threading.Lock] = {}


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal[
        "create", "link", "validate", "sync", "access", "disable", "enable", "unlink", "delete"
    ]
    revision: int = Field(ge=0)
    gateway_id: str | None = Field(
        default=None, pattern=r"^[a-z0-9-]+-[a-z0-9]{10}$", max_length=128
    )
    target_id: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9]+$", max_length=64)
    tools: list[str] = Field(
        default_factory=lambda: [support.DEFAULT_TOOL], min_length=1, max_length=5
    )
    visibility: Literal["admins", "all", "selected"] = "admins"
    projects: list[str] = Field(default_factory=list, max_length=500)
    require_user: bool = False
    confirm: str | None = None


def lookup(db: Session, workspace_id: str, cid: str) -> AgentContextGateway | None:
    return (
        db.query(AgentContextGateway)
        .filter_by(workspace_id=workspace_id, context_id=cid)
        .populate_existing()
        .one_or_none()
    )


def projects(db, workspace_id):
    return [
        {"id": pid, "name": name}
        for pid, name in db.query(Project.id, Project.name)
        .join(ProjectWorkspace, ProjectWorkspace.project_id == Project.id)
        .filter(ProjectWorkspace.workspace_id == workspace_id, Project.status == "active")
        .order_by(Project.name)
    ]


def visible(row, pid: str | None) -> bool:
    if row is None:
        return True
    mode = row.settings["visibility"]
    return mode == "all" or (mode == "selected" and pid in row.settings["projects"])


def access(row, pid: str | None, *, admin=False, read=False):
    if not row:
        return
    if not admin and not visible(row, pid):
        raise AppError("agent_context.not_found", "Agent Context not found", status_code=404)
    if read:
        return
    if row.settings.get("require_user"):
        raise AppError(
            "aws_context.user_required", "End-user access is not available yet", status_code=403
        )
    if row.settings.get("disabled"):
        raise AppError(
            "aws_context.disabled", "Access to this Agent Context is disabled", status_code=403
        )


def summary(row, *, admin=False):
    if not row:
        return None
    data = dict(row.settings)
    data.update(
        revision=row.revision,
        gateway_id=row.gateway_id,
        target_id=row.target_id,
        owned=bool(row.owner_key),
    )
    if not admin:
        for key in ("projects", "skipped", "role_arn", "url"):
            data.pop(key, None)
    elif data.get("skipped"):
        # rows saved before the notes were de-duplicated per connection
        data["skipped"] = aws_context.unique(data["skipped"])
    return data


def references(db, ws_id, cid):
    with project_context(None):
        return [
            a
            for a in db.query(Agent)
            .filter(Agent.workspace_id == ws_id, Agent.status != "deleted")
            .all()
            if support.agent_context_id(a.spec or {}) == cid
        ]


def migration_status(ws, agents, cid):
    """Count residual direct grants across projects without returning any names."""
    from app.services.agent_iam import role_name_for

    counts = {"direct": 0, "residual": 0, "unverified": 0, "clear": 0}
    for agent in agents:
        if agent.spec["agent_context"].get("via") != "gateway":
            counts["direct"] += 1
            continue
        if agent.status != "active":
            counts["unverified"] += 1
            continue
        actions = {f"context:{op}" for op in support.GATEWAY_TOOLS}
        arn = support.agent_context_arn(ws.partition, ws.region, ws.account_id, cid)
        role = role_name_for(agent.name, agent.id)
        try:
            result = ws.client("iam").simulate_principal_policy(
                PolicySourceArn=f"arn:{ws.partition}:iam::{ws.account_id}:role/{role}",
                ActionNames=sorted(actions),
                ResourceArns=[arn],
            )
        except (ClientError, BotoCoreError):
            counts["unverified"] += 1
            continue
        rows = result.get("EvaluationResults", [])
        if any(item.get("EvalDecision") == "allowed" for item in rows):
            counts["residual"] += 1
        elif {item.get("EvalActionName") for item in rows} == actions and all(
            item.get("EvalDecision") in ("explicitDeny", "implicitDeny")
            and not item.get("MissingContextValues")
            for item in rows
        ):
            counts["clear"] += 1
        else:
            counts["unverified"] += 1
    return counts


def _dependencies(agents, change):
    linked = [a for a in agents if a.spec["agent_context"].get("via") == "gateway"]
    if change.action in ("delete", "unlink"):
        aws.require(not linked, "Migrate or detach dependent agents first")
    if change.action == "sync":
        aws.require(
            all(set(support.opened_tools(a.spec)) <= set(change.tools) for a in linked),
            "An agent still needs a tool selected for removal",
        )
    if change.action == "access":
        aws.require(
            not change.require_user or not agents,
            "Migrate or detach existing agents before requiring user identity",
        )
        aws.require(
            not agents
            or change.visibility == "all"
            or (
                change.visibility == "selected"
                and all(a.project_id in change.projects for a in agents)
            ),
            "Existing bindings would lose project access",
        )


def manage(db: Session, ws: WorkspaceContext, cid: str, change: Change):
    key = (ws.id, cid)
    with _locks.setdefault(key, threading.Lock()):
        row = lookup(db, ws.id, cid)
        aws.require(
            (row.revision if row else 0) == change.revision, "Refresh the binding and retry"
        )
        action = change.action
        agents = references(db, ws.id, cid)
        _dependencies(agents, change)
        if action in ("create", "link", "sync"):
            aws.require(set(change.tools) <= set(support.GATEWAY_TOOLS), "Unknown read tool")
            tools = [op for op in support.GATEWAY_TOOLS if op in change.tools]
        if not row:
            aws.require(action in ("create", "link"), "Configure the Gateway first")
            row = AgentContextGateway(
                workspace_id=ws.id,
                context_id=cid,
                settings={
                    "visibility": "all" if agents else "admins",
                    "projects": [],
                    "disabled": False,
                    "require_user": False,
                    "tools": tools,
                    "verified": False,
                },
            )
            db.add(row)
        elif action in ("create", "link"):
            aws.require(not row.gateway_id and not row.owner_key, "Already linked")
            row.settings = {
                **row.settings,
                "tools": tools,
                "verified": False,
                "existing_gateway": False,
            }
        if action == "access":
            selected = sorted(set(change.projects)) if change.visibility == "selected" else []
            if change.visibility == "selected":
                aws.require(
                    selected and set(selected) <= {p["id"] for p in projects(db, ws.id)},
                    "Select active projects in this workspace",
                )
            row.settings = {
                **row.settings,
                "visibility": change.visibility,
                "projects": selected,
                "require_user": change.require_user,
            }
            if change.require_user:
                row.settings = {**row.settings, "disabled": True, "verified": False}
                db.commit()
                if row.owner_key and not row.settings.get("existing_gateway"):
                    aws.write_policy(ws, row, {}, disabled=True)
        elif action in ("unlink", "delete"):
            if action == "delete":
                aws.require(
                    row.owner_key and change.confirm == cid, "Confirm the managed context ID"
                )
                row.settings = {**row.settings, "verified": False}
                db.commit()
                aws.destroy(db, ws, row)
                row.owner_key = None
            else:
                aws.require(not row.owner_key, "Managed resources require explicit deletion")
            row.gateway_id = row.target_id = None
            row.settings = {
                **row.settings,
                "verified": False,
                "role_arn": None,
                "url": None,
                "skipped": [],
            }
        elif action == "enable" and row.settings.get("require_user"):
            raise AppError(
                "aws_context.user_required", "End-user access is not available yet", status_code=403
            )
        elif action == "enable" and not row.gateway_id and not row.owner_key:
            row.settings = {**row.settings, "disabled": False}
        elif action == "disable":
            row.settings = {**row.settings, "disabled": True, "verified": False}
            db.commit()
            if row.owner_key and not row.settings.get("existing_gateway"):
                aws.write_policy(ws, row, {}, disabled=True)
        else:
            detail = aws_context.active_detail(ws, cid)
            if action == "link":
                aws.require(
                    change.gateway_id and change.target_id, "Gateway and target IDs required"
                )
                row.gateway_id = change.gateway_id
                row.target_id = change.target_id
            if action == "create":
                row.owner_key = uuid.uuid4().hex
                row.gateway_id = change.gateway_id
                row.settings = {**row.settings, "existing_gateway": bool(change.gateway_id)}
                if row.gateway_id:
                    aws.check_empty(ws, row)
            if action == "sync":
                aws.require(row.owner_key, "External targets are read-only")
                row.settings = {**row.settings, "tools": tools}
            aws.require(
                action == "enable" or not row.settings["disabled"],
                "Enable the binding before updating it",
            )
            provisioning = action in ("create", "sync") or (action == "enable" and row.owner_key)
            if provisioning:
                row.settings = {**row.settings, "verified": False}
                db.commit()
                skipped = aws.provision(db, ws, row, detail)
                row.settings = {**row.settings, "skipped": skipped}
            aws.require(row.gateway_id and row.target_id, "Missing Gateway or target")
            if action == "validate":
                row.settings = {**row.settings, "verified": False}
                db.commit()
            live = (
                aws.validate_after_write(ws, row)
                if provisioning
                else aws.validate(ws, row, discover=True)
            )
            row.settings = {**row.settings, **live, "verified": True, "disabled": False}
        db.commit()
        output = summary(row, admin=True)
        if action == "validate":
            output["migration"] = migration_status(ws, agents, cid)
        return output


def require_tools(row, tools):
    if not tools <= set(row.settings["tools"]):
        raise AppError(
            "aws_context.tool_denied", "Operation requires administrator approval", status_code=403
        )


def _route(row, ref):
    aws.require(
        row and row.settings.get("verified") and row.gateway_id and row.target_id,
        "Validate the Agent Context Gateway first",
    )
    require_tools(row, set(ref.get("tools", [])))


def guard_gateway_tools(db, workspace_id, spec):
    """A generic Registry Gateway binding must not bypass the Context policy."""
    ids = {
        str((t.get("config") or {}).get("gateway_id"))
        for t in spec.get("tools") or []
        if isinstance(t, dict) and t.get("type") == "gateway" and isinstance(t.get("config"), dict)
    }
    if ids:
        blocked = (
            db.query(AgentContextGateway)
            .filter_by(workspace_id=workspace_id)
            .filter(AgentContextGateway.gateway_id.in_(ids))
            .first()
        )
        aws.require(not blocked, "Use the Agent Context binding for this Gateway")


def bind(db, ws, spec, *, per_agent_roles, previous=None):
    if bool((previous or {}).get("refund_workshop")) != bool(spec.refund_workshop) and previous:
        raise AppError(
            "agent.workshop_mode", "Create a separate agent to change classroom mode.",
            status_code=422,
        )
    guard_gateway_tools(db, ws.id, spec.model_dump())
    ref = spec.agent_context
    if not ref:
        return spec
    cid = ref.agent_context_id
    row = lookup(db, ws.id, cid)
    access(row, current_project())
    old = (previous or {}).get("agent_context") or {}
    legacy = old.get("agent_context_id") == cid and old.get("via") != "gateway"
    if spec.refund_workshop and not legacy and ref.via != "direct":
        raise AppError(
            "agent.workshop_identity", "Confirm Agent identity for this workshop Context.",
            status_code=422,
        )
    if ref.via == "gateway" or (row and not legacy):
        aws.require(not spec.refund_workshop, "The refund lab requires a direct Context binding")
        aws.require(ref.via != "direct", "New managed bindings require the Gateway")
        _route(row, ref.model_dump())
        aws.require(per_agent_roles, "A dedicated agent execution role is required")
        detail = aws_context.active_detail(ws, cid)
        aws.validate(ws, row)
        clean = type(ref)(
            agent_context_id=cid,
            name=detail["name"],
            tools=ref.tools,
            via="gateway",
            gateway_id=row.gateway_id,
        )
        _check_selectors(spec.allowed_tools, clean)
        return spec.model_copy(update={"agent_context": clean})
    aws.require("AgenticRetrieve" not in ref.tools, "AgenticRetrieve requires a Gateway")
    clean = ref.model_copy(update={"gateway_id": None, "via": None})
    result = aws_context.bind_agent_context(
        ws, spec.model_copy(update={"agent_context": clean}), per_agent_roles=per_agent_roles
    )
    if result.refund_workshop:
        from app.services.refund_workshop import validate_binding

        validate_binding(result, ws)
    return result


def _check_selectors(patterns, ref):
    """An explicit Harness allow-list cannot reopen the whole remote MCP server."""
    selectors = support.harness_selectors({"agent_context": ref})
    for pattern in patterns or ():
        server = pattern.lstrip("@").split("/", 1)[0]
        if pattern == "*" or server == support.SERVER_NAME:
            aws.require(pattern in selectors, "Use the selected Context tools in allowed_tools")


def check_agent(db, agent, ws=None):
    spec = agent.spec or {}
    if spec.get("refund_workshop"):
        from app.services.refund_workshop import check_owner

        check_owner(agent, ws)
    cid = support.agent_context_id(spec)
    if not cid:
        return
    row = lookup(db, agent.workspace_id, cid)
    access(row, agent.project_id)
    ref = spec["agent_context"]
    if ref.get("via") == "gateway":
        _route(row, ref)
        aws.require(
            row.gateway_id == ref.get("gateway_id"), "Gateway changed. Redeploy this agent."
        )
        if ws:
            _check_selectors(spec.get("allowed_tools"), ref)
            aws.require(not ref.get("sources"), "Unexpected direct grants on Gateway binding")
            aws_context.active_detail(ws, cid)
            aws.validate(ws, row)


def check_invoke(agent, workspace=None):
    spec = agent.spec or {}
    if spec.get("refund_workshop") or support.agent_context_id(spec):
        with SessionLocal() as db:
            # Keep ordinary Gateway invokes local. Deploy-time checks also read AWS.
            check_agent(db, agent, workspace if spec.get("refund_workshop") else None)
