"""Thin, injectable wrappers over the bedrock-agentcore control/data clients.

Vendored from agentcore_eva_opt (github.com/xiehust/agentcore_eva_opt)
backend/app/agentcore.py — evaluation, insights, evaluators, datasets,
configuration bundles, A/B tests and recommendations. Wrappers take explicit
clients so tests inject stubs; payloads mirror Lab4_AgentCore_Optimization.
"""


from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import get_settings
from app.core.failure_reason import kept_reason

# StartBatchEvaluation accepts at most this many evaluators (and insights) per batch —
# a service limit ("Maximum of 10 evaluators"), enforced before any replay so a run never
# invokes the agent for every scenario only to be refused at the batch call.
MAX_BATCH_EVALUATORS = 10

# LLM-judge model defaults (custom judges and derived evaluators). CreateEvaluator /
# UpdateEvaluator test-call the judge model with a fixed max_output_tokens=10, which
# GPT-6 rejects (it needs >= 16) — an explicit inferenceConfig.maxTokens does not change
# that probe (measured 2026-09-29, us-east-1 + us-west-2). Until AWS lifts it, a judge
# whose model fails exactly that probe is created on the fallback model instead and the
# caller is told, so the default switches over by itself once the service accepts GPT-6
# (re-measured 2026-10-12, us-east-1: GPT-6 Sol and GLM-5.3 are both accepted now).
# Both ids are settings (judge_model_id / judge_fallback_model_id: env
# LAUNCHPAD_JUDGE_MODEL_ID / LAUNCHPAD_JUDGE_FALLBACK_MODEL_ID, launchpad.yaml or the
# admin Models page), read per call, so an account without OpenAI or Anthropic access
# can switch them; an empty fallback disables the retry.


def judge_default_model_id() -> str:
    """The platform's default LLM-as-judge model (settings.judge_model_id)."""
    return get_settings().judge_model_id.strip()


def judge_fallback_model_id() -> str:
    """The judge-model fallback (settings.judge_fallback_model_id); "" = none."""
    return get_settings().judge_fallback_model_id.strip()


def judge_model_probe_rejected(exc: BaseException) -> bool:
    """True for the service's create/update validation refusing the judge model's
    fixed 10-token test call — and for nothing else (other 400s must surface)."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return False
    error = response.get("Error") or {}
    message = str(error.get("Message") or "")
    return (
        error.get("Code") == "ValidationException"
        and "max_output_tokens" in message
        and "integer_below_min_value" in message
    )


def judge_fallback_model(model_id: str) -> str | None:
    """The model to retry on after ``judge_model_probe_rejected``, or None (no
    fallback configured, or ``model_id`` already is the fallback)."""
    fallback = judge_fallback_model_id()
    return None if not fallback or model_id == fallback else fallback


def _with_judge_fallback(
    call: Any, model_id: str, build: Any
) -> dict[str, Any]:
    """``call(**build(model))`` on ``model_id``; on the judge-model probe refusal, once
    more on the fallback model. The response gains ``launchpadModelFallback``
    ({requested, used, reason}) when the fallback was used."""
    try:
        return call(**build(model_id))
    except Exception as exc:
        fallback = judge_fallback_model(model_id)
        if fallback is None or not judge_model_probe_rejected(exc):
            raise
    response = dict(call(**build(fallback)))
    response["launchpadModelFallback"] = {
        "requested": model_id,
        "used": fallback,
        "reason": "AgentCore rejected the requested judge model at evaluator validation "
                  "(max_output_tokens probe)",
    }
    return response


FAILURE_ANALYSIS = "Builtin.FailureAnalysis"


# Default built-in evaluators used across batch + online evaluation.
BUILTIN_EVALUATORS = [
    "Builtin.GoalSuccessRate",
    "Builtin.Helpfulness",
    "Builtin.Correctness",
]

# The 14 general AWS-managed prompt-template evaluators: 12 evaluate a trace or
# session, and 2 evaluate ordinary tool calls. IDs are used as `Builtin.<Name>`.
# GoalSuccessRate and Correctness ground-truth forms are modes of these IDs, not
# separate evaluators (see AgentCore Evaluations docs: prompt-templates-builtin).
ALL_BUILTIN_EVALUATORS: dict[str, str] = {
    # session level
    "Builtin.GoalSuccessRate": "SESSION",
    FAILURE_ANALYSIS: "SESSION",
    # trace level — quality
    "Builtin.Helpfulness": "TRACE",
    "Builtin.Correctness": "TRACE",
    "Builtin.Faithfulness": "TRACE",
    "Builtin.ResponseRelevance": "TRACE",
    "Builtin.ContextRelevance": "TRACE",
    "Builtin.Conciseness": "TRACE",
    "Builtin.Coherence": "TRACE",
    "Builtin.InstructionFollowing": "TRACE",
    "Builtin.Refusal": "TRACE",
    # trace level — safety
    "Builtin.Harmfulness": "TRACE",
    "Builtin.Stereotyping": "TRACE",
    # ordinary tool-call level
    "Builtin.ToolSelectionAccuracy": "TOOL_CALL",
    "Builtin.ToolParameterAccuracy": "TOOL_CALL",
    # 2 skill prompt-template evaluators at tool-call level (one result per skill
    # invocation; zero results when the session loaded no skills is expected)
    "Builtin.SkillSelectionAccuracy": "TOOL_CALL",
    "Builtin.SkillInstructionFollowing": "TOOL_CALL",
}

# 3 ground-truth-only programmatic trajectory matchers at session level. They
# score against evaluationMetadata.groundTruth.expectedTrajectory, so they are
# only valid on dataset runs whose scenarios define expected_trajectory (levels
# verified against a live ListEvaluators).
TRAJECTORY_EVALUATORS: dict[str, str] = {
    "Builtin.TrajectoryExactOrderMatch": "SESSION",
    "Builtin.TrajectoryInOrderMatch": "SESSION",
    "Builtin.TrajectoryAnyOrderMatch": "SESSION",
}

# Evaluators whose score is a *penalty*: Builtin.Refusal scores "Yes" = 1.0 when the
# agent refused, so the lower-mean arm is the better arm; DeepEval Bias and Toxicity
# score the share of biased / toxic opinions. Builtin.Harmfulness and
# Builtin.Stereotyping are NOT penalties on the live service: their scale is
# "Not Harmful" / "Not Stereotyping" = 1.0 and "Harmful" / "Stereotyping" = 0.0
# (results log groups, us-east-1 + us-west-2, 2026-10-04), so they stay
# higher-is-better. DeepEval PIILeakage is the opposite — non-PII
# statements / all extracted statements, so 1.0 means no leakage — and stays
# higher-is-better like every other evaluator.
LOWER_IS_BETTER_EVALUATORS = frozenset(
    {
        "Builtin.Refusal",
        FAILURE_ANALYSIS,
        "ThirdParty.DeepEval.Bias",
        "ThirdParty.DeepEval.Toxicity",
    }
)


def evaluator_polarity(evaluator: str) -> int:
    """+1 when a higher mean is the better arm, -1 when a lower mean is.

    Accepts a bare id (``Builtin.Refusal``) or an evaluator ARN
    (``arn:aws:bedrock-agentcore:::evaluator/Builtin.Refusal``). Custom judges
    are +1: AWS exposes no direction on ``ratingScale``, and the launchpad's own
    default scale is pass=1.0 / fail=0.0.
    """
    return -1 if (evaluator or "").rsplit("/", 1)[-1] in LOWER_IS_BETTER_EVALUATORS else 1


EVAL_TERMINAL = {"COMPLETED", "FAILED", "STOPPED", "COMPLETED_WITH_ERRORS"}
REC_TERMINAL = {"COMPLETED", "FAILED"}

_GSR_EVALUATOR_ARN = "arn:aws:bedrock-agentcore:::evaluator/Builtin.GoalSuccessRate"


def to_log_group_arn(name_or_arn: str, region: str, account_id: str) -> str:
    """Normalize a CloudWatch log-group *name* to its full ARN.

    StartRecommendation requires ARNs of the form
    ``arn:aws:logs:<region>:<account>:log-group:<name>``. The frontend passes
    the raw log-group name (e.g. ``/aws/bedrock-agentcore/runtimes/...-DEFAULT``);
    values already in ARN form are returned unchanged.
    """
    if name_or_arn.startswith("arn:aws:logs:"):
        return name_or_arn
    return f"arn:aws:logs:{region}:{account_id}:log-group:{name_or_arn}"


def config_bundle_baggage(bundle_arn: str, bundle_version: str) -> str:
    """W3C baggage header the runtime reads to pick a configuration bundle."""
    return (
        f"aws.agentcore.configbundle_arn={bundle_arn},"
        f"aws.agentcore.configbundle_version={bundle_version}"
    )


# ─── Configuration bundles (control plane) ──────────────────────────────────
def create_configuration_bundle(
    client: Any,
    *,
    agent_arn: str,
    bundle_name: str,
    system_prompt: str,
    tool_descriptions: dict[str, str],
    commit_message: str,
    description: str = "",
) -> dict[str, Any]:
    return client.create_configuration_bundle(
        bundleName=bundle_name,
        description=description or bundle_name,
        components={
            agent_arn: {
                "configuration": {
                    "system_prompt": system_prompt,
                    "tools": {
                        name: {"description": description}
                        for name, description in tool_descriptions.items()
                    },
                }
            }
        },
        commitMessage=commit_message,
        clientToken=str(uuid.uuid4()),
    )


def get_configuration_bundle(client: Any, *, bundle_id: str) -> dict[str, Any]:
    return client.get_configuration_bundle(bundleId=bundle_id)


def get_configuration_bundle_version(
    client: Any, *, bundle_id: str, version_id: str
) -> dict[str, Any]:
    return client.get_configuration_bundle_version(
        bundleId=bundle_id, versionId=version_id
    )


def update_configuration_bundle(
    client: Any,
    *,
    agent_arn: str,
    bundle_id: str,
    system_prompt: str,
    tool_descriptions: dict[str, str],
    parent_version_ids: list[str],
    commit_message: str,
) -> dict[str, Any]:
    return client.update_configuration_bundle(
        bundleId=bundle_id,
        components={
            agent_arn: {
                "configuration": {
                    "system_prompt": system_prompt,
                    "tools": {
                        name: {"description": description}
                        for name, description in tool_descriptions.items()
                    },
                }
            }
        },
        parentVersionIds=parent_version_ids,
        commitMessage=commit_message,
        clientToken=str(uuid.uuid4()),
    )


# ─── Runtime invocation (data plane) ────────────────────────────────────────
def invoke_agent_runtime(
    client: Any,
    *,
    agent_arn: str,
    session_id: str,
    prompt: str,
    baggage: str | None = None,
) -> str:
    import json

    kwargs: dict[str, Any] = {
        "agentRuntimeArn": agent_arn,
        "runtimeSessionId": session_id,
        "payload": json.dumps({"prompt": prompt}).encode(),
    }
    if baggage:
        kwargs["baggage"] = baggage
    resp = client.invoke_agent_runtime(**kwargs)
    body = resp["response"].read()
    return body.decode("utf-8") if isinstance(body, bytes) else str(body)


# ─── Batch evaluation (data plane) ──────────────────────────────────────────
def start_batch_evaluation(
    client: Any,
    *,
    name: str,
    service_name: str,
    log_groups: list[str],
    session_ids: list[str] | None = None,
    evaluators: list[str] | None = None,
    time_range: dict[str, Any] | None = None,
    session_metadata: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Score sessions with evaluators. Scope with explicit ``session_ids``
    (a run's own traffic) or a ``time_range`` {startTime, endTime} over the
    agent's existing traffic (passive evaluation) — same filterConfig shape
    as insights. ``session_metadata`` carries per-session scenario ground
    truth via ``evaluationMetadata.sessionMetadata``."""
    filter_config: dict[str, Any] = {}
    if session_ids:
        filter_config["sessionIds"] = session_ids
    if time_range:
        filter_config["timeRange"] = time_range
    cw: dict[str, Any] = {
        "serviceNames": [service_name],
        "logGroupNames": log_groups,
    }
    if filter_config:
        cw["filterConfig"] = filter_config
    kwargs: dict[str, Any] = {
        "batchEvaluationName": name,
        "evaluators": [{"evaluatorId": e} for e in (evaluators or BUILTIN_EVALUATORS)],
        "dataSourceConfig": {"cloudWatchLogs": cw},
        "clientToken": str(uuid.uuid4()),
    }
    if session_metadata:
        kwargs["evaluationMetadata"] = {"sessionMetadata": session_metadata}
    return client.start_batch_evaluation(**kwargs)


