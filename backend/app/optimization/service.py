"""Optimization loop orchestration (adapted from agentcore_eva_opt
routers/abtest.py + recommend.py + bundles.py — github.com/xiehust/agentcore_eva_opt).

Stepwise actions, each user-triggered (stage = furthest point completed):
    recommend → accept → bundles → gateway → abtest → traffic → verdict
    → promote → cleanup
Long actions run on a daemon thread via run_action, streaming a progress
line onto the experiment row (running_action/progress) so the UI can poll
and a reload resumes mid-action. Short actions run inline in the request.

The experiment gateway is separate from launchpad-gw: AWS_IAM auth, no
protocolType, targets of type http→agentcoreRuntime so A/B routing happens
at {gatewayUrl}/{target}/invocations.
"""

import queue
import re
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.failure_reason import kept_reason
from app.core.project_scope import current_project, project_context
from app.deployer.pipeline import create_deployment, execute_deploy_job
from app.evaluation import agentcore_eval as ac
from app.evaluation.findings import batch_findings
from app.evaluation.models import EvalRun
from app.evaluation.online_evaluators import (  # noqa: F401 — re-exported
    ONLINE_EVAL_DEFAULT,
    ONLINE_EVAL_MAX,
    normalize_online_evaluators,
)
from app.evaluation.scenarios import normalize_scenarios, scenario_prompts
from app.models.ledger import Agent, Deployment, Job
from app.optimization import providers as rec_providers
from app.optimization.models import Experiment, RuntimeCanary
from app.optimization.providers import evidence as rec_evidence
from app.optimization.providers.base import OptimizeRequest
from app.schemas.agent import AgentSpec
from app.services import creators, memory_ownership, skill_paths, visibility
from app.services.agentcore.client import api_data_client as data_client
from app.services.agentcore.client import control_client
from app.services.agentcore.gateway import sigv4_post
from app.services.harness_convert import graft_config_bundle
from app.services.visibility import Viewer
from app.services.withheld import Withheld
from app.services.workspace import WorkspaceContext, context_for_workspace
from app.templates.toolkits import toolkit_tool_descriptions

EXP_GATEWAY_NAME = "launchpad-exp-gw"

# Online evaluation for an experiment: the arms are scored by whatever evaluators
# the operator picks at the GATEWAY stage. The validation and defaults live in
# app.evaluation.online_evaluators (shared with the per-agent online evaluation
# surface); re-exported here so callers and tests keep importing from service.
__all__ = ["ONLINE_EVAL_DEFAULT", "ONLINE_EVAL_MAX", "normalize_online_evaluators"]

# Ceiling on in-flight gateway posts per traffic send, independent of what
# `settings.traffic_concurrency` (or a caller) asks for. Every prompt opens its
# own runtime session, so this is the one knob bounding how hard a replay leans
# on the target runtime's concurrency quota — keep it a code constant so no
# yaml/env value can raise it.
TRAFFIC_MAX_CONCURRENCY = 10
# Per-request ceiling for a replay post, above sigv4_post's 120s default. A
# replay is a background stage, so waiting longer is nearly free — whereas the
# same helper's default guards the *interactive* canary route in
# services.invoke, where a long wait is paid by a chat caller before the stable
# endpoint fallback kicks in. Raising it there and here are different decisions,
# so this one is explicit. Well under the 15min AgentCore sync limit either way:
# a prompt slower than this fails the stage rather than the sample (see the
# exception contract below). It covers the default agent execution budget (600 s)
# plus a margin: at 180 s, slow research sessions failed whole canary rounds.
TRAFFIC_REQUEST_TIMEOUT_S = 660.0
# Runtime user id every experiment / canary replay session is attributed to.
TRAFFIC_USER_ID = "launchpad-experiment-traffic"
# Outcome for a prompt that was never sent because an earlier one failed
# fatally. Never surfaces to a caller: its presence implies a stored exception,
# which send_gateway_traffic raises before it builds a result.
_TRAFFIC_SKIPPED = object()

_sleep = time.sleep  # injectable


def _is_conflict(exc: Exception) -> bool:
    return type(exc).__name__ == "ConflictException"


def _is_not_found(exc: Exception) -> bool:
    return type(exc).__name__ in {"ResourceNotFoundException", "NotFoundException"}


def _update(exp_id: str, **fields: Any) -> None:
    db = SessionLocal()
    try:
        exp = db.get(Experiment, exp_id)
        artifacts = fields.pop("artifact", None)
        if artifacts:
            merged = dict(exp.artifacts)
            merged.update(artifacts)
            exp.artifacts = merged
        for key, value in fields.items():
            setattr(exp, key, value)
        db.commit()
    finally:
        db.close()


def _get(exp_id: str) -> Experiment:
    db = SessionLocal()
    try:
        return db.get(Experiment, exp_id)
    finally:
        db.close()


Progress = Callable[[str], None]


def _spawn(target: Callable[[], None]) -> None:  # injectable for tests
    threading.Thread(target=target, daemon=True).start()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def promotion_complete(artifacts: dict[str, Any]) -> bool:
    promote = artifacts.get("promote") or {}
    return bool(
        promote.get("deployment_id")
        and promote.get("ab_test_status") == "STOPPED"
    )


def legacy_promotion(artifacts: dict[str, Any]) -> bool:
    promote = artifacts.get("promote") or {}
    return bool(promote.get("after_weights") and not promotion_complete(artifacts))


def experiment_status(exp: Experiment) -> str:
    """The status the console shows: an unfinished legacy promotion reads ``ready``
    (it can still be completed) even after the row was marked cleaned."""
    return "ready" if legacy_promotion(exp.artifacts) else exp.status


def run_action(exp_id: str, action: str, fn: Callable[[Progress], Any]) -> None:
    """Run a stage action on a daemon thread with row-level progress.

    The wrapped fn persists its own artifact + stage on success; this runner
    only owns the running_action/progress/error lifecycle. A failure keeps
    the stage so re-POSTing the same action retries it (AWS creates are
    idempotent — conflict-adopt by name).
    """
    def progress(msg: str) -> None:
        _update(exp_id, progress=msg[:300])

    # Refuse before running_action is written and before the thread exists: a
    # system-managed preset is never the subject of an experiment action.
    exp = _get(exp_id)
    _refuse_system_agent(exp.agent_id, action)
    # a thread inherits no context: the action reads and writes as the experiment's
    # project (a promote's deploy job is stamped there, not platform-wide)
    project_id = exp.project_id

    def runner() -> None:
        with project_context(project_id):
            try:
                fn(progress)
                _update(exp_id, running_action=None, progress=None)
            except Exception as exc:
                # the action prefix lets the UI pin the failure to its button
                _update(exp_id, running_action=None, progress=None,
                        error=kept_reason(f"{action}: {type(exc).__name__}: {exc}", 500))

    _update(exp_id, running_action=action, error=None)
    _spawn(runner)


def clear_stale_running_actions() -> list[str]:
    """Startup sweep: a restarted worker can't still be running an action.

    Action threads are daemons of the previous process — after a restart a
    non-null running_action is stale and would 409 every retry forever. Clear
    it and leave a retryable error so the UI shows what happened.
    """
    db = SessionLocal()
    try:
        rows = db.query(Experiment).filter(
            Experiment.running_action.isnot(None)
        ).all()
        cleared: list[str] = []
        for exp in rows:
            exp.error = (f"{exp.running_action}: interrupted by a backend "
                         "restart — retry the action")
            exp.running_action = None
            exp.progress = None
            cleared.append(exp.id)
        db.commit()
        return cleared
    finally:
        db.close()


# strands `@tool def name(...):` followed by a docstring — the summary line is
# the tool description the model sees, so it is what a recommendation improves.
_TOOL_DEF_RE = re.compile(
    r"@tool\s*\ndef\s+(\w+)\s*\([^)]*\)[^:]*:\s*\n\s+(?:\"\"\"|''')([\s\S]*?)(?:\"\"\"|''')"
)


def discover_agent_tools(spec: dict[str, Any]) -> dict[str, str]:
    """toolName → current description, from the agent's own spec.

    Sources: registry tool attachments (spec.tools), platform toolkits
    (spec.toolkits) and `@tool` docstrings in the agent's code / code bundle.
    Gateway-served tools (KB targets, MCP) only exist at runtime and can't be
    discovered here — the recommend UI lets the user add those by hand.

    Toolkits are read from the registry, NOT from the emitted source: a template
    agent's `spec.code`/`code_bundle` are `None` by design (writing generated code
    into either flips experiment_capability to "custom-source-unverified"), so the
    docstring regex below can never see them. The registry derives the same
    names + descriptions the template renders from, so the two cannot drift.
    Consequence for readiness: expected_tools for a toolkit agent is exactly the
    toolkit's tools — the template's own calculator/current_utc_time are neither
    emitted nor expected, so they cannot pin `state` at "sparse" forever.

    A gateway/mcp ToolRef names a **server, not a tool**, and is skipped for the
    same reason. Its tools arrive namespaced (`hr-database___get_employee`) and only
    at runtime, so the bare server name can never appear in observed telemetry —
    leaving it in `expected_tools` made `missing_tools` permanently non-empty, which
    `readiness` turns into `state="sparse"` forever (measured live on an agent
    carrying both a toolkit and a gateway attachment). Builtin ToolRefs stay: their
    names ARE what the model calls.
    """
    tools: dict[str, str] = {}
    for entry in spec.get("tools") or []:
        if not isinstance(entry, dict) or not entry.get("name"):
            continue
        if entry.get("type") in ("gateway", "mcp"):
            continue
        tools[str(entry["name"])] = str(
            entry.get("description") or entry.get("desc") or ""
        )
    # update, not setdefault: a toolkit owns its description more authoritatively
    # than a same-named registry attachment would.
    tools.update(toolkit_tool_descriptions(list(spec.get("toolkits") or [])))
    sources = [spec.get("code")] if isinstance(spec.get("code"), str) else []
    bundle = spec.get("code_bundle")
    if isinstance(bundle, dict):
        sources += [s for s in bundle.values() if isinstance(s, str)]
    for src in sources:
        for name, doc in _TOOL_DEF_RE.findall(src or ""):
            # docstring summary only — Args/Returns sections are signature
            # docs, not part of the description contract
            summary = re.split(r"\n\s*\n|\n\s*(?:Args|Returns|Raises):", doc)[0]
            tools.setdefault(name, " ".join(summary.split())[:500])
    tools.update({
        str(name): str(description)
        for name, description in (spec.get("tool_description_overrides") or {}).items()
    })
    return tools


