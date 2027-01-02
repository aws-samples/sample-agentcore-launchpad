"""Agents API — create/deploy, list, invoke, delete; jobs polling; BYOC uploads."""

import hashlib
import json
import logging
import tempfile
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, get_args

from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy.orm import Session, object_session
from starlette.datastructures import UploadFile

from app.assistant import purge as assistant_purge
from app.assistant.principal import principal_of
from app.assistant.sessions import PrivateSessions
from app.core import spec_values, url_credentials
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError, NotFoundError
from app.core.failure_reason import whole_reason
from app.core.project_scope import current_project, project_context, visible_in_current_project
from app.deployer import byoc as byoc_method
from app.deployer import container as container_method
from app.deployer import harness as harness_method
from app.deployer import zip_runtime as zip_method
from app.deployer.harness_reconcile import reconcile_publish_timeout
from app.deployer.pipeline import create_deployment, network_gate, start_deploy_async
from app.deployer.runtime_config import (
    carry_runtime_config,
    cpu_architecture_gate,
    platform_version_gate,
)
from app.models.ledger import Agent, Deployment, IdentityProvider, Job
from app.routers.auth import Identity, require_identity, require_permission
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.schemas.agent import (
    AgentSpec,
    ByocPythonVersion,
    ConvertRequest,
    InvokeRequest,
    InvokeResponse,
    NetworkProfileRef,
    RuntimeImportRequest,
    display_name_of,
    exact_model_ids,
)
from app.schemas.inbound_auth import JWT_CAPABLE_METHODS, InboundAuth
from app.services import (
    agent_access,
    agent_artifacts,
    agent_files,
    agent_iam,
    agent_identity,
    agent_images,
    agent_names,
    agent_project,
    agent_source,
    agent_templates,
    agent_tools,
    byoc_uploads,
    claude_features,
    context_layer,
    context_layer_gateway,
    creators,
    custom_tools,
    external_entry,
    identity_providers,
    mcp_servers,
    memory_ownership,
    mount_policy,
    oauth_sessions,
    pdf_slots,
    project_purge,
    project_quotas,
    promotion_exec,
    registry_console,
    resource_traces,
    runtime_logs,
    skill_paths,
    snapshots,
    studio_agents,
)
from app.services import delegation as delegation_service
from app.services import inbound_auth as inbound_auth_service
from app.services.agent_versions import list_agent_versions
from app.services.agentcore import harness as harness_api
from app.services.agentcore.client import control_client
from app.services.attachments import attachment_capability, prepare_attachments
from app.services.creators import Creator
from app.services.invoke import invoke_agent_text, upstream_invoke_error
from app.services.memory import scoped_actor
from app.services.runtime_discovery import (
    DISCOVERED_METHOD,
    import_harnesses,
    import_runtimes,
    invoke_capability,
    require_invoke_capability,
    scan_harnesses,
    scan_runtimes,
)
from app.services.spec_view import Reader, Shown, of_job, require_reader
from app.services.suggestions import suggested_questions
from app.services.sync_deadline import call_within, ensure_session_id
from app.services.visibility import Viewer, require_viewer
from app.services.workspace import WorkspaceContext, context_for_workspace
from app.system_agents import service as system_agents
from app.system_agents.presets import is_reserved_name
from app.templates import context_layer_support

logger = logging.getLogger("launchpad.agents")

router = APIRouter(prefix="/api", tags=["agents"])

# Creation methods a NEW agent may use. "studio" (the retired Strands Studio canvas) stays a
# valid method of the agents that exist: they are read, invoked, evaluated, released,
# re-published and deleted like any Runtime agent, but no new one is created.
SUPPORTED_METHODS = {"harness", "zip_runtime", "container", "byoc"}
# what to use instead, best fit first (the console's copy names the same three)
STUDIO_ALTERNATIVES = ("zip_runtime", "byoc", "harness")
BYOC_PYTHON_VERSIONS = set(get_args(ByocPythonVersion))


def _agent_out(
    agent: Agent, deployment: Deployment | None = None, reader: Reader = Reader.NOBODY
) -> dict[str, Any]:
    from app.optimization.service import canary_capability, experiment_capability

    shown = reader.of(agent)
    out = {
        "id": agent.id,
        "name": agent.name,
        # Human label from the spec (T04); the console renders display_name || name.
        "display_name": display_name_of(agent.spec),
        "method": agent.method,
        "status": agent.status,
        "arn": agent.arn,
        "resource_id": agent.resource_id,
        "registry_record_id": agent.registry_record_id,
        "version": agent.version,
        "owner": agent.owner,
        # the creating principal (NULL for discovered / preset / legacy rows)
        **creators.fields(agent),
        # whole for who may deploy the agent, one sentence for anybody else
        "error": shown.failure(agent.error),
        # one sentence for everybody, for a list (core/failure_reason)
        "error_summary": shown.summary(agent.error),
        "spec": shown.spec_out(),
        # the caller reads neither the values in `spec` nor whole errors (services/spec_view)
        "details_hidden": shown.details_hidden,
        # Server-owned; None for every ordinary agent. The console renders the
        # SYSTEM chip and disables the protected actions from this, never from spec.
        "system": system_agents.system_projection(agent),
        "experiment_capability": experiment_capability(agent),
        "canary_capability": canary_capability(agent),
        "invoke_capability": invoke_capability(agent),
        "attachment_capability": attachment_capability(agent),
        # Inbound auth of the LIVE runtime (deploy-time snapshot; discovered
        # imports project their scanned authorizer_type). NULL snapshot on a
        # launchpad row = deployed before the feature, i.e. IAM.
        "inbound_auth_mode": inbound_auth_service.display_mode(agent),
        "inbound_auth_config": agent.inbound_auth_config,
        # a gated agent: the memory flags of the version `live` serves, which the spec
        # runs ahead of until the release is signed; None when the spec is what serves
        "serving_memory": _serving_memory(agent),
        # a Claude Agent SDK agent whose serving version was built before the template limited
        # its tools: publishing it again gives it the current one
        "old_template": _old_template(agent),
        "created_at": agent.created_at.isoformat() if agent.created_at else None,
        "updated_at": agent.updated_at.isoformat() if agent.updated_at else None,
    }
    if deployment is not None:
        out["deployment"] = _deployment_out(deployment, shown)
    return out


def _old_template(agent: Agent) -> bool:
    db = object_session(agent)
    if agent.method != "container" or not agent.version or db is None:
        return False
    version = agent.version
    if agent.endpoint_mode == "live":
        from app.dlc.releases import live_version

        version = live_version(db, agent) or version
    return not (agent.tool_contracts or {}).get(str(version))


def _serving_memory(agent: Agent) -> dict[str, bool] | None:
    db = object_session(agent)
    if db is None or agent.endpoint_mode != "live":
        return None
    from app.dlc.releases import live_version, version_spec

    spec = version_spec(db, agent, live_version(db, agent))
    if spec is None:
        return None
    memory = spec.get("memory") or {}
    return {"short_term": bool(memory.get("short_term", True)),
            "long_term": bool(memory.get("long_term"))}


def _deployment_out(dep: Deployment, shown: Shown) -> dict[str, Any]:
    return {
        "id": dep.id,
        "agent_id": dep.agent_id,
        "job_id": dep.job_id,
        "status": dep.status,
        "stages": shown.stages(dep.stages),
        "started_at": dep.started_at.isoformat() if dep.started_at else None,
        "ended_at": dep.ended_at.isoformat() if dep.ended_at else None,
    }


def _agent_in(
    db: Session, ws: WorkspaceScope, agent_id: str, viewer: Viewer = Viewer.ALL
) -> Agent | None:
    """The agent, but only if it lives in this workspace and ``viewer`` may see it
    (workspace isolation). Deleted rows are returned; callers decide.

    A foreign or hidden id is indistinguishable from a missing one on purpose: the
    caller learns nothing about other workspaces' (or members') agents.
    """
    return agent_access.agent_in(db, ws.id, agent_id, viewer=viewer, include_deleted=True)


def _holder_id(db: Session, viewer: Viewer, holder: Agent) -> str | None:
    """The live name holder's id for the 409 detail — only when the caller may see it
    (the holder may be another project's: names are unique across projects)."""
    return agent_names.holder_id_for(db, viewer, holder)


def _latest_deployment(db: Session, agent_id: str) -> Deployment | None:
    return (
        db.query(Deployment)
        .filter(Deployment.agent_id == agent_id)
        .order_by(Deployment.started_at.desc())
        .first()
    )


def _delete_agent_resources(agent: Agent, workspace: WorkspaceContext) -> bool:
    """Tear down the method-specific AWS resource for an agent (idempotent)."""
    if not delete_agent_cloud_resource(agent, workspace):
        return False
    # After the resource, never before: deleting the execution role while the
    # runtime still references it can wedge the runtime's own deletion. A failed
    # role delete must not block deleting the agent, so this returns rather than
    # raises and logs the role name for a later sweep.
    delete_agent_role(agent, workspace)
    delete_agent_registry_record(agent, workspace)
    # the packages / build contexts the deploy wrote under the agent's own keys
    agent_artifacts.delete_agent_artifacts(agent, workspace)
    # the session output folder's objects (best-effort; the bucket's 30-day lifecycle
    # rule is the backstop)
    agent_files.delete_agent_files(agent, workspace)
    return True


