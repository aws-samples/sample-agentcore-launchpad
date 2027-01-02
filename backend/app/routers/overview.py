"""Mission-control overview: live tile metrics + what is known about each service."""

import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.project_scope import project_context
from app.evaluation import online as online_eval
from app.evaluation.agentcore_eval import evaluator_polarity
from app.evaluation.models import EvalRun
from app.models.ledger import ChatSession
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import visibility
from app.services.agent_access import HiddenAgents, hidden_agent_ids
from app.services.agentcore.client import control_client
from app.services.governance import last_policy_engine_id, read_policy_engine_id
from app.services.observability import ProjectAgents
from app.services.registry_console import console_list
from app.services.ttfa import compute_ttfa
from app.services.visibility import Viewer, require_viewer
from app.services.workspace import WorkspaceContext

router = APIRouter(prefix="/api", tags=["overview"])

_TTL_SECONDS = 30.0
# Logs Insights is billed per scan; the online-quality tile polls with the page.
_QUALITY_TTL_SECONDS = 120.0
# Keyed by workspace: every value below is a fact about one account/region.
_cache: dict[str, dict[str, Any]] = {}
# Single-flight per (workspace, viewer): a slow Logs Insights poll for one account
# must not hold up another workspace's tile. Under workspace isolation a member's
# tile covers only their visible configs, so the quality value is cached per
# `Viewer.principal_key()` ("all" for every viewer who sees everything, prefixed
# with the project: online configs are project rows).
_quality_locks: dict[tuple[str, str], threading.Lock] = {}
_quality_locks_guard = threading.Lock()


def _slot(workspace_id: str) -> dict[str, Any]:
    return _cache.setdefault(
        workspace_id,
        {"assets_at": 0.0, "assets": None, "traces_at": 0.0, "traces": None,
         "quality": {}},
    )


def _registry_assets(workspace: WorkspaceContext) -> dict[str, int]:
    """Non-deprecated record counts per asset type (30s cache — AWS-backed)."""
    slot = _slot(workspace.id)
    if slot["assets"] is not None and time.monotonic() - slot["assets_at"] < _TTL_SECONDS:
        return slot["assets"]
    counts = {"agents": 0, "tools": 0, "skills": 0}
    by_type = {"A2A": "agents", "MCP": "tools", "AGENT_SKILLS": "skills"}
    a2a_ids: list[str] = []
    try:
        for record in console_list(workspace):
            if record.get("status") == "DEPRECATED":
                continue
            key = by_type.get(record.get("descriptorType", ""))
            if key:
                counts[key] += 1
            if key == "agents" and record.get("recordId"):
                a2a_ids.append(str(record["recordId"]))
    except Exception:
        # keep the last good value warm; on a cold cache return the default
        # WITHOUT caching it, so the next request retries immediately
        return slot["assets"] if slot["assets"] is not None else counts
    # the A2A record ids ride along so a member's count can drop hidden agents'
    slot.update(assets_at=time.monotonic(), assets=counts, a2a_ids=a2a_ids)
    return counts


def _viewer_assets(
    db: Session,
    workspace: WorkspaceContext,
    viewer: Viewer,
    assets: dict[str, int],
    project: ProjectAgents | None = None,
) -> dict[str, int]:
    """The cached counts as `viewer` sees them. In a workspace of several projects
    the A2A records counted are the current project's agents' (and the presets'),
    plus — for an administrator — records no agent claims; MCP and skill records are
    workspace-level and stay whole (design §5.5). Under workspace isolation the A2A
    records of agents hidden from a member are not counted."""
    listed = set(_slot(workspace.id).get("a2a_ids") or [])
    if project:
        mine = listed & project.record_ids
        if project.bypass:
            mine |= listed - project.known_record_ids
        listed = mine
        assets = {**assets, "agents": len(listed)}
    if not viewer.filters:
        return assets
    hidden = HiddenAgents(db, viewer, workspace.id).record_ids
    drop = len(hidden & listed)
    return {**assets, "agents": max(0, assets.get("agents", 0) - drop)} if drop else assets


def _traces_active(workspace: WorkspaceContext) -> bool | None:
    """Transaction Search destination check (30s cache — AWS-backed); None when it
    could not be read now, whatever an older read said."""
    slot = _slot(workspace.id)
    if slot["traces"] is not None and time.monotonic() - slot["traces_at"] < _TTL_SECONDS:
        return slot["traces"]
    try:
        dest = workspace.client("xray")
        response = dest.get_trace_segment_destination()
        active = response.get("Destination") == "CloudWatchLogs" and response.get(
            "Status"
        ) in ("ACTIVE", "PENDING")
    except Exception:
        return None  # nothing cached — retry next request
    slot.update(traces_at=time.monotonic(), traces=active)
    return active


def _eval_score(runs: list[EvalRun]) -> dict[str, Any]:
    """The average evaluation score over completed ``runs`` and the period it covers.

    An average of scores, not a share of runs that passed. Every evaluator counts
    "higher is better": a Refusal score of 0.1 contributes 0.9, as on the online-quality
    tile. ``from`` / ``to`` are the first and last run that has a score."""
    values: list[float] = []
    scored: list[datetime] = []
    for run in runs:
        mine = [
            1 - s["score"] if evaluator_polarity(s.get("evaluatorId") or "") < 0 else s["score"]
            for s in (run.scores or [])
            if isinstance(s.get("score"), (int, float))
        ]
        if mine:
            values += mine
            scored.append(run.created_at)
    return {
        "mean": round(sum(values) / len(values), 3) if values else None,
        "scores": len(values),
        "runs": len(scored),
        "from": min(scored).isoformat() if scored else None,
        "to": max(scored).isoformat() if scored else None,
    }