# A COA context layer acts as the signed-in member; experiment and canary traffic has
# no console user to act for (and a COA token never rides a canary gateway).
_CONTEXT_LAYER_REFUSAL = {
    "reason_code": "context-layer",
    "reason": (
        "Agents with a COA context layer act as the signed-in member, and experiment "
        "or canary traffic has no console user to act for."
    ),
}


def experiment_capability(agent_row: Any) -> dict[str, Any]:
    """Backend-owned config-bundle experiment capability projection."""
    spec = agent_row.spec or {}
    base = {
        "eligible": False,
        "system_prompt": False,
        "tool_descriptions": False,
        "reason": None,
        "reason_code": None,
    }
    if getattr(agent_row, "system_key", None):
        return {
            **base,
            "reason_code": "system-managed",
            "reason": "System-managed presets cannot be modified by an experiment.",
        }
    if (spec or {}).get("refund_workshop"):
        return {**base, "reason_code": "refund-workshop",
                "reason": "The workshop execution role cannot read configuration bundles."}
    if (spec or {}).get("context_layer"):
        return {**base, **_CONTEXT_LAYER_REFUSAL}
    if agent_row.method == "byoc":
        # Same verdict as spec.code/code_bundle below — BYOC is user source by
        # definition, and it never reaches that branch because the method gate
        # right after this would answer "not-http-runtime" instead.
        return {
            **base,
            "reason_code": "custom-source-unverified",
            "reason": (
                "Custom runtime source is not verified to consume "
                "Launchpad configuration bundles."
            ),
        }
    if agent_row.method != "zip_runtime":
        return {
            **base,
            "reason_code": "not-http-runtime",
            "reason": (
                "Only Launchpad-managed HTTP runtime agents support "
                "config-bundle experiments."
            ),
        }
    if spec.get("protocol", "http") != "http":
        return {
            **base,
            "reason_code": "a2a",
            "reason": "A2A protocol agents do not consume routed configuration bundles.",
        }
    if spec.get("source_harness"):
        from app.services.harness_convert import GRAFT_START, has_config_bundle_graft

        main_py = (spec.get("code_bundle") or {}).get("main.py", "")
        if not has_config_bundle_graft(main_py):
            return {
                **base,
                "reason_code": "missing-graft",
                "reason": "This converted runtime is missing the Launchpad config-bundle graft.",
            }
        return {
            **base,
            "eligible": True,
            "system_prompt": True,
            "tool_descriptions": GRAFT_START in main_py,
        }
    if spec.get("code") or spec.get("code_bundle"):
        return {
            **base,
            "reason_code": "custom-source-unverified",
            "reason": (
                "Custom runtime source is not verified to consume "
                "Launchpad configuration bundles."
            ),
        }
    return {
        **base,
        "eligible": True,
        "system_prompt": True,
        "tool_descriptions": True,
    }


def canary_capability(agent_row: Any) -> dict[str, Any]:
    """Backend-owned target-canary subject capability projection.

    Model 1 canaries mint a candidate version of ONE agent, so the subject must
    be a runtime whose candidate can be minted from an edited spec. Container
    candidate minting needs a CodeBuild image push (a follow-up), so only
    ``zip_runtime`` / ``studio`` are eligible today.
    """
    base = {"eligible": False, "reason": None, "reason_code": None}
    if getattr(agent_row, "system_key", None):
        return {
            **base,
            "reason_code": "system-managed",
            "reason": "System-managed presets cannot be the subject of a canary.",
        }
    if agent_row.status != "active":
        return {
            **base,
            "reason_code": "not-active",
            "reason": "Canary agent must be active.",
        }
    if getattr(agent_row, "endpoint_mode", None) == "live":
        # A gated agent serves production from its named `live` endpoint and ships
        # through the release gate. A canary routes production through its own
        # gateway and compares against DEFAULT (possibly an unsigned candidate),
        # so it would bypass the gate, and its promote would never move `live`.
        return {
            **base,
            "reason_code": "gated",
            "reason": "This agent ships through the release gate (live / candidate "
                      "endpoints); a canary would route its production traffic around "
                      "the gate. Release it through the gate instead.",
        }
    if (agent_row.spec or {}).get("refund_workshop"):
        return {**base, "reason_code": "refund-workshop",
                "reason": "Workshop agents cannot be canary targets."}
    if (agent_row.spec or {}).get("context_layer"):
        return {**base, **_CONTEXT_LAYER_REFUSAL}
    if agent_row.method == "harness":
        # A Harness canary A/Bs two EXISTING versions (control vs the latest)
        # behind passthrough gateway targets — nothing to mint from a spec.
        if ":harness/" not in str(agent_row.arn or ""):
            return {
                **base,
                "reason_code": "no-harness-arn",
                "reason": "The agent has no deployed Harness ARN.",
            }
        return {**base, "eligible": True, "kind": "harness"}
    if agent_row.method not in {"zip_runtime", "container", "studio", "byoc"}:
        return {
            **base,
            "reason_code": "not-runtime",
            "reason": "Target canaries require an AgentCore Runtime agent.",
        }
    if agent_row.method == "container":
        return {
            **base,
            "reason_code": "container-followup",
            "reason": "Container canary candidate minting via CodeBuild is a follow-up.",
        }
    if agent_row.method == "byoc":
        # candidate minting rebuilds the artifact from an edited spec, which the
        # platform cannot do for user-owned source
        return {
            **base,
            "reason_code": "custom-source-unverified",
            "reason": "BYOC candidates cannot be minted from an edited spec.",
        }
    if (agent_row.spec or {}).get("protocol", "http") != "http":
        return {
            **base,
            "reason_code": "a2a",
            "reason": "A2A agents are not compatible with HTTP target-canary traffic.",
        }
    if getattr(agent_row, "inbound_auth_mode", None) == "jwt":
        # The canary gateway reaches the runtime with SigV4 (runtime targets),
        # and the invoke path's bearer branch bypasses canary routing — a JWT
        # authorizer would 403 every variant request.
        return {
            **base,
            "reason_code": "jwt-inbound",
            "reason": (
                "Agents with JWT inbound auth cannot be canaried: the canary "
                "gateway calls the Runtime with SigV4, which a JWT authorizer refuses."
            ),
        }
    if ":runtime/" not in str(agent_row.arn or ""):
        return {
            **base,
            "reason_code": "no-runtime-arn",
            "reason": "The agent has no deployed AgentCore Runtime ARN.",
        }
    return {**base, "eligible": True}


def _agent_meta(exp: Experiment, workspace: WorkspaceContext) -> dict[str, Any]:
    """Runtime facts captured at create time; rebuilt lazily for old rows."""
    meta = exp.artifacts.get("agent_meta")
    if meta and all(k in meta for k in ("tools", "experiment_capability", "bundle_config")):
        return meta
    from app.models.ledger import Agent  # local import — avoids cycle at module load

    db = SessionLocal()
    try:
        agent_row = db.get(Agent, exp.agent_id)
    finally:
        db.close()
    if meta:  # old row — backfill newer projections, keep captured facts
        if agent_row is not None:
            meta = {
                **meta,
                "tools": discover_agent_tools(agent_row.spec or {}),
                "experiment_capability": experiment_capability(agent_row),
                "bundle_config": bundle_config(agent_row.spec or {}),
            }
            _update(exp.id, artifact={"agent_meta": meta})
        return meta
    if agent_row is None:
        raise RuntimeError("agent behind this experiment no longer exists")
    control = control_client(workspace)
    meta = {
        "id": agent_row.id,
        "name": agent_row.name,
        "arn": agent_row.arn,
        "resource_id": agent_row.resource_id,
        "runtime_name": rt_name(control, agent_row.resource_id),
        "system_prompt": (agent_row.spec or {}).get("system_prompt", ""),
        "tools": discover_agent_tools(agent_row.spec or {}),
        "experiment_capability": experiment_capability(agent_row),
        # where this agent's production traffic is logged (`live` once gated)
        "telemetry_endpoint": _telemetry_endpoint(agent_row),
        "bundle_config": bundle_config(agent_row.spec or {}),
    }
    _update(exp.id, artifact={"agent_meta": meta})
    return meta


def _noop(_msg: str) -> None:
    pass


# ─── stage implementations ───────────────────────────────────────────────────
REC_TYPES = ("system_prompt", "tool_descriptions")
# Ledger-side cap on a recommended / accepted prompt. The AgentCore path still
# truncates AWS-produced text to it (as it always has); a 3rd-party provider is
# handed the budget up front and FAILS rather than truncate (see gepa_lite).
REC_PROMPT_MAX_CHARS = 8000

# artifact keys owned by each recommendation type — a re-generation of one
# type replaces exactly these and leaves the other type's output in place.
# provider* keys ride with the system prompt: they attribute exactly that text.
_REC_KEYS: dict[str, tuple[str, ...]] = {
    "system_prompt": ("system_prompt_status", "system_prompt_error",
                      "recommended_prompt", "explanation",
                      "provider", "provider_model_id", "provider_meta"),
    "tool_descriptions": ("tool_status", "tool_error", "tool_descriptions",
                          "analyzed_tools", "tool_explanation",
                          "tool_provider", "tool_provider_model_id", "tool_provider_meta"),
}