def delete_agent_cloud_resource(agent: Agent, workspace: WorkspaceContext) -> bool:
    """Request deletion of the method-specific AWS resource only (no role, no ledger);
    ``False`` for a discovered runtime, which is never ours to delete. Deletion is
    asynchronous: the conversation purge reads it back before the role goes."""
    if agent.method == DISCOVERED_METHOD:
        return False
    # Before the resource: AWS leaves a deleted runtime's trace delivery behind, and a
    # Harness's backing runtime is only resolvable while the Harness exists. Never
    # raises — a leftover delivery source must not block the delete.
    traces = resource_traces.remove_agent_traces(workspace, agent)
    if traces.get("status") == "failed":
        logger.warning("agent %s: trace delivery left behind: %s", agent.id, traces)
    if agent.method == "harness":
        harness_method.delete_agent_resources(agent, workspace)
    elif agent.method in ("zip_runtime", "studio"):
        zip_method.delete_agent_resources(agent, workspace)
    elif agent.method == "container":
        container_method.delete_agent_resources(agent, workspace)
    elif agent.method == "byoc":
        byoc_method.delete_agent_resources(agent, workspace)
    return True


def delete_agent_registry_record(agent: Agent, workspace: WorkspaceContext) -> bool:
    """Best-effort removal of the A2A record the deploy ``register`` stage created for
    this agent (a record the id no longer names as this agent's stays); never raises —
    ``False`` logs the record id for a later sweep."""
    try:
        registry_console.delete_agent_record(agent, workspace)
        return True
    except Exception as exc:  # noqa: BLE001 — a registry hiccup must not block the delete
        logger.warning("agent %s: could not delete registry record %s: %s", agent.id,
                       agent.registry_record_id, f"{type(exc).__name__}: {exc}")
        return False


def delete_agent_role(agent: Agent, workspace: WorkspaceContext) -> bool:
    """Delete the agent's own execution role (the shared role is never touched);
    never raises — ``False`` leaves the role findable for a later sweep."""
    return agent_iam.delete_execution_role(
        agent,
        get_settings(),
        workspace,
        lambda msg: logger.info("agent %s: %s", agent.id, msg),
    )


def _refuse_new_context_layer(spec: AgentSpec, previous_spec: dict[str, Any] | None) -> None:
    """The COA context layer is legacy (GLOSSARY.md, design Q2): an agent that already
    attaches it keeps re-publishing, but no agent attaches it anew — a create, or a
    re-publish of an agent stored without one, is refused (422
    ``context_layer.legacy``). New work binds an Agent Context."""
    if spec.context_layer is None:
        return
    if previous_spec is not None and previous_spec.get("context_layer"):
        return
    raise AppError(
        "context_layer.legacy",
        "the COA context layer is legacy and no agent can attach it anew — bind an "
        "Agent Context (agent_context) instead",
        {}, status_code=422,
    )


def _validate_tool_auth(db: Session, spec: AgentSpec, ws: WorkspaceScope) -> None:
    """Every tool auth block names a live Connection of the declared kind.

    Only reaches AWS when some tool carries auth, so an ordinary deploy's
    request path is unchanged. A spec attaching the COA context layer needs the
    workspace to have one connected (``context_layer.not_connected``), and one in
    gateway mode its managed COA gateway enabled (``context_layer.gateway_unavailable``,
    ledger only; the deploy's generate stage checks again)."""
    if any(tool.auth is not None for tool in spec.tools):
        identity_providers.validate_tool_auth(control_client(ws.context), spec)
    if spec.model_provider is not None:
        _validate_model_provider(control_client(ws.context), spec)
    if any(tool.auth is not None for tool in spec.tools) or spec.model_provider is not None:
        _require_project_connections(db, spec, ws)
    if spec.context_layer is not None:
        layer = context_layer.require_connected(ws.id)
        if context_layer_support.via_gateway(spec) and context_layer.gateway_ref(layer) is None:
            raise context_layer_gateway.gateway_unavailable()
    if spec.inbound_auth is not None:
        # A spec-pinned JWT config gets the same save-time discovery probe as
        # the workspace default, so a bad URL fails the request, not the deploy.
        inbound_auth_service.validate_inbound_auth(spec.inbound_auth)


def _validate_model_provider(control: Any, spec: AgentSpec) -> None:
    """SB-2: the model provider's Connection is a live ``api_key`` Connection —
    the same answers ``validate_tool_auth`` gives a tool's auth block."""
    provider = spec.model_provider
    assert provider is not None
    name = provider.connection
    if name in identity_providers.provider_names(control, identity_providers.KIND_API_KEY):
        return
    if name in identity_providers.provider_names(control, identity_providers.KIND_OAUTH2):
        raise AppError(
            "identity.kind_mismatch",
            f"model_provider: connection {name!r} is an oauth2 connection, but a model "
            "provider's key needs an api_key connection",
            detail={"tool": "model_provider", "connection": name, "kind": "oauth2"},
            status_code=422,
        )
    raise AppError(
        "identity.connection_unknown",
        f"model_provider references connection {name!r}, which does not exist in this "
        "workspace — create it on the Connections page first",
        detail={"tool": "model_provider", "connection": name},
        status_code=422,
    )


def _resolve_agent_tools(
    db: Session, spec: AgentSpec, ws: WorkspaceScope, agent_id: str | None
) -> AgentSpec:
    """SB-2: agents offered as tools resolved from the ledger at save time — a
    foreign id answers 404, an ineligible one 422 (the deploy re-checks)."""
    if not spec.agent_tools:
        return spec
    return agent_tools.resolved_spec(db, spec, agent_id=agent_id, workspace_id=ws.id)


def _resolve_delegation(
    db: Session,
    spec: AgentSpec,
    ws: WorkspaceScope,
    agent_id: str | None,
    viewer: Viewer,
    previous_spec: dict[str, Any] | None = None,
) -> AgentSpec:
    """Delegation (ADR-0002) at save time, before any AWS call: refused under the
    shared execution role (422); every allow-listed id ADDED relative to
    ``previous_spec`` must be an agent the caller sees (404 otherwise, the answer a
    missing id gets) and eligible (422), then kind / ARN are read from the ledger. An
    id already stored skips the visibility check and resolves leniently (dropped when
    gone, kept when only transiently ineligible) — as ``agent_access.check_pins``
    treats stored pins, so a re-publish never breaks on an agent the editor cannot
    see. A list that dropping would empty is refused (422), never stored as empty."""
    if spec.delegation is None:
        return spec
    delegation_service.refuse_shared_role(spec)
    stored = ((previous_spec or {}).get("delegation") or {}).get("allow") or []
    stored_ids = frozenset(
        ref["agent_id"] for ref in stored if isinstance(ref, dict) and ref.get("agent_id")
    )
    for ref in spec.delegation.allow:
        if ref.agent_id in stored_ids:
            continue
        if agent_access.agent_in(db, ws.id, ref.agent_id, viewer=viewer) is None:
            raise delegation_service.not_found(ref.agent_id)
    return delegation_service.resolved_spec(
        db, spec, agent_id=agent_id, workspace_id=ws.id, lenient_ids=stored_ids
    )


def _gate_custom_tools(
    db: Session, spec: AgentSpec, ws: WorkspaceScope, project_id: str | None
) -> AgentSpec:
    """SB-3: refuse an unapproved custom tool version or a sandboxed tool the
    workspace has not opened when the agent is saved (422; the deploy's generate
    stage re-checks), and stamp the workspace's Code Interpreter id — a client-sent
    one never survives."""
    return custom_tools.assert_deployable(db, spec, workspace=ws.row, project_id=project_id)


def _require_project_connections(db: Session, spec: AgentSpec, ws: WorkspaceScope) -> None:
    """A Connection the console recorded for another project reads as unknown, the
    answer a name missing from the vault gets (design §5.4). One created outside the
    console has no row and stays usable, as it is today."""
    if current_project() is None:
        return
    wanted = {
        (tool.auth.kind, tool.auth.connection): tool.name
        for tool in spec.tools if tool.auth is not None
    }
    if spec.model_provider is not None:
        wanted.setdefault(("api_key", spec.model_provider.connection), "model_provider")
    with project_context(None):
        rows = (
            db.query(IdentityProvider)
            .filter(
                IdentityProvider.workspace_id == ws.id,
                IdentityProvider.name.in_({name for _, name in wanted}),
            )
            .all()
        )
    for row in sorted(rows, key=lambda r: r.name):
        if (row.kind, row.name) in wanted and not visible_in_current_project(row):
            tool_name = wanted[(row.kind, row.name)]
            raise AppError(
                "identity.connection_unknown",
                f"tool {tool_name!r} references connection {row.name!r}, which does not "
                "exist in this workspace — create it on the Connections page first",
                detail={"tool": tool_name, "connection": row.name},
                status_code=422,
            )


def _stored_network(
    db: Session, ws: WorkspaceScope, request: Request, spec: AgentSpec,
) -> AgentSpec:
    """The spec with its network in stored form (design §12.10-2): a usable profile
    reference; inline ids only from an administrator, filed as a legacy profile."""
    if spec.network is None:
        return spec
    from app.services import network_profiles

    identity = require_identity(request)
    project = getattr(request.state, "project", None)
    stored = network_profiles.normalize_spec_network(
        db, ws.id, project.id if project is not None else None,
        spec.model_dump(mode="json", exclude_none=False),
        is_admin=identity.is_admin, actor=identity.username,
    )
    return AgentSpec.model_validate(stored)