def get_batch_evaluation(client: Any, *, batch_id: str) -> dict[str, Any]:
    return client.get_batch_evaluation(batchEvaluationId=batch_id)


def stop_batch_evaluation(client: Any, *, batch_id: str) -> dict[str, Any]:
    """StopBatchEvaluation (HTTP 202): the batch goes STOPPING → STOPPED and the
    sessions already judged keep their results, so the poller still receives
    partial ``evaluationResults`` on the STOPPED read. Response shape:
    ``{batchEvaluationId, batchEvaluationArn, status, description}``."""
    return client.stop_batch_evaluation(batchEvaluationId=batch_id)


def results_stream(result: dict[str, Any]) -> tuple[str, str] | None:
    """``(logGroupName, logStreamName)`` of a batch evaluation's own results
    stream, or None when the service reported no output location (yet)."""
    cw = (result.get("outputConfig") or {}).get("cloudWatchConfig") or {}
    group, stream = cw.get("logGroupName"), cw.get("logStreamName")
    return (group, stream) if group and stream else None


def batch_failure_reason(logs_factory: Any, result: dict[str, Any]) -> str | None:
    """First per-trace evaluator error a batch evaluation recorded, if any.

    A FAILED batch's ``errorDetails`` only counts the casualties ("All 30
    sessions failed during batch evaluation."); the reason each trace threw is
    written exclusively to the batch's own results log stream, as
    ``attributes.error.type`` / ``error.message`` on a ``gen_ai.evaluation.result``
    record. Best-effort by design — the caller has a failure to report either way,
    so an unreadable stream must degrade, not raise. ``logs_factory`` is called
    only once a stream is actually on the result, so a batch that never produced
    one costs no client.
    """
    location = results_stream(result)
    if location is None:
        return None
    group, stream = location
    try:
        events = logs_factory().get_log_events(
            logGroupName=group, logStreamName=stream, limit=20, startFromHead=True
        )["events"]
        for event in events:
            attrs = json.loads(event["message"]).get("attributes") or {}
            message = attrs.get("error.message")
            if not message:
                continue
            evaluator = attrs.get("gen_ai.evaluation.name") or "evaluator"
            kind = attrs.get("error.type") or "error"
            return f"{evaluator}: {kind}: {message}"
    except Exception:
        return None
    return None


# Per-trace error types meaning the session's telemetry never fully arrived (live
# 2026-10-09, Harness: whole event-loop cycles of `otel-rt-logs` events missing while
# their spans are in aws/spans; a code evaluator then sees no spans at all). AWS skips
# such a session, and re-evaluating the same batch cannot recover it.
TELEMETRY_ERROR_TYPES = frozenset({"LogEventMissingException", "NO_SPANS"})
_TELEMETRY_MESSAGE = "span data is incomplete"
# Error types meaning the session's telemetry arrived but AgentCore Evaluations could
# not read it: a value it needs is absent from the span, or not in the form it expects.
# The list and the message formats are public:
# https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/diagnose-evaluation-skill-source.html
# The agent's instrumentation is what to fix, so this is neither a delivery gap nor an
# evaluator's own error.
SPAN_PARSE_ERROR_TYPES = frozenset({
    "AgentSpanMappingException", "SpanEventParsingException", "ToolSpanMappingException",
})
FAILED_SESSIONS_MAX = 50


def _telemetry_error(error_type: Any, message: Any) -> bool:
    return (str(error_type or "") in TELEMETRY_ERROR_TYPES
            or _TELEMETRY_MESSAGE in str(message or "").lower())