def resolve_recommend_source(
    agent_id: str, run_id: str | None, workspace: WorkspaceContext, *,
    viewer: Viewer = Viewer.ALL,
) -> dict[str, Any]:
    """An evaluation run id → the trace source RECOMMEND should read, validated.

    ``{}`` means "use the default rolling window". Otherwise the returned dict pins
    the recommendation to that run's batch evaluation, so the input is reproducible
    instead of time-dependent — and, when the run is an Insights job, the
    recommendation has actual data lineage to the analysis a user just looked at
    rather than merely overlapping windows.

    The single ``GetBatchEvaluation`` call **is** the validation: it proves the job
    exists and is readable in this account. Everything else is checked against the
    ledger first so a bad selection costs no AWS call.
    """
    if not run_id:
        return {}
    db = SessionLocal()
    try:
        run = db.get(EvalRun, run_id)
        if run is not None and (not visibility.sees(viewer, db, run.created_by)
                                or Withheld(db, viewer, run.workspace_id).run(run)):
            run = None  # workspace isolation / a withheld preset's: a missing one
        if run is None:
            raise AppError(
                "experiment.recommend_source_not_found",
                "the selected evaluation run does not exist",
                status_code=404,
            )
        if run.agent_id != agent_id:
            # Recommending from another agent's traces cannot produce a meaningful
            # result, and the mistake is invisible in the finished recommendation.
            raise AppError(
                "experiment.recommend_source_foreign",
                "the selected evaluation run belongs to a different agent",
                {"run_agent_id": run.agent_id, "experiment_agent_id": agent_id},
                status_code=400,
            )
        if run.status != "completed":
            raise AppError(
                "experiment.recommend_source_unfinished",
                "only a completed evaluation run can be a recommendation source",
                {"status": run.status},
                status_code=409,
            )
        if not run.batch_eval_id:
            # A window-scoped run that never started a batch has no ARN to pin to.
            raise AppError(
                "experiment.recommend_source_no_batch",
                "the selected evaluation run has no batch evaluation to read",
                status_code=400,
            )
        batch_id, mode, sessions = run.batch_eval_id, run.mode, len(run.session_ids or [])
    finally:
        db.close()

    try:
        detail = ac.get_batch_evaluation(data_client(workspace), batch_id=batch_id)
    except Exception as exc:
        raise AppError(
            "experiment.recommend_source_unreadable",
            "the selected run's batch evaluation could not be read from AWS",
            {"batch_eval_id": batch_id, "aws_error": f"{type(exc).__name__}: {exc}"},
            status_code=502,
        ) from exc
    arn = detail.get("batchEvaluationArn")
    if not arn:
        raise AppError(
            "experiment.recommend_source_no_arn",
            "the selected run's batch evaluation reported no ARN",
            {"batch_eval_id": batch_id},
            status_code=502,
        )
    # The batch's own results stream — where a 3rd-party provider reads the
    # per-session scores/explanations from (the AgentCore job reads via the ARN).
    cw = (detail.get("outputConfig") or {}).get("cloudWatchConfig") or {}
    source = {
        "kind": "batch_evaluation",
        "run_id": run_id,
        "batch_eval_id": batch_id,
        "batch_evaluation_arn": str(arn),
        "run_mode": mode,
        "session_count": sessions,
    }
    if cw.get("logGroupName") and cw.get("logStreamName"):
        source["results_log_group"] = cw["logGroupName"]
        source["results_log_stream"] = cw["logStreamName"]
    return source


def stage_recommend(
    exp_id: str,
    agent: dict[str, Any],
    workspace: WorkspaceContext,
    progress: Progress = _noop,
    types: tuple[str, ...] = REC_TYPES,
    tools: dict[str, str] | None = None,
    source: dict[str, Any] | None = None,
    provider: str | None = None,
    model_id: str | None = None,
) -> dict[str, Any]:
    data = data_client(workspace)
    # recommendations read past production traffic: a gated agent's is on `live`
    endpoint = agent.get("telemetry_endpoint") or "DEFAULT"
    log_group = f"/aws/bedrock-agentcore/runtimes/{agent['resource_id']}-{endpoint}"
    log_group_arns = [
        ac.to_log_group_arn(log_group, workspace.region, workspace.account_id),
        ac.to_log_group_arn("aws/spans", workspace.region, workspace.account_id),
    ]
    service_names = [f"{agent['runtime_name']}.{endpoint}"]
    current_prompt = agent["system_prompt"]
    out: dict[str, Any] = {}

    # Which traces this recommendation read. Recorded for BOTH paths — "which source
    # was used" is unanswerable after the fact if only the non-default case is stored.
    pinned_arn = (source or {}).get("batch_evaluation_arn") or None
    out["trace_source"] = dict(source) if pinned_arn else {
        "kind": "cloudwatch",
        "lookback_days": ac.RECOMMEND_LOOKBACK_DAYS,
    }
    # A pinned source replaces the window for BOTH generators — a recommendation that
    # read the pinned sessions for the prompt but a 7-day window for the tool
    # descriptions would not be "only that job's sessions" in any useful sense. The
    # prompt job reads the batch itself; the tool job refuses a batch source (live
    # ValidationException 2026-09-30), so it gets the same run's sessions' spans
    # inline instead (resolved lazily, only when tools are recommended).
    window_args: dict[str, Any] = {
        "log_group_arns": log_group_arns, "service_names": service_names,
    }
    trace_args: dict[str, Any] = (
        {"batch_evaluation_arn": pinned_arn} if pinned_arn else window_args
    )

    # regeneration is now a first-class flow — job names get a per-run suffix
    # so a re-run never collides with the job an earlier run created
    run_tag = uuid.uuid4().hex[:6]

    provider_id = provider or rec_providers.DEFAULT_PROVIDER
    # the types a 3rd-party provider takes over; everything else keeps its
    # AgentCore generator. Empty for the default provider ⇒ the path below is
    # exactly the pre-provider code.
    mine: tuple[str, ...] = ()
    if provider_id != rec_providers.DEFAULT_PROVIDER:
        supported = rec_providers.get_provider(provider_id).supports
        mine = tuple(t for t in types if t in supported)
    if mine:
        # one provider call covers every type it supports (one reflection can
        # revise the instruction and the tool descriptions together); it writes
        # the same keys the AWS jobs do, plus provider attribution
        out.update(
            _third_party_prompt_recommendation(
                exp_id, agent, workspace, progress,
                provider_id=provider_id, model_id=model_id, source=source or {},
                # the DISCOVERED set is authoritative for a provider component —
                # the bundle overlay can only change tools it knows, so a caller's
                # `recommend_tools` is ignored here (it keeps its meaning on the
                # AgentCore branch below)
                components=mine, tools=agent.get("tools") or {},
            )
        )
    if "system_prompt" in types and "system_prompt" not in mine:
        progress(
            "generating system-prompt recommendation from "
            + ("the selected evaluation run…" if pinned_arn else "recent traces…")
        )
        sp = ac.start_system_prompt_recommendation(
            data,
            name=f"exp_{exp_id[:8]}_sp_{run_tag}",
            system_prompt=current_prompt,
            **trace_args,
        )
        sp_result = ac.poll_recommendation(
            data, recommendation_id=sp["recommendationId"], max_polls=45
        )
        sp_payload = sp_result.get("recommendationResult", {}).get(
            "systemPromptRecommendationResult", {}
        )
        sp_status = sp_result.get("status") or ""
        sp_out = sp_payload.get("recommendedSystemPrompt") or ""
        if sp_status == "COMPLETED" and sp_out:
            out.update(
                system_prompt_status=sp_status,
                recommended_prompt=sp_out[:REC_PROMPT_MAX_CHARS],
                explanation=sp_payload.get("explanation", "")[:600],
            )
        else:
            # a job AWS did not complete (safety-filter ValidationException,
            # too few traces, …) has no recommendation — never substitute
            # invented text for it, or the failure reads as a success
            # downstream (bundles/A-B would run on text no optimizer produced)
            out.update(
                system_prompt_status=sp_status or "FAILED",
                system_prompt_error=kept_reason(
                    ac.recommendation_error(sp_payload, sp_status), 300),
            )

    if "tool_descriptions" in types and "tool_descriptions" not in mine:
        # the optimizer improves descriptions for the tools it is handed —
        # they must be the agent's real tools, or it has nothing to match
        # against in the traces
        analyzed = tools or agent.get("tools") or {}
        out["analyzed_tools"] = analyzed
        if not analyzed:
            out["tool_status"] = "no-tools"
            out["tool_descriptions"] = {}
        else:
            try:
                tool_trace_args = window_args
                if pinned_arn:
                    progress("reading the selected evaluation run's session spans…")
                    tool_trace_args = {
                        "session_spans": _source_run_spans(source or {}, workspace)
                    }
                progress("generating tool-description recommendation…")
                suggestions, status, err = _run_tool_recommendation(
                    data, exp_id, run_tag, analyzed, tool_trace_args,
                )
                # the job rejects the WHOLE tool list when any listed tool is
                # absent from the sampled traces (live-verified
                # ValidationException) — retry once with only traced tools
                missing = ac.tools_not_in_traces(err)
                remaining = {k: v for k, v in analyzed.items()
                             if k not in missing}
                if status != "COMPLETED" and missing and remaining:
                    progress("retrying without tools absent from traces: "
                             f"{sorted(missing)}…")
                    out["analyzed_tools"] = remaining
                    suggestions, status, err = _run_tool_recommendation(
                        data, exp_id, f"{run_tag}r", remaining, tool_trace_args,
                    )
                if status == "COMPLETED":
                    out["tool_status"] = "COMPLETED"
                    out["tool_descriptions"] = suggestions
                else:
                    out["tool_status"] = "error"
                    out["tool_error"] = kept_reason(
                        err or f"recommendation job ended {status}", 300)
                    out["tool_descriptions"] = {}
            except Exception as exc:
                out["tool_status"] = "error"
                out["tool_error"] = kept_reason(f"{type(exc).__name__}: {exc}", 200)
                out["tool_descriptions"] = {}

    return out


def _source_run_spans(
    source: dict[str, Any], workspace: WorkspaceContext
) -> list[dict[str, Any]]:
    """The pinned evaluation run's session spans — the tool job's exact scope."""
    from app.evaluation.recommendations import run_spans

    db = SessionLocal()
    try:
        run = db.get(EvalRun, source.get("run_id"))
    finally:
        db.close()
    if run is None:
        raise RuntimeError("the selected evaluation run no longer exists")
    return run_spans(run, workspace)