def _stored_storage(
    db: Session, ws: WorkspaceScope, request: Request, spec: AgentSpec, *,
    creating: bool = False, previous_spec: dict[str, Any] | None = None,
    agent: Agent | None = None,
) -> AgentSpec:
    """Catalog mounts in stored form (storage-mounts §4.2, §5): each entry in the
    project's allowed set and within its max mode, its kind and access point stamped by
    the server, and the storage × network preflight passed. ``previous_spec`` is the
    stored spec of the agent being re-published: a spec that names no ``runtime_config``
    keeps the stored one (as `_start_redeploy` carries it), which is the platform the
    S3 bucket gate must judge. The session output folder (``filesystem.outputs``) is
    stamped here too, with the workspace's agent-files bucket and the agent's project
    (``agent`` when re-publishing, else the request's)."""
    if not spec.filesystem.mounts and spec.filesystem.outputs is None:
        return spec
    from app.services import storage_mounts

    project = getattr(request.state, "project", None)
    pid = project.id if project is not None else None
    raw = spec.model_dump(mode="json")
    if previous_spec is not None:
        raw = carry_runtime_config(raw, previous_spec)
    stored = raw
    if spec.filesystem.mounts:
        stored = storage_mounts.normalize_spec_storage(db, ws.id, pid, stored, creating=creating)
        storage_mounts.assert_preflight(db, ws.context, stored, pid)
    if spec.filesystem.outputs is not None:
        stored = storage_mounts.normalize_outputs(
            stored, ws.context.resources, agent.project_id if agent is not None else pid,
            creating=creating)
    return AgentSpec.model_validate(stored)