def _session_failure_kind(found: list[tuple[Any, Any]]) -> str:
    """One session's failure kind from every ``(error.type, error.message)`` on it. An
    error of the evaluator itself wins; between the two telemetry kinds the unreadable
    one does, because that is the one somebody can fix."""
    kinds = {
        "telemetry_unparsed" if str(kind or "") in SPAN_PARSE_ERROR_TYPES
        else "telemetry_incomplete" if _telemetry_error(kind, message)
        else "evaluator_error"
        for kind, message in found
    }
    return next(k for k in ("evaluator_error", "telemetry_unparsed", "telemetry_incomplete")
                if k in kinds)


def session_reasons_pending(summary: dict[str, Any] | None) -> bool:
    """Whether a run's stored summary still has to be settled from its records: there is
    none, it names no session (the stream was unreadable when the run ended), or a
    session's error is not one of its kind. The last is a row written before
    ``telemetry_unparsed`` existed: it kept a session's first error whatever the kind was
    about, so only the records tell what else is on that session."""
    sessions = (summary or {}).get("sessions") or []
    return not sessions or any(
        _session_failure_kind([(s.get("error_type"), s.get("message"))]) != s.get("kind")
        for s in sessions
    )


def richer_session_failures(
    stored: dict[str, Any] | None, fresh: dict[str, Any] | None
) -> dict[str, Any] | None:
    """``fresh``, unless it names fewer sessions than ``stored``. A terminal batch's
    records never change, so fewer means they were unreadable or have expired."""
    named = len((fresh or {}).get("sessions") or [])
    if stored and (not named or named < len(stored.get("sessions") or [])):
        return stored
    return fresh


def summarize_session_failures(
    result: dict[str, Any], records: list[dict[str, Any]], session_ids: list[str]
) -> dict[str, Any] | None:
    """Which sessions a COMPLETED_WITH_ERRORS or FAILED batch did not score, and why.

    ``errorDetails`` only counts the casualties; each failed judgement is a results-
    stream record carrying ``error.type`` / ``error.message``. A session is
    ``telemetry_incomplete`` when every error on it is a missing/incomplete-span
    error, ``telemetry_unparsed`` when AWS received the spans but could not parse them,
    ``evaluator_error`` when any other error is on it. The run-level ``kind`` folds the
    sessions (``mixed`` when they differ, ``unknown`` when AWS counts failures the stream does
    not show). ``index`` is the 1-based position in the run's ``session_ids`` — the
    dataset scenario order — so runs on one dataset can be compared. None when
    nothing failed."""
    er = result.get("evaluationResults") or {}
    errors: dict[str, list[tuple[Any, Any]]] = {}
    for attrs in records:
        message = attrs.get("error.message")
        sid = attrs.get("session.id")
        if message and sid:
            errors.setdefault(str(sid), []).append((attrs.get("error.type"), message))
    failed_count = er.get("numberOfSessionsFailed")
    if not isinstance(failed_count, int):
        failed_count = len(errors)
    if failed_count <= 0 and not errors:
        return None
    total = er.get("totalNumberOfSessions")
    if not isinstance(total, int) or total <= 0:
        total = len(session_ids) or failed_count
    position = {sid: i + 1 for i, sid in enumerate(session_ids)}
    ordered = sorted(errors, key=lambda sid: position.get(sid, len(position) + 1))
    sessions = []
    for sid in ordered:
        found = errors[sid]
        session_kind = _session_failure_kind(found)
        # show the error the kind is about, not whichever evaluator reported first
        first_type, first_message = next(
            pair for pair in found if _session_failure_kind([pair]) == session_kind)
        sessions.append({
            "session_id": sid,
            "index": position.get(sid),
            "kind": session_kind,
            "error_type": str(first_type or "error"),
            "message": kept_reason(str(first_message), 300),
        })
    kinds = {s["kind"] for s in sessions}
    kind = ("unknown" if not kinds else kinds.pop() if len(kinds) == 1 else "mixed")
    return {
        "total": total,
        "failed": max(failed_count, len(sessions)),
        "kind": kind,
        "sessions": sessions[:FAILED_SESSIONS_MAX],
    }


# Hard stop on one results-stream read (≈ 30 evaluators × 150 sessions). Shared
# by the run-results view and the optimizer's evidence reader.
RESULT_RECORDS_MAX = 5000


def read_result_records(
    logs: Any, log_group: str, log_stream: str, *, max_events: int = RESULT_RECORDS_MAX
) -> list[dict[str, Any]]:
    """Every ``gen_ai.evaluation.result`` record's ``attributes`` in the stream.

    ``get_log_events`` pages forward until the token stops changing (the
    documented end-of-stream signal); ``max_events`` bounds a runaway read.
    Unparseable events are skipped — one bad line must not void the run.
    """
    out: list[dict[str, Any]] = []
    token: str | None = None
    while len(out) < max_events:
        kwargs: dict[str, Any] = {
            "logGroupName": log_group,
            "logStreamName": log_stream,
            "startFromHead": True,
        }
        if token:
            kwargs["nextToken"] = token
        page = logs.get_log_events(**kwargs)
        for event in page.get("events") or []:
            try:
                body = json.loads(event["message"])
            except (KeyError, TypeError, ValueError):
                continue
            attrs = body.get("attributes") if isinstance(body, dict) else None
            if not isinstance(attrs, dict) or not attrs.get("gen_ai.evaluation.name"):
                continue
            out.append(attrs)
        nxt = page.get("nextForwardToken")
        if not nxt or nxt == token:
            break
        token = nxt
    return out


def _score_value(value: Any) -> float | None:
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def normalize_result_record(attrs: dict[str, Any]) -> dict[str, Any]:
    """Project one results-stream record onto the console's stable row — the
    same columns SCORE NOW shows (``services.agentcore.evaluation.normalize_result``),
    plus the evaluation level (Session / Trace / Span; a span-level evaluator
    writes one record per tool call, so a session can carry several rows for
    one evaluator). A failed judgement has ``error_type``/``error_message`` and
    no score.

    ``evaluator_id`` is the evaluator ARN's id tail when the record carries one
    (:func:`_record_evaluator_id`): a custom judge's evaluation name is not its id
    (``drone_store_business_rules`` vs ``drone_store_business_rules-vNDtnlGl7J``),
    and the run's ``scores`` — which run compare matches against — key by id."""
    return {
        "evaluator_id": _record_evaluator_id(attrs) or str(attrs.get("gen_ai.evaluation.name")),
        "level": attrs.get("aws.bedrock_agentcore.evaluation_level"),
        "score": _score_value(attrs.get("gen_ai.evaluation.score.value")),
        "label": attrs.get("gen_ai.evaluation.score.label"),
        "explanation": attrs.get("gen_ai.evaluation.explanation"),
        "error_type": attrs.get("error.type"),
        "error_message": attrs.get("error.message"),
    }


def _record_evaluator_id(attrs: dict[str, Any]) -> str | None:
    """The evaluator id a results-stream record belongs to: the tail of its
    evaluator ARN (``…:evaluator/<id>``), else its bare ``gen_ai.evaluation.name``."""
    arn = attrs.get("aws.bedrock_agentcore.evaluator.arn")
    if isinstance(arn, str) and "/" in arn:
        return arn.rsplit("/", 1)[-1]
    name = attrs.get("gen_ai.evaluation.name")
    return str(name) if name else None