def _third_party_prompt_recommendation(
    exp_id: str,
    agent: dict[str, Any],
    workspace: WorkspaceContext,
    progress: Progress,
    *,
    provider_id: str,
    model_id: str | None,
    source: dict[str, Any],
    transcript: rec_evidence.TranscriptFn | None = None,
    logs: Any = None,
    converse: Any = None,
    components: tuple[str, ...] = ("system_prompt",),
    tools: dict[str, str] | None = None,
    tool_turns: rec_evidence.ToolTurnsFn | None = None,
    tool_spans: rec_evidence.ToolSpansFn | None = None,
) -> dict[str, Any]:
    """Recommendation(s) from a registered non-AgentCore provider — the system
    prompt and/or the agent's own tool descriptions, per ``components``.

    Evidence is the pinned run's own batch-evaluation results stream joined
    with each session's transcript; the router already guaranteed a pinned
    source for providers that need one. Returns the artifact keys for the
    system-prompt type — COMPLETED with a prompt, or FAILED with a reason and no
    prompt (never an invented one), exactly like the AWS job path.
    """
    prov = rec_providers.get_provider(provider_id)
    resolved_model = model_id or prov.default_model_id() or ""
    want_prompt = "system_prompt" in components
    want_tools = "tool_descriptions" in components
    own_tools = dict(tools or {})
    attribution: dict[str, Any] = {}
    if want_prompt:
        attribution.update(provider=prov.id, provider_model_id=resolved_model)
    if want_tools:
        attribution.update(
            tool_provider=prov.id, tool_provider_model_id=resolved_model,
            analyzed_tools=own_tools,
        )

    def _failed(reason: str) -> dict[str, Any]:
        reason = kept_reason(reason, 300)
        out: dict[str, Any] = dict(attribution)
        if want_prompt:
            out.update(system_prompt_status="FAILED", system_prompt_error=reason)
        if want_tools:
            out.update(tool_status="error", tool_error=reason, tool_descriptions={})
        return out

    log_group, log_stream = source.get("results_log_group"), source.get("results_log_stream")
    if not (log_group and log_stream):
        return _failed("the selected run's batch evaluation has no results log stream to read")
    settings = get_settings()
    db = SessionLocal()
    try:
        run = db.get(EvalRun, source.get("run_id") or "")
        agent_row = db.get(Agent, agent.get("id") or "")
        extra_feedback = []
        if run is not None and run.mode == "insights":
            extra_feedback = rec_evidence.insight_feedback(run.insights)
        elif run is not None:
            snapshot = batch_findings(run, workspace=workspace)
            extra_feedback = rec_evidence.failure_analysis_feedback(snapshot["findings"])
        progress("collecting evidence from the selected evaluation run…")
        started_at = run.created_at if run is not None else None
        if want_tools:
            # tool evidence: content-log calls/results + spans (names, the
            # description the model saw); injected stubs win in tests
            tool_turns = tool_turns or rec_evidence.default_tool_turns(
                workspace, agent_row, started_at
            )
            tool_spans = tool_spans or rec_evidence.default_tool_spans(workspace, started_at)
        else:
            tool_turns = tool_spans = None
        evidence, stats = rec_evidence.collect_evidence(
            workspace=workspace,
            log_group=str(log_group),
            log_stream=str(log_stream),
            transcript=transcript or rec_evidence.default_transcript(db, workspace, agent_row),
            max_sessions=settings.prompt_opt_max_sessions,
            logs=logs,
            progress=progress,
            tool_turns=tool_turns,
            tool_spans=tool_spans,
        )
    finally:
        db.close()
    result = prov.optimize(
        OptimizeRequest(
            current_prompt=agent.get("system_prompt") or "",
            agent=agent,
            trace_source=source,
            evidence=evidence,
            stats=stats,
            model_id=resolved_model,
            workspace=workspace,
            max_chars=REC_PROMPT_MAX_CHARS,
            extra_feedback=extra_feedback,
            max_tokens=settings.prompt_opt_max_tokens,
            components=components,
            tools=own_tools,
        ),
        progress,
        converse=converse,
    )
    out: dict[str, Any] = dict(attribution)
    if want_prompt:
        # the prompt's meta; the tool component's counters live in tool_provider_meta
        out["provider_meta"] = {
            k: v for k, v in result.meta.items() if not k.startswith("tool_")
        }
        if result.status == "COMPLETED" and result.recommended_prompt:
            out["system_prompt_status"] = "COMPLETED"
            out["recommended_prompt"] = result.recommended_prompt
            out["explanation"] = result.explanation
        else:
            out["system_prompt_status"] = "FAILED"
            out["system_prompt_error"] = kept_reason(
                result.error or "provider produced no prompt", 300)
    if want_tools:
        out["tool_provider_meta"] = {
            k: v for k, v in result.meta.items()
            if k.startswith("tool_") or k in (
                "evidence_sessions", "evidence_records", "sessions_with_tool_calls",
                "latency_ms", "calls",
            )
        }
        out["tool_status"] = result.tool_status or "error"
        out["tool_descriptions"] = result.tool_descriptions or {}
        if result.tool_status == "COMPLETED":
            if result.tool_explanation:
                out["tool_explanation"] = result.tool_explanation
        else:
            out["tool_error"] = kept_reason(
                result.tool_error or result.error
                or "provider produced no tool descriptions", 300)
    return out


def recommendation_attribution(rec: dict[str, Any] | None) -> str | None:
    """`"<provider> · <model>"` for a non-AgentCore recommendation, else None."""
    rec = rec or {}
    # either component may carry the attribution; the prompt's wins when both do
    provider = rec.get("provider") or rec.get("tool_provider")
    if not provider or provider == rec_providers.DEFAULT_PROVIDER:
        return None
    model = rec.get("provider_model_id") or rec.get("tool_provider_model_id")
    return f"{provider} · {model}" if model else str(provider)


def _run_tool_recommendation(
    data: Any, exp_id: str, tag: str, tools: dict[str, str],
    trace_args: dict[str, Any],
) -> tuple[dict[str, str], str, str]:
    """One tool-description job → (suggestions, job status, error text).

    ``trace_args`` is whatever ``recommendation_traces`` needs — either the
    log-group/service-name pair or a pinned run's ``session_spans`` — so both
    generators in one RECOMMEND always read the same sessions.
    """
    td = ac.start_tool_description_recommendation(
        data,
        name=f"exp_{exp_id[:8]}_td_{tag}",
        tools=[{"toolName": k, "description": v} for k, v in tools.items()],
        **trace_args,
    )
    result = ac.poll_recommendation(
        data, recommendation_id=td["recommendationId"], max_polls=30
    )
    payload = result.get("recommendationResult", {}).get(
        "toolDescriptionRecommendationResult", {}
    )
    suggestions: dict[str, str] = {}
    for tool in payload.get("tools", []):
        name = tool.get("toolName", "")
        desc = tool.get("recommendedToolDescription", "")
        if name and desc:
            suggestions[name] = desc
    err = payload.get("errorMessage") or ""
    if payload.get("errorCode"):
        err = f"{payload['errorCode']}: {err}" if err else str(payload["errorCode"])
    return suggestions, result.get("status") or "COMPLETED", err


def system_prompt_rec_failed(rec: dict[str, Any]) -> bool:
    """True when the stored system-prompt recommendation is a failed one.

    A row carrying neither key never ran the prompt generator (tool-only run)
    or predates the status field — both count as not-failed, so old rows and
    tool-description-only experiments keep accepting as before.
    """
    status = rec.get("system_prompt_status")
    if status is None and not rec.get("system_prompt_error"):
        return False
    return status != "COMPLETED" or not rec.get("recommended_prompt")


DEFAULT_TOOL_DESCS = {"calculator": "Evaluate a basic arithmetic expression"}

# strands-builder SB-1: the spec settings the generated Strands runtime also reads
# from the config bundle per request (same keys), so an experiment can compare them
BUNDLE_CONFIG_KEYS = ("model_params", "conversation", "few_shot_examples", "prompt_variables")


def bundle_config(spec: dict[str, Any]) -> dict[str, Any]:
    """The agent's own SB-1 bundle settings — only the ones it sets."""
    return {key: spec[key] for key in BUNDLE_CONFIG_KEYS if spec.get(key)}


def _create_bundle(
    control: Any, *, extra_config: dict[str, Any] | None = None, **kwargs: Any,
) -> dict[str, Any]:
    """`ac.create_configuration_bundle`, plus the SB-1 keys beside the system
    prompt and tools in the agent's configuration (none set: the same request)."""
    if not extra_config:
        return ac.create_configuration_bundle(control, **kwargs)
    return control.create_configuration_bundle(
        bundleName=kwargs["bundle_name"],
        description=kwargs.get("description") or kwargs["bundle_name"],
        components={kwargs["agent_arn"]: {"configuration": {
            **extra_config,
            "system_prompt": kwargs["system_prompt"],
            "tools": {name: {"description": description}
                      for name, description in kwargs["tool_descriptions"].items()},
        }}},
        commitMessage=kwargs["commit_message"],
        clientToken=str(uuid.uuid4()),
    )


def create_bundle_idempotent(control: Any, **kwargs: Any) -> dict[str, Any]:
    """create_configuration_bundle with conflict-adopt — a retried bundles
    action after a partial failure must re-use the bundle it already made.
    ``extra_config`` carries the SB-1 keys (``BUNDLE_CONFIG_KEYS``)."""
    try:
        return _create_bundle(control, **kwargs)
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        name = kwargs["bundle_name"]
        match = None
        token: str | None = None
        while match is None:
            page = control.list_configuration_bundles(
                **({"nextToken": token} if token else {})
            )
            match = next((b for b in page.get("bundles", [])
                          if b.get("bundleName") == name), None)
            token = page.get("nextToken")
            if match is None and not token:
                raise
        detail = control.get_configuration_bundle(bundleId=match["bundleId"])
        return {"bundleId": match["bundleId"],
                "bundleArn": match.get("bundleArn"),
                "versionId": detail.get("versionId")}