@router.post("/agents", status_code=202)
def create_agent(
    spec: AgentSpec,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    return start_create(
        db, ws, spec, request=request, creator=Creator.of_request(request), viewer=viewer,
        reader=reader,
    )


def _refuse_studio_create(spec: AgentSpec) -> None:
    """422 ``agent.studio_retired`` for a new canvas agent, before any lookup or row."""
    if spec.method != studio_agents.METHOD:
        return
    raise AppError(
        "agent.studio_retired",
        "the Strands Studio canvas is retired and creates no new agents — use "
        "'zip_runtime' (a generated Strands agent), 'byoc' (your own Strands code, e.g. "
        "a Graph or Swarm) or 'harness' (managed, no code) instead",
        {"method": spec.method, "use": list(STUDIO_ALTERNATIVES)},
        status_code=422,
    )


def start_create(
    db: Session, ws: WorkspaceScope, spec: AgentSpec, *, request: Request,
    creator: Creator | None, viewer: Viewer = Viewer.ALL, reader: Reader = Reader.NOBODY,
) -> dict[str, Any]:
    """The create guards + a deploy job for a new agent stamped with ``creator`` —
    shared by ``POST /api/agents`` and the coding agent's deploy handoff
    (``app/coding/deploy.py``), so an agent deployed from the coding console is an
    ordinary governed Agent by construction: filed under a business project, inside
    its quota and monthly budget. ``request`` carries that project (body project_id
    or X-Project) and the caller's identity. ``viewer`` decides which KB / memory
    pins the caller may use and whether a name holder's id is disclosed."""
    _refuse_studio_create(spec)
    spec_values.refuse_hidden(spec.model_dump())
    # the business project the agent is filed under (body project_id or X-Project),
    # validated before anything else — it becomes the request's project from here on
    project_id = agent_project.resolve_agent_project(
        request, db, ws.id, spec.project_id, "agents.deploy",
    )
    # the project's agent quota (projects §11.3), before any AWS read
    project_quotas.assert_capacity(db, current_project(), "max_agents")
    # a deploy spends: the filed-under project's monthly budget (core/billing_policy)
    project_quotas.assert_budget(db, project_id)
    spec = _with_hidden_credentials(ws, viewer, spec, None)
    spec = _stored_network(db, ws, request, spec)
    # inline S3 Files / EFS mounts are an administrator's (storage-mounts D-2)
    mount_policy.assert_inline_mounts_allowed(
        spec, None, is_admin=require_identity(request).is_admin,
    )
    spec = _stored_storage(db, ws, request, spec, creating=True)
    if spec.method not in SUPPORTED_METHODS:
        raise AppError(
            "agent.method_not_available",
            f"method '{spec.method}' ships in a later phase",
            {"supported": sorted(SUPPORTED_METHODS)},
            status_code=400,
        )
    # the Claude Agent SDK method drives Claude only (claude_only_features_enabled)
    claude_features.require_method(spec.method)
    if is_reserved_name(spec.name):
        # Reserved for a system-managed preset: an ordinary agent can never hold it,
        # so a later install cannot be confused with (or adopt) a member's agent.
        raise AppError(
            "agent.name_reserved",
            f"'{spec.name}' is reserved for a system-managed preset",
            {"name": spec.name},
            status_code=409,
        )
    # Names are unique per workspace, not per ledger: two environments own their
    # own AgentCore resource namespaces.
    existing = agent_names.live_holder(db, ws.id, spec.name)
    if existing:
        raise agent_names.name_exists_error(spec.name, _holder_id(db, viewer, existing))
    # every KB / memory the spec pins must be visible to the caller (isolation)
    agent_access.check_pins(db, viewer, ws.context, spec.model_dump())
    # ledger-only, so a refused allow-list answers before any AWS call
    spec = _resolve_delegation(db, spec, ws, None, viewer)
    _refuse_new_context_layer(spec, None)
    checked = skill_paths.check(db, ws.context, spec, project_id=project_id, creating=True)
    spec = spec.model_copy(update={"skills": checked.skills})
    # a brought image is one the project may use; the deploy job checks it again
    agent_images.check_spec(db, ws.context, spec, project_id=project_id)
    _validate_tool_auth(db, spec, ws)
    # an Agent Context exists ACTIVE here and the agent gets its own role (Q14, Q16)
    from app.services import context_gateway
    spec = context_gateway.bind(
        db, ws.context, spec, per_agent_roles=get_settings().per_agent_execution_roles)
    spec = _resolve_agent_tools(db, spec, ws, None)
    spec = _gate_custom_tools(db, spec, ws, current_project())
    spec = _server_owned_mcp(spec, None)
    # a pinned memory must be one this workspace manages and ACTIVE (issue #55);
    # the deploy job re-checks before any stage, this answers before any row
    memory_ownership.require_spec_memory(db, ws.context, spec.model_dump())
    # PUBLIC allowed here / the network profile passes its preflight for this agent
    # (design §12.4-§12.6) — refused before any row, so no job starts
    network_gate(db, ws.context, spec.model_dump())
    # X86_64 only where AWS offers it (the image itself is checked by the deploy job)
    cpu_architecture_gate(ws.context, spec)
    # V1 is being retired: a new agent runs on V2 (the create default) or is refused
    platform_version_gate(spec)
    agent = Agent(
        workspace_id=ws.id,
        name=spec.name,
        method=spec.method,
        status="deploying",
        spec=spec.model_dump(),
        project_id=project_id,
    )
    # the creating account (ownership, display and TTFA); server-derived, never from
    # the spec — `owner` stays the provenance label
    creators.stamp(agent, creator)
    db.add(agent)
    skill_paths.remember(db, ws.id, project_id, checked.prefixes)
    db.flush()
    # counted again with this row in: a concurrent creator of the last slot loses here
    project_quotas.recheck_after_insert(db, agent.project_id, "max_agents")
    # Atomic reservation shared with the assistant approval path: a concurrent
    # creator of the same name loses here with the same 409, before any job.
    agent_names.claim_agent_name(db, ws.id, spec.name, agent.id, viewer=viewer)
    deployment, job = create_deployment(db, agent)
    start_deploy_async(job.id)
    return {"agent": _agent_out(agent, reader=reader), "job_id": job.id,
            "deployment_id": deployment.id}


@router.get("/agents")
def list_agents(
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    agents = (
        db.query(Agent)
        .filter(
            Agent.workspace_id == ws.id,
            Agent.status != "deleted",
            agent_access.agent_clause(viewer),
        )
        .order_by(Agent.created_at.desc())
        .all()
    )
    out = []
    for a in agents:
        row = _agent_out(a, _latest_deployment(db, a.id), reader)
        # each (re)publish is one Deployment row — the count is the revision no.
        row["revision"] = (
            db.query(Deployment).filter(Deployment.agent_id == a.id).count()
        )
        out.append(row)
    return {"agents": out}


@router.get("/agent-templates")
def list_agent_templates() -> dict[str, Any]:
    """The scenario-template catalogue the wizard's gallery shows (T10).

    Static data: no ledger, no AWS, and nothing workspace-specific — the wizard
    applies a template client-side and still posts an ordinary ``AgentSpecInput``.
    """
    return {"templates": agent_templates.catalogue()}


@router.get("/refund-workshop")
def refund_workshop_template(
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The workshop recipe only. Live resource references stay on the server."""
    from app.services.refund_workshop import classroom

    return classroom(ws.context, current_project())


@router.get("/agents/eligible-projects")
def list_eligible_projects(
    request: Request,
    permission: str = "agents.deploy",
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The projects the caller may file a new agent under (the create flow's project
    picker): active business projects with a department — plus the workspace
    ``default`` project while ``agent_allow_default_project`` is on — holding
    ``permission`` (one of the creation keys) for the caller; server-filtered, so a
    project the caller cannot create in is never listed. ``default_project_allowed``
    tells the picker which empty-list copy applies."""
    if permission not in agent_project.CREATE_PERMISSIONS:
        raise AppError(
            "agent.project_permission_invalid",
            f"permission must be one of {list(agent_project.CREATE_PERMISSIONS)}",
            status_code=422,
        )
    identity = require_identity(request)
    from app.services import agent_project_settings

    return {
        "projects": agent_project.eligible_projects(db, identity, ws.id, permission),
        "default_project_allowed": agent_project_settings.allowed(),
    }


@router.get("/agents/discovery")
def discover_runtimes(
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    control = control_client(ws.context)
    runtimes = scan_runtimes(control, db, workspace_id=ws.id)
    harnesses, harness_scan_error = scan_harnesses(control, db, workspace_id=ws.id)
    _mask_foreign_managed([*runtimes, *harnesses], db, ws, viewer)
    if not _can_import(request):
        # design §5.5: a runtime no agent manages is offered to importers only; the
        # rows this project manages still render for every member
        runtimes = [c for c in runtimes if _managed(c)]
        harnesses = [c for c in harnesses if _managed(c)]
    return {
        "region": ws.context.region,
        "runtimes": runtimes,
        "harnesses": harnesses,
        "harness_scan_error": harness_scan_error,
    }


@router.post("/agents/discovery/import")
def import_discovered_runtimes(
    req: RuntimeImportRequest,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Import selected Runtimes and/or Harnesses; result rows are keyed by kind.
    New rows are filed under the request's business project (``project_id`` /
    ``X-Project``, services/agent_project)."""
    project_id = agent_project.resolve_agent_project(
        request, db, ws.id, req.project_id, "agents.import",
    )
    control = control_client(ws.context)
    result = import_runtimes(
        control, db, req.runtime_ids, workspace_id=ws.id, project_id=project_id,
    )
    for bucket, rows in import_harnesses(
        control, db, req.harness_ids, workspace_id=ws.id, project_id=project_id,
    ).items():
        result[bucket].extend(rows)
    # the project's max_agents quota (projects §11.3), counted after the flush: a
    # re-import only updates its row, so a full project may still refresh what it
    # has; new rows past the limit roll the whole import back (409)
    if result.get("imported"):
        project_quotas.recheck_after_insert(db, current_project(), "max_agents")
    db.commit()
    _mask_foreign_managed(
        [row for rows in result.values() for row in (rows if isinstance(rows, list) else [])
         if isinstance(row, dict)],
        db, ws, viewer,
    )
    return result


def _managed(candidate: dict[str, Any]) -> bool:
    """A scan candidate some agent manages (``managed`` = masked, owner withheld)."""
    return bool(candidate.get("managed_agent_id") or candidate.get("managed"))


def _can_import(request: Request) -> bool:
    """The caller holds ``agents.import`` (in the request's project, when there is one)."""
    try:
        require_permission(request, "agents.import")
    except AppError:
        return False
    return True


def _mask_foreign_managed(rows: list[dict[str, Any]], db: Session, ws: WorkspaceScope,
                          viewer: Viewer) -> None:
    """Mask every managing agent the caller may not see: hidden by isolation, or of
    another project (an allow-set — a hidden-set built under the project filter never
    holds another project's ids)."""
    hidden = agent_access.hidden_agent_ids(db, viewer, ws.id)
    project = agent_access.ProjectAgents(db, ws.id)
    if not hidden and not project:
        return
    for row in rows:
        _mask_managed(row, lambda agent_id: agent_id in hidden or not project.allows(agent_id))


def _mask_managed(row: dict[str, Any], hides: Any) -> None:
    """A runtime managed by an agent the caller cannot see (``hides(agent_id)``) stays
    marked managed (``managed: true``; it is not importable either way) but names
    no owner — scan candidates (``managed_agent_*``) and import results
    (``already_managed`` → ``agent_id`` / ``agent_name``) alike."""
    for id_key, name_key in (("managed_agent_id", "managed_agent_name"),
                             ("agent_id", "agent_name")):
        if row.get(id_key) and hides(row[id_key]):
            row[id_key] = None
            row[name_key] = None
            row["managed"] = True
            if "managed_agent_method" in row:
                row["managed_agent_method"] = None
            if "importable" in row:  # a scan candidate: still not importable
                row["importable"] = False
                row["reason_code"] = "already-managed"
                row["reason"] = "This resource is already managed by a Launchpad agent."


@router.post("/agents/uploads", status_code=201)
async def upload_byoc_artifact(
    request: Request,
    python_version: str = "PYTHON_3_13",
    cpu_architecture: Literal["ARM64", "X86_64"] = "ARM64",
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Stage a BYOC source zip (multipart, single part ``file``, .zip only).

    Streams to a temp file (250 MiB cap enforced mid-stream — the Content-Length
    guard in ``byoc_uploads.upload_body_limit_middleware`` already refused
    known-oversize bodies before the parser ran), validates the archive without
    executing anything in it, stores zip + manifest to the artifacts bucket under
    ``byoc/{workspace_id}/{upload_id}/`` and returns the detection summary —
    including a dry resolve of the zip's requirements.txt against the deploy
    target for ``python_version`` and ``cpu_architecture``, so the wizard can flag an
    unresolvable file before deploy. Staging runs in the threadpool: the resolve may take tens of
    seconds and must not stall the event loop.
    """
    identity = require_identity(request)
    if python_version not in BYOC_PYTHON_VERSIONS:
        raise AppError(
            "byoc.invalid_python_version",
            f"python_version must be one of {sorted(BYOC_PYTHON_VERSIONS)}",
            status_code=422,
        )
    form = await request.form()
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        raise AppError("byoc.invalid_upload", "expected a .zip part named 'file'",
                       status_code=400)
    filename = Path(upload.filename or "").name
    if not filename.lower().endswith(".zip"):
        raise AppError("byoc.invalid_upload", "expected a .zip file", status_code=400)

    digest = hashlib.sha256()
    size = 0
    with tempfile.TemporaryDirectory(prefix="byoc-upload-") as tmp:
        tmp_zip = Path(tmp) / "source.zip"
        with tmp_zip.open("wb") as target:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > byoc_uploads.MAX_ZIP_BYTES:
                    raise AppError(
                        "byoc.upload_too_large",
                        "BYOC upload exceeds the 250 MiB zip limit",
                        status_code=413,
                    )
                digest.update(chunk)
                target.write(chunk)
        if size == 0:
            raise AppError("byoc.invalid_upload", "the uploaded file is empty",
                           status_code=400)
        manifest = await run_in_threadpool(
            byoc_uploads.stage_upload,
            ws.context,
            filename=filename,
            tmp_zip=tmp_zip,
            sha256=digest.hexdigest(),
            size_bytes=size,
            uploaded_by=identity.username,
            uploaded_at=datetime.now(UTC).isoformat(timespec="seconds"),
            python_version=python_version,
            cpu_architecture=cpu_architecture,
        )
    logger.info(
        "byoc upload %s staged by %s (%s, %d bytes, sha256 %s)",
        manifest["upload_id"], identity.username, filename, size, manifest["sha256"][:12],
    )
    return manifest


@router.get("/agents/byoc/image-platforms")
def byoc_image_platforms(
    image_uri: Annotated[str, Query(min_length=1, max_length=1024)],
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """What a brought ECR image runs on, so the wizard can preselect (and warn about)
    the agent's CPU architecture: ``{readable, platforms, cpu_architectures, error}``.
    An image this workspace cannot read, one the project may not use, or a URI that is
    not a private ECR image in the workspace's account and Region is ``readable: false``
    with the reason, never an error (saving the agent is what refuses it)."""
    try:
        image = agent_images.check(db, ws.context, image_uri)
    except AppError as exc:
        return {"readable": False, "platforms": [], "cpu_architectures": [],
                "error": exc.message}
    return byoc_method.image_architecture_report(ws.context, image)


@router.get("/agents/uploads/{upload_id}")
def get_byoc_upload(
    upload_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The stored detection summary + provenance for one staged BYOC upload."""
    manifest = byoc_uploads.get_manifest(ws.context, upload_id)
    # an upload staged in another project reads as missing (manifests from before
    # projects carry no project and stay readable)
    staged_in = manifest.get("project_id") if isinstance(manifest, dict) else None
    if staged_in and current_project() and staged_in != current_project():
        raise NotFoundError("byoc.upload_not_found", "upload not found")
    return manifest


@router.get("/agents/{agent_id}")
def get_agent(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    # a harness deploy that failed only because its wait ran out is settled from AWS
    # on every load / refresh (a no-op for any other agent)
    reconcile_publish_timeout(db, agent)
    deployments = (
        db.query(Deployment)
        .filter(Deployment.agent_id == agent_id)
        .order_by(Deployment.started_at.desc())
        .all()
    )
    out = _agent_out(agent, reader=reader)
    shown = reader.of(agent)
    out["deployments"] = [_deployment_out(d, shown) for d in deployments]
    if agent.method == studio_agents.METHOD:
        view = studio_agents.publish_view(agent.spec or {})
        # quotes what the code reads from a variable
        out["studio"] = {**view, "unresolved": [shown.code(why) for why in view["unresolved"]]}
    return out


@router.get("/agents/{agent_id}/suggested-questions")
def get_suggested_questions(
    agent_id: str,
    lang: str = "en",
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """3-5 starter questions for the try-chat panel; cached, never 500s on model failure."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    return suggested_questions(
        ws.context, agent.id, agent.spec or {}, "zh-CN" if lang.startswith("zh") else "en"
    )


@router.get("/agents/{agent_id}/conversions")
def list_agent_conversions(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """The runtime twins converted from this agent, newest first.

    A conversion stamps ``spec.source_harness.agent_id`` on the new ``-rt`` agent
    and never touches the source, so the ledger already holds the relation; this
    read projects it (with each twin's latest deployment) for the assistant's
    NEXT STEPS, which switches to the twin once it is active and needs to find it
    again after a reload — or when the operator converted from the Agents page.
    Pure ledger read; nothing on AWS is called.
    """
    source = _agent_in(db, ws, agent_id, viewer)
    if source is None or source.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    twins = [
        a
        for a in db.query(Agent)
        .filter(
            Agent.workspace_id == ws.id,
            Agent.status != "deleted",
            agent_access.agent_clause(viewer),
        )
        .all()
        if ((a.spec or {}).get("source_harness") or {}).get("agent_id") == agent_id
    ]
    twins.sort(key=lambda a: a.created_at or datetime.min.replace(tzinfo=UTC), reverse=True)
    return {
        "source": {
            "id": source.id,
            "name": source.name,
            "method": source.method,
            "status": source.status,
        },
        "conversions": [_agent_out(a, _latest_deployment(db, a.id), reader) for a in twins],
    }


@router.get("/agents/{agent_id}/versions")
def get_agent_versions(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Read-only AWS versions + endpoints of the agent's Runtime or Harness.

    Follows every list page; the projection is allow-listed (no environment,
    artifact, role or authorizer values). 409 ``agent.no_resource`` when the row
    has no AWS resource to ask about.
    """
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    found = list_agent_versions(control_client(ws.context), agent)
    shown = reader.of(agent)
    return {**found, "endpoints": [
        {**e, "failure_reason": shown.failure(e["failure_reason"])} for e in found["endpoints"]]}


@router.get("/agents/{agent_id}/prompt-drift")
def get_agent_prompt_drift(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Read-only: the ledger's system prompt beside the one the Harness's latest AWS
    version carries (an AWS console edit), see ``services/prompt_drift``."""
    from app.services import prompt_drift

    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    return prompt_drift.read(control_client(ws.context), agent)


class PromptAdoptBody(BaseModel):
    model_config = {"extra": "forbid"}

    # the AWS version the operator reviewed; a newer one is refused (stale)
    aws_version: str = Field(min_length=1, max_length=16)


@router.post("/agents/{agent_id}/prompt-drift/adopt", status_code=202)
def adopt_agent_prompt(
    agent_id: str,
    body: PromptAdoptBody,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Adopt the prompt changed in the AWS console: write it into the ledger spec and
    re-publish (the redeploy path, its guards and gate), so the page, the snapshots
    and the next deploy all carry it."""
    from app.services import prompt_drift

    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    spec, current = prompt_drift.adopt_spec(control_client(ws.context), agent,
                                            body.aws_version)
    result = republish_agent(
        db, agent, spec, ws, actor=require_identity(request).username,
        note=f"prompt adopted from AWS version {current['aws_version']}", viewer=viewer,
        reader=reader,
    )
    return {**result, "adopted_from_version": current["aws_version"]}


@router.get("/agents/{agent_id}/mcp")
def get_agent_mcp(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """An MCP server's Gateway wiring read back live: target status and the tools
    agents see through the Gateway (``<target>___<tool>``)."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    if (agent.spec or {}).get("protocol") != "mcp":
        raise AppError(
            "agent.not_mcp_server", "this agent is not an MCP server", status_code=409
        )
    found, shown = mcp_servers.server_status(ws.context, agent), reader.of(agent)
    # its tools stay as the server words them, as for who approves them (routers/mcp_reviews)
    return {key: item if key == "tools" else shown.document(item, key=key)
            for key, item in found.items()}


@router.get("/agents/{agent_id}/source")
def get_agent_source(
    agent_id: str,
    path: str | None = None,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Read-only CODE view: the code AWS runs (or a Harness's configuration).

    ``path`` reads one listed file the response budget left out. 409
    ``agent.source_unavailable`` when the platform holds no code for the agent
    (see ``services/agent_source``)."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    latest = _latest_deployment(db, agent.id)
    return agent_source.agent_source(
        control_client(ws.context),
        ws.context.client("s3"),
        ws.context,
        agent,
        path=path,
        deployment_status=latest.status if latest else None,
        shown=reader.of(agent),
    )


@router.get("/agents/{agent_id}/identity")
def get_agent_identity(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Read-only identity view: workload identity, inbound mode, and every
    downstream with its acting mode and Connection (see docs/identity.md §5)."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    return agent_identity.agent_identity(
        control_client(ws.context), agent, ws.context.resources or {}
    )


@router.get("/agents/{agent_id}/network")
def get_agent_network(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """The agent's network (design §12.11): PUBLIC or VPC, the resolved profile with its
    last preflight, and the ENIs in the profile's subnets (per profile — see
    `services/agent_network`). Another project's agent answers 404."""
    from app.services import agent_network

    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    return agent_network.agent_network(db, ws.context, agent)


@router.get("/agents/{agent_id}/runtime-logs")
def get_agent_runtime_logs(
    agent_id: str,
    request: Request,
    range: Annotated[str, Query(pattern="^(1h|6h|24h|7d)$")] = "1h",
    session_id: Annotated[
        str | None, Query(pattern=r"^[A-Za-z0-9_\-#:.@]{8,256}$")
    ] = None,
    keyword: Annotated[str | None, Query(max_length=128)] = None,
    next_token: Annotated[str | None, Query(max_length=8192)] = None,
    limit: Annotated[int, Query(ge=1, le=runtime_logs.MAX_LIMIT)] = 100,
    include_otel: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Read-only stdout/stderr of the agent's Runtime (FilterLogEvents on the log
    group derived from the row, oldest first). Another principal's private
    session answers 404 like a missing one, and its events never appear in an
    unfiltered page."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    identity = require_identity(request)
    private = PrivateSessions(db, ws.id, principal_of(identity), admin=identity.is_admin)
    if session_id:
        private.require_visible(session_id)
    return runtime_logs.agent_runtime_logs(
        agent, ws.context, range=range, session_id=session_id, keyword=keyword,
        include_otel=include_otel, next_token=next_token, limit=limit,
        visible=private.visible,
        hide_unattributed=runtime_logs.may_host_private_sessions(db, agent),
        shown=reader.of(agent),
    )


@router.post("/agents/{agent_id}/redeploy", status_code=202)
def redeploy_agent(
    agent_id: str,
    spec: AgentSpec,
    request: Request,
    keep_external_entry: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Re-publish an agent in place with an edited spec.

    Runs the pipeline in "update" mode: the deploy stage calls UpdateHarness /
    UpdateAgentRuntime instead of Create, so AgentCore publishes a NEW VERSION
    on the SAME resource — the agentRuntimeId/harnessId and ARN are unchanged
    and the DEFAULT endpoint auto-rolls to the new version (near-zero downtime,
    versioned + rollback-able). package/provision still rebuild the artifact so
    edited code/requirements ship. If the agent has no live resource yet (e.g. a
    failed first deploy), the deploy stage falls back to Create.

    Name and method are immutable — changing either would be a different agent.
    """
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    # before any step that re-validates the spec: only the raw request body can say
    # whether `env` was stated
    spec = _keep_converted_env(spec, agent.spec or {})
    system_agents.refuse_system_mutation(agent, "redeploy")
    if agent.method != studio_agents.METHOD:  # its provider keys have their own answer
        spec_values.refuse_hidden(spec.model_dump(), agent.spec or {})
    spec = _with_hidden_credentials(ws, viewer, spec, agent.spec)
    return _redeploy_spec(
        db, ws, request, viewer, agent, spec, reader, keep_external_entry)


ProviderKey = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4096)]


class StudioProviderKeys(BaseModel):
    """The keys the canvas took on its nodes, by the environment variable the generated
    code reads. A key left out stays as stored."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    OPENAI_API_KEY: ProviderKey | None = None
    BEDROCK_API_KEY: ProviderKey | None = None


class StudioRedeploy(BaseModel):
    """What may change without the canvas; everything left out stays as stored."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # `{"profile_id": …}`, or null for the public network
    network: NetworkProfileRef | None = None
    provider_keys: StudioProviderKeys = Field(default_factory=StudioProviderKeys)
    # Bedrock model ids the stored code calls but does not show (`studio.unresolved`);
    # replaces the ones named before, and null forgets them
    allowed_models: list[str] | None = Field(default=None, max_length=20)


@router.post("/agents/{agent_id}/studio-redeploy", status_code=202)
def redeploy_studio_agent(
    agent_id: str,
    body: StudioRedeploy,
    request: Request,
    keep_external_entry: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Re-publish a Studio agent's stored code, unchanged.

    The canvas that wrote the code is retired, so nobody has a copy to send: the server
    takes the stored spec and applies only what this body names. An ordinary redeploy
    otherwise, with the same guards."""
    agent = _redeployable(db, ws, agent_id, viewer)
    if agent.method != studio_agents.METHOD:
        raise AppError(
            "agent.not_studio",
            "only an agent built on the Strands Studio canvas is re-published this way",
            {"method": agent.method},
            status_code=422,
        )
    stored = agent.spec or {}
    changes: dict[str, Any] = {}
    if keys := body.provider_keys.model_dump(exclude_none=True):
        changes["env"] = {**(stored.get("env") or {}), **keys}
    if "network" in body.model_fields_set:
        changes["network"] = body.network.model_dump() if body.network else None
    if "allowed_models" in body.model_fields_set:
        try:
            changes["allowed_models"] = exact_model_ids(body.allowed_models or []) or None
        except ValueError as exc:
            raise AppError(
                "agent.studio_model_invalid", url_credentials.mask_text(str(exc)), status_code=422
            ) from exc
    try:
        spec = AgentSpec.model_validate({**stored, **changes})
    except ValidationError as exc:
        raise AppError(
            "agent.stored_spec_invalid",
            "the stored settings of this agent do not pass today's checks: "
            + "; ".join(dict.fromkeys(
                url_credentials.mask_text(error["msg"]) for error in exc.errors())),
            # a message may quote a dependency's address
            {"errors": url_credentials.mask_value(exc.errors(
                include_url=False, include_context=False, include_input=False
            ))},
            status_code=422,
        ) from exc
    return _redeploy_spec(
        db, ws, request, viewer, agent, spec, reader, keep_external_entry)


def _redeploy_spec(
    db: Session, ws: WorkspaceScope, request: Request, viewer: Viewer, agent: Agent,
    spec: AgentSpec, reader: Reader, keep_external_entry: bool,
) -> dict[str, Any]:
    """The checks a request's spec passes on its way to `republish_agent`."""
    spec = _stored_network(db, ws, request, spec)
    # inline S3 Files / EFS mounts are an administrator's (storage-mounts D-2)
    mount_policy.assert_inline_mounts_allowed(
        spec, agent.spec, is_admin=require_identity(request).is_admin,
    )
    spec = _stored_storage(db, ws, request, spec, previous_spec=agent.spec or {},
                           agent=agent)
    return republish_agent(
        db, agent, spec, ws, actor=require_identity(request).username, viewer=viewer,
        reader=reader,
        keep_external=external_entry.confirmation(require_identity(request), keep_external_entry),
    )


def _with_hidden_credentials(
    ws: WorkspaceScope, viewer: Viewer, spec: AgentSpec, stored: dict[str, Any] | None
) -> AgentSpec:
    """``spec`` with the user names and passwords the console does not show: those of the
    agent's stored spec, and of an MCP server picked from the registry."""
    from app.routers.registry import registered_address

    return url_credentials.restore_spec(
        spec, stored, lambda tool: registered_address(ws, viewer, tool))


def _keep_converted_env(spec: AgentSpec, stored: dict[str, Any]) -> AgentSpec:
    """A re-publish that does not state ``env`` keeps a converted agent's stored env.

    A conversion wires the exported code's ``GATEWAY_*_URL`` / ``MEMORY_*_ID`` into
    ``spec.env`` and nothing in the console edits them, yet the redeploy replaces the
    stored spec wholesale — a client that rebuilds the spec from a form (the V2 edit
    page did, 2026-12-20) wrote ``env = {}`` and the twin lost its Gateway tools and
    memory id. Only an *omitted* field is carried: an explicit ``env`` (even ``{}``) is
    the caller's decision and wins.
    """
    if "env" in spec.model_fields_set or not stored.get("code_bundle") or not stored.get("env"):
        return spec
    return spec.model_copy(update={"env": dict(stored["env"])})


def republish_agent(
    db: Session,
    agent: Agent,
    spec: AgentSpec,
    ws: WorkspaceScope,
    *,
    actor: str | None = None,
    note: str | None = None,
    viewer: Viewer = Viewer.ALL,
    allow_extraction: bool = False,
    reader: Reader = Reader.NOBODY,
    keep_external: external_entry.Confirmation | None = None,
) -> dict[str, Any]:
    """The one in-place re-publish: every guard, then an "update"-mode deploy job.

    Shared by the redeploy route, accepting an AI recommendation (a new Harness version)
    and snapshot rollback (T18) — so a rollback is, by construction, an ordinary redeploy
    that happens to carry an older spec. `actor` / `note` are recorded on the spec
    snapshot the publish writes. ``viewer`` only decides which *newly added* KB /
    memory pins the caller may use; the caller has already checked the agent itself
    is visible. ``allow_extraction`` (a rollback) keeps a pinned memory that extracts
    long-term records although the spec has them off. ``reader``: what the answer shows of
    the agent. ``keep_external``: an administrator's word that the agent stays allowed for
    outside callers (`services/external_entry`)."""
    _refuse_redeploy(agent)
    if spec.name != agent.name or spec.method != agent.method:
        raise AppError(
            "agent.redeploy_immutable",
            "name and method cannot change on re-publish — clone to a new agent instead",
            {"name": agent.name, "method": agent.method},
            status_code=400,
        )
    was_mcp = (agent.spec or {}).get("protocol") == "mcp"
    if was_mcp != (spec.protocol == "mcp"):
        raise AppError(
            "agent.redeploy_immutable",
            "an MCP server and an agent are different things — the protocol cannot "
            "switch to or from 'mcp' on re-publish",
            {"protocol": (agent.spec or {}).get("protocol") or "http"},
            status_code=400,
        )
    spec = _server_owned_mcp(spec, agent.spec or {})
    # A converted agent's exported code bakes its system prompt and model: an edit of
    # either would be silently ignored, and a model change would re-scope the execution
    # role away from the model the code actually calls.
    stored = agent.spec or {}
    if stored.get("code_bundle") and spec.code_bundle:
        changed = [
            field for field in ("model_id", "system_prompt")
            if getattr(spec, field) != stored.get(field)
        ]
        if changed:
            raise AppError(
                "agent.converted_locked",
                "a converted agent's system prompt and model are baked into its exported "
                "code and cannot change on re-publish",
                {"fields": changed},
                status_code=400,
            )

    return _start_redeploy(db, ws, agent, spec, actor=actor, note=note, viewer=viewer,
                           allow_extraction=allow_extraction, reader=reader,
                           keep_external=keep_external)


def _server_owned_mcp(spec: AgentSpec, stored: dict[str, Any] | None) -> AgentSpec:
    """An MCP server's client / provider / target ids are stamped by the deploy
    pipeline only: whatever the request carries is replaced by the stored values
    (or cleared on create), so no caller can point the pipeline at a Gateway
    target — or Cognito client — that is not this server's own."""
    if spec.mcp is None:
        return spec
    prior = (stored or {}).get("mcp") or {}
    owned = {key: prior.get(key) for key in ("client_id", "provider_arn", "target_id")}
    return spec.model_copy(update={"mcp": spec.mcp.model_copy(update=owned)})


def _redeployable(
    db: Session, ws: WorkspaceScope, agent_id: str, viewer: Viewer = Viewer.ALL
) -> Agent:
    """The agent row a re-publish may update in place, or the refusal."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    _refuse_redeploy(agent)
    return agent


def _refuse_redeploy(agent: Agent) -> None:
    """Refuse a re-publish of a system preset, a discovered runtime or a busy agent."""
    system_agents.refuse_system_mutation(agent, "redeploy")
    assistant_purge.refuse_while_clearing(agent.id, "redeploy")
    if agent.method == DISCOVERED_METHOD:
        raise AppError(
            "agent.redeploy_external",
            "discovered runtimes are externally owned and cannot be re-published",
            status_code=400,
        )
    if agent.status == "deploying":
        raise AppError(
            "agent.deploy_in_progress",
            "a deployment is already in progress for this agent",
            status_code=409,
        )


def _start_redeploy(
    db: Session,
    ws: WorkspaceScope,
    agent: Agent,
    spec: AgentSpec,
    *,
    actor: str | None = None,
    note: str | None = None,
    viewer: Viewer = Viewer.ALL,
    allow_extraction: bool = False,
    reader: Reader = Reader.NOBODY,
    keep_external: external_entry.Confirmation | None = None,
) -> dict[str, Any]:
    standing = external_entry.standing(db, agent, keep_external)
    if (
        "long_term" not in spec.memory.model_fields_set and spec.memory.short_term
        and "long_term" not in ((agent.spec or {}).get("memory") or {})
    ):
        # neither names the flag: the stored agent predates it, which means "on"
        # (`memory_ownership.with_stored_long_term`)
        spec = spec.model_copy(
            update={"memory": spec.memory.model_copy(update={"long_term": True})})
    # every re-publish of a Studio agent — redeploy, inbound auth, rollback — ships its
    # stored code: it must exist, and its models must be known before the role is written
    studio_agents.require_publishable(spec)
    spec = studio_agents.drop_replaced_node_keys(spec, agent.spec or {})
    studio_agents.refuse_masked_keys(spec)
    spec_values.refuse_hidden(spec.model_dump(), agent.spec or {})
    spec = AgentSpec.model_validate(carry_runtime_config(spec.model_dump(), agent.spec or {}))
    # the CPU architecture is fixed at create (AWS cannot change it; never recreated)
    cpu_architecture_gate(context_for_workspace(agent.workspace_id), spec,
                          previous_spec=agent.spec or {})
    # an agent already on V1 keeps it; none moves onto it
    platform_version_gate(spec, previous_spec=agent.spec or {})
    # only pins ADDED relative to the stored spec must be visible: an agent pinned
    # while the workspace was shared keeps re-publishing after a switch to isolated
    agent_access.check_pins(
        db, viewer, context_for_workspace(agent.workspace_id), spec.model_dump(),
        previous_spec=agent.spec or {},
    )
    # ledger-only, so a refused allow-list answers before any AWS call
    spec = _resolve_delegation(
        db, spec, ws, agent.id, viewer, previous_spec=agent.spec or {}
    )
    _refuse_new_context_layer(spec, agent.spec or {})
    checked = skill_paths.check(db, context_for_workspace(agent.workspace_id), spec,
                                project_id=agent.project_id)
    spec = spec.model_copy(update={"skills": checked.skills})
    agent_images.check_spec(db, context_for_workspace(agent.workspace_id), spec,
                            project_id=agent.project_id)
    _validate_tool_auth(db, spec, ws)
    from app.services import context_gateway
    spec = context_gateway.bind(
        db, context_for_workspace(agent.workspace_id), spec, previous=agent.spec,
        per_agent_roles=get_settings().per_agent_execution_roles)
    spec = _resolve_agent_tools(db, spec, ws, agent.id)
    spec = _gate_custom_tools(db, spec, ws, agent.project_id)
    # a pinned memory must be one this workspace manages and ACTIVE (issue #55) —
    # refused before the stored spec changes, so a refusal leaves the agent as is
    memory_ownership.require_spec_memory(
        db, context_for_workspace(agent.workspace_id), spec.model_dump(),
        allow_extraction=allow_extraction,
    )
    # the network gate (design §12.6): a changed network is an ordinary re-publish —
    # the deploy stage sends the new networkConfiguration on the update
    network_extras = network_gate(
        db, context_for_workspace(agent.workspace_id), spec.model_dump(),
        previous_spec=agent.spec or {},
    )
    agent.spec = spec.model_dump()
    agent.status = "deploying"
    agent.error = None
    agent.updated_at = datetime.now(UTC)
    skill_paths.remember(db, agent.workspace_id, agent.project_id, checked.prefixes)
    db.flush()
    deployment, job = create_deployment(
        db, agent, mode="update", actor=actor, note=note,
        payload_extra=network_extras or None, keep_memory=allow_extraction, commit=False,
    )
    external_entry.keep(db, agent, standing, keep_external, spec=agent.spec,
                        deployment_id=deployment.id)
    db.commit()
    start_deploy_async(job.id)
    return {"agent": _agent_out(agent, reader=reader), "job_id": job.id,
            "deployment_id": deployment.id}


@router.get("/agents/{agent_id}/snapshots")
def list_agent_snapshots(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Ledger spec snapshots, newest first (no specs — fetch one for its body)."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    return {
        "snapshots": [
            snapshots.snapshot_out(snap)
            for snap in snapshots.list_snapshots(db, agent.id)
        ]
    }


@router.get("/agents/{agent_id}/snapshots/diff")
def diff_agent_snapshots(
    agent_id: str,
    from_seq: int,
    to_seq: int,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Field-level, human-readable difference between two snapshots' specs."""
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    before = snapshots.get_snapshot(db, agent.id, from_seq)
    after = snapshots.get_snapshot(db, agent.id, to_seq)
    shown = reader.of(agent)
    return {
        "from": snapshots.snapshot_out(before),
        "to": snapshots.snapshot_out(after),
        "changes": shown.changes(studio_agents.hide_changes(
            snapshots.shown_changes(before.spec or {}, after.spec or {}), agent.spec or {})),
        "details_hidden": shown.details_hidden,
    }


@router.get("/agents/{agent_id}/snapshots/{seq}")
def get_agent_snapshot(
    agent_id: str,
    seq: int,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    snap = snapshots.get_snapshot(db, agent.id, seq)
    return snapshots.snapshot_out(snap, shown=replace(reader.of(agent), spec=snap.spec))


@router.post("/agents/{agent_id}/snapshots/{seq}/rollback", status_code=202)
def rollback_agent_snapshot(
    agent_id: str,
    seq: int,
    request: Request,
    keep_external_entry: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Re-deploy a stored spec as a NEW publish (never an AWS-side version revert).

    Goes through `_republish`, so the redeploy guards apply unchanged: system presets,
    discovered runtimes, an in-flight deploy, and a converted agent's baked prompt and
    model all refuse exactly as they do on redeploy. Prod workspaces refuse members
    centrally (`PROD_PROTECTED`).
    """
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None or agent.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    system_agents.refuse_system_mutation(agent, "rollback")
    snap = snapshots.get_snapshot(db, agent.id, seq)
    try:
        spec = AgentSpec.model_validate(
            memory_ownership.with_stored_long_term(snap.spec or {}))
    except ValidationError as exc:
        raise AppError(
            "snapshot.spec_invalid",
            "this snapshot's spec no longer validates against the current schema",
            {"errors": len(exc.errors())},
            status_code=409,
        ) from exc
    return republish_agent(
        db,
        agent,
        spec,
        ws,
        actor=require_identity(request).username,
        note=f"rollback to #{seq}",
        viewer=viewer,
        # the old spec runs as it ran then; the deploy log says what it extracts
        allow_extraction=True,
        reader=reader,
        keep_external=external_entry.confirmation(require_identity(request), keep_external_entry),
    )


class InboundAuthSwitch(BaseModel):
    """``inbound_auth: null`` drops the pin, so the agent inherits the workspace default.

    The key is required and unknown keys are refused: every accepted body starts a
    full redeploy, so a mistyped one (``{}``, or the config sent at the top level)
    must fail with a 422, not quietly re-publish the agent unpinned.
    """

    model_config = ConfigDict(extra="forbid")

    inbound_auth: InboundAuth | None


@router.post("/agents/{agent_id}/inbound-auth", status_code=202)
def switch_inbound_auth(
    agent_id: str,
    body: InboundAuthSwitch,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Switch the agent's inbound auth IN PLACE: pin (or unpin) ``inbound_auth``
    on the stored spec and re-publish it — UpdateAgentRuntime on the same
    runtime, a new version, the DEFAULT endpoint rolls. Every other spec field
    is re-published unchanged, so this is the wizard's re-publish minus the form.
    """
    agent = _redeployable(db, ws, agent_id, viewer)
    stored = agent.spec or {}
    if stored.get("protocol") == "mcp":
        raise AppError(
            "agent.inbound_auth_unsupported",
            "an MCP server's inbound auth is managed by the platform — the Gateway "
            "calls it with the server's own Cognito client",
            {"method": agent.method, "protocol": "mcp"},
            status_code=422,
        )
    if body.inbound_auth is not None and body.inbound_auth.mode == "jwt" and (
        agent.method not in JWT_CAPABLE_METHODS or stored.get("protocol") == "a2a"
    ):
        raise AppError(
            "agent.inbound_auth_unsupported",
            "only HTTP Runtime agents (zip / studio / container / byoc) can carry a "
            "JWT authorizer",
            {"method": agent.method},
            status_code=422,
        )
    try:
        spec = AgentSpec(**{**stored, "inbound_auth": body.inbound_auth})
    except ValidationError as exc:
        raise AppError(
            "agent.inbound_auth_invalid",
            "the stored spec cannot be re-published with this inbound auth",
            {"errors": exc.errors(
                include_url=False, include_context=False, include_input=False
            )},
            status_code=422,
        ) from exc
    return _start_redeploy(
        db, ws, agent, spec, actor=require_identity(request).username,
        note="inbound auth switched", viewer=viewer, reader=reader,
    )


@router.post("/agents/{agent_id}/convert", status_code=202)
def convert_agent(
    agent_id: str,
    request: Request,
    body: ConvertRequest | None = None,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    """Convert a managed-harness agent into a NEW runtime-backed agent.

    Exports the harness code (agentcore CLI), grafts the launchpad config-
    bundle contract onto the entrypoint (so experiments can A/B it — the
    export alone would no-op, same as the harness), and deploys the result
    through the standard zip pipeline. The source harness is untouched.
    The twin is filed under the request's business project (optional body
    ``project_id``, which must match ``X-Project`` when both are sent).
    """
    from app.deployer.zip_runtime import platform_requirements
    from app.services import harness_convert as hc

    project_id = agent_project.resolve_agent_project(
        request, db, ws.id, body.project_id if body else None, "agents.convert",
    )
    # the twin's deploy spends: its project's monthly budget (core/billing_policy)
    project_quotas.assert_budget(db, project_id)

    source = _agent_in(db, ws, agent_id, viewer)
    if source is None or source.status == "deleted":
        raise NotFoundError("agent.not_found", "agent not found")
    system_agents.refuse_system_mutation(source, "convert")
    assistant_purge.refuse_while_clearing(source.id, "convert")
    if context_layer_support.attached(source.spec):
        # the exported code carries no COA tool, and a code_bundle spec cannot attach one
        raise AppError(
            "context_layer.unsupported_method",
            "an agent with a COA context layer cannot be converted to a runtime — the "
            "exported code would lose the context layer",
            {"reason": "conversion"},
            status_code=422,
        )
    if (source.spec or {}).get("agent_context"):
        # the exported code_bundle never renders the AWS Context tools (AgentSpec refuses
        # an Agent Context next to code/code_bundle)
        raise AppError(
            "agent_context.unsupported",
            "an agent bound to an Agent Context cannot be converted to a runtime — the "
            "exported code would lose it; bind it again after converting",
            {"reason": "conversion"},
            status_code=422,
        )
    if source.method != "harness" or source.status != "active":
        raise AppError(
            "agent.convert_unsupported",
            "conversion targets active managed-harness agents only",
            status_code=400,
        )
    in_flight = [
        a for a in db.query(Agent)
        .filter(Agent.workspace_id == ws.id, Agent.status == "deploying")
        .all()
        if (a.spec or {}).get("source_harness", {}).get("agent_id") == agent_id
    ]
    if in_flight:
        # the mutex is workspace-wide; the message names the twin only when visible
        twin = in_flight[0]
        label = f" ({twin.name})" if agent_access.agent_visible(db, viewer, twin) else ""
        raise AppError(
            "agent.convert_in_flight",
            f"a conversion of this harness is already deploying{label}",
            status_code=409,
        )
    # the twin inherits the source's KB / memory pins — refuse before the export
    agent_access.check_pins(db, viewer, ws.context, source.spec or {})

    # {name}-rt, suffixed -2/-3… until free (never overwrite, R5) — free across every
    # project of the workspace: AgentCore names are per account and region (§4.3)
    with project_context(None):
        taken = {
            name
            for (name,) in db.query(Agent.name)
            .filter(Agent.workspace_id == ws.id, Agent.status != "deleted")
            .all()
        }
    new_name = f"{source.name}-rt"[:48]
    counter = 2
    while new_name in taken:
        new_name = f"{source.name}-rt-{counter}"[:48]
        counter += 1

    # The FULL platform contribution for the spec about to be built, not just the
    # template base list: it is both the dedupe set and the graph resolve_pins
    # resolves against, so an omission here produces pins the package stage
    # cannot lock (mcp==2.0.0 vs strands-agents' mcp<2.0.0).
    platform = platform_requirements(*hc.conversion_platform_inputs(source))
    try:
        files = hc.export_harness(source.arn)
        # The live Harness is the source of the Gateway clients the export drops.
        harness = (
            harness_api.get_harness(control_client(ws.context), source.resource_id)
            if any(
                isinstance(ref, dict) and ref.get("type") == "gateway"
                for ref in (source.spec or {}).get("tools") or []
            )
            else None
        )
        spec = hc.build_conversion_spec(
            source, files, platform, new_name, ws.context, harness=harness
        )
    except hc.ConversionError as exc:
        raise AppError("agent.convert_failed", whole_reason(str(exc)) or "",
                       status_code=502) from exc
    # the twin inherits the source's KB / memory pins: the converter must see them
    agent_access.check_pins(db, viewer, ws.context, spec.model_dump())
    # the source's Skills, and those the exported code reads
    checked = skill_paths.check(db, ws.context, spec, project_id=project_id)
    spec = spec.model_copy(update={"skills": checked.skills})
    # the twin inherits the source's memory pin — same ownership rule (issue #55)
    memory_ownership.require_spec_memory(db, ws.context, spec.model_dump())
    network_gate(db, ws.context, spec.model_dump())

    agent = Agent(
        workspace_id=ws.id, name=spec.name, method=spec.method, status="deploying",
        spec=spec.model_dump(), project_id=project_id,
    )
    # the twin is a new agent: its creator is the converter, not the source's
    creators.stamp(agent, Creator.of_request(request))
    db.add(agent)
    skill_paths.remember(db, ws.id, project_id, checked.prefixes)
    db.flush()
    agent_names.claim_agent_name(db, ws.id, spec.name, agent.id, viewer=viewer)
    deployment, job = create_deployment(db, agent)
    start_deploy_async(job.id)
    return {"agent": _agent_out(agent, reader=reader), "job_id": job.id,
            "deployment_id": deployment.id}


@router.post("/agents/{agent_id}/invoke", response_model=InvokeResponse)
async def invoke_agent(
    agent_id: str,
    req: InvokeRequest,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> InvokeResponse:
    identity = require_identity(request)
    return await pdf_slots.in_turn(
        request, pdf_slots.person(identity.username, identity.user_id), req.attachments,
        lambda place: _invoke_agent(agent_id, req, identity, db, ws, viewer, reader, place),
    )


def _invoke_agent(
    agent_id: str, req: InvokeRequest, identity: Identity, db: Session, ws: WorkspaceScope,
    viewer: Viewer, reader: Reader, place: pdf_slots.Place | None,
) -> InvokeResponse:
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    require_invoke_capability(agent)
    prepared = prepare_attachments(
        agent, req.attachments, prompt=req.prompt, session_id=req.session_id,
        place=place,
    )
    started = time.monotonic()
    extra: dict[str, Any] = {"attachments": prepared} if prepared else {}
    # an agent calling other agents names its Specialists' runtime user from the
    # signed-in member, never from the client-chosen actor_id (invoke.delegated_user_for)
    extra["delegated_user"] = identity.username
    if context_layer_support.attached(agent.spec):
        # a COA context layer acts as the signed-in member, never as a client-chosen actor
        extra["runtime_user_id"] = identity.username
        if context_layer_support.uses_gateway(agent.spec):
            # the managed gateway's consent gate mints the member's pool JWT for this role
            extra["user_role"] = identity.role
            extra["user_email"] = identity.email
    # A sync request sends nothing until the answer exists: past the deadline it
    # answers a readable 504 naming the session and the streaming route instead
    # of being cut off by the proxy (services/sync_deadline.py).
    session_id = ensure_session_id(req.session_id)
    try:
        result = call_within(
            lambda: invoke_agent_text(
                agent, req.prompt, session_id=session_id,
                actor_id=scoped_actor(agent.id, req.actor_id),
                workspace=ws.context,
                **extra,
            ),
            session_id=session_id, stream_route=f"/api/chat/{agent.id}",
        )
    except Exception as exc:
        upstream = upstream_invoke_error(exc)
        if upstream is None:
            raise
        upstream.detail = reader.of(agent).told(upstream.detail or {})
        raise upstream from exc
    coa_asks = [
        ask for ask in result.get("auth_required") or []
        if ask.get("tool") in (context_layer_support.GRANT_TOOL, context_layer_support.TOOL_NAME)
    ]
    if coa_asks and context_layer_support.attached(agent.spec):
        # this response has no consent card: name the missing consent instead of
        # answering with the empty text of a turn that never reached COA
        raise AppError(
            "context_layer.authorization_required",
            "authorize Launchpad to act as you in COA first (from Chat or the Context "
            "Layer page), then retry",
            {
                "authorization_url": coa_asks[0].get("url"),
                "connection": coa_asks[0].get("provider"),
                "agent_id": agent.id,
            },
            status_code=409,
        )
    return InvokeResponse(
        answered_by=result.get("answered_by", "model"),
        text=result["text"],
        session_id=result["session_id"],
        latency_ms=int((time.monotonic() - started) * 1000),
        attachments=prepared.metadata if prepared else [],
    )


@router.delete("/agents/{agent_id}")
def delete_agent(
    agent_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, agent_id, viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    # the conversation purge owns this agent's teardown while it runs
    assistant_purge.refuse_while_clearing(agent.id, "delete")
    aws_resource_deleted = delete_agent_row(db, agent, ws.context)
    return {
        "deleted": True,
        "agent_id": agent_id,
        "aws_resource_deleted": aws_resource_deleted,
    }


def delete_agent_row(db: Session, agent: Agent, workspace: WorkspaceContext) -> bool:
    """The one agent teardown: refuse a protected preset BEFORE any AWS call, delete the
    method-specific resource + execution role, mark the ledger row deleted and release
    its name claim. Shared by the route above and the architect assistant's
    conversation purge, so both delete an agent the same way."""
    # Before the AWS teardown: a refused delete must leave the harness untouched.
    system_agents.refuse_system_mutation(agent, "delete")
    try:
        aws_resource_deleted = _delete_agent_resources(agent, workspace)
    except AppError as exc:
        if exc.code != "agent.teardown_pending":
            raise
        # AWS is still letting go of the resource (a gated agent's endpoints can stay
        # DELETING for minutes). The console row goes now; `dlc.scheduler
        # .sweep_deleted_resources` retries every row carrying `teardown_pending_at`
        # until the AWS delete succeeds, so the
        # alternative — refusing the delete — would just leave the operator retrying
        # by hand against an asynchronous AWS state machine.
        logger.info("agent %s: AWS teardown deferred — %s", agent.id, exc.message)
        aws_resource_deleted = False
        # the sweep's marker, whatever the endpoint_mode: a default-mode harness held
        # by Runtime Canary endpoints must be retried as surely as a gated one
        agent.teardown_pending_at = datetime.now(UTC)
    mark_agent_deleted(db, agent)
    try:  # a VPC agent's ENIs linger after the delete; wait them out (§12.9)
        from app.deployer import pipeline as deploy_pipeline

        deploy_pipeline.start_eni_release_wait(db, agent, workspace)
    except Exception:  # noqa: BLE001 — the delete itself succeeded
        logger.warning("agent %s: could not start the ENI release wait", agent.id,
                       exc_info=True)
    return aws_resource_deleted


def mark_agent_deleted(db: Session, agent: Agent) -> None:
    """The ledger half of an agent delete: forget its workload identity (and every 3LO
    token keyed by it, which went with the runtime), mark it deleted, release its name."""
    oauth_sessions.forget_agent(db, agent.workspace_id, agent.id)
    agent.status = "deleted"
    agent.updated_at = datetime.now(UTC)
    agent_names.release_agent_name(db, agent.workspace_id, agent.name, agent.id)
    db.commit()


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    job = db.get(Job, job_id)
    # a project purge is the hub's, not its workspace's: administrators follow it on
    # GET /api/projects/{id}/lifecycle
    if job is None or job.workspace_id != ws.id or job.type == project_purge.JOB_TYPE:
        raise NotFoundError("job.not_found", "job not found")
    # a deploy job of an agent hidden by workspace isolation — or of another project's
    # agent (a platform-level job is readable from every project) — reads as missing
    payload = job.payload if isinstance(job.payload, dict) else {}
    job_agent_id = payload.get("agent_id")
    if job_agent_id and not agent_access.ProjectAgents(db, ws.id).allows(job_agent_id):
        raise NotFoundError("job.not_found", "job not found")
    if (
        job_agent_id and viewer.restricts
        and job_agent_id in agent_access.hidden_agent_ids(db, viewer, ws.id)
    ):
        raise NotFoundError("job.not_found", "job not found")
    events = [json.loads(line) for line in job.log.splitlines() if line.strip()]
    agent = db.get(Agent, job_agent_id) if job_agent_id else None
    shown = of_job(reader, db, job, agent)
    if job.type == promotion_exec.JOB_TYPE:  # who approves releases reads why one failed
        shown = replace(shown, whole=shown.whole or reader.releases)
    return {
        "id": job.id,
        "type": job.type,
        "status": job.status,
        "payload": shown.job_payload(job.payload, failed=job.status == "failed"),
        "error": shown.failure(job.error),
        "events": shown.events(events),
        "details_hidden": shown.details_hidden,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
    }
