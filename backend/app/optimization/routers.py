"""Experiments API — create, inspect, and drive one stage action at a time."""

import re
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session, object_session

from app.assistant import purge as assistant_purge
from app.core import billing_policy
from app.core.db import get_db
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project, project_context
from app.evaluation.online_evaluators import refuse_hidden_evaluators
from app.evaluation.routers import _dataset_in
from app.models.ledger import Agent
from app.optimization import providers as rec_providers
from app.optimization import readiness, service
from app.optimization.models import STAGES, Experiment
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import agent_access, creators, visibility
from app.services.agentcore.client import control_client
from app.services.creators import Creator
from app.services.spec_view import Reader, Shown, require_reader
from app.services.visibility import Viewer, require_viewer
from app.system_agents import service as system_agents

router = APIRouter(prefix="/api/experiments", tags=["experiments"])


def _shown(exp: Experiment, reader: Reader) -> Shown:
    # its promotion deploys the agent, so an error may quote what is set in the spec
    db = object_session(exp)
    agent = db.get(Agent, exp.agent_id) if db is not None and exp.agent_id else None
    return reader.of_copy(agent.spec if agent is not None else None, exp.agent_id, db)


def _out(
    exp: Experiment, reader: Reader = Reader.NOBODY
) -> dict[str, Any]:
    shown = _shown(exp, reader)
    status = service.experiment_status(exp)
    return {
        "id": exp.id,
        "name": exp.name,
        "agent_id": exp.agent_id,
        "agent_name": exp.agent_name,
        "status": status,
        "stage": exp.stage,
        "stages": STAGES,
        "artifacts": shown.document(exp.artifacts),
        "details_hidden": shown.details_hidden,
        "running_action": exp.running_action,
        "progress": exp.progress,
        "error": shown.step_failure(exp.error),
        "created_at": exp.created_at.isoformat() if exp.created_at else None,
        **creators.fields(exp),
    }


