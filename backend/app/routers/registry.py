"""Registry console API — records per type, register, lifecycle actions,
attachables catalog, search, defaults sync, multi-source skill ingestion."""

import contextvars
import json
import logging
import secrets
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict
from typing import Any, Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from starlette.datastructures import UploadFile

from app.assistant.principal import principal_of
from app.core import url_credentials
from app.core.db import SessionLocal, get_db
from app.core.errors import (
    AppError,
    NotFoundError,
    aws_error_code,
    aws_error_message,
    envelope,
    is_not_found,
    mapped_aws_error,
    mask_account_ids,
)
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent
from app.routers.auth import require_identity, require_permission
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import chat as chat_service
from app.services import project_quotas, registry_sync, skill_edits
from app.services import registry_console as console
from app.services import skill_ingest as si
from app.services.agent_access import agent_in
from app.services.agentcore.registry import is_bare_record_id
from app.services.invoke import invoke_agent_text, upstream_invoke_error
from app.services.memory import scoped_actor
from app.services.skill_edits import Editor, require_editor
from app.services.skill_ingest import (
    SKILL_BUNDLE_MAX_BYTES,
    SkillBundle,
    bundle_errors,
    bundle_from_zip,
)
from app.services.spec_view import Reader, Shown, require_reader
from app.services.sync_deadline import TIMEOUT_CODE, ensure_session_id
from app.services.visibility import Viewer, require_viewer
from app.templates import context_layer_support

router = APIRouter(prefix="/api/registry", tags=["registry"])
logger = logging.getLogger(__name__)


class A2ADemoRequest(BaseModel):
    """A2A demo ask: invoke a delegating agent and pass its delegation trace through."""

    agent_id: str
    question: str = Field(min_length=1, max_length=4000)


def _hidden_record_ids(ws: WorkspaceScope, viewer: Viewer) -> frozenset[str]:
    """Registry record ids of agents hidden from ``viewer`` (workspace isolation, a
    withheld preset), or owned by another project's agent (an A2A record is the agent's: its deploy
    ``register`` stage created it), or an Agent-skill record another project
    registered (its ownership row, ``creators.REGISTRY_SKILL``; shared ones stay
    visible). MCP records, system preset skills and skills registered before
    projects have no ownership row and stay workspace level. One ledger read with a
    project current; none otherwise for a viewer from whom nothing is hidden."""
    pid = current_project()
    if not viewer.restricts and pid is None:
        return frozenset()
    from app.core.db import SessionLocal
    from app.models.ledger import Agent
    from app.services.agent_access import HiddenAgents

    db = SessionLocal()
    try:
        hidden = HiddenAgents(db, viewer, ws.id).record_ids if viewer.restricts else frozenset()
        if pid is None:
            return hidden
        # read across projects: the project-filtered read cannot see whose a record is
        with project_context(None):
            foreign = {
                rid
                for (rid,) in db.query(Agent.registry_record_id).filter(
                    Agent.workspace_id == ws.id,
                    Agent.registry_record_id.is_not(None),
                    Agent.project_id.is_not(None),
                    Agent.project_id != pid,
                )
            }
        return frozenset(hidden | foreign | _foreign_skill_ids(db, ws.id, pid))
    finally:
        db.close()


def _foreign_skill_ids(db: Any, workspace_id: str, pid: str) -> set[str]:
    """Agent-skill records whose ownership row names another project than ``pid``,
    minus those that project shared with ``pid``."""
    from sqlalchemy import select

    from app.models.ledger import ResourceCreator
    from app.services import creators, resource_shares

    with project_context(None):
        rows = db.execute(
            select(ResourceCreator.resource_id).where(
                ResourceCreator.workspace_id == workspace_id,
                ResourceCreator.kind == creators.REGISTRY_SKILL,
                ResourceCreator.project_id.is_not(None),
                ResourceCreator.project_id != pid,
            )
        ).scalars().all()
    if not rows:
        return set()
    shared = resource_shares.received_ids(db, creators.REGISTRY_SKILL, project_id=pid)
    return {rid for rid in rows if rid not in shared}


def _require_record_visible(ws: WorkspaceScope, viewer: Viewer, record_id: str) -> None:
    """A hidden (or another project's) agent's A2A record answers like a missing
    record — before AWS. So does an id that is not a bare one: the lookup would miss it."""
    if not is_bare_record_id(record_id) or record_id in _hidden_record_ids(ws, viewer):
        raise NotFoundError("aws.not_found", "registry record not found")