def stage_bundles(
    exp_id: str, agent: dict[str, Any], treatment_prompt: str,
    workspace: WorkspaceContext,
    treatment_tool_descs: dict[str, str] | None = None,
    attribution: str | None = None,
    treatment_config: dict[str, Any] | None = None,
) -> dict:
    control = control_client(workspace)
    current_prompt = agent["system_prompt"]
    # control mirrors production: the agent's own tool descriptions; treatment
    # overlays the accepted edits on that same base
    current_descs = agent.get("tools") or DEFAULT_TOOL_DESCS
    # SB-1 settings likewise: control carries the agent's own, treatment overlays
    # its overrides (`BUNDLE_CONFIG_KEYS` only) on them
    current_config = dict(agent.get("bundle_config") or {})
    overrides = {k: v for k, v in (treatment_config or {}).items() if k in BUNDLE_CONFIG_KEYS}
    control_bundle = create_bundle_idempotent(
        control,
        agent_arn=agent["arn"],
        bundle_name=f"exp_{exp_id[:8]}_control",
        system_prompt=current_prompt,
        tool_descriptions=current_descs,
        commit_message="control — current production config",
        extra_config=current_config,
    )
    treatment_bundle = create_bundle_idempotent(
        control,
        agent_arn=agent["arn"],
        bundle_name=f"exp_{exp_id[:8]}_treatment",
        system_prompt=treatment_prompt,
        tool_descriptions={**current_descs, **(treatment_tool_descs or {})},
        extra_config={**current_config, **overrides},
        # who produced the treatment text is part of the bundle's own history
        commit_message="treatment — accepted recommendation"
        + (f" ({attribution})" if attribution else ""),
    )
    return {
        "control": {
            "bundle_id": control_bundle.get("bundleId"),
            "arn": control_bundle.get("bundleArn"),
            "version": control_bundle.get("versionId") or "1",
        },
        "treatment": {
            "bundle_id": treatment_bundle.get("bundleId"),
            "arn": treatment_bundle.get("bundleArn"),
            "version": treatment_bundle.get("versionId") or "1",
        },
    }


def create_runtime_target_idempotent(
    control: Any, gateway_id: str, name: str, agent_arn: str,
    qualifier: str = "DEFAULT",
) -> str:
    """Create (or adopt on conflict) an http-runtime gateway target.

    ``qualifier`` selects the runtime endpoint the target fronts — DEFAULT
    (auto-follows latest) by default; a named endpoint pins a version, which
    the target-based canary uses for its stable/treatment variant pair.
    """
    try:
        target = control.create_gateway_target(
            gatewayIdentifier=gateway_id,
            name=name,
            targetConfiguration={
                "http": {"agentcoreRuntime": {"arn": agent_arn, "qualifier": qualifier}}
            },
            credentialProviderConfigurations=[{"credentialProviderType": "GATEWAY_IAM_ROLE"}],
            clientToken=str(uuid.uuid4()),
        )
        target_id = target["targetId"]
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        items = control.list_gateway_targets(gatewayIdentifier=gateway_id).get("items", [])
        target_id = next(t["targetId"] for t in items if t.get("name") == name)
    for _ in range(30):
        detail = control.get_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
        if detail.get("status") == "READY":
            return target_id
        _sleep(5)
    raise TimeoutError(f"target {name} not READY")


def create_online_eval_idempotent(
    control: Any, *, name: str, log_group: str, service_name: str, role_arn: str,
    evaluators: Sequence[str] | None = None,
) -> dict[str, Any]:
    try:
        return control.create_online_evaluation_config(
            onlineEvaluationConfigName=name,
            description=f"Launchpad experiment online eval · {name}",
            dataSourceConfig={
                "cloudWatchLogs": {
                    "logGroupNames": [log_group],
                    "serviceNames": [service_name],
                }
            },
            evaluators=[
                {"evaluatorId": e}
                for e in (evaluators or ONLINE_EVAL_DEFAULT)
            ],
            rule={
                "samplingConfig": {"samplingPercentage": 100.0},
                "sessionConfig": {"sessionTimeoutMinutes": 2},
            },
            evaluationExecutionRoleArn=role_arn,
            enableOnCreate=True,
            clientToken=str(uuid.uuid4()),
        )
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        configs = control.list_online_evaluation_configs().get("onlineEvaluationConfigs", [])
        return next(
            c for c in configs if c.get("onlineEvaluationConfigName") == name
        )


def find_experiment_gateway(control: Any) -> dict[str, Any] | None:
    """Return the live shared experiment Gateway detail without creating it."""
    items = control.list_gateways(maxResults=100).get("items", [])
    summary = next((g for g in items if g.get("name") == EXP_GATEWAY_NAME), None)
    if summary is None:
        return None
    return control.get_gateway(gatewayIdentifier=summary["gatewayId"])


def ensure_experiment_gateway(
    control: Any,
    workspace: WorkspaceContext,
    progress: Progress = _noop,
) -> dict[str, Any]:
    """Create or adopt the shared experiment Gateway and wait until READY."""
    progress("creating experiment gateway…")
    try:
        gateway = control.create_gateway(
            name=EXP_GATEWAY_NAME,
            description="Launchpad experiment gateway (A/B routing)",
            authorizerType="AWS_IAM",
            roleArn=workspace.resources["gateway_role_arn"],
            clientToken=str(uuid.uuid4()),
        )
        gateway_id = gateway["gatewayId"]
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        existing = find_experiment_gateway(control)
        if existing is None:
            raise
        gateway_id = existing["gatewayId"]

    progress("waiting for gateway READY…")
    for _ in range(30):
        detail = control.get_gateway(gatewayIdentifier=gateway_id)
        if detail.get("status") == "READY":
            return {
                "gateway_id": gateway_id,
                "gateway_arn": detail["gatewayArn"],
                "gateway_url": detail["gatewayUrl"],
            }
        _sleep(5)
    raise TimeoutError(f"gateway {gateway_id} not READY")


def list_ab_tests(data: Any) -> list[dict[str, Any]]:
    """List every A/B test, following the preview API's nextToken pagination."""
    tests: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        response = (
            data.list_ab_tests(nextToken=token)
            if token
            else data.list_ab_tests()
        )
        tests.extend(response.get("abTests", []))
        token = response.get("nextToken")
        if not token:
            return tests


_ARM_NAME_RE = re.compile(r"^(exp|can)_([A-Za-z0-9]+)_", re.IGNORECASE)


def _other_project_test(name: str) -> bool:
    """An `exp_<id8>_…` / `can_<id8>_…` A/B test whose experiment or canary belongs
    to another project than the current one (the shared gateway is workspace-wide)."""
    m = _ARM_NAME_RE.match(name)
    if m is None or current_project() is None:
        return False
    model = Experiment if m.group(1).lower() == "exp" else RuntimeCanary
    id8 = m.group(2)
    db = SessionLocal()
    try:
        def owner() -> str | None:
            return db.scalar(select(model.id).where(
                func.lower(model.id).startswith(id8.lower(), autoescape=True)).limit(1))

        if owner() is not None:
            return False  # the current project's own
        with project_context(None):
            return owner() is not None
    finally:
        db.close()


def assert_gateway_available(
    gateway_arn: str,
    data: Any,
    *,
    own_test_name: str | None = None,
) -> None:
    """Reject a foreign active A/B test on the shared Gateway."""
    active = [
        test
        for test in list_ab_tests(data)
        if test.get("gatewayArn") == gateway_arn
        and test.get("executionStatus") != "STOPPED"
        and (
            own_test_name is None
            or str(test.get("name", "")).lower() != own_test_name.lower()
        )
    ]
    if active:
        raise AppError(
            "experiment.gateway_busy",
            "the shared experiment Gateway already has an active A/B test",
            {
                "gateway_arn": gateway_arn,
                "active_tests": [
                    {
                        "id": test.get("abTestId"),
                        "name": test.get("name"),
                        "execution_status": test.get("executionStatus"),
                    }
                    if not _other_project_test(str(test.get("name") or ""))
                    # another project's test: busy, but not named
                    else {"id": None, "name": None,
                          "execution_status": test.get("executionStatus")}
                    for test in active
                ],
            },
            status_code=409,
        )


def assert_shared_gateway_available(
    workspace: WorkspaceContext,
    *,
    own_test_name: str | None = None,
    control: Any | None = None,
    data: Any | None = None,
) -> None:
    """Read-only preflight used before an action starts AWS mutation."""
    gateway = find_experiment_gateway(control or control_client(workspace))
    if gateway is not None:
        assert_gateway_available(
            gateway["gatewayArn"],
            data or data_client(workspace),
            own_test_name=own_test_name,
        )


def stage_gateway(
    exp_id: str, agent: dict[str, Any], workspace: WorkspaceContext,
    progress: Progress = _noop,
    evaluators: Sequence[str] | None = None,
) -> dict[str, Any]:
    control = control_client(workspace)
    gateway = ensure_experiment_gateway(control, workspace, progress)
    gateway_id = gateway["gateway_id"]

    target_v1 = f"exp{exp_id[:6]}v1"
    progress("creating v1 runtime target…")
    target_id = create_runtime_target_idempotent(control, gateway_id, target_v1, agent["arn"])
    log_group = f"/aws/bedrock-agentcore/runtimes/{agent['resource_id']}-DEFAULT"
    chosen = normalize_online_evaluators(evaluators, control)
    progress(f"creating online evaluation config ({len(chosen)} evaluators)…")
    online_eval = create_online_eval_idempotent(
        control,
        name=f"exp_{exp_id[:8]}_oe1",
        log_group=log_group,
        service_name=f"{agent['runtime_name']}.DEFAULT",
        role_arn=workspace.resources["execution_role_arn"],
        evaluators=chosen,
    )
    return {
        **gateway,
        "target_v1": target_v1,
        "target_id_v1": target_id,
        "online_eval_arn": online_eval.get("onlineEvaluationConfigArn"),
        "online_eval_id": online_eval.get("onlineEvaluationConfigId"),
        # what the two arms are scored on — a claimed pre-existing config keeps
        # its own set, so this records the request, not a re-read from AWS
        "online_evaluators": chosen,
    }


def stage_abtest(
    exp_id: str, gateway_art: dict, bundle_art: dict, workspace: WorkspaceContext
) -> dict[str, Any]:
    data = data_client(workspace)
    test_name = f"exp_{exp_id[:8]}_bundle"
    assert_gateway_available(
        gateway_art["gateway_arn"], data, own_test_name=test_name
    )
    variants = ac.config_bundle_variants(
        bundle_art["control"]["arn"],
        bundle_art["control"]["version"],
        bundle_art["treatment"]["arn"],
        bundle_art["treatment"]["version"],
    )
    try:
        response = ac.create_ab_test(
            data,
            name=test_name,
            gatewayArn=gateway_art["gateway_arn"],
            roleArn=workspace.resources["execution_role_arn"],
            enableOnCreate=True,
            evaluationConfig={"onlineEvaluationConfigArn": gateway_art["online_eval_arn"]},
            variants=variants,
        )
    except Exception as exc:
        if not _is_conflict(exc):
            raise
        response = next(
            (
                test
                for test in list_ab_tests(data)
                if str(test.get("name", "")).lower() == test_name.lower()
            ),
            None,
        )
        if response is None:
            assert_gateway_available(
                gateway_art["gateway_arn"], data, own_test_name=test_name
            )
            raise
    return {"ab_test_id": response.get("abTestId"), "variants": variants}