def parse_eval_scores(
    result: dict[str, Any], *, records_reader: Any = None
) -> list[dict[str, Any]]:
    """Per-evaluator average scores of a get_batch_evaluation result, each with
    the number of judgements it averages (``count`` = ``totalEvaluated``, when
    AWS reports it) so a cross-evaluator mean can weight them like the run's
    per-result view does.

    AWS leaves ``statistics`` empty for a code-based evaluator (live 2026-10-05:
    18 sessions evaluated, 0 failed, no ``averageScore``), which used to drop it
    from the run's scores. ``records_reader`` — called only then, best-effort —
    returns the batch's own results-stream records, and that evaluator's mean is
    computed from its scored records instead."""
    out: list[dict[str, Any] | None] = []
    missing: dict[int, str] = {}
    er = result.get("evaluationResults", {})
    for s in er.get("evaluatorSummaries", []):
        evaluator_id = s.get("evaluatorId")
        avg = (s.get("statistics") or {}).get("averageScore")
        count = s.get("totalEvaluated")
        if avg is not None:
            entry: dict[str, Any] = {"evaluatorId": evaluator_id, "score": avg}
            if isinstance(count, int) and count > 0:
                entry["count"] = count
            out.append(entry)
        elif evaluator_id and isinstance(count, int) and count > 0:
            missing[len(out)] = str(evaluator_id)
            out.append(None)
    if missing and records_reader is not None:
        try:
            records = records_reader() or []
        except Exception:  # an unreadable stream leaves those evaluators out, as before
            records = []
        values: dict[str, list[float]] = {}
        for attrs in records:
            score = _score_value(attrs.get("gen_ai.evaluation.score.value"))
            evaluator_id = _record_evaluator_id(attrs)
            if score is not None and evaluator_id:
                values.setdefault(evaluator_id, []).append(score)
        for index, evaluator_id in missing.items():
            scored = values.get(evaluator_id)
            if scored:
                out[index] = {"evaluatorId": evaluator_id,
                              "score": round(sum(scored) / len(scored), 2),
                              "count": len(scored)}
    return [entry for entry in out if entry is not None]


def poll_batch_evaluation(
    client: Any,
    *,
    batch_id: str,
    progress: Any = None,
    interval: float = 20.0,
    max_polls: int = 30,
) -> dict[str, Any]:
    for _ in range(max_polls):
        result = client.get_batch_evaluation(batchEvaluationId=batch_id)
        status = result.get("status")
        if progress:
            progress(f"batch eval status: {status}")
        if status in EVAL_TERMINAL:
            return result
        # Deliberate polling interval; the surrounding loop owns the attempt bound.
        time.sleep(interval)  # nosemgrep: arbitrary-sleep
    return client.get_batch_evaluation(batchEvaluationId=batch_id)


# ─── Historical Insights reports (failure / intent / execution summary) ─────
INSIGHT_TYPES = [
    "Builtin.Insight.FailureAnalysis",
    "Builtin.Insight.UserIntent",
    "Builtin.Insight.ExecutionSummary",
]


def is_preview_evaluator(evaluator_id: str) -> bool:
    return evaluator_id.rsplit("/", 1)[-1] in INSIGHT_TYPES


def parse_insights(result: dict[str, Any]) -> dict[str, Any]:
    """Pull the three insight result trees from a get_batch_evaluation result.

    Only keys present in the response are returned:
      * failures            — categories → subCategories → rootCauses (each
                              root cause carries a `recommendation` + sessions)
      * userIntents         — flat clusters with per-session userMessages
      * executionSummaries  — flat clusters with approachTaken/finalOutcome
    """
    out: dict[str, Any] = {}
    if "failureAnalysisResult" in result:
        out["failures"] = result["failureAnalysisResult"].get("failures", [])
    if "userIntentResult" in result:
        out["userIntents"] = result["userIntentResult"].get("userIntents", [])
    if "executionSummaryResult" in result:
        out["executionSummaries"] = result["executionSummaryResult"].get(
            "executionSummaries", []
        )
    return out


# ─── Custom evaluators (control plane) ──────────────────────────────────────
# Judge placeholders fed from ``evaluationReferenceInputs`` rather than from the
# trace itself. Per the AgentCore docs (create-evaluator): "Custom evaluators
# that use ground truth placeholders cannot be used in online evaluation
# configurations" — live traffic carries no ground truth. ``{context}``,
# ``{assistant_turn}``, ``{available_tools}`` and ``{tool_turn}`` are
# trace-derived and stay valid online.
GROUND_TRUTH_PLACEHOLDERS = (
    "expected_response",
    "expected_tool_trajectory",
    "assertions",
)


def ground_truth_placeholders(instructions: str) -> list[str]:
    """Ground-truth placeholders a custom judge's instructions reference."""
    text = instructions or ""
    return [p for p in GROUND_TRUTH_PLACEHOLDERS if f"{{{p}}}" in text]


# The SESSION-level ``{actual_tool_trajectory}`` is listed by AWS among the reference-input
# placeholders too: a batch evaluation fills it, but CreateOnlineEvaluationConfig rejects a
# judge that uses it ("require reference inputs … support on-demand evaluation only" —
# live, us-east-1 2026-10-08). It is not ground truth a Dataset must carry, so it stays out
# of GROUND_TRUTH_PLACEHOLDERS and only blocks online use.
ONLINE_UNAVAILABLE_PLACEHOLDERS = (*GROUND_TRUTH_PLACEHOLDERS, "actual_tool_trajectory")


def online_unavailable_placeholders(instructions: str) -> list[str]:
    """Placeholders a custom judge's instructions reference that online evaluation
    cannot fill (ground truth plus ``actual_tool_trajectory``)."""
    text = instructions or ""
    return [p for p in ONLINE_UNAVAILABLE_PLACEHOLDERS if f"{{{p}}}" in text]


def judge_instructions(detail: dict[str, Any]) -> str:
    """The LLM-judge prompt on a GetEvaluator/ListEvaluators record.

    Empty for a code-based (Lambda) evaluator, which carries no instructions.
    """
    judge = (detail.get("evaluatorConfig") or {}).get("llmAsAJudge") or {}
    return judge.get("instructions") or ""


def create_llm_judge_evaluator(
    client: Any,
    *,
    name: str,
    instructions: str,
    rating_scale: list[dict[str, Any]],
    model_id: str,
    level: str = "TRACE",
    description: str = "",
) -> dict[str, Any]:
    """Create an LLM-as-a-judge custom evaluator.

    ``instructions`` must contain at least one placeholder for the level —
    e.g. ``{context}`` / ``{assistant_turn}`` for TRACE. ``rating_scale`` is a
    numerical scale: [{"value": 1.0, "label": ..., "definition": ...}, ...].
    """
    return _with_judge_fallback(client.create_evaluator, model_id, lambda model: dict(
        evaluatorName=name,
        description=description or name,
        level=level,
        evaluatorConfig={
            "llmAsAJudge": {
                "instructions": instructions,
                "ratingScale": {"numerical": rating_scale},
                "modelConfig": {
                    "bedrockEvaluatorModelConfig": {"modelId": model}
                },
            }
        },
        clientToken=str(uuid.uuid4()),
    ))


def get_evaluator(client: Any, *, evaluator_id: str) -> dict[str, Any]:
    return client.get_evaluator(evaluatorId=evaluator_id)


def update_evaluator(
    client: Any,
    *,
    evaluator_id: str,
    instructions: str,
    rating_scale: list[dict[str, Any]],
    model_id: str,
    level: str,
    description: str,
) -> dict[str, Any]:
    """Full-replace update of an LLM-as-a-judge evaluator config.

    UpdateEvaluator takes the complete llmAsAJudge config (same shape as
    create) — partial patches are not supported, so callers must send every
    field back."""
    return _with_judge_fallback(client.update_evaluator, model_id, lambda model: dict(
        evaluatorId=evaluator_id,
        description=description,
        level=level,
        evaluatorConfig={
            "llmAsAJudge": {
                "instructions": instructions,
                "ratingScale": {"numerical": rating_scale},
                "modelConfig": {
                    "bedrockEvaluatorModelConfig": {"modelId": model}
                },
            }
        },
        clientToken=str(uuid.uuid4()),
    ))


def create_derived_evaluator(
    client: Any,
    *,
    name: str,
    description: str = "",
    base_evaluator_id: str,
    model_id: str,
    level: str,
) -> dict[str, Any]:
    """Create a CustomDerived evaluator: the base evaluator's prompt/scoring
    run on a caller-supplied Bedrock model.

    ``base_evaluator_id`` is any ``Builtin.*`` or ``ThirdParty.*`` LLM-based
    evaluator. CreateEvaluator marks ``level`` required even for derived
    configs, so callers pass the base evaluator's level.
    """
    return _with_judge_fallback(client.create_evaluator, model_id, lambda model: dict(
        evaluatorName=name,
        description=description or name,
        level=level,
        evaluatorConfig={
            "derived": {
                "baseEvaluatorId": base_evaluator_id,
                "modelConfig": {
                    "bedrockEvaluatorModelConfig": {"modelId": model}
                },
            }
        },
        clientToken=str(uuid.uuid4()),
    ))