def _visible_records(
    ws: WorkspaceScope, viewer: Viewer, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    hidden = _hidden_record_ids(ws, viewer)
    if not hidden:
        return records
    return [r for r in records if str(r.get("recordId") or "") not in hidden]


# How long the A2A demo stream waits for its turn before it gives up with
# ``invoke.timeout``. Heartbeats keep the connection alive meanwhile, so this is a
# backstop for a turn that never ends, not the 50 s sync deadline (a delegating
# turn — model, discover, model, a Specialist, model — routinely takes 45-60 s).
A2A_DEMO_MAX_WAIT_S = 600.0


@router.post("/a2a-demo")
def a2a_demo(
    req: A2ADemoRequest,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> StreamingResponse:
    """Ask a delegating agent; answer an SSE stream of named ``heartbeat`` frames
    (``{elapsed_ms}``, every ``chat.KEEPALIVE_SECONDS``) while the turn runs, then
    exactly one ``result`` (``{answer, trace, session_id, latency_ms}``) or one
    ``error`` (the AppError envelope: ``{code, message, detail}``).

    ``trace`` is the turn's ``delegation_trace`` (DISCOVER / INVOKE stage records)
    from the ordinary invoke chain, so the gate's ``live`` endpoint, the runtime
    user, the inbound mode (IAM or JWT), the budget and the guardrail apply as for
    any console caller. A turn that carries no trace (a canary arm, a screened
    answer) answers with ``[]``.

    The call mirrors ``POST /api/agents/{id}/invoke`` (same upstream-error mapping,
    the signed-in member for a context layer) except for its sync deadline: a
    delegating turn outlasts it, so the stream heartbeats instead (CloudFront cuts
    only a silent response). Past ``A2A_DEMO_MAX_WAIT_S`` the stream ends with
    ``invoke.timeout``; the turn is never cancelled and finishes on its own thread,
    as it does when the client goes away. The refusals below are plain JSON errors:
    they are raised before the stream opens.
    """
    # An agent from another workspace (or hidden by workspace isolation) is as good
    # as absent: this route is an invoke entrance, so it owes the same boundary as
    # /agents/{id}/invoke.
    agent = agent_in(db, ws.id, req.agent_id, viewer=viewer)
    if agent is None or agent.status != "active" or not agent.arn:
        raise AppError("registry.a2a_demo_agent", "agent not found or not active",
                       status_code=404)
    if (agent.spec or {}).get("delegation") is None:
        raise AppError("registry.a2a_demo_unsupported",
                       "the demo drives agents that delegate to other agents",
                       status_code=400)
    # the project's monthly budget: a plain 409 before the stream opens, like /v1's
    # stream (the turn checks it again; a later refusal is an `error` event)
    project_quotas.assert_agent_budget(agent)
    # the signed-in member: the Specialists' runtime user (the actor is a fixed one)
    extra: dict[str, Any] = {"delegated_user": require_identity(request).username}
    if context_layer_support.attached(agent.spec):
        # a COA context layer acts as the signed-in member, never as a fixed actor
        identity = require_identity(request)
        extra["runtime_user_id"] = identity.username
        if context_layer_support.uses_gateway(agent.spec):
            extra["user_role"] = identity.role
            extra["user_email"] = identity.email
    started = time.monotonic()
    session_id, agent_id = ensure_session_id(None), agent.id
    actor_id = scoped_actor(agent.id, "a2a-demo")
    workspace = ws.context
    outcome: dict[str, dict[str, Any]] = {}
    done = threading.Event()

    def run() -> None:
        try:
            result = invoke_agent_text(
                agent, req.question, session_id=session_id, actor_id=actor_id,
                workspace=workspace, **extra,
            )
            outcome["final"] = {"event": "result", "data": {
                "answer": str(result.get("text") or ""),
                "trace": result.get("delegation_trace") or [],
                "session_id": result.get("session_id") or session_id,
                "latency_ms": int((time.monotonic() - started) * 1000),
            }}
        except Exception as exc:  # noqa: BLE001 - every failure becomes an `error` event
            with SessionLocal() as own:  # the request's session may be closed by now
                shown = reader.of(own.get(Agent, agent_id))
                outcome["final"] = {"event": "error",
                                    "data": _a2a_demo_error(exc, session_id, shown)}
        finally:
            done.set()

    # Started here, not when the body is first read: the turn runs in the request's
    # context (workspace, project, identity) and outlives a client that goes away.
    ctx = contextvars.copy_context()
    threading.Thread(target=ctx.run, args=(run,), name="a2a-demo", daemon=True).start()

    def frames() -> Iterator[str]:
        # read per call, so a test can shorten it
        interval = chat_service.KEEPALIVE_SECONDS
        while not done.wait(interval):
            elapsed = time.monotonic() - started
            if elapsed >= A2A_DEMO_MAX_WAIT_S:
                logger.info("a2a demo session %s still running after %ss; stream ended",
                            session_id, A2A_DEMO_MAX_WAIT_S)
                timeout = {"event": "error", "data": _a2a_demo_timeout(session_id)}
                yield chat_service.sse_encode(timeout)
                return
            beat = {"event": "heartbeat", "data": {"elapsed_ms": int(elapsed * 1000)}}
            yield chat_service.sse_encode(beat, named_heartbeat=True)
        # a BaseException that ended the worker left no outcome: still one final frame
        yield chat_service.sse_encode(outcome.get("final") or {
            "event": "error", "data": envelope("http.500", "the turn ended without an answer"),
        })

    return StreamingResponse(
        frames(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _a2a_demo_error(exc: BaseException, session_id: str, shown: Shown) -> dict[str, Any]:
    """The ``error`` event's data: the envelope the JSON route would have answered —
    the upstream-error mapping first (``agent.upstream_error`` …), then an AppError
    as raised, then a mapped AWS error (account ids masked), else ``http.500``. ``shown``:
    as much of it as the caller reads of the agent's failures."""
    upstream = upstream_invoke_error(exc)
    if upstream is not None:
        exc = upstream
    if isinstance(exc, AppError):
        said = shown.told(envelope(exc.code, exc.message, exc.detail))
        detail = said.get("detail")
        if upstream is not None and isinstance(detail, dict):
            for key in ("upstream_message", "reason"):  # AWS's words; the message may quote them
                if isinstance(raw := detail.get(key), str) and raw:
                    detail[key] = shown.failure(raw) or ""
                    if raw in said["message"]:
                        said["message"] = said["message"].replace(raw, detail[key])
                    elif key == "reason":
                        said["message"] = shown.failure(said["message"])
        return said
    mapped = mapped_aws_error(exc)
    if mapped is not None and isinstance(exc, ClientError):
        logger.info("a2a demo session %s: aws %s", session_id, aws_error_code(exc))
        message = shown.failure(aws_error_message(exc)) or aws_error_code(exc)
        return envelope(mapped[1], mask_account_ids(message),
                        {"aws_error_code": aws_error_code(exc),
                         "operation": exc.operation_name or ""})
    logger.error("a2a demo session %s failed", session_id, exc_info=exc)
    return envelope("http.500", shown.failure(f"{type(exc).__name__}: {exc}"))


def _a2a_demo_timeout(session_id: str) -> dict[str, Any]:
    return envelope(
        TIMEOUT_CODE,
        f"The agent is still answering after {A2A_DEMO_MAX_WAIT_S:g} s. The turn keeps "
        f"running in session {session_id}.",
        {"session_id": session_id, "deadline_s": A2A_DEMO_MAX_WAIT_S},
    )


# Per workspace: the catalog is that environment's registry + gateways.
_attachables_cache: dict[str, dict[str, Any]] = {}

# Skill inspect→import staging. inspect() acquires + validates bundles into a
# server-side temp dir and parks them here under a random id; import() consumes
# by id. Single-process uvicorn (this project's deploy shape) → an in-process
# dict is sufficient; no Redis. TTL keeps abandoned uploads/clones from leaking.
_STAGING_TTL_S = 600  # 10 minutes
_staging: dict[str, dict[str, Any]] = {}  # id → {"bundles": [SkillBundle], "expires": float}


def _invalidate_attachables(workspace_id: str) -> None:
    _attachables_cache.pop(workspace_id, None)


def _shown_mcp(mcp: dict[str, Any]) -> dict[str, Any]:
    """An MCP record's descriptor with the user name and password in its address hidden."""
    known = [console.mcp_record_url({"descriptors": {"mcp": mcp}})]
    shown = dict(mcp)
    for part, content in mcp.items():
        try:
            stored = json.loads(content["inlineContent"])
        except (KeyError, TypeError, ValueError):
            continue
        if (hidden := url_credentials.mask_value(stored, known)) != stored:
            shown[part] = {**content, "inlineContent": json.dumps(hidden)}
    return shown


def _shown_descriptors(descriptors: Any) -> Any:
    """``descriptors`` without the user name and password in an MCP server's address, or in
    a skill's source URL: imports kept the latter before they stopped storing it, and such a
    record still re-imports with it."""
    if isinstance(descriptors, dict) and isinstance(descriptors.get("mcp"), dict):
        return {**descriptors, "mcp": _shown_mcp(descriptors["mcp"])}
    try:
        skills = descriptors["agentSkills"]
        definition = json.loads(skills["skillDefinition"]["inlineContent"])
        url = definition["source"]["url"]
        shown = url_credentials.mask_url(url)
    except (KeyError, TypeError, ValueError, AttributeError):
        return descriptors  # another record type, or no URL to hide
    if shown == url:
        return descriptors
    definition["source"]["url"] = shown
    return {**descriptors, "agentSkills": {**skills, "skillDefinition": {
        **skills["skillDefinition"], "inlineContent": json.dumps(definition)}}}


def _record_out(
    record: dict[str, Any], system: dict[str, Any] | None = None
) -> dict[str, Any]:
    """API projection. ``system`` is the server-owned SE-043 member — derived from the
    workspace's ledger mapping by record id (``_with_system``), never from the
    record's descriptors or tags, so a client payload cannot claim protection."""
    return {
        "system": system,
        "record_id": record.get("recordId"),
        "name": record.get("name"),
        "description": console.shown_description(record.get("description", "")),
        "type": record.get("descriptorType"),
        "status": record.get("status"),
        "status_reason": record.get("statusReason"),
        "version": record.get("recordVersion"),
        "descriptors": _shown_descriptors(record.get("descriptors")),
        "created_at": str(record.get("createdAt", "")) or None,
        "updated_at": str(record.get("updatedAt", "")) or None,
        "content_lock": None,  # `_shown`
    }


def _with_system(ws: WorkspaceScope, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Scoped to the workspace AND its current registry identity: a mapping left by a
    replaced registry never classifies a same-id record in the new one."""
    from app.system_agents.skill_registry import projections_for

    owned = projections_for(ws.context, [str(r.get("recordId") or "") for r in records])
    return [_record_out(r, owned.get(str(r.get("recordId") or ""))) for r in records]


def _shown(
    ws: WorkspaceScope, editor: Editor, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """`_with_system`, and why the caller may not change the files of a Skill: ``content_lock``
    is null when they may (`skill_edits.Lock`). It says nothing about a Skill of a preset,
    which nobody changes here, nor whether the caller may write in the project at all."""
    rows = _with_system(ws, records)
    locks = skill_edits.locks(ws.context, editor, [
        (str(r["name"] or "").strip(), str(r["record_id"] or "")) for r in rows
        if r["type"] == "AGENT_SKILLS" and not r["system"]])
    return [{**r, "content_lock": asdict(lock)} if (lock := locks.get(str(r["record_id"] or "")))
            else r for r in rows]


def _one_shown(ws: WorkspaceScope, editor: Editor, record: dict[str, Any]) -> dict[str, Any]:
    return _shown(ws, editor, [record])[0]


@router.get("/records")
def list_records(
    type: str | None = None,
    status: str | None = None,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    try:
        listed = console.console_list(ws.context, type, status)
    except ValueError as exc:  # unknown ?type= — a caller mistake, not a 500
        raise AppError("registry.bad_type", str(exc), status_code=422) from exc
    records = _visible_records(ws, viewer, listed)
    return {"records": _shown(ws, editor, records)}


@router.get("/records/search")
def search(
    q: str,
    search_type: Literal["HYBRID", "SEMANTIC", "KEYWORD"] = "HYBRID",
    type: str | None = None,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    """``SearchDiscoverableRegistryRecords``: ``search_type`` picks the ranking
    (HYBRID by default; a Region without semantic search falls back to KEYWORD and
    ``search_type`` in the reply says so), ``type`` narrows to one record type
    server-side, and pages are followed up to a cap — ``truncated`` flags more."""
    try:
        found = console.console_search(ws.context, q, search_type, type or None)
    except ValueError as exc:  # unknown ?type= — a caller mistake, not a 500
        raise AppError("registry.bad_type", str(exc), status_code=422) from exc
    records = _visible_records(ws, viewer, found["records"])
    return {
        "records": _shown(ws, editor, records),
        "search_type": found["search_type"],
        "requested_search_type": found["requested_search_type"],
        "truncated": found["truncated"],
    }


def _discoverable_out(record: dict[str, Any]) -> dict[str, Any]:
    """A data-plane summary: the publisher projection plus the consumer-facing
    fields, minus ``descriptors`` (the discovery API never returns them)."""
    out = _record_out(record)
    out.pop("descriptors", None)
    out.pop("content_lock")  # asked for the record itself
    out["display_name"] = record.get("displayName")
    out["descriptor_types"] = list(record.get("descriptorTypes") or [])
    return out


@router.get("/records/discoverable")
def list_discoverable(
    type: str | None = None,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Consumer view of `launchpad-registry`: the records a consumer or agent with
    data-plane access can actually discover (`ListDiscoverableRegistryRecords`,
    paginated to completion). Control-plane records missing from this list are the
    ones approval has not exposed yet (DRAFT / PENDING_APPROVAL / REJECTED /
    DEPRECATED). Read-only; `descriptors` are never part of a summary — open a
    record (`GET /records/{record_id}`) for the payload.
    """
    try:
        records = console.console_list_discoverable(ws.context, type)
    except ValueError as exc:  # unknown ?type= — a caller mistake, not a 500
        raise AppError("registry.bad_type", str(exc), status_code=422) from exc
    records = _visible_records(ws, viewer, records)
    return {"records": [_discoverable_out(r) for r in records], "count": len(records)}


@router.get("/records/{record_id}")
def get_record(
    record_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    _require_record_visible(ws, viewer, record_id)
    return _one_shown(ws, editor, console.console_get(ws.context, record_id))


@router.get("/records/{record_id}/live-agent-card")
def live_agent_card(
    record_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """The A2A card the runtime behind this record serves right now (GetAgentCard).

    Record → ledger agent → ``Agent.arn`` is resolved here, server-side; the
    browser only names the record. Every refusal is decided on the ledger before
    AWS is called: a record no Launchpad agent owns (404), an agent that is not an
    A2A server (409), an agent not yet deployed / no longer active (409). The
    data plane's ``ClientError`` keeps the standard 4xx envelope; a runtime-side
    failure the envelope has no mapping for is a 502, never a bare 500.
    """
    from app.core.db import SessionLocal
    from app.models.ledger import Agent
    from app.services.agent_access import agent_clause

    db = SessionLocal()
    try:
        agent = (
            db.query(Agent)
            .filter(
                Agent.registry_record_id == record_id,
                Agent.workspace_id == ws.id,
                Agent.status != "deleted",
                # a hidden agent's record reads as one no Launchpad agent owns
                agent_clause(viewer),
            )
            .order_by(Agent.updated_at.desc())
            .first()
        )
        if agent is None:
            raise AppError(
                "registry.record_not_deployed",
                "no Launchpad agent owns this registry record",
                status_code=404,
            )
        if (agent.spec or {}).get("protocol") != "a2a":
            raise AppError(
                "registry.record_not_a2a",
                "the agent behind this record is not an A2A server",
                detail={"agent_id": agent.id, "protocol": (agent.spec or {}).get("protocol")},
                status_code=409,
            )
        if agent.status != "active" or not agent.arn:
            raise AppError(
                "registry.agent_not_ready",
                f"agent is {agent.status}, not deployed and active",
                detail={"agent_id": agent.id, "status": agent.status},
                status_code=409,
            )
        db.expunge(agent)
    finally:
        db.close()

    try:
        return console.console_live_agent_card(ws.context, record_id, agent)
    except ClientError as exc:
        if mapped_aws_error(exc) is not None:
            raise  # standard 4xx envelope (not found / access denied / throttled …)
        raise AppError(
            "registry.live_card_failed",
            aws_error_message(exc),
            detail={"aws_error_code": exc.response.get("Error", {}).get("Code")},
            status_code=502,
        ) from exc


def _require_mcp_record_approvable(request: Request, ws: WorkspaceScope, record_id: str) -> None:
    """Design §15.13: approving an MCP record takes `mcp.approve`, and a hosted MCP
    server's record only after its tool list passed review (§15.6). Other record
    types keep their lifecycle unchanged."""
    record = console.console_get(ws.context, record_id)
    if str(record.get("descriptorType") or "").upper() != "MCP":
        return
    require_permission(request, "mcp.approve")
    from app.core.db import SessionLocal
    from app.models.ledger import Agent
    from app.services import mcp_reviews

    name = str(record.get("name") or "")
    db = SessionLocal()
    try:
        hosted = [
            a for a in db.query(Agent).filter(
                Agent.workspace_id == ws.id, Agent.status != "deleted",
            ).all()
            if (a.spec or {}).get("protocol") == "mcp"
            and ((a.spec or {}).get("mcp") or {}).get("target_name") == name
        ]
        for agent in hosted:
            if mcp_reviews.state(db, agent.id).get("state") != "approved":
                raise AppError(
                    "mcp.review_pending",
                    "approve this MCP server's tool list first (MCP server → Tool review)",
                    {"agent_id": agent.id}, status_code=409,
                )
    finally:
        db.close()


class ActionRequest(BaseModel):
    # submit | approve | publish | reject | disable | republish (submit + approve again,
    # for a record an edit sent back to DRAFT)
    action: str


@router.post("/records/{record_id}/action")
def record_action(
    record_id: str,
    req: ActionRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    _require_record_visible(ws, viewer, record_id)
    # The caller's role reaches the service explicitly: a system-managed Skill's
    # lifecycle is administrator-only, ordinary records stay member-operable.
    identity = require_identity(request)
    if req.action in ("approve", "publish", "republish"):
        _require_mcp_record_approvable(request, ws, record_id)
    try:
        console.console_action(ws.context, record_id, req.action, is_admin=identity.is_admin)
    except ValueError as exc:
        raise AppError("registry.unknown_action", str(exc), status_code=400) from exc
    _invalidate_attachables(ws.id)
    return _one_shown(ws, editor, console.console_get(ws.context, record_id))


class RegisterRequest(BaseModel):
    """Console-side registration: external MCP servers and skills. A2A records
    are never registered by hand — deploys create and refresh them."""

    type: Literal["MCP", "AGENT_SKILLS"]
    name: str = Field(pattern=r"^[a-z][a-z0-9-]{2,63}$")
    description: str = Field(default="", max_length=500)
    url: str | None = None  # MCP: streamable-http endpoint
    skill_md: str | None = Field(default=None, max_length=102400)  # AGENT_SKILLS (AWS cap)


@router.post("/records", status_code=201)
def register_record(
    req: RegisterRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    if req.type == "MCP":
        _refuse_on_project_path(request)
        if not req.url or not req.url.startswith(("https://", "http://")):
            raise AppError(
                "registry.invalid_url",
                "MCP registration needs a http(s) streamable-http server URL",
                status_code=400,
            )
        if url_credentials.is_hidden(req.url):
            raise url_credentials.HiddenCredentialsError(
                "the URL of this record", "registry.hidden_credentials")
        record = console.register_mcp_server(
            ws.context, req.name, req.description, req.url
        )
        _invalidate_attachables(ws.id)
        return _record_out(record)
    if not req.skill_md or not req.skill_md.strip():
        raise AppError(
            "registry.skill_md_required",
            "skill registration needs SKILL.md content",
            status_code=400,
        )
    record = console.register_skill(ws.context, req.name, req.description, req.skill_md,
                                    editor=editor)
    _own_skill(request, ws, record)
    _invalidate_attachables(ws.id)
    return _record_out(record)


def _refuse_on_project_path(request: Request) -> None:
    """A non-admin reached a create route through the project-owned skill path
    (route policy): only an Agent-skill record may be created there."""
    if getattr(request.state, "project_skill_only", False):
        raise AppError(
            "auth.infra_admin_required",
            "this workspace holds several projects, so its shared infrastructure "
            "(governance, registry catalog, gateway targets…) is changed by an "
            "administrator only",
            status_code=403,
        )


def _own_skill(request: Request, ws: WorkspaceScope, record: dict[str, Any]) -> None:
    """The current project owns the skill record it just registered (its members
    manage it in a multi-project workspace)."""
    from app.core.db import SessionLocal
    from app.services import creators

    record_id = str(record.get("recordId") or "")
    if not record_id:
        return
    db = SessionLocal()
    try:
        creators.record(db, ws.id, creators.REGISTRY_SKILL, record_id,
                        creators.Creator.of_request(request))
    finally:
        db.close()


def _sweep_staging() -> None:
    now = time.time()
    for sid, entry in list(_staging.items()):
        if entry["expires"] <= now:
            _staging.pop(sid, None)
            for bundle in entry["bundles"]:
                bundle.close()


def _stage(bundles: list[SkillBundle]) -> str:
    _sweep_staging()
    sid = secrets.token_urlsafe(16)
    _staging[sid] = {"bundles": bundles, "expires": time.time() + _STAGING_TTL_S}
    return sid


def _staged_for(sid: str, ws: WorkspaceScope) -> dict[str, Any] | None:
    """The staging entry ``sid`` when it was inspected in this workspace and project
    (an entry that recorded neither — staged by another route — is not bound)."""
    _sweep_staging()
    entry = _staging.get(sid)
    if entry is None:
        return None
    if entry.get("workspace_id", ws.id) != ws.id:
        return None
    if entry.get("project_id", current_project()) != current_project():
        return None
    return entry


def _drop_staging(sid: str) -> None:
    entry = _staging.pop(sid, None)
    if entry:
        for bundle in entry["bundles"]:
            bundle.close()


def _skill_out(bundle: SkillBundle, errors: list[str], index: int) -> dict[str, Any]:
    return {
        "index": index,
        "name": bundle.name,
        "description": bundle.description,
        "version": bundle.version,
        "files": bundle.files,
        "skill_md_excerpt": bundle.skill_md[:4000],
        "source": asdict(bundle.source),
        "valid": not errors,
        "errors": errors,
    }


@router.post("/skills/inspect")
async def inspect_skill(
    request: Request, ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Acquire + validate skill bundles from a source without touching S3, park
    them in staging, and return the parsed skills for preview. Accepts either a
    multipart ``.zip`` upload or a JSON ``{"source": {...}}`` body (git for now);
    a monorepo git source yields multiple skills. The whole request is refused
    (4xx) when no skill is importable."""
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("multipart/form-data"):
        bundles = await _acquire_zip(request)
    elif content_type.startswith("application/json"):
        try:
            body = await request.json()
        except ValueError:  # malformed JSON body → clean 400, not an unhandled 500
            raise AppError(
                "registry.invalid_upload", "malformed JSON body", status_code=400
            ) from None
        if not isinstance(body, dict):
            raise AppError(
                "registry.invalid_upload", "expected a JSON object body", status_code=400
            )
        bundles = _acquire_source(body.get("source") or {})
    else:
        raise AppError(
            "registry.invalid_upload",
            "expected a multipart .zip upload or a JSON source",
            status_code=400,
        )
    response = _stage_and_respond(bundles)
    # Assistant imports require the same immutable principal and workspace that
    # inspected the source. No client-supplied source paths cross this boundary.
    _staging[response["staging_id"]].update(
        owner_principal=principal_of(require_identity(request)), workspace_id=ws.id,
        project_id=current_project(),
    )
    return response


async def _acquire_zip(request: Request) -> list[SkillBundle]:
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise AppError("registry.invalid_upload", "expected a .zip file", status_code=400)
    if not (upload.filename or "").lower().endswith(".zip"):
        raise AppError("registry.invalid_upload", "expected a .zip file", status_code=400)
    data = await upload.read()
    if len(data) > SKILL_BUNDLE_MAX_BYTES:
        raise AppError(
            "registry.upload_too_large",
            f"upload exceeds the {SKILL_BUNDLE_MAX_BYTES} byte limit",
            status_code=413,
        )
    return [bundle_from_zip(data)]  # archive-safety violations raise here (422)


def _acquire_source(source: dict[str, Any]) -> list[SkillBundle]:
    """Dispatch a JSON source descriptor to its acquirer. The token (git private
    repos) is used transiently here and never stored on the bundle or logged."""
    kind = source.get("kind")
    if kind == "git":
        return si.bundles_from_git(
            url=source.get("url") or "",
            ref=source.get("ref") or None,
            subdir=source.get("subdir") or None,
            token=source.get("token") or None,
        )
    if kind == "url":
        return [si.bundle_from_url(source.get("url") or "")]
    raise AppError(
        "registry.invalid_source",
        f"unsupported skill source '{kind}'",
        status_code=400,
    )


def _stage_and_respond(bundles: list[SkillBundle]) -> dict[str, Any]:
    staged = [(b, bundle_errors(b)) for b in bundles]
    if not any(not errs for _, errs in staged):
        for bundle, _ in staged:
            bundle.close()
        first_errors = staged[0][1] if staged else ["no SKILL.md found in source"]
        raise AppError(
            "registry.skill_invalid",
            "; ".join(first_errors),
            detail=first_errors,
            status_code=422,
        )
    sid = _stage([b for b, _ in staged])
    return {
        "staging_id": sid,
        "skills": [_skill_out(b, errs, i) for i, (b, errs) in enumerate(staged)],
    }


class ImportSelection(BaseModel):
    """Pick a staged skill by ``index`` (preferred, unambiguous) or by ``name``;
    ``name_override`` / ``description_override`` edit the registered record."""

    index: int | None = None
    name: str = ""
    name_override: str | None = Field(default=None, max_length=64)
    description_override: str | None = Field(default=None, max_length=500)


class ImportRequest(BaseModel):
    staging_id: str
    selections: list[ImportSelection]


def _match_bundle(bundles: list[SkillBundle], sel: ImportSelection) -> SkillBundle | None:
    if sel.index is not None:
        return bundles[sel.index] if 0 <= sel.index < len(bundles) else None
    for bundle in bundles:
        if bundle.name == sel.name:
            return bundle
    return None


@router.post("/skills/import")
def import_skills(
    req: ImportRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    """Register each selected staged bundle via the shared pipeline. A per-item
    failure (name conflict, validation) is reported inline and never aborts the
    other selections. Staging is consumed once the batch completes."""
    entry = _staged_for(req.staging_id, ws)
    if entry is None:
        raise AppError(
            "registry.staging_expired",
            "staging session expired or unknown — re-inspect the source",
            status_code=410,
        )
    bundles: list[SkillBundle] = entry["bundles"]
    records: list[dict[str, Any]] = []
    for sel in req.selections:
        label = sel.name_override or sel.name or f"#{sel.index}"
        bundle = _match_bundle(bundles, sel)
        if bundle is None:
            records.append(
                {"name": label, "ok": False,
                 "error": "no staged skill matches this selection",
                 "error_code": "registry.skill_not_staged"}
            )
            continue
        try:
            record = console.register_skill_bundle(
                bundle,
                ws.context,
                name_override=sel.name_override,
                description_override=sel.description_override,
                editor=editor,
            )
            _own_skill(request, ws, record)
            records.append({"name": record.get("name", label), "ok": True,
                            "record": _record_out(record)})
        except AppError as exc:
            # error is a plain string for inline display; error_code kept for i18n.
            records.append({"name": label, "ok": False,
                            "error": exc.message, "error_code": exc.code})
        except Exception as exc:  # never let one bad skill abort the batch
            records.append({"name": label, "ok": False,
                            "error": str(exc), "error_code": "registry.import_failed"})
    # keep staging on any failure so the user can fix (e.g. rename) and retry
    # without re-uploading; the TTL sweep reclaims abandoned sessions
    if all(r["ok"] for r in records):
        _drop_staging(req.staging_id)
    if any(r["ok"] for r in records):
        _invalidate_attachables(ws.id)
    return {"records": records}


@router.get("/skills/capabilities")
def skill_capabilities() -> dict[str, Any]:
    """Report git-import capability so the frontend's git branch can warn and
    offer auto-install when the ``git`` CLI is missing."""
    return {"git": si.git_capabilities()}


@router.post("/skills/capabilities/git-install")
def install_git() -> dict[str, Any]:
    """Explicit, user-triggered best-effort install of the ``git`` CLI (changes
    server state — only called from the capabilities UI button). No-ops with a
    hint when the server lacks the privilege to install."""
    return si.install_git()


@router.post("/records/{record_id}/reimport")
def reimport_record(
    record_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    """Re-run the ingestion pipeline for a git/url-sourced skill: re-acquire from
    the stored source, replace the S3 prefix, and bump the record version. Returns
    the updated record (same shape as GET). inline/zip records (no retrievable
    origin) and DEPRECATED records return 400 ``registry.not_reimportable``; one whose
    URL needed a password returns 422 ``registry.source_credentials_removed``; a failed
    re-acquire/validation returns 422 ``registry.skill_invalid``."""
    _require_record_visible(ws, viewer, record_id)
    record = console.reimport_skill(ws.context, record_id, editor=editor)
    _invalidate_attachables(ws.id)
    return _one_shown(ws, editor, record)


class UpdateRecordRequest(BaseModel):
    """Partial edit of an existing record (the edit sub-page). At least one field
    must be set. ``url`` is MCP-only; ``skill_md`` and ``staging_id`` are
    AGENT_SKILLS-only and mutually exclusive — inline SKILL.md edit vs. replacing
    the whole bundle from a staged (inspected) upload. The record's name is never
    editable (it keys the S3 prefix and record identity)."""

    description: str | None = Field(default=None, max_length=500)
    url: str | None = None  # MCP: streamable-http endpoint
    skill_md: str | None = Field(default=None, max_length=102400)  # AGENT_SKILLS (AWS cap)
    staging_id: str | None = None  # AGENT_SKILLS: bundle replace from inspect staging
    index: int = 0  # which staged bundle (single-skill upload → 0)


@router.put("/records/{record_id}")
def update_record(
    record_id: str,
    req: UpdateRecordRequest,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    """Edit a record's description and/or content. Description-only edits don't
    bump the version; content edits (MCP url / skill SKILL.md / whole bundle) do.
    Returns the refreshed record (same shape as GET). DEPRECATED/A2A records are
    not editable (400). A ``staging_id`` bundle is consumed only on success so a
    failed save can be retried without re-uploading (same as import)."""
    _require_record_visible(ws, viewer, record_id)
    if (
        req.description is None and req.url is None
        and req.skill_md is None and req.staging_id is None
    ):
        raise AppError(
            "registry.nothing_to_update",
            "provide at least one field to update",
            status_code=400,
        )
    if req.skill_md is not None and req.staging_id is not None:
        raise AppError(
            "registry.field_conflict",
            "skill_md and staging_id are mutually exclusive — edit SKILL.md inline "
            "or replace the whole bundle, not both",
            status_code=400,
        )

    # A system-managed Skill (SE-043) refuses every edit here, before the type read.
    from app.system_agents.skill_registry import refuse_protected_mutation

    refuse_protected_mutation(ws.context, record_id, "replace" if req.staging_id else "edit")
    rtype = console.console_get(ws.context, record_id).get("descriptorType")
    if req.url is not None and rtype != "MCP":
        raise AppError(
            "registry.field_type_mismatch",
            "url can only be set on an MCP record",
            status_code=400,
        )
    if (req.skill_md is not None or req.staging_id is not None) and rtype != "AGENT_SKILLS":
        raise AppError(
            "registry.field_type_mismatch",
            "skill_md/staging_id can only be set on an AGENT_SKILLS record",
            status_code=400,
        )
    if req.url is not None and not req.url.startswith(("https://", "http://")):
        raise AppError(
            "registry.invalid_url",
            "MCP url must be a http(s) streamable-http server URL",
            status_code=400,
        )

    bundle: SkillBundle | None = None
    if req.staging_id is not None:
        entry = _staged_for(req.staging_id, ws)
        if entry is None:
            raise AppError(
                "registry.staging_expired",
                "staging session expired or unknown — re-inspect the source",
                status_code=410,
            )
        bundles: list[SkillBundle] = entry["bundles"]
        if not 0 <= req.index < len(bundles):
            raise AppError(
                "registry.skill_not_staged",
                f"no staged skill at index {req.index}",
                status_code=400,
            )
        bundle = bundles[req.index]

    # An AppError from update_record propagates and skips the drop below, so a
    # staged bundle survives for retry; it is dropped only once the save lands.
    result = console.update_record(
        record_id,
        ws.context,
        description=req.description,
        url=req.url,
        skill_md=req.skill_md,
        bundle=bundle,
        editor=editor,
    )
    if req.staging_id is not None:
        _drop_staging(req.staging_id)
    _invalidate_attachables(ws.id)
    return _one_shown(ws, editor, result)


@router.delete("/records/{record_id}")
def delete_record(
    record_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    """404 for an id that names no record. A Skill's platform-written bundle files go
    with it unless a live agent still mounts them (``files`` says what happened)."""
    _require_record_visible(ws, viewer, record_id)
    outcome = console.console_delete(ws.context, record_id, editor=editor)
    from app.core.db import SessionLocal
    from app.services import creators

    db = SessionLocal()
    try:
        creators.forget(db, ws.id, creators.REGISTRY_SKILL, record_id)
    finally:
        db.close()
    _invalidate_attachables(ws.id)
    return {"deleted": True, "record_id": record_id, "files": (outcome or {}).get("files")}


@router.get("/attachables")
def attachables(
    refresh: bool = False, ws: WorkspaceScope = Depends(require_workspace)
) -> dict[str, Any]:
    """APPROVED MCP servers + skills the create wizard offers for mounting.
    Cached 60s per workspace — each call walks GetRegistryRecord per record; the
    current project's view drops another project's skill records after the cache."""
    slot = _attachables_cache.get(ws.id)
    if not refresh and slot is not None and time.time() - slot["at"] < 60:
        data = slot["data"]
    else:
        data = console.attachable_records(ws.context)
        _attachables_cache[ws.id] = {"data": data, "at": time.time()}
    data = _project_attachables(ws, data)
    return {**data, "mcp_servers": [
        {**server, "url": url_credentials.mask_url(server.get("url")),
         "description": console.shown_description(server.get("description"))}
        for server in data.get("mcp_servers") or []
    ]}


def registered_address(ws: WorkspaceScope, viewer: Viewer, tool: Any) -> str | None:
    """The complete URL behind an MCP tool the create page took from ``/attachables``, where
    it is shown without its user name and password. Only for an APPROVED record the caller
    can see, and only when the tool has exactly the URL that is shown for it.

    ``record_id`` names the record. A page loaded before it was sent names the server only."""
    record_id = tool.config.get("record_id")
    if record_id and not is_bare_record_id(record_id):
        return None
    if record_id:
        ids = [record_id]
    else:
        try:
            ids = [str(row.get("recordId"))
                   for row in console.console_list(ws.context, "MCP", "APPROVED")
                   if row.get("name") == tool.name]
        except (AppError, BotoCoreError, ClientError) as exc:
            # nothing says that this tool came from the registry: refused like any other
            logger.info("no registry lookup for tool %s: %s", tool.name, type(exc).__name__)
            return None
    hidden = _hidden_record_ids(ws, viewer)
    for rid in ids:
        if rid in hidden:
            continue
        try:
            record = console.console_get(ws.context, rid)
        except (ClientError, NotFoundError) as exc:
            if isinstance(exc, ClientError) and not is_not_found(exc):
                raise
            continue
        url = console.mcp_record_url(record)
        if (record.get("descriptorType"), record.get("status")) == ("MCP", "APPROVED") and (
                url_credentials.mask_url(url) == tool.config.get("url")):
            return url
    return None


def _project_attachables(ws: WorkspaceScope, data: dict[str, Any]) -> dict[str, Any]:
    pid = current_project()
    if pid is None or not data.get("skills"):
        return data
    from app.core.db import SessionLocal

    db = SessionLocal()
    try:
        foreign = _foreign_skill_ids(db, ws.id, pid)
    finally:
        db.close()
    if not foreign:
        return data
    return {**data, "skills": [s for s in data["skills"] if s.get("record_id") not in foreign]}


@router.post("/sync-defaults", status_code=202)
def sync_defaults(
    request: Request, ws: WorkspaceScope = Depends(require_workspace)
) -> dict[str, Any]:
    """Queue the registration of the gateway targets (MCP) + the sample skill bundle
    (AGENT_SKILLS) as a `registry_sync_defaults` job — it waits every new record out
    of CREATING, longer than an origin request may take. A sync already in flight is
    returned instead of starting another. Poll `GET /sync-defaults/{job_id}`. The sample
    Skill is left as it is (``skipped``) when agents use it that the caller may not deploy."""
    from app.core.db import SessionLocal

    db = SessionLocal()
    try:
        job, created = registry_sync.queue(db, ws.id, principal_of(require_identity(request)))
        if created:
            registry_sync.start_async(job.id)
        return {**registry_sync.view(job), "started": created}
    finally:
        db.close()


@router.get("/sync-defaults/{job_id}")
def sync_defaults_status(
    job_id: str, ws: WorkspaceScope = Depends(require_workspace)
) -> dict[str, Any]:
    """A sync job's status and the per-record results recorded so far."""
    from app.core.db import SessionLocal
    from app.models.ledger import Job

    db = SessionLocal()
    try:
        job = db.get(Job, job_id)
        if job is None or job.type != registry_sync.JOB_TYPE or job.workspace_id != ws.id:
            raise NotFoundError("job.not_found", "job not found")
        return registry_sync.view(job)
    finally:
        db.close()