def _service_state(present: bool | None, *, checked: bool) -> str:
    """What the console may claim about a service: ``verified`` only when it was read from
    AWS for this answer (or within the 30 s cache); an id in the workspace's config, or an
    evaluation that once ran, is ``configured``. ``unknown`` = the check failed now,
    ``missing`` = not set up."""
    if present is None:
        return "unknown"
    if not present:
        return "missing"
    return "verified" if checked else "configured"


@router.get("/overview")
def overview(
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    resources = ws.context.resources
    scope = getattr(request.state, "project", None)
    project = ProjectAgents(db, ws.id, bypass=bool(scope is not None and scope.bypass))
    assets = _viewer_assets(db, ws.context, viewer, _registry_assets(ws.context), project)
    policy_engine_id = read_policy_engine_id(control_client(ws.context), ws.context)
    traces = _traces_active(ws.context)
    # the state says what this answer checked; the booleans keep what was last known
    known_engine = (last_policy_engine_id(ws.context)
                    if policy_engine_id is None else policy_engine_id)
    known_traces = _slot(ws.id)["traces"] if traces is None else traces

    day_ago = datetime.now(UTC) - timedelta(hours=24)
    sessions = db.query(ChatSession).filter(
        ChatSession.workspace_id == ws.id, ChatSession.last_at >= day_ago
    )
    hidden_agents = hidden_agent_ids(db, viewer, ws.id)
    if hidden_agents:  # the viewer's agents only (workspace isolation)
        sessions = sessions.filter(ChatSession.agent_id.not_in(hidden_agents))
    active_sessions = sessions.count()

    runs = (
        db.query(EvalRun)
        .filter(
            EvalRun.workspace_id == ws.id,
            EvalRun.status == "completed",
            # the average score and run count are the viewer's (workspace isolation)
            visibility.clause(viewer, EvalRun.created_by),
        )
        .all()
    )
    services = {
        "gateway": bool(resources.get("gateway_id")),
        "memory": bool(resources.get("memory_id")),
        "registry": bool(resources.get("registry_id")),
        "policy": bool(known_engine),
        "evaluation": len(runs) > 0,
        "observability": bool(known_traces),
    }
    state = {
        **{key: _service_state(services[key], checked=False)
           for key in ("gateway", "memory", "registry", "evaluation")},
        "policy": _service_state(
            None if policy_engine_id is None else bool(policy_engine_id), checked=True),
        "observability": _service_state(traces, checked=True),
    }
    detail = {
        "gateway": resources.get("gateway_id", ""),
        "memory": resources.get("memory_id", ""),
        "registry": (
            resources.get("registry_id", "")
            or resources.get("registry_unavailable_reason", "")
        ),
        "policy": known_engine,
        "evaluation": f"{len(runs)} runs" if runs else "",
        "observability": "aws/spans" if services["observability"] else "",
    }
    return {
        "registry_assets": {**assets, "total": sum(assets.values())},
        "active_sessions": active_sessions,
        "eval_score": _eval_score(runs),
        "eval_runs": len(runs),
        "services": services,
        "service_state": state,
        "service_detail": detail,
    }


@router.get("/overview/ttfa")
def overview_ttfa(
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """Time to First Agent for this workspace's registered accounts (admin-only in
    `route_policy`: it lists per-user activity). Ledger read only, no AWS call.

    Workspace-wide, whichever project the console is in: a user whose first agent
    lives in another project still has one (an administrator's cross-project view,
    like `/api/costs`)."""
    with project_context(None):
        return compute_ttfa(db, ws.id)


@router.get("/overview/online-quality")
def overview_online_quality(
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """ONLINE QUALITY · 24h tile: polarity-normalised mean of every online
    evaluation score the workspace's agent-owned configs produced in the last
    24 h. Served from a 120 s per-workspace cache with single-flight (one Logs
    Insights scan per window, however many tabs poll); a workspace with no agent
    config short-circuits without any AWS call. Under workspace isolation a member
    sees only their visible configs, cached under their own key — and every key
    carries the project (`Viewer.principal_key`): the configs are project rows."""
    key = viewer.principal_key()
    by_viewer = _slot(ws.id).setdefault("quality", {})

    def fresh() -> dict[str, Any] | None:
        hit = by_viewer.get(key)
        if hit is not None and not force and (
            time.monotonic() - hit[0] < _QUALITY_TTL_SECONDS
        ):
            return hit[1]
        return None

    if (hit := fresh()) is not None:
        return {**hit, "cached": True}
    with _quality_locks_guard:
        lock = _quality_locks.setdefault((ws.id, key), threading.Lock())
    with lock:
        if (hit := fresh()) is not None:
            return {**hit, "cached": True}
        value = online_eval.online_quality(db, ws.context, viewer=viewer)
        by_viewer[key] = (time.monotonic(), value)
    return {**value, "cached": False}