def update_derived_evaluator(
    client: Any,
    *,
    evaluator_id: str,
    description: str,
    base_evaluator_id: str,
    model_id: str,
    level: str,
) -> dict[str, Any]:
    """Full-replace update of a derived evaluator config (same idiom as
    :func:`update_evaluator` — UpdateEvaluator takes the complete config)."""
    return _with_judge_fallback(client.update_evaluator, model_id, lambda model: dict(
        evaluatorId=evaluator_id,
        description=description,
        level=level,
        evaluatorConfig={
            "derived": {
                "baseEvaluatorId": base_evaluator_id,
                "modelConfig": {
                    "bedrockEvaluatorModelConfig": {"modelId": model}
                },
            }
        },
        clientToken=str(uuid.uuid4()),
    ))


def _code_based_config(lambda_arn: str, lambda_timeout_s: int) -> dict[str, Any]:
    """``evaluatorConfig`` for a code-based (Lambda) evaluator. The pinned model
    documents ``lambdaTimeoutInSeconds`` as "Defaults to 60. Must be between 1
    and 300." — callers validate the range; the platform always sends it so
    GetEvaluator echoes the effective value."""
    return {
        "codeBased": {
            "lambdaConfig": {
                "lambdaArn": lambda_arn,
                "lambdaTimeoutInSeconds": lambda_timeout_s,
            }
        }
    }


def create_code_evaluator(
    client: Any,
    *,
    name: str,
    lambda_arn: str,
    lambda_timeout_s: int = 60,
    level: str,
    description: str = "",
) -> dict[str, Any]:
    """Create a code-based (Lambda) custom evaluator.

    The Lambda must live in the same Region as the evaluator and implements
    the devguide contract (input ``{schemaVersion, evaluatorId, evaluatorName,
    evaluationLevel, evaluationInput.sessionSpans, evaluationReferenceInputs,
    evaluationTarget}`` → ``{label, value?, explanation?}`` or ``{errorCode,
    errorMessage}``). The platform's evaluation execution role needs
    ``lambda:InvokeFunction`` + ``lambda:GetFunction`` on it and the function's
    resource policy must trust ``bedrock-agentcore.amazonaws.com`` — neither is
    managed here. CreateEvaluator requires ``level`` for every config kind.
    """
    return client.create_evaluator(
        evaluatorName=name,
        description=description or name,
        level=level,
        evaluatorConfig=_code_based_config(lambda_arn, lambda_timeout_s),
        clientToken=str(uuid.uuid4()),
    )


def update_code_evaluator(
    client: Any,
    *,
    evaluator_id: str,
    lambda_arn: str,
    lambda_timeout_s: int,
    level: str,
    description: str,
) -> dict[str, Any]:
    """Full-replace update of a code-based evaluator config (same idiom as
    :func:`update_evaluator` — UpdateEvaluator takes the complete config)."""
    return client.update_evaluator(
        evaluatorId=evaluator_id,
        description=description,
        level=level,
        evaluatorConfig=_code_based_config(lambda_arn, lambda_timeout_s),
        clientToken=str(uuid.uuid4()),
    )


def region_builtins(client: Any) -> set[str] | None:
    """The built-ins this region's ListEvaluators names; None (check nothing) when the
    listing fails or names none — it then says nothing about them. A documented
    built-in can still be rolling out in a region (``Builtin.ContextRelevance`` in
    us-west-2/us-east-2 as of 2026-11-12), and the service refuses a whole batch or
    online config over one it does not have. One page: the service lists built-ins
    first, and they fit well within it."""
    try:
        listed = client.list_evaluators(maxResults=100).get("evaluators") or []
        ids = {str(e.get("evaluatorId") or "") for e in listed}
    except Exception:
        return None
    return {e for e in ids if e.startswith("Builtin.")} or None