def send_gateway_traffic(
    gateway_url: str, target: str, prompts: list[str],
    workspace: WorkspaceContext,
    poster: Any = None, signer: Any = None, progress: Progress = _noop,
    concurrency: int | None = None, user_id: str = TRAFFIC_USER_ID,
    path_suffix: str = "/invocations",
    body_for: Callable[[str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """SigV4 POST each prompt through the experiment gateway (A/B routes them).

    ``path_suffix`` / ``body_for`` default to the Runtime target contract
    (``/<target>/invocations`` + ``{prompt, sessionId}``); a Harness canary's
    passthrough targets take ``/<target>`` and the InvokeHarness body instead.

    Prompts go out **concurrently**, at most ``TRAFFIC_MAX_CONCURRENCY`` in
    flight, because each prompt is an independent session: its ``uuid4`` session
    id is pinned into the sticky runtime-session header, so one prompt is one
    session is one arm and the 50/50 split happens *across* prompts. Nothing is
    shared between two sends, so the only thing concurrency changes is how long
    the stage takes (``ceil(N / workers)`` round trips instead of ``N``).

    Three properties the callers depend on:

    * ``progress`` is only ever called on **this** thread. It ends in a ledger
      write (``_update``), and ten worker threads writing the same SQLite row
      would contend for the writer lock; the workers therefore do HTTP and
      nothing else, while completions are consumed here.
    * ``session_ids`` is ordered by **input prompt order**, not completion order
      — the ids are minted before submission — so replaying one dataset twice
      yields comparable artifacts.
    * An *exception* (expired credentials, DNS, a request slower than
      ``TRAFFIC_REQUEST_TIMEOUT_S``) still propagates and fails the stage, as it
      did when this loop was serial: a fatal error must not be laundered into
      the ``failed`` count — note that this makes one too-slow prompt fail the
      whole send rather than costing one sample. The workers
      stop picking up new prompts as soon as one of them fails, so a bad
      credential does not fire N more doomed requests; requests already in
      flight finish and are joined first. Which error surfaces is decided by
      input order, not by which failure came back first.

    Every prompt carries the runtime user id header (``user_id``): the Gateway passes
    it on as ``runtimeUserId``, which is what gives the runtime a workload access
    token — without it an agent whose tools need an outbound Identity token (a
    converted twin's Gateway MCP client) errors on every session and the A/B test
    never gets a score.

    Non-200 responses keep counting into ``failed`` (the stage still succeeds).
    ``status_counts`` breaks those down by status code so a throttled run
    (``{"200": 47, "429": 3}``) is distinguishable from an agent error — keys are
    strings because the artifact round-trips through a JSON column, which would
    stringify int keys anyway.
    """
    url = f"{gateway_url.rstrip('/')}/{target}{path_suffix}"
    # (prompt, session_id) fixed up front: this is what makes the result order
    # independent of which request happens to come back first
    seeds = [(prompt, str(uuid.uuid4())) for prompt in prompts]
    if not seeds:
        return {"session_ids": [], "sent": 0, "failed": 0, "status_counts": {}}

    limit = get_settings().traffic_concurrency if concurrency is None else concurrency
    workers = max(1, min(int(limit), TRAFFIC_MAX_CONCURRENCY, len(seeds)))

    def send_one(prompt: str, session_id: str) -> int:
        body = (body_for(prompt, session_id) if body_for
                else {"prompt": prompt, "sessionId": session_id})
        response = sigv4_post(
            url,
            body,
            workspace,
            session_id=session_id,
            user_id=user_id,
            poster=poster,
            signer=signer,
            timeout=TRAFFIC_REQUEST_TIMEOUT_S,
        )
        return int(response.status_code)

    # Hand-rolled daemon workers rather than ThreadPoolExecutor: the executor's
    # threads are non-daemon and joined by an atexit hook, so a SIGTERM during a
    # send would hold the process open for a full request timeout. This
    # whole surface is deliberately daemon-threaded (see _spawn and
    # clear_stale_running_actions) — a restart kills in-flight work and the
    # startup sweep turns the stuck row into a retryable error.
    pending: queue.SimpleQueue[int] = queue.SimpleQueue()   # indices still to send
    finished: queue.SimpleQueue[int] = queue.SimpleQueue()  # indices reported back
    for index in range(len(seeds)):
        pending.put(index)
    # outcomes[i] is a status code, an exception, or _TRAFFIC_SKIPPED; only ever
    # written by the one worker that owns index i, so no lock is needed
    outcomes: list[Any] = [None] * len(seeds)
    abort = threading.Event()

    def worker() -> None:
        while True:
            try:
                index = pending.get_nowait()
            except queue.Empty:
                return
            try:
                if abort.is_set():
                    outcomes[index] = _TRAFFIC_SKIPPED
                else:
                    outcomes[index] = send_one(*seeds[index])
            except BaseException as exc:  # re-raised by the caller, in order
                outcomes[index] = exc
                abort.set()  # one fatal error stops the prompts not yet started
            finally:
                # unconditional: the caller waits for exactly one report per
                # index, so a swallowed report would hang the stage
                finished.put(index)

    threads = [
        threading.Thread(target=worker, daemon=True, name=f"exp-traffic-{i}")
        for i in range(workers)
    ]
    for thread in threads:
        thread.start()
    sent_ok = live_failed = 0
    for _ in range(len(seeds)):
        if outcomes[finished.get()] == 200:
            sent_ok += 1
        else:
            live_failed += 1
        progress(f"sent {sent_ok}/{len(seeds)} ({live_failed} failed)")
    for thread in threads:
        thread.join()

    for outcome in outcomes:
        # first failure in INPUT order, so the surfaced error does not depend on
        # which request happened to come back first
        if isinstance(outcome, BaseException):
            raise outcome

    session_ids: list[str] = []
    failed = 0
    status_counts: dict[str, int] = {}
    for (_, session_id), status in zip(seeds, outcomes, strict=True):
        status_counts[str(status)] = status_counts.get(str(status), 0) + 1
        if status == 200:
            session_ids.append(session_id)
        else:
            failed += 1
    return {
        "session_ids": session_ids, "sent": len(session_ids), "failed": failed,
        "status_counts": status_counts,
    }


def metric_evaluator_id(metric: dict[str, Any]) -> str:
    """The evaluator id a normalized metric belongs to: the tail of its evaluator ARN
    (``…:evaluator/<id>``) or its bare id / label."""
    return str(metric.get("evaluatorId") or metric.get("label") or "").rsplit("/", 1)[-1]


def compute_verdict(
    metrics: list[dict[str, Any]], min_n: int = 3, *, primary: str | None = None,
) -> dict[str, Any]:
    """Honest small-n verdict from normalized A/B metrics.

    With ``primary`` set, that ONE evaluator decides (see :func:`_primary_verdict`);
    every other metric is reference only. Without it, the aggregate below decides.

    Evaluators do not all point the same way: ``Builtin.Refusal`` and the other
    penalty scores are better *lower*, so each raw ``t_mean - c_mean`` is
    oriented by :func:`ac.evaluator_polarity` before it is averaged. ``avg_delta``
    is therefore polarity-normalized — positive always favours treatment,
    whatever the evaluator measures — and custom judges count as higher-is-better
    (AWS exposes no direction for them).

    The average is weighted by ``min`` of the two arms' sample sizes: a delta is
    only as trustworthy as its smaller arm, so an evaluator that produced two
    scores no longer outvotes one that produced forty.

    ``min_n`` gates EACH arm, not the two together: a weighted 90/10 split once gave
    47 control and 2 treatment sessions, which passed a combined ``n >= 2 * min_n``
    and let the sign over 2 sessions decide (issue #298). An arm's count here is
    its largest ``sampleSize`` over the metrics that have means — every evaluator
    scores the same sessions, so summing would pass 2 sessions × 2 evaluators as 4.
    ``n`` stays the combined total (a console contract); ``n_control`` /
    ``n_treatment`` report the per-arm counts the gate used.
    """
    if not metrics:
        if primary is not None:
            return _primary_verdict(metrics, primary, min_n=min_n, avg_delta=None)
        return {"verdict": "insufficient-data", "reason": "no evaluator metrics yet"}
    weighted_delta = 0.0
    weight_total = 0.0
    total_n = 0
    arm_n = {"control": 0, "treatment": 0}
    significant = False
    for metric in metrics:
        polarity = ac.evaluator_polarity(
            metric.get("evaluatorId") or metric.get("label") or ""
        )
        control = metric.get("control", {})
        for variant in metric.get("variants", []):
            c_mean, t_mean = control.get("mean"), variant.get("mean")
            c_n = control.get("sampleSize") or 0
            v_n = variant.get("sampleSize") or 0
            total_n += c_n + v_n
            if c_mean is not None and t_mean is not None:
                # means with no reported sample size still carry evidence — keep
                # them in the average at unit weight rather than dropping them
                weight = float(min(c_n, v_n)) or 1.0
                weighted_delta += polarity * (t_mean - c_mean) * weight
                weight_total += weight
                arm_n["control"] = max(arm_n["control"], int(c_n))
                arm_n["treatment"] = max(arm_n["treatment"], int(v_n))
            if variant.get("isSignificant"):
                significant = True
    if primary is not None:
        avg = round(weighted_delta / weight_total, 4) if weight_total else None
        return _primary_verdict(metrics, primary, min_n=min_n, avg_delta=avg)
    if not weight_total:
        return {"verdict": "insufficient-data", "reason": "arms have no means yet"}
    avg_delta = weighted_delta / weight_total
    counts = {"n": total_n, "n_control": arm_n["control"], "n_treatment": arm_n["treatment"]}
    if min(arm_n.values()) < min_n:
        return {"verdict": "insufficient-n", "avg_delta": round(avg_delta, 4), **counts}
    winner = "treatment" if avg_delta > 0 else ("control" if avg_delta < 0 else "tie")
    return {
        "verdict": f"{winner}-wins" if winner != "tie" else "tie",
        "avg_delta": round(avg_delta, 4),
        **counts,
        "significant": significant,
    }


def _primary_verdict(
    metrics: list[dict[str, Any]], primary: str, *, min_n: int, avg_delta: float | None,
) -> dict[str, Any]:
    """The verdict of the primary evaluator alone: winner = the sign of its
    polarity-oriented delta, ``significant`` = its own test, ``n`` = its own samples.

    ``avg_delta`` (the all-evaluator aggregate) is kept for display only. A primary
    that produced no comparable means is ``insufficient-data`` — the other
    evaluators never stand in for it. Each arm needs ``min_n`` of the primary's own
    samples (``n_control`` / ``n_treatment``): 47 control scores cannot make up
    for 2 treatment ones."""
    base: dict[str, Any] = {"primary": primary}
    if avg_delta is not None:
        base["avg_delta"] = avg_delta
    metric = next((m for m in metrics if metric_evaluator_id(m) == primary), None)
    control = (metric or {}).get("control") or {}
    variant = next(iter((metric or {}).get("variants") or []), None) or {}
    c_mean, t_mean = control.get("mean"), variant.get("mean")
    if metric is None or c_mean is None or t_mean is None:
        return {**base, "verdict": "insufficient-data", "reason": "primary evaluator unscored",
                "n": 0}
    c_n, t_n = int(control.get("sampleSize") or 0), int(variant.get("sampleSize") or 0)
    delta = ac.evaluator_polarity(primary) * (t_mean - c_mean)
    base.update(primary_delta=round(delta, 4), n=c_n + t_n, n_control=c_n, n_treatment=t_n)
    if min(c_n, t_n) < min_n:
        return {**base, "verdict": "insufficient-n"}
    winner = "treatment" if delta > 0 else ("control" if delta < 0 else "tie")
    return {
        **base,
        "verdict": f"{winner}-wins" if winner != "tie" else "tie",
        "significant": bool(variant.get("isSignificant")),
    }


# ─── stepwise actions ────────────────────────────────────────────────────────
ASYNC_ACTIONS = frozenset(
    {
        "recommend", "gateway", "abtest", "traffic", "verdict", "promote",
        "cleanup",
    }
)

_ACTION_PREREQS: dict[str, tuple[str, str]] = {
    # action → (artifact that must exist, reason returned on 409)
    "accept": ("recommend", "run recommend first"),
    "gateway": ("bundles", "create the bundles first"),
    "abtest": ("gateway", "create the gateway first"),
    "traffic": ("abtest", "create the A/B test first"),
    "verdict": ("traffic", "send traffic first"),
    "promote": ("verdict", "wait for the verdict first"),
}


def stage_not_ready_reason(exp: Experiment, action: str) -> str | None:
    """None when the action's prerequisite artifact exists, else the reason."""
    if action == "bundles":
        rec = exp.artifacts.get("recommend") or {}
        # old auto-pipeline rows never wrote accepted_* — an existing bundles
        # artifact keeps their retry path open
        if rec.get("accepted_prompt") or "bundles" in exp.artifacts:
            return None
        return "accept a recommendation first"
    rule = _ACTION_PREREQS.get(action)
    if rule and rule[0] not in exp.artifacts:
        return rule[1]
    return None


def act_recommend(
    exp_id: str,
    progress: Progress,
    types: Sequence[str] | None = None,
    tools: dict[str, str] | None = None,
    source: dict[str, Any] | None = None,
    provider: str | None = None,
    model_id: str | None = None,
) -> None:
    exp = _get(exp_id)
    workspace = context_for_workspace(exp.workspace_id)
    sel = tuple(t for t in REC_TYPES if t in (types or REC_TYPES))
    rec = stage_recommend(
        exp_id,
        _agent_meta(exp, workspace),
        workspace,
        progress,
        types=sel,
        tools=tools,
        source=source,
        # only when chosen: the default path's call shape stays exactly as before
        **({"provider": provider} if provider else {}),
        **({"model_id": model_id} if model_id else {}),
    )
    # merge over the prior artifact: the type(s) just generated replace their
    # own keys; the other type's output and any earlier accept survive
    merged = dict(exp.artifacts.get("recommend") or {})
    for t in sel:
        for key in _REC_KEYS[t]:
            merged.pop(key, None)
    merged.update(rec)
    _update(exp_id, stage="recommend", artifact={"recommend": merged})


def action_accept(
    exp: Experiment, prompt: str, tool_descriptions: dict[str, str] | None
) -> dict[str, Any]:
    """Persist the (possibly user-edited) recommendation; unlocks bundles."""
    rec = dict(exp.artifacts.get("recommend") or {})
    rec["accepted_prompt"] = prompt[:REC_PROMPT_MAX_CHARS]
    if tool_descriptions is None:
        # absent ⇒ accept the recommended tool descriptions as-is (the same
        # accepted→recommended fallback the prompt has); an explicit {} means
        # "no tool changes" and is honoured. Found live: a scripted accept
        # without the field built a treatment bundle with the OLD descriptions.
        tool_descriptions = rec.get("tool_descriptions") or None
    if tool_descriptions is not None:
        rec["accepted_tool_descriptions"] = {
            str(k): str(v) for k, v in tool_descriptions.items()
        }
    # an edited accept still descends from the provider's seed — attribution
    # stays, but the edit is on record (either component)
    tools_edited = "accepted_tool_descriptions" in rec and (
        rec["accepted_tool_descriptions"] != (rec.get("tool_descriptions") or {})
    )
    rec["accepted_edited"] = (
        rec["accepted_prompt"] != (rec.get("recommended_prompt") or "") or tools_edited
    )
    _update(exp.id, stage="bundles", artifact={"recommend": rec})
    return rec


def action_bundles(exp: Experiment) -> dict[str, Any]:
    rec = exp.artifacts.get("recommend") or {}
    treatment_prompt = rec.get("accepted_prompt") or rec.get("recommended_prompt") or ""
    workspace = context_for_workspace(exp.workspace_id)
    attribution = recommendation_attribution(rec)
    result = stage_bundles(
        exp.id, _agent_meta(exp, workspace), treatment_prompt, workspace,
        rec.get("accepted_tool_descriptions"),
        # only for a 3rd-party recommendation — the AgentCore path is unchanged
        **({"attribution": attribution} if attribution else {}),
        # SB-1 settings the treatment changes (model params, conversation, …)
        **({"treatment_config": rec["accepted_config"]}
           if isinstance(rec.get("accepted_config"), dict) else {}),
    )
    _update(exp.id, stage="bundles", artifact={"bundles": result})
    return result


def act_gateway(
    exp_id: str, progress: Progress, evaluators: Sequence[str] | None = None
) -> None:
    exp = _get(exp_id)
    workspace = context_for_workspace(exp.workspace_id)
    result = stage_gateway(
        exp_id, _agent_meta(exp, workspace), workspace, progress,
        evaluators=evaluators,
    )
    _update(exp_id, stage="gateway", artifact={"gateway": result})


def act_abtest(exp_id: str, progress: Progress) -> None:
    exp = _get(exp_id)
    progress("creating config-bundle A/B test (50/50)…")
    result = stage_abtest(
        exp_id,
        exp.artifacts["gateway"],
        exp.artifacts["bundles"],
        context_for_workspace(exp.workspace_id),
    )
    _update(exp_id, stage="abtest", artifact={"abtest": result})


def resolve_traffic_prompts(dataset: Any) -> list[str]:
    """Extract sendable prompts from an EvalDataset (legacy/predefined only)."""
    return [prompt for _label, prompt in resolve_traffic_items(dataset)]


def resolve_traffic_items(dataset: Any) -> list[tuple[str, str]]:
    """``(scenario label, prompt)`` per sendable item — the label names a question
    in a paired verdict (``scenario_id``, else ``item_<n>``)."""
    if dataset.kind == "simulated":
        raise ValueError("simulated datasets need an actor loop — pick a "
                         "predefined or legacy prompt dataset")
    prompts: list[tuple[str, str]] = []
    for index, item in enumerate(dataset.items or []):
        if dataset.kind == "predefined":
            # a scenario's first user turn — reuse the eval replay extractor so
            # dict inputs ({"content"|"prompt": …}, imported JSON) unwrap the
            # same way here as when the dataset is replayed for evaluation
            # (normalized first: an input-only dynamic scenario is one turn)
            turn_prompts = [p for p in scenario_prompts(normalize_scenarios([item])[0])
                            if p.strip()]
            text = turn_prompts[0] if turn_prompts else ""
        else:
            text = str(item.get("prompt") or "")
        if text.strip():
            prompts.append((str(item.get("scenario_id") or f"item_{index + 1}"), text.strip()))
    if not prompts:
        raise ValueError("dataset has no usable prompts")
    return prompts


def act_traffic(
    exp_id: str, prompts: list[str], dataset_info: dict[str, str],
    progress: Progress,
) -> None:
    exp = _get(exp_id)
    gateway = exp.artifacts["gateway"]
    result = send_gateway_traffic(
        gateway["gateway_url"], gateway["target_v1"],
        prompts,
        context_for_workspace(exp.workspace_id),
        progress=progress,
    )
    result.update(dataset_info)
    _update(exp_id, stage="traffic", artifact={"traffic": result})


def act_verdict(exp_id: str, progress: Progress) -> None:
    exp = _get(exp_id)
    ab_test_id = exp.artifacts["abtest"]["ab_test_id"]
    data = data_client(context_for_workspace(exp.workspace_id))
    deadline = time.time() + 900
    metrics: list[dict[str, Any]] = []
    while True:
        result = ac.get_ab_test(data, ab_test_id=ab_test_id)
        metrics = ac.normalize_ab_results(result)
        if compute_verdict(metrics)["verdict"] not in ("insufficient-data",):
            break
        if time.time() >= deadline:
            break
        progress(f"aggregating · status {result.get('executionStatus', '?')} — "
                 "results take ~10–15 min after the last session")
        _sleep(45)
    verdict = compute_verdict(metrics)
    _update(exp_id, status="ready", stage="verdict",
            artifact={"verdict": {"metrics": metrics, **verdict}})


def _telemetry_endpoint(agent_row: Any) -> str:
    from app.evaluation.service import telemetry_endpoint

    return telemetry_endpoint(agent_row)


def start_experiment(
    agent_row: Any, workspace: WorkspaceContext, *, creator: creators.Creator | None = None
) -> Experiment:
    """Create the experiment row only — every stage waits for its action."""
    control = control_client(workspace)
    agent_meta = {
        "id": agent_row.id,
        "name": agent_row.name,
        "arn": agent_row.arn,
        "resource_id": agent_row.resource_id,
        "runtime_name": rt_name(control, agent_row.resource_id),
        "system_prompt": (agent_row.spec or {}).get("system_prompt", ""),
        "tools": discover_agent_tools(agent_row.spec or {}),
        "experiment_capability": experiment_capability(agent_row),
        # where this agent's production traffic is logged (`live` once gated)
        "telemetry_endpoint": _telemetry_endpoint(agent_row),
        "bundle_config": bundle_config(agent_row.spec or {}),
    }
    db = SessionLocal()
    try:
        exp = Experiment(
            workspace_id=agent_row.workspace_id,
            name=f"EXP-{agent_row.name[:20]}", agent_id=agent_row.id,
            agent_name=agent_row.name, artifacts={"agent_meta": agent_meta},
        )
        creators.stamp(exp, creator)
        db.add(exp)
        db.commit()
        exp_id = exp.id
    finally:
        db.close()
    return _get(exp_id)


def rt_name(control: Any, runtime_id: str) -> str:
    return control.get_agent_runtime(agentRuntimeId=runtime_id)["agentRuntimeName"]


# ─── explicit actions ────────────────────────────────────────────────────────
def update_weights_with_pause(data: Any, ab_test_id: str, variants: list[dict]) -> None:
    """Weights can only change while PAUSED/NOT_STARTED — pause, update, resume.

    The pause transition is asynchronous; wait for the status to actually flip
    before touching the variants.
    """
    ab = ac.get_ab_test(data, ab_test_id=ab_test_id)
    was_running = ab.get("executionStatus") == "RUNNING"
    if was_running:
        data.update_ab_test(abTestId=ab_test_id, executionStatus="PAUSED")
        for _ in range(30):
            if ac.get_ab_test(data, ab_test_id=ab_test_id).get(
                "executionStatus"
            ) == "PAUSED":
                break
            _sleep(3)
    ac.update_ab_test_weights(data, ab_test_id=ab_test_id, variants=variants)
    if was_running:
        data.update_ab_test(abTestId=ab_test_id, executionStatus="RUNNING")


def _stop_ab_test(
    data: Any,
    ab_test_id: str,
    progress: Progress,
    label: str = "A/B test",
) -> dict[str, Any]:
    current = ac.get_ab_test(data, ab_test_id=ab_test_id)
    if current.get("executionStatus") != "STOPPED":
        progress(f"stopping {label}…")
        data.update_ab_test(abTestId=ab_test_id, executionStatus="STOPPED")
    for _ in range(60):
        current = ac.get_ab_test(data, ab_test_id=ab_test_id)
        status = current.get("executionStatus")
        if status == "STOPPED":
            return current
        progress(f"waiting for A/B test to stop · status {status or '?'}")
        _sleep(3)
    raise TimeoutError(f"{label} {ab_test_id} did not reach STOPPED")


def _refuse_system_agent(agent_id: str | None, action: str) -> None:
    from app.system_agents.service import refuse_system_agent_id

    refuse_system_agent_id(agent_id, action)


def assert_experiment_promotable(exp: Experiment, *, allow_non_significant: bool) -> None:
    """Promote redeploys the agent in place, so the verdict must back it (F6).

    Mirrors the canary's `assert_verdict_allows`: control-wins and insufficient data
    never promote; a treatment win that is not significant, or a tie, promotes only
    with an explicit override the caller recorded.
    """
    verdict = exp.artifacts.get("verdict") or {}
    label = str(verdict.get("verdict") or "")
    if label == "control-wins":
        raise AppError(
            "experiment.verdict_blocked",
            "the control arm won — promoting the treatment would ship a worse version",
            status_code=409,
        )
    if not label or label.startswith("insufficient"):
        raise AppError(
            "experiment.verdict_blocked",
            "the A/B test has not produced a usable verdict yet",
            status_code=409,
        )
    strong = label == "treatment-wins" and verdict.get("significant") is True
    if not strong and not allow_non_significant:
        raise AppError(
            "experiment.verdict_not_significant",
            "the treatment did not win significantly — confirm the override to promote anyway",
            status_code=409,
        )


def _promotable_skills(agent_id: str) -> skill_paths.Checked:
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        if agent is None or agent.status == "deleted":
            raise RuntimeError("production agent no longer exists")
        return skill_paths.check(db, context_for_workspace(agent.workspace_id),
                                 agent.spec or {}, project_id=agent.project_id)
    finally:
        db.close()


def act_promote(exp_id: str, progress: Progress) -> dict[str, Any]:
    """Stop the A/B test, apply treatment defaults, and deploy in place."""
    # Before the status write and before the A/B test is touched.
    _refuse_system_agent(_get(exp_id).agent_id, "promote")
    checked = _promotable_skills(_get(exp_id).agent_id)
    _update(exp_id, status="ready")
    exp = _get(exp_id)
    data = data_client(context_for_workspace(exp.workspace_id))
    ab_test_id = exp.artifacts["abtest"]["ab_test_id"]
    stopped = _stop_ab_test(data, ab_test_id, progress)
    prior = exp.artifacts.get("promote") or {}
    attempt = {
        "ab_test_id": ab_test_id,
        "ab_test_status": stopped.get("executionStatus"),
        "stopped_at": _now(),
    }
    _update(
        exp_id,
        artifact={"promotion_attempt": attempt},
    )

    rec = exp.artifacts.get("recommend") or {}
    meta = exp.artifacts.get("agent_meta") or {}
    db = SessionLocal()
    try:
        agent = db.get(Agent, exp.agent_id)
        if agent is None or agent.status == "deleted":
            raise RuntimeError("production agent no longer exists")
        spec_data = dict(agent.spec or {})
        prompt = str(
            rec.get("accepted_prompt")
            or rec.get("recommended_prompt")
            or meta.get("system_prompt")
            or spec_data.get("system_prompt")
            or ""
        ).strip()
        accepted_tools = {
            str(name): str(description)
            for name, description in (
                rec.get("accepted_tool_descriptions") or {}
            ).items()
        }
        overrides = dict(spec_data.get("tool_description_overrides") or {})
        overrides.update(accepted_tools)
        spec_data.update({
            "name": agent.name,
            "method": agent.method,
            "system_prompt": prompt,
            "tool_description_overrides": overrides,
        })
        spec = AgentSpec(**memory_ownership.with_stored_long_term(spec_data))
        if spec.source_harness:
            bundle = dict(spec.code_bundle or {})
            if "main.py" not in bundle:
                raise RuntimeError("converted runtime bundle has no main.py")
            bundle["main.py"] = graft_config_bundle(
                bundle["main.py"],
                default_system_prompt=prompt,
                tool_description_overrides=overrides,
            )
            spec = spec.model_copy(update={"code_bundle": bundle})
        spec = spec.model_copy(update={"skills": checked.skills})
        skill_paths.remember(db, agent.workspace_id, agent.project_id, checked.prefixes)
        agent.spec = spec.model_dump()
        agent.status = "deploying"
        agent.error = None
        deployment, job = create_deployment(
            db, agent, mode="update", skip_register=True
        )
        deployment_id = deployment.id
        job_id = job.id
    finally:
        db.close()

    _update(
        exp_id,
        artifact={
            "promotion_attempt": {
                **attempt,
                "deployment_id": deployment_id,
                "job_id": job_id,
            }
        },
    )
    progress("deploying accepted treatment to the production runtime…")
    execute_deploy_job(job_id)
    db = SessionLocal()
    try:
        deployment = db.get(Deployment, deployment_id)
        job = db.get(Job, job_id)
        agent = db.get(Agent, exp.agent_id)
        if (
            deployment is None
            or job is None
            or agent is None
            or deployment.status != "succeeded"
            or job.status != "succeeded"
        ):
            detail = job.error if job is not None else "deployment ledger row missing"
            raise RuntimeError(f"production deployment failed: {detail}")
        agent_version = agent.version
    finally:
        db.close()

    result = {
        "ab_test_id": ab_test_id,
        "ab_test_status": "STOPPED",
        "agent_id": exp.agent_id,
        "deployment_id": deployment_id,
        "job_id": job_id,
        "agent_version": agent_version,
        "applied_system_prompt": True,
        "applied_tool_descriptions": sorted(accepted_tools),
        "completed_at": _now(),
    }
    if prior.get("after_weights"):
        result["prior_shift"] = dict(prior["after_weights"])
    _update(exp_id, status="promoted", stage="promote", artifact={"promote": result})
    return result


def act_cleanup(exp_id: str, progress: Progress = _noop) -> list[dict[str, str]]:
    """Tear down record-owned resources; keep the shared experiment Gateway."""
    exp = _get(exp_id)
    workspace = context_for_workspace(exp.workspace_id)
    control = control_client(workspace)
    data = data_client(workspace)
    artifacts = exp.artifacts
    progress("tearing down A/B tests, online evals, bundles, gateway targets…")
    ab_ids = [a for a in [
        (artifacts.get("abtest") or {}).get("ab_test_id"),
        (artifacts.get("canary") or {}).get("canary_ab_test_id"),
    ] if a]
    # resolve online-eval ids from the live listing by name prefix — the
    # artifact id can be stale after an idempotent adopt
    prefix = f"exp_{exp.id[:8]}_"
    online_evals = [
        c["onlineEvaluationConfigId"]
        for c in control.list_online_evaluation_configs().get(
            "onlineEvaluationConfigs", []
        )
        if str(c.get("onlineEvaluationConfigName", "")).startswith(prefix)
    ]
    bundles = [b for b in [
        ((artifacts.get("bundles") or {}).get("control") or {}).get("bundle_id"),
        ((artifacts.get("bundles") or {}).get("treatment") or {}).get("bundle_id"),
    ] if b]
    gateway = artifacts.get("gateway") or {}
    targets = [t for t in [gateway.get("target_id_v1"),
                           (artifacts.get("canary") or {}).get("target_id_v2")] if t]
    results = ac.cleanup_resources(
        control, data,
        ab_test_ids=ab_ids,
        online_eval_ids=online_evals,
        bundle_ids=bundles,
        gateway_id=gateway.get("gateway_id"),
        target_ids=targets,
        delete_gateway=False,
    )
    _update(exp.id, status="cleaned", stage="cleanup",
            artifact={"cleanup": results})
    return results