@router.get("")
def list_experiments(
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    rows = (
        db.query(Experiment)
        .filter(Experiment.workspace_id == ws.id)
        .filter(visibility.clause(viewer, Experiment.created_by))  # before .limit(20)
        .order_by(Experiment.created_at.desc())
        .limit(20)
        .all()
    )
    return {"experiments": [_out(e, reader) for e in rows]}


def _experiment_in(
    db: Session, ws: WorkspaceScope, exp_id: str, *, viewer: Viewer = Viewer.ALL
) -> Experiment:
    """The experiment, or 404 — another workspace's row, or one hidden from the
    viewer by workspace isolation, is not visible here."""
    exp = db.get(Experiment, exp_id)
    if exp is None or exp.workspace_id != ws.id:
        raise NotFoundError("experiment.not_found", "experiment not found")
    visibility.require_seen(
        viewer, db, exp.created_by,
        NotFoundError("experiment.not_found", "experiment not found"),
    )
    return exp


def _eligible_agent(
    agent_id: str, db: Session, ws: WorkspaceScope, viewer: Viewer = Viewer.ALL
) -> Agent:
    agent = agent_access.agent_in(db, ws.id, agent_id, viewer=viewer)
    if agent is None or agent.status != "active":
        raise AppError("agent.not_active", "agent must be active", status_code=400)
    assistant_purge.refuse_while_clearing(agent.id, "experiment")
    capability = service.experiment_capability(agent)
    if not capability["eligible"]:
        code = "experiment.agent_unsupported"
        if agent.method == "harness":
            code = "experiment.method_unsupported"
        elif (agent.spec or {}).get("protocol") == "a2a":
            code = "experiment.protocol_unsupported"
        raise AppError(
            code,
            capability["reason"],
            {"experiment_capability": capability},
            status_code=400,
        )
    return agent


@router.get("/readiness")
def experiment_readiness(
    agent_id: str = Query(min_length=1, max_length=32),
    lookback_hours: int = Query(
        default=readiness.DEFAULT_LOOKBACK_HOURS,
        ge=readiness.MIN_LOOKBACK_HOURS,
        le=readiness.MAX_LOOKBACK_HOURS,
    ),
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    agent = _eligible_agent(agent_id, db, ws, viewer)
    return readiness.project_readiness(
        agent,
        db,
        ws.context,
        lookback_hours=lookback_hours,
        force=force,
    )


@router.get("/providers")
def recommend_providers(
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    """The recommend-stage generators the console can offer (no AWS call)."""
    return {"providers": rec_providers.describe_providers()}


@router.get("/{exp_id}")
def get_experiment(
    exp_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    return _out(_experiment_in(db, ws, exp_id, viewer=viewer), reader)


class ExperimentCreate(BaseModel):
    agent_id: str
    lookback_hours: int = Field(
        default=readiness.DEFAULT_LOOKBACK_HOURS,
        ge=readiness.MIN_LOOKBACK_HOURS,
        le=readiness.MAX_LOOKBACK_HOURS,
    )


@router.post("", status_code=201)
def create_experiment(
    req: ExperimentCreate,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    # experiments share one gateway (EXP_GATEWAY_NAME) and the AB service
    # allows a single active test per gateway — a concurrent loop would fail
    # at the abtest stage, so reject up front.
    pid = current_project()
    with project_context(None):  # the gateway is shared by every project too
        running = (
            db.query(Experiment)
            .filter(Experiment.workspace_id == ws.id, Experiment.status == "running")
            .first()
        )
    if running is not None:
        # the single-running slot is workspace-wide (one shared gateway), but a
        # member of an isolated workspace — or of another project — is not told
        # which hidden experiment holds it
        named = (
            f"experiment {running.name}"
            if (pid is None or running.project_id == pid)
            and visibility.sees(viewer, db, running.created_by)
            else "another experiment in this workspace"
        )
        raise AppError(
            "experiment.already_running",
            f"{named} is still running — wait for its verdict or clean it up first",
            status_code=409,
        )
    agent = _eligible_agent(req.agent_id, db, ws, viewer)
    trace_readiness = readiness.project_readiness(
        agent,
        db,
        ws.context,
        lookback_hours=req.lookback_hours,
    )
    if trace_readiness["state"] == "missing":
        raise AppError(
            "experiment.trace_required",
            "CloudWatch traces are required within the selected lookback window",
            {"readiness": trace_readiness},
            status_code=409,
        )
    exp = service.start_experiment(agent, ws.context, creator=Creator.of_request(request))
    return _out(exp, reader)


class ActionRequest(BaseModel):
    action: str = Field(
        pattern="^(recommend|accept|bundles|gateway|abtest|traffic|verdict"
                "|promote|canary|ramp|cleanup)$"
    )
    # recommend — which generators to run (default: both) and, for the
    # tool-description one, the toolName → current-description set to analyze
    # (default: tools discovered from the agent's spec)
    recommend_types: list[Literal["system_prompt", "tool_descriptions"]] | None = (
        Field(default=None, min_length=1)
    )
    recommend_tools: dict[str, str] | None = None
    # recommend — pin the trace source to one completed evaluation run (typically an
    # Insights job) instead of the default rolling window, so the recommendation is
    # generated from exactly the sessions that run analysed. Omitted ⇒ unchanged.
    recommend_source_run_id: str | None = Field(default=None, min_length=1, max_length=16)
    # recommend — which system-prompt generator runs. Absent ⇒ the AgentCore
    # recommendation job (unchanged path). A 3rd-party provider reflects on the
    # pinned run's scored sessions with the given Bedrock model (or its default);
    # tool descriptions always come from AgentCore. The Literal mirrors
    # providers.PROVIDER_IDS (pinned by a test) so an unknown id is a 422.
    recommend_provider: Literal["agentcore", "gepa_lite"] | None = None
    recommend_model_id: str | None = Field(default=None, min_length=3, max_length=128)
    # promote — ship a treatment whose win is not significant (or a tie); never a loss
    allow_non_significant: bool = False
    accepted_prompt: str | None = None                        # accept
    accepted_tool_descriptions: dict[str, str] | None = None  # accept
    dataset_id: str | None = None                             # traffic
    # gateway — evaluators the online evaluation config scores both arms with
    # (default: service.ONLINE_EVAL_DEFAULT). AWS caps the list at 10.
    online_evaluators: list[str] | None = Field(
        default=None, min_length=1, max_length=service.ONLINE_EVAL_MAX
    )
    challenger_agent_id: str | None = None                    # legacy canary


_MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{2,127}$")


def _validate_recommend_provider(req: ActionRequest) -> None:
    """Provider-side preconditions, checked before any thread or AWS call.

    A provider that reflects on scored evidence needs a pinned evaluation run —
    the rolling CloudWatch window carries traces but no judge scores. Only
    enforced when at least one selected generator is one the provider supports;
    a type the provider does not support stays with AgentCore (default provider:
    both types, no source rule).
    """
    if req.recommend_model_id is not None and not _MODEL_ID.match(req.recommend_model_id):
        raise AppError(
            "experiment.model_id_invalid",
            "recommend_model_id must be a Bedrock model / inference-profile id",
            {"model_id": req.recommend_model_id},
            status_code=422,
        )
    provider = rec_providers.get_provider(req.recommend_provider)
    # the types this provider would take over (the rest stay AgentCore's)
    wants = set(req.recommend_types or service.REC_TYPES) & set(provider.supports)
    if wants and provider.requires_source and not req.recommend_source_run_id:
        raise AppError(
            "experiment.provider_requires_source",
            f"the {provider.id} provider reflects on a completed evaluation run's "
            "scores — pin one with recommend_source_run_id",
            {"provider": provider.id},
            status_code=422,
        )


# Actions that never touch the experiment's agent: the verdict read and the
# teardown of the experiment's own resources.
AGENT_FREE_ACTIONS = frozenset({"verdict", "cleanup"})


def _as_stored(
    req: ActionRequest, exp: Experiment, rec: dict[str, Any], reader: Reader
) -> ActionRequest:
    """What is accepted, with the stored text where it is exactly what was shown for it: it may
    have had the password of an address in it. An edit that kept the placeholder is refused."""
    shown = _shown(exp, reader)
    update: dict[str, Any] = {}
    if (sent := req.accepted_prompt) is not None:
        control = (exp.artifacts.get("agent_meta") or {}).get("system_prompt")
        stored = next((text for text in (rec.get("recommended_prompt"), control)
                       if text and sent == shown.document(text)), rec.get("recommended_prompt"))
        update["accepted_prompt"] = shown.stored_text(sent, stored, "accepted_prompt")
    if (tools := req.accepted_tool_descriptions) is not None:
        before = rec.get("tool_descriptions") or {}
        update["accepted_tool_descriptions"] = {
            name: shown.stored_text(says, before.get(name), f"accepted_tool_descriptions.{name}")
            for name, says in tools.items()}
    return req.model_copy(update=update)


@router.post("/{exp_id}/action")
def experiment_action(
    exp_id: str, req: ActionRequest, response: Response,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    exp = _experiment_in(db, ws, exp_id, viewer=viewer)
    if req.action not in AGENT_FREE_ACTIONS:
        # A visible experiment does not make its agent the caller's: every action
        # that reads, invokes or re-publishes it needs the agent visible too
        # (workspace isolation). Its own cleanup stays the experiment owner's.
        agent_access.require_agent_visible(
            db, viewer, db.get(Agent, exp.agent_id) if exp.agent_id else None,
            NotFoundError("agent.not_found", "agent not found"),
        )
    # A stale row that references a system-managed preset must not drive any
    # action — checked before running_action or any other state is written.
    system_agents.assert_not_system_agent(db, exp.agent_id, "experiment")
    assistant_purge.refuse_while_clearing(exp.agent_id, f"experiment {req.action}")
    if exp.running_action:
        raise AppError(
            "experiment.action_in_flight",
            f"{exp.running_action} is still running — wait for it to finish",
            status_code=409,
        )
    if req.action in {"canary", "ramp"}:
        raise AppError(
            "experiment.action_moved",
            "Runtime canaries now use /api/runtime-canaries",
            {"runtime_canaries_path": "/api/runtime-canaries"},
            status_code=410,
        )
    reason = service.stage_not_ready_reason(exp, req.action)
    if reason:
        raise AppError("experiment.stage_not_ready", reason, status_code=409)
    # the project's monthly budget, for the actions that spend (core/billing_policy.py);
    # verdict / cleanup and the other wind-down actions are never refused
    billing_policy.gate_action(getattr(exp, "project_id", None), req.action,
                               billing_policy.EXPERIMENT_BILLABLE_ACTIONS)

    # sync actions answer inline; async ones 202 into a background thread and
    # the client watches running_action/progress on the experiment itself
    if req.action == "accept":
        rec = exp.artifacts.get("recommend") or {}
        req = _as_stored(req, exp, rec, reader)
        # tool-description-only recommendations have no recommended_prompt —
        # the treatment keeps the current production prompt
        meta = exp.artifacts.get("agent_meta") or {}
        control = (meta.get("system_prompt") or "").strip()
        if service.system_prompt_rec_failed(rec):
            # a failed system-prompt job produced nothing to accept — the only
            # ways forward are a successful re-generation or an operator-authored
            # treatment prompt that actually differs from the control. Any stored
            # recommended_prompt is ignored: rows written before this guard hold
            # the old generic fallback text, which no optimizer produced.
            prompt = (req.accepted_prompt or "").strip()
            if not prompt or prompt == control:
                raise AppError(
                    "experiment.accept_rec_failed",
                    "the system-prompt recommendation failed ("
                    f"{rec.get('system_prompt_error') or rec.get('system_prompt_status')}"
                    ") — re-generate it or supply an edited treatment prompt",
                    status_code=409,
                )
        else:
            prompt = (req.accepted_prompt or rec.get("recommended_prompt")
                      or control).strip()
        if not prompt:
            raise AppError("experiment.accept_invalid",
                           "accepted prompt is empty", status_code=400)
        service.action_accept(exp, prompt, req.accepted_tool_descriptions)
    elif req.action == "bundles":
        service.action_bundles(exp)
    elif req.action == "promote":
        if not (exp.artifacts.get("promote") or exp.artifacts.get("promotion_attempt")):
            # a retry of a promotion already admitted is not re-judged
            service.assert_experiment_promotable(
                exp, allow_non_significant=req.allow_non_significant
            )
        service.run_action(
            exp.id,
            "promote",
            lambda progress: service.act_promote(exp_id, progress),
        )
    elif req.action == "traffic":
        if not req.dataset_id:
            raise AppError(
                "experiment.dataset_required",
                "traffic requires a replay dataset",
                status_code=422,
            )
        dataset = _dataset_in(db, ws, req.dataset_id, viewer=viewer)
        try:
            prompts = service.resolve_traffic_prompts(dataset)
        except ValueError as exc:
            raise AppError("experiment.dataset_unsupported", str(exc),
                           status_code=422) from exc
        dataset_info = {"dataset_id": dataset.id, "dataset_name": dataset.name}
        service.run_action(
            exp.id, "traffic",
            lambda progress: service.act_traffic(exp_id, prompts, dataset_info,
                                                 progress),
        )
    elif req.action == "recommend":
        _validate_recommend_provider(req)
        # resolved here, not inside the thread: a run that is missing, unfinished, or
        # another agent's should be an immediate API error, not a failed background
        # job the user has to go read a stage error to understand
        source = service.resolve_recommend_source(
            exp.agent_id, req.recommend_source_run_id, ws.context, viewer=viewer
        )
        service.run_action(
            exp.id, "recommend",
            lambda progress: service.act_recommend(
                exp_id, progress,
                types=req.recommend_types, tools=req.recommend_tools,
                source=source, provider=req.recommend_provider,
                model_id=req.recommend_model_id),
        )
    elif req.action == "gateway":
        service.assert_shared_gateway_available(ws.context)
        # validated here, not inside the thread: a bad evaluator id shouldn't
        # cost a gateway + runtime-target round-trip before it is caught
        refuse_hidden_evaluators(db, ws.id, viewer, req.online_evaluators)
        evaluators = service.normalize_online_evaluators(
            req.online_evaluators, control_client(ws.context)
        )
        service.run_action(
            exp.id, "gateway",
            lambda progress: service.act_gateway(exp_id, progress, evaluators),
        )
    else:  # abtest | verdict | cleanup
        if req.action == "abtest":
            service.assert_shared_gateway_available(
                ws.context, own_test_name=f"exp_{exp.id[:8]}_bundle"
            )
        fn = {
            "abtest": service.act_abtest,
            "verdict": service.act_verdict,
            "cleanup": service.act_cleanup,
        }[req.action]
        service.run_action(exp.id, req.action,
                           lambda progress: fn(exp_id, progress))

    if req.action in service.ASYNC_ACTIONS:
        response.status_code = 202
    db.expire_all()  # the action thread/service wrote via its own session
    exp = db.get(Experiment, exp_id)
    return {"experiment": _out(exp, reader)}