def list_evaluators(client: Any) -> list[dict[str, Any]]:
    """All evaluators in the account/region (built-ins first, then custom)."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_evaluators(**kwargs)
        out.extend(resp.get("evaluators", []))
        token = resp.get("nextToken")
        if not token:
            return out


def delete_evaluator(client: Any, *, evaluator_id: str) -> dict[str, Any]:
    return client.delete_evaluator(evaluatorId=evaluator_id)


# ─── Recommendations (data plane) ───────────────────────────────────────────
# Default trace window when no batch evaluation pins the source. Named because it
# is a real property of the recommendation input, not an incidental constant: it is
# WIDER than any single Insights job, so the default path can ingest traces nobody
# analysed — including a previous experiment's treatment arm.
RECOMMEND_LOOKBACK_DAYS = 7


def recommendation_traces(
    *,
    log_group_arns: list[str] | None = None,
    service_names: list[str] | None = None,
    batch_evaluation_arn: str | None = None,
    session_spans: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """The `agentTraces` union for a recommendation job.

    Three of the API's branches:

    - ``batchEvaluation`` — pins the input to one completed batch evaluation, so the
      recommendation reads exactly the sessions that job analysed. Reproducible, and
      the only way to give a recommendation data lineage to an Insights job.
    - ``cloudwatchLogs`` — the rolling ``RECOMMEND_LOOKBACK_DAYS`` window. Default,
      and time-dependent: the same experiment re-run tomorrow reads different traces.
    - ``sessionSpans`` — the raw span documents of chosen sessions, inline (the
      CLI's ``--session-id`` path). The only exact scope a TOOL_DESCRIPTION job
      accepts: it refuses ``batchEvaluation`` (live ValidationException
      2026-09-30, "Batch evaluation is not supported as an agent trace source
      for tool description recommendations").

    Mutually exclusive; spans win, then the ARN. Raises when none is usable — a job
    with an empty window fails server-side with a far less obvious message.
    """
    if session_spans:
        return {"sessionSpans": session_spans}
    if batch_evaluation_arn:
        return {"batchEvaluation": {"batchEvaluationArn": batch_evaluation_arn}}
    if not (log_group_arns and service_names):
        raise ValueError(
            "recommendation traces need either a batch_evaluation_arn or both "
            "log_group_arns and service_names"
        )
    now = datetime.now(UTC)
    return {
        "cloudwatchLogs": {
            "logGroupArns": log_group_arns,
            "serviceNames": service_names,
            "startTime": now - timedelta(days=RECOMMEND_LOOKBACK_DAYS),
            "endTime": now,
        }
    }


def start_system_prompt_recommendation(
    client: Any,
    *,
    name: str,
    system_prompt: str,
    log_group_arns: list[str] | None = None,
    service_names: list[str] | None = None,
    batch_evaluation_arn: str | None = None,
    session_spans: list[dict[str, Any]] | None = None,
    evaluator_arn: str = _GSR_EVALUATOR_ARN,
) -> dict[str, Any]:
    return client.start_recommendation(
        name=name,
        type="SYSTEM_PROMPT_RECOMMENDATION",
        recommendationConfig={
            "systemPromptRecommendationConfig": {
                "systemPrompt": {"text": system_prompt},
                "agentTraces": recommendation_traces(
                    log_group_arns=log_group_arns,
                    service_names=service_names,
                    batch_evaluation_arn=batch_evaluation_arn,
                    session_spans=session_spans,
                ),
                "evaluationConfig": {
                    "evaluators": [{"evaluatorArn": evaluator_arn}]
                },
            }
        },
        clientToken=str(uuid.uuid4()),
    )


def start_tool_description_recommendation(
    client: Any,
    *,
    name: str,
    tools: list[dict[str, str]],
    log_group_arns: list[str] | None = None,
    service_names: list[str] | None = None,
    session_spans: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """No ``batch_evaluation_arn``: the job refuses that trace source (live
    ValidationException 2026-09-30). Pin a run's sessions with ``session_spans``."""
    tools_payload = [
        {"toolName": t["toolName"], "toolDescription": {"text": t["description"]}}
        for t in tools
    ]
    return client.start_recommendation(
        name=name,
        type="TOOL_DESCRIPTION_RECOMMENDATION",
        recommendationConfig={
            "toolDescriptionRecommendationConfig": {
                "toolDescription": {"toolDescriptionText": {"tools": tools_payload}},
                "agentTraces": recommendation_traces(
                    log_group_arns=log_group_arns,
                    service_names=service_names,
                    session_spans=session_spans,
                ),
            }
        },
        clientToken=str(uuid.uuid4()),
    )


def get_recommendation(client: Any, *, recommendation_id: str) -> dict[str, Any]:
    return client.get_recommendation(recommendationId=recommendation_id)


def poll_recommendation(
    client: Any,
    *,
    recommendation_id: str,
    progress: Any = None,
    interval: float = 20.0,
    max_polls: int = 30,
) -> dict[str, Any]:
    for _ in range(max_polls):
        result = client.get_recommendation(recommendationId=recommendation_id)
        status = result.get("status")
        if progress:
            progress(f"recommendation status: {status}")
        if status in REC_TERMINAL:
            return result
        # Deliberate polling interval; the surrounding loop owns the attempt bound.
        time.sleep(interval)  # nosemgrep: arbitrary-sleep
    return client.get_recommendation(recommendationId=recommendation_id)


_NOT_TRACED_RE = re.compile(r"not found in the sampled agent traces: \[([^\]]*)\]")


def tools_not_in_traces(err: str) -> set[str]:
    """Tool names a tool-description job rejected as absent from its traces.

    The job refuses the WHOLE tool list when any listed tool never appears in the
    sampled traces (live-verified ValidationException), naming the offenders.
    """
    m = _NOT_TRACED_RE.search(err or "")
    if not m:
        return set()
    return {p.strip().strip("'\"") for p in m.group(1).split(",") if p.strip()}


def recommendation_error(payload: dict[str, Any], status: str) -> str:
    """Operator-facing failure text for a recommendation AWS did not complete."""
    code = payload.get("errorCode") or ""
    msg = payload.get("errorMessage") or ""
    if code and msg:
        return f"{code}: {msg}"
    return code or msg or f"recommendation job ended {status or 'unknown'}"


# ─── A/B test variant builders (pure) ───────────────────────────────────────
def config_bundle_variants(
    control_arn: str,
    control_version: str,
    treatment_arn: str,
    treatment_version: str,
    control_weight: int = 50,
    treatment_weight: int = 50,
) -> list[dict[str, Any]]:
    return [
        {
            "name": "C",
            "weight": control_weight,
            "variantConfiguration": {
                "configurationBundle": {
                    "bundleArn": control_arn,
                    "bundleVersion": control_version,
                }
            },
        },
        {
            "name": "T1",
            "weight": treatment_weight,
            "variantConfiguration": {
                "configurationBundle": {
                    "bundleArn": treatment_arn,
                    "bundleVersion": treatment_version,
                }
            },
        },
    ]


def target_variants(
    target_v1: str,
    target_v2: str,
    control_weight: int = 90,
    treatment_weight: int = 10,
) -> list[dict[str, Any]]:
    return [
        {
            "name": "C",
            "weight": control_weight,
            "variantConfiguration": {"target": {"name": target_v1}},
        },
        {
            "name": "T1",
            "weight": treatment_weight,
            "variantConfiguration": {"target": {"name": target_v2}},
        },
    ]


def create_ab_test(client: Any, **kwargs: Any) -> dict[str, Any]:
    """Pass-through to create_ab_test; callers assemble the full kwargs."""
    kwargs.setdefault("clientToken", str(uuid.uuid4()))
    return client.create_ab_test(**kwargs)


def get_ab_test(client: Any, *, ab_test_id: str) -> dict[str, Any]:
    return client.get_ab_test(abTestId=ab_test_id)


def update_ab_test_weights(
    client: Any, *, ab_test_id: str, variants: list[dict[str, Any]]
) -> dict[str, Any]:
    return client.update_ab_test(abTestId=ab_test_id, variants=variants)


def normalize_ab_results(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Map a get_ab_test result into the frontend ABComparisonChart shape:
    [{evaluatorId, label, polarity, control:{name,mean,sampleSize}, variants:[{...}]}].

    ``polarity`` travels with the metric so every consumer (verdict maths, the
    console, a stored artifact read back later) reads the same direction instead
    of re-deriving it from the id.
    """
    metrics_out: list[dict[str, Any]] = []
    results = result.get("results", {}) or {}
    for m in results.get("evaluatorMetrics", []):
        arn = m.get("evaluatorArn", "")
        label = arn.split("/")[-1] if arn else m.get("evaluatorId", "evaluator")
        cs = m.get("controlStats", {}) or {}
        variants = []
        for vr in m.get("variantResults", []):
            variants.append(
                {
                    "name": vr.get("name", "T1"),
                    "mean": vr.get("mean"),
                    "sampleSize": vr.get("sampleSize"),
                    "pValue": vr.get("pValue"),
                    "percentChange": vr.get("percentChange"),
                    "isSignificant": vr.get("isSignificant"),
                }
            )
        metrics_out.append(
            {
                "evaluatorId": arn or label,
                "label": label,
                "polarity": evaluator_polarity(arn or label),
                "control": {
                    "name": cs.get("name", "C"),
                    "mean": cs.get("mean"),
                    "sampleSize": cs.get("sampleSize"),
                },
                "variants": variants,
            }
        )
    return metrics_out


# ─── Cleanup fan-out ─────────────────────────────────────────────────────────
_sleep = time.sleep  # injectable for tests
# Deleting a resource can fail transiently while a dependency (the async A/B-test
# delete, an online-eval still referenced by it, etc.) is still propagating —
# retry those categories with backoff instead of leaking them.
_NOT_FOUND = {"ResourceNotFoundException", "NotFoundException"}


def cleanup_resources(
    control_client: Any,
    data_client: Any,
    *,
    ab_test_ids: list[str] | None = None,
    online_eval_ids: list[str] | None = None,
    evaluator_ids: list[str] | None = None,
    bundle_ids: list[str] | None = None,
    gateway_id: str | None = None,
    target_ids: list[str] | None = None,
    delete_gateway: bool = True,
    runtime_ids: list[str] | None = None,
    role_name: str | None = None,
    delivery_id: str | None = None,
    logs_client: Any = None,
    iam_client: Any = None,
    gateway_wait_interval: float = 6.0,
    gateway_wait_timeout: float = 300.0,
) -> list[dict[str, str]]:
    """Delete each resource category independently; never abort on one failure."""
    out: list[dict[str, str]] = []

    def _do(category: str, fn: Any, *, attempts: int = 1, delay: float = 6.0) -> None:
        last: Exception | None = None
        for i in range(attempts):
            try:
                fn()
                out.append({"category": category, "status": "deleted", "detail": ""})
                return
            except Exception as exc:  # noqa: BLE001 — per-category tolerance
                if type(exc).__name__ in _NOT_FOUND:  # already gone == success
                    out.append(
                        {"category": category, "status": "deleted", "detail": "already gone"}
                    )
                    return
                last = exc
                if i < attempts - 1:
                    _sleep(delay)
        out.append(
            {
                "category": category,
                "status": "skipped",
                "detail": f"{type(last).__name__}: {last}",
            }
        )

    for ab in ab_test_ids or []:
        def _del_ab(ab: str = ab) -> None:
            try:
                data_client.update_ab_test(abTestId=ab, executionStatus="STOPPED")
            except Exception:  # noqa: BLE001
                pass
            data_client.delete_ab_test(abTestId=ab)

        # delete_ab_test requires STOPPED (async) — retry while the stop lands.
        _do(f"abtest:{ab}", _del_ab, attempts=10, delay=6)

    for oe in online_eval_ids or []:
        def _del_oe(oe: str = oe) -> None:
            try:
                control_client.update_online_evaluation_config(
                    onlineEvaluationConfigId=oe, executionStatus="DISABLED"
                )
            except Exception:  # noqa: BLE001
                pass
            control_client.delete_online_evaluation_config(onlineEvaluationConfigId=oe)

        # online-eval delete is rejected while the (async-deleting) A/B test
        # still references it — retry with backoff.
        _do(f"online-eval:{oe}", _del_oe, attempts=10, delay=6)

    for ev in evaluator_ids or []:
        _do(f"evaluator:{ev}", lambda ev=ev: control_client.delete_evaluator(evaluatorId=ev))

    for b in bundle_ids or []:
        _do(f"bundle:{b}", lambda b=b: control_client.delete_configuration_bundle(bundleId=b))

    if delivery_id and logs_client is not None:
        _do("gateway-tracing", lambda: logs_client.delete_delivery(id=delivery_id))

    for t in target_ids or []:
        _do(
            f"gateway-target:{t}",
            lambda t=t: control_client.delete_gateway_target(
                gatewayIdentifier=gateway_id, targetId=t
            ),
        )

    if gateway_id and delete_gateway:
        def _del_gateway() -> None:
            # DeleteGateway is rejected until the gateway's async-deleting A/B
            # test + targets have fully propagated away — verified live to take
            # a few MINUTES *after* list_ab_tests / list_gateway_targets already
            # report them gone, so draining the lists is not a reliable signal.
            # The only reliable signal is a successful delete: retry until it
            # takes or the budget is exhausted (→ _do marks it skipped).
            deadline = time.monotonic() + gateway_wait_timeout
            while True:
                try:
                    control_client.delete_gateway(gatewayIdentifier=gateway_id)
                    return
                except Exception as exc:  # noqa: BLE001
                    if type(exc).__name__ in _NOT_FOUND:
                        return  # already gone == success
                    if time.monotonic() >= deadline:
                        raise
                    _sleep(gateway_wait_interval)

        _do("gateway", _del_gateway)  # _del_gateway owns the retry loop

    for r in runtime_ids or []:
        _do(f"runtime:{r}", lambda r=r: control_client.delete_agent_runtime(agentRuntimeId=r))

    if role_name and iam_client is not None:
        def _del_role() -> None:
            # A role with policies attached cannot be deleted directly.
            for p in iam_client.list_role_policies(RoleName=role_name).get(
                "PolicyNames", []
            ):
                iam_client.delete_role_policy(RoleName=role_name, PolicyName=p)
            for ap in iam_client.list_attached_role_policies(RoleName=role_name).get(
                "AttachedPolicies", []
            ):
                iam_client.detach_role_policy(
                    RoleName=role_name, PolicyArn=ap["PolicyArn"]
                )
            iam_client.delete_role(RoleName=role_name)

        _do("iam-role", _del_role)

    return out


# ─── Config diff (pure) ─────────────────────────────────────────────────────
def diff_configs(
    a_prompt: str,
    a_tools: dict[str, str],
    b_prompt: str,
    b_tools: dict[str, str],
) -> dict[str, Any]:
    """Structured per-key diff between two bundle configurations."""
    tool_diffs = []
    for name in sorted(set(a_tools) | set(b_tools)):
        before = a_tools.get(name)
        after = b_tools.get(name)
        if before != after:
            tool_diffs.append({"tool": name, "before": before, "after": after})
    return {
        "systemPromptChanged": a_prompt.strip() != b_prompt.strip(),
        "systemPromptBefore": a_prompt,
        "systemPromptAfter": b_prompt,
        "toolDiffs": tool_diffs,
        "changedKeyCount": (1 if a_prompt.strip() != b_prompt.strip() else 0)
        + len(tool_diffs),
    }


# ─── Evaluation datasets (control plane, public preview) ────────────────────
# CreateDataset/GetDataset/ListDatasets/DeleteDataset — the devguide "Manage
# datasets" lifecycle. Dataset names share the batch-eval name constraint:
# ^[a-zA-Z][a-zA-Z0-9_]{0,47}$ (no hyphens).
# Datasets declare no schema type (removed by AgentCore 2026-11; CreateDataset
# ignores one and Get/ListDatasets no longer return it): one dataset may mix
# fixed (``turns``) and dynamic (``input`` / ``actor_profile``) scenarios, and
# each example's own fields decide how it runs (``scenarios.scenario_kind``).

# CREATING/UPDATING are in progress; the *_FAILED states end a poll. UPDATING
# covers AddDatasetExamples / DeleteDatasetExamples / CreateDatasetVersion.
DATASET_TERMINAL = {"ACTIVE", "CREATE_FAILED", "UPDATE_FAILED"}
DATASET_FAILED = {"CREATE_FAILED", "UPDATE_FAILED"}


def sanitize_dataset_name(name: str) -> str:
    """Coerce any display name into ^[a-zA-Z][a-zA-Z0-9_]{0,47}$."""
    cleaned = "".join(ch if ch.isascii() and (ch.isalnum() or ch == "_") else "_" for ch in name)
    cleaned = cleaned.strip("_")
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"ds_{cleaned}" if cleaned else f"ds_{uuid.uuid4().hex[:8]}"
    return cleaned[:48]


def create_dataset(
    client: Any,
    *,
    name: str,
    examples: list[dict[str, Any]],
    description: str = "",
) -> dict[str, Any]:
    """CreateDataset with inline examples (async — poll to ACTIVE after). With no
    examples the ``source`` is omitted: an empty Draft, filled later (a dataset
    generation writes into it)."""
    kwargs: dict[str, Any] = {
        "datasetName": name,
        "clientToken": str(uuid.uuid4()),
    }
    if examples:
        kwargs["source"] = {"inlineExamples": {"examples": examples}}
    if description:
        kwargs["description"] = description
    return client.create_dataset(**kwargs)


def get_dataset(
    client: Any, *, dataset_id: str, version: str | None = None
) -> dict[str, Any]:
    """GetDataset — the DRAFT by default, or one published version when
    ``version`` (a version number, never the literal ``DRAFT``) is given."""
    kwargs: dict[str, Any] = {"datasetId": dataset_id}
    if version:
        kwargs["datasetVersion"] = version
    return client.get_dataset(**kwargs)


def list_datasets(client: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs = {"nextToken": token} if token else {}
        resp = client.list_datasets(**kwargs)
        out.extend(resp.get("datasets", []))
        token = resp.get("nextToken")
        if not token:
            return out


def list_dataset_examples(
    client: Any, *, dataset_id: str, version: str | None = None,
    generation_id: str | None = None,
) -> list[dict[str, Any]]:
    """All examples of a cloud dataset, in the schema they were created with
    (each carries a service-assigned ``exampleId`` on top). Reads the DRAFT
    unless ``version`` pins a published version; AWS only honours
    ``datasetVersion`` on the first page (later pages take it from the
    pagination token), so it is sent once. ``generation_id`` keeps only the
    examples one dataset generation wrote; that filter must ride on EVERY page
    (a filtered page can be empty and still carry a token)."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"datasetId": dataset_id}
        if generation_id:
            kwargs["filter"] = {"generationIds": [generation_id]}
        if token:
            kwargs["nextToken"] = token
        elif version:
            kwargs["datasetVersion"] = version
        resp = client.list_dataset_examples(**kwargs)
        out.extend(resp.get("examples", []))
        token = resp.get("nextToken")
        if not token:
            return out


def add_dataset_examples(
    client: Any, *, dataset_id: str, examples: list[dict[str, Any]]
) -> dict[str, Any]:
    """AddDatasetExamples onto the dataset's DRAFT — all-or-nothing validation,
    async (status goes UPDATING; poll to ACTIVE after)."""
    return client.add_dataset_examples(
        datasetId=dataset_id,
        clientToken=str(uuid.uuid4()),
        source={"inlineExamples": {"examples": examples}},
    )


def delete_dataset_examples(
    client: Any, *, dataset_id: str, example_ids: list[str]
) -> dict[str, Any]:
    """DeleteDatasetExamples from the DRAFT by service-assigned exampleId —
    all-or-nothing, async (poll to ACTIVE after)."""
    return client.delete_dataset_examples(
        datasetId=dataset_id, clientToken=str(uuid.uuid4()), exampleIds=example_ids
    )


# AddDatasetExamples / DeleteDatasetExamples / UpdateDatasetExamples take at most this
# many examples per call.
DATASET_EXAMPLES_PER_CALL = 1000


def update_dataset_examples(
    client: Any, *, dataset_id: str, examples: list[dict[str, Any]]
) -> dict[str, Any]:
    """UpdateDatasetExamples on the DRAFT — every element is ``{exampleId, scenario_id,
    …fields}`` and REPLACES that example outright (live-verified: fields left out are
    dropped, not merged), so send the complete scenario. All-or-nothing validation,
    async (poll to ACTIVE after)."""
    return client.update_dataset_examples(
        datasetId=dataset_id, clientToken=str(uuid.uuid4()), examples=examples
    )


def create_dataset_version(client: Any, *, dataset_id: str) -> dict[str, Any]:
    """Publish the DRAFT as the next immutable numbered version. The draft
    persists (draftStatus flips MODIFIED → UNMODIFIED); status goes UPDATING
    until the snapshot is taken — poll to ACTIVE after."""
    return client.create_dataset_version(datasetId=dataset_id, clientToken=str(uuid.uuid4()))


def list_dataset_versions(client: Any, *, dataset_id: str) -> list[dict[str, Any]]:
    """Published versions ({datasetVersion, exampleCount, createdAt}), newest
    first as AWS returns them; the DRAFT is not a version and is not listed."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"datasetId": dataset_id}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_dataset_versions(**kwargs)
        out.extend(resp.get("versions", []))
        token = resp.get("nextToken")
        if not token:
            return out


def delete_dataset(
    client: Any, *, dataset_id: str, version: str | None = None
) -> dict[str, Any]:
    """DeleteDataset — the whole dataset (draft + every version), or one
    published version when ``version`` is given."""
    kwargs: dict[str, Any] = {"datasetId": dataset_id}
    if version:
        kwargs["datasetVersion"] = version
    return client.delete_dataset(**kwargs)


# ─── Dataset generation (data plane, public preview) ────────────────────────
# StartDatasetGeneration reads an agent's traces and writes scenarios into a
# dataset's DRAFT (one generation per dataset at a time; the draft is locked
# — ConflictException — while it runs). Live facts: research/spike-findings.md
# of the 11-26-adopt-dataset-generation task, summarised in
# .trellis/spec/launchpad/pipeline-agentcore-source.md.
GENERATION_TERMINAL = {"COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"}


def start_dataset_generation(
    data: Any,
    *,
    dataset_id: str,
    name: str,
    scenario_type: str,
    source: dict[str, Any],
    client_token: str,
    description: str = "",
) -> dict[str, Any]:
    """StartDatasetGeneration (202) → ``{generationId, status: IN_PROGRESS, …}``.
    ``source`` is the ``traceGeneration`` member; ``client_token`` makes a retry of
    the same request return the same generation."""
    kwargs: dict[str, Any] = {
        "datasetId": dataset_id,
        "name": name,
        "scenarioType": scenario_type,
        "source": {"traceGeneration": source},
        "clientToken": client_token,
    }
    if description:
        kwargs["description"] = description[:200]
    return data.start_dataset_generation(**kwargs)


def list_dataset_generations(data: Any, *, dataset_id: str) -> list[dict[str, Any]]:
    """ListDatasetGenerations (response key ``datasetGenerations``), every page."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"datasetId": dataset_id}
        if token:
            kwargs["nextToken"] = token
        resp = data.list_dataset_generations(**kwargs)
        out.extend(resp.get("datasetGenerations", []))
        token = resp.get("nextToken")
        if not token:
            return out


def get_dataset_generation(data: Any, *, dataset_id: str, generation_id: str) -> dict[str, Any]:
    """GetDatasetGeneration — status, generationResults counts, errorDetails,
    redactionSummary, failureReason."""
    return data.get_dataset_generation(datasetId=dataset_id, generationId=generation_id)


def poll_dataset_active(
    client: Any,
    *,
    dataset_id: str,
    progress: Any = None,
    sleeper: Any = time.sleep,
    interval: float = 2.0,
    max_polls: int = 60,
) -> dict[str, Any]:
    """Poll GetDataset (the DRAFT) until ACTIVE. CREATING and UPDATING are in
    progress; CREATE_FAILED / UPDATE_FAILED raise RuntimeError carrying the AWS
    failureReason; TimeoutError after ``max_polls``."""
    for _ in range(max_polls):
        result = client.get_dataset(datasetId=dataset_id)
        status = result.get("status")
        if progress:
            progress(f"dataset status: {status}")
        if status == "ACTIVE":
            return result
        if status in DATASET_FAILED:
            reason = result.get("failureReason") or "unknown failure"
            verb = "creation" if status == "CREATE_FAILED" else "update"
            raise RuntimeError(f"dataset {verb} failed: {reason}")
        sleeper(interval)
    raise TimeoutError(f"dataset {dataset_id} not ACTIVE after {max_polls} polls")


# ─── Online evaluation configs (control plane) ──────────────────────────────
# Continuous, sampled scoring of live sessions. Results land in a per-config
# CloudWatch log group (also EMF metrics under Bedrock-AgentCore/Evaluations).

ONLINE_EVAL_RESULTS_PREFIX = "/aws/bedrock-agentcore/evaluations/results/"


def online_eval_results_log_group(config_id: str) -> str:
    """The results log group AWS creates for a config (live-verified shape)."""
    return f"{ONLINE_EVAL_RESULTS_PREFIX}{config_id}"


def list_online_eval_configs(client: Any) -> list[dict[str, Any]]:
    """Every online evaluation config summary in the account/region."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_online_evaluation_configs(**kwargs)
        out.extend(resp.get("onlineEvaluationConfigs", []))
        token = resp.get("nextToken")
        if not token:
            return out


def get_online_eval_config(client: Any, *, config_id: str) -> dict[str, Any]:
    return client.get_online_evaluation_config(onlineEvaluationConfigId=config_id)


def create_online_eval_config(
    client: Any,
    *,
    name: str,
    description: str,
    log_group: str,
    service_name: str,
    evaluators: Sequence[str] | None,
    rule: dict[str, Any],
    role_arn: str,
    enable_on_create: bool,
) -> dict[str, Any]:
    """``CreateOnlineEvaluationConfig`` with the platform's fixed data-source shape.

    ``rule`` must be complete (sampling + session timeout + filters): AWS treats
    it as one value on Update, so the caller owns its assembly in one place.
    """
    kwargs: dict[str, Any] = {
        "onlineEvaluationConfigName": name,
        "description": description,
        "dataSourceConfig": {
            "cloudWatchLogs": {"logGroupNames": [log_group], "serviceNames": [service_name]}
        },
        "rule": rule,
        "evaluationExecutionRoleArn": role_arn,
        "enableOnCreate": enable_on_create,
        "clientToken": str(uuid.uuid4()),
    }
    kwargs["evaluators"] = [{"evaluatorId": e} for e in (evaluators or [])]
    return client.create_online_evaluation_config(**kwargs)


def list_batch_evaluations(client: Any, *, limit: int = 300) -> list[dict[str, Any]]:
    """Batch evaluation summaries, newest first. The API does not order by
    creation time (live-verified), so every page is read (bounded by ``limit``)
    and sorted here."""
    out: list[dict[str, Any]] = []
    token: str | None = None
    while len(out) < limit:
        kwargs: dict[str, Any] = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        resp = client.list_batch_evaluations(**kwargs)
        out.extend(resp.get("batchEvaluations", []))
        token = resp.get("nextToken")
        if not token:
            break
    out.sort(key=lambda b: str(b.get("createdAt") or ""), reverse=True)
    return out[:limit]


def report_source_arn(batch: dict[str, Any]) -> str | None:
    """Config ARN a batch evaluation was sourced from, or None for cloudWatchLogs
    sources (console runs)."""
    src = (batch.get("dataSourceConfig") or {}).get("onlineEvaluationConfigSource") or {}
    return src.get("onlineEvaluationConfigArn") or None


def update_online_eval_config(client: Any, *, config_id: str, **fields: Any) -> dict[str, Any]:
    """``UpdateOnlineEvaluationConfig``: omitted top-level fields are kept, but a
    supplied ``rule`` REPLACES the whole rule (filters + sessionConfig included —
    live-verified 2026-09-02). Pass the complete rule or none at all."""
    return client.update_online_evaluation_config(
        onlineEvaluationConfigId=config_id, clientToken=str(uuid.uuid4()), **fields
    )


def delete_online_eval_config(client: Any, *, config_id: str) -> dict[str, Any]:
    """Delete works while ENABLED (live-verified); the results log group survives."""
    return client.delete_online_evaluation_config(onlineEvaluationConfigId=config_id)
