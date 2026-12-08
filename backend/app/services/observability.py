"""Observability aggregations — Logs Insights over AgentCore telemetry + metrics.

Design contract: design/mockup-observability.html. Every view is served from a
60s TTL cache so the (slow, billed-per-scan) Logs Insights queries run at most
once a minute per (view, range). Tokens-by-model comes from the
`bedrock-agentcore` metrics namespace (gen_ai.client.token.usage, per the
mockup); top tools and all trace/session rollups cover both the legacy shared
aws/spans destination and unified per-runtime log groups.

Cost figures are advisory estimates, labelled with their `cost_source`: AgentCore
Observability's own per-span figure (`aws.cost.total`, agent cost visibility — model
calls, Runtime compute, Gateway, Memory, tools) wherever AgentCore priced the span,
else token counts × config `model_prices` (USD per 1M tokens, substring-matched on the
model id; unknown model → None) for the LLM calls it did not price (`estimate`); a
rollup holding both is `mixed` (`blended_cost`).
"""

import json
import re
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Any

from botocore.exceptions import ClientError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import current_project, project_context
from app.evaluation.models import EvalRun
from app.models.ledger import Agent, ChatMessage, ChatSession
from app.models.projects import PROJECT_ID_PATTERN
from app.optimization.models import Experiment
from app.services import inference_profiles, memory, memory_ownership
from app.services.agentcore import evaluation as agentcore_evaluation
from app.services.agentcore.client import data_client
from app.services.observability_messages import (
    GEN_AI_MESSAGE_EVENTS,
    MESSAGE_SPANS_CAP,
    message_event_session_ids,
    parse_message_events,
    span_attribute_messages,
)
from app.services.observability_messages import (
    MESSAGE_TEXT_CAP as MESSAGE_TEXT_CAP,
)
from app.services.project_telemetry import ATTR_PROJECT
from app.services.workspace import WorkspaceContext

SPANS_LOG_GROUP = "aws/spans"
RUNTIME_LOG_GROUP_PREFIX = "/aws/bedrock-agentcore/runtimes/"
SPANS_SOURCE = (
    "SOURCE logGroups(namePrefix: "
    f"['{SPANS_LOG_GROUP}', '{RUNTIME_LOG_GROUP_PREFIX}'])"
)
RANGE_HOURS = {"1h": 1, "6h": 6, "24h": 24, "7d": 168}
BIN_BY_RANGE = {"1h": "5m", "6h": "15m", "24h": "1h", "7d": "6h"}
# List caps: the UI paginates client-side (50/100/200 per page), so fetch a
# deeper window per Logs Insights query; row counts this size are cheap.
TRACE_LIMIT = 500
ROOT_TRACE_CHUNK = 100  # trace ids per roots query (~3.5k chars of filter)
SESSION_LIMIT = 500
SPANS_PER_TRACE = 500
# On-demand scoring sends a whole session to Evaluate (model cap 20k spans);
# a bounded Logs Insights fetch keeps one call's payload and scan predictable.
SESSION_SPANS_LIMIT = 2000
MAX_ON_DEMAND_EVALUATORS = 5
CACHE_TTL_SECONDS = 60.0
QUERY_DEADLINE_SECONDS = 55
NANOS_PER_MS = 1_000_000
# A trace's entry span. AgentCore Runtime and Harness invocations never export a
# parentless span: even `POST /invocations` carries the caller's parentSpanId
# (measured 2026-10-14: zero parentless spans on the us-east-1 hub over 24h, so
# "no parent" alone counted no traces there). Parentless spans still count, for
# OTel sources that emit a true root. A trace can hold two `POST /invocations`
# spans (a Harness and its backing runtime), so anything that counts traces must
# aggregate per traceId first (see the dashboard queries).
#
# AgentCore Memory spans (1 / 0). With the memory's trace delivery open (#411, so
# AgentCore prices Memory), AgentCore writes a span for every Memory API call, carrying
# `memory.id` (devguide "Provided span data") and, once priced, `aws.resource.type
# AWS::BedrockAgentCore::Memory`. A call made inside an agent invocation joins that
# trace; one with no incoming trace context (the Launchpad backend reading a session's
# events or a memory's records) is a parentless trace of its own whose service.name is
# the memory id. Such a memory-only trace is no agent's trajectory: it is never a root,
# and the trace and session lists drop a trace / session made of nothing else. The
# spans stay in every sum, so a mixed trace keeps its Memory spans and their cost.
MEMORY_SPAN_FIELD = (
    "(1 - (1 - ispresent(attributes.memory.id))"
    ' * (1 - strcontains(coalesce(attributes.aws.resource.type, ""), "::Memory")))'
)
# The same test as a `filter` predicate: Logs Insights refuses arithmetic or
# strcontains() as a filter condition (MalformedQueryException, live 2026-12-08).
NOT_MEMORY_SPAN = (
    'not ispresent(attributes.memory.id)'
    ' and coalesce(attributes.aws.resource.type, "") not like /::Memory/'
)
ROOT_SPAN_FILTER = (
    '(not ispresent(parentSpanId) or name = "POST /invocations")'
    f" and {NOT_MEMORY_SPAN}"
)

# Anthropic-convention multipliers applied when a price entry has no explicit
# cache_read / cache_write rate — advisory, like every cost figure here.
CACHE_READ_FACTOR = 0.1
CACHE_WRITE_FACTOR = 1.25

# The router enforces these shapes too; re-checked here (defense in depth)
# because the ids are interpolated into Logs Insights query strings.
# AgentCore only bounds runtimeSessionId by length (33..256, no alphabet), and
# external integrations compose ids such as `<ulid>#feishu#<chat_id>` — so the
# allowlist admits `#` `:` `.` `@` while still excluding the characters that
# would matter inside a double-quoted Logs Insights literal (`"`, `\`, `|`).
TRACE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_\-#:.@]{8,256}$")
# The span resource attribute naming an isolated project's agent (design §10.8,
# `services/project_telemetry.py`); its value is a project slug, re-checked before it
# is read from a row or interpolated into a filter.
SPAN_PROJECT_ATTR = ATTR_PROJECT
_PROJECT_RE = re.compile(PROJECT_ID_PATTERN)

_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()
_KEY_LOCKS: dict[str, threading.Lock] = {}


def _require(pattern: re.Pattern[str], value: str, what: str) -> str:
    if not pattern.fullmatch(value):
        raise AppError("observability.bad_id", f"invalid {what}", status_code=422)
    return value


def _now() -> float:
    return time.time()


def reset_cache() -> None:
    _CACHE.clear()
    _KEY_LOCKS.clear()


def cached(key: str, force: bool, build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """60s TTL cache with per-key single-flight (Logs Insights is billed per
    scan — concurrent misses must not stampede) and expired-entry eviction
    (detail keys are per trace/session id and would otherwise accumulate)."""

    def lookup() -> dict[str, Any] | None:
        hit = _CACHE.get(key)
        if hit and not force and _now() - hit[0] < CACHE_TTL_SECONDS:
            return {**hit[1], "cache": {"hit": True, "age_seconds": round(_now() - hit[0], 1)}}
        return None

    if (fresh := lookup()) is not None:
        return fresh
    with _CACHE_LOCK:
        key_lock = _KEY_LOCKS.setdefault(key, threading.Lock())
    with key_lock:
        if (fresh := lookup()) is not None:  # a concurrent request built it
            return fresh
        value = build()
        now = _now()
        with _CACHE_LOCK:
            for stale in [k for k, (ts, _) in _CACHE.items() if now - ts >= CACHE_TTL_SECONDS]:
                _CACHE.pop(stale, None)
                _KEY_LOCKS.pop(stale, None)
            _CACHE[key] = (now, value)
    return {**value, "cache": {"hit": False, "age_seconds": 0.0}}


def logs_client(workspace: WorkspaceContext) -> Any:
    return workspace.client("logs")


def cw_client(workspace: WorkspaceContext) -> Any:
    return workspace.client("cloudwatch")


# ── Logs Insights runner ────────────────────────────────────────────────────


def _start_query(
    logs: Any, query: str, start: int, end: int,
    log_groups: list[str] | None = None,
) -> str | None:
    """Returns the query id, or None when the target log group doesn't exist
    (fresh account before any agent traffic) — callers degrade to empty rows."""
    if log_groups:
        target: dict[str, Any] = {"logGroupNames": log_groups}
    elif query.lstrip().startswith("SOURCE "):
        target = {}
    else:
        target = {"logGroupName": SPANS_LOG_GROUP}
    for attempt in (0, 1):
        try:
            return logs.start_query(
                **target,
                startTime=start,
                endTime=end,
                queryString=query,
            )["queryId"]
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code == "ResourceNotFoundException":
                return None
            if attempt == 0 and code in ("ThrottlingException", "LimitExceededException"):
                # One bounded backoff prevents an immediate repeat throttle.
                time.sleep(1.5)  # nosemgrep: arbitrary-sleep
                continue
            raise AppError(
                "observability.query_failed",
                f"Logs Insights start_query failed: {code}",
                status_code=502,
            ) from exc
    raise AppError("observability.query_failed", "unreachable", status_code=502)


def run_insights_queries(
    queries: dict[str, str], hours: int, logs: Any = None,
    log_groups: list[str] | None = None,
    workspace: WorkspaceContext | None = None,
    window: tuple[int, int] | None = None,
) -> dict[str, list[dict[str, str]]]:
    """Start all queries concurrently, poll each to completion, flatten rows.

    Queries run in the workspace's region — CloudWatch Logs is regional, so a
    caller must supply either a ``logs`` client or the ``workspace`` to build one
    from. ``window`` = (start, end) epoch seconds overrides the trailing ``hours``
    (a calendar period: last week, last month…).
    """
    if logs is None:
        if workspace is None:
            raise ValueError("run_insights_queries needs either logs or workspace")
        logs = logs_client(workspace)
    if window is not None:
        start, end = int(window[0]), int(window[1])
    else:
        end = int(_now())
        start = end - hours * 3600
    query_ids = {
        name: _start_query(logs, q, start, end, log_groups=log_groups)
        for name, q in queries.items()
    }
    results: dict[str, list[dict[str, str]]] = {}
    deadline = time.time() + QUERY_DEADLINE_SECONDS
    for name, qid in query_ids.items():
        if qid is None:  # log group missing — empty view, not an error
            results[name] = []
            continue
        while True:
            try:
                res = logs.get_query_results(queryId=qid)
            except ClientError as exc:
                code = exc.response.get("Error", {}).get("Code", "")
                raise AppError(
                    "observability.query_failed",
                    f"Logs Insights polling failed: {code}",
                    status_code=502,
                ) from exc
            status = res["status"]
            if status == "Complete":
                results[name] = [
                    {f["field"]: f["value"] for f in row if f["field"] != "@ptr"}
                    for row in res["results"]
                ]
                break
            if status in ("Failed", "Cancelled", "Timeout"):
                raise AppError(
                    "observability.query_failed",
                    f"Logs Insights query '{name}' ended with status {status}",
                    status_code=502,
                )
            if time.time() > deadline:
                try:
                    logs.stop_query(queryId=qid)  # don't keep billing a lost query
                except ClientError:
                    pass
                raise AppError(
                    "observability.query_failed",
                    f"Logs Insights query '{name}' timed out after "
                    f"{QUERY_DEADLINE_SECONDS}s",
                    status_code=502,
                )
            # Deliberate query polling interval; max attempts bound the wait.
            time.sleep(0.8)  # nosemgrep: arbitrary-sleep
    return results


# ── Query builders (shapes validated against live aws/spans data) ──────────


# Aggregations restrict token sums/LLM counts to one token-bearing span:
# (a) agent-level spans (operation.name=invoke_agent) repeat their children's
# gen_ai.usage.* values, and (b) the Strands SDK emits each LLM call twice —
# a framework wrapper span (gen_ai.system=strands-agents) plus the terminal
# provider span (gen_ai.system=aws.bedrock) with identical token counts (both
# verified against live data; naive sums count 2-3x). Native Claude SDK spans
# instead put the aggregate usage on their OpenInference AGENT root.
_MODEL_FIELD = "coalesce(attributes.gen_ai.request.model, attributes.llm.model_name)"
_INPUT_TOKENS_FIELD = (
    "coalesce(attributes.gen_ai.usage.input_tokens, attributes.llm.token_count.prompt)"
)
_OUTPUT_TOKENS_FIELD = (
    "coalesce(attributes.gen_ai.usage.output_tokens, attributes.llm.token_count.completion)"
)
_CACHE_READ_FIELD = (
    "coalesce(attributes.gen_ai.usage.cache_read_input_tokens, "
    "attributes.llm.token_count.prompt_details.cache_read)"
)
_CACHE_WRITE_FIELD = (
    "coalesce(attributes.gen_ai.usage.cache_write_input_tokens, "
    "attributes.llm.token_count.prompt_details.cache_write)"
)
_NATIVE_AGENT_FIELD = (
    'strcontains(coalesce(attributes.openinference.span.kind, ""), "AGENT")'
)
_OPERATION_FIELD = 'coalesce(attributes.gen_ai.operation.name, "")'

# The `x * is_llm` multiplication is Logs Insights' conditional sum.
_IS_LLM_FIELDS = f"""fields {_MODEL_FIELD} as telemetry_model,
       ((strcontains({_OPERATION_FIELD}, "chat")
        + strcontains({_OPERATION_FIELD}, "text_completion")
        + strcontains({_OPERATION_FIELD}, "generate_content"))
        * (1 - strcontains(coalesce(attributes.gen_ai.system, ""), "strands-agents"))
        * (1 - {_NATIVE_AGENT_FIELD})
        + {_NATIVE_AGENT_FIELD}) as is_llm,
       strcontains(status.code, "ERROR") as is_error
| fields {_INPUT_TOKENS_FIELD} * is_llm as llm_in,
         {_OUTPUT_TOKENS_FIELD} * is_llm as llm_out,
         {_CACHE_READ_FIELD} * is_llm as llm_cache_read,
         {_CACHE_WRITE_FIELD} * is_llm as llm_cache_write"""

# AgentCore Observability's own cost estimate (agent cost visibility, preview since
# 2026-12): AgentCore writes `aws.cost.total` (USD, public list rates) on every span it
# prices — the provider model-call span (never the Strands wrapper or invoke_agent, so
# summing every span's figure counts each call once), `AgentCore.Runtime` (compute,
# in its own trace but carrying session.id), and the Gateway / Memory / tool spans.
# A span it could not price carries the STRING "unavailable".
#
# The number is extracted with `parse`, never read as a field: summing a JSON field
# that holds a string in even one row blanks the whole stats result (verified live,
# 2026-12-02), while a parsed field that does not match a number is simply absent.
_AWS_COST_PARSE = (
    r'parse @message /"aws\.cost\.total":(?<aws_cost_num>-?[0-9][0-9.eE+-]*)/'
)
# Per-span fields carry an `s_` prefix: a stats alias may not reuse an ephemeral
# field's name (MalformedQueryException), and the rows keep the unprefixed names.
_AWS_PRICED_FIELDS = f"""{_AWS_COST_PARSE}
| fields ispresent(aws_cost_num)
         * strcontains(coalesce(attributes.aws.cost.currency, "USD"), "USD") as s_aws_priced,
         strcontains(coalesce(attributes.aws.cost.total, ""), "unavailable") as s_aws_unavailable,
         strcontains(coalesce(attributes.aws.resource.type, ""), "::Runtime") as s_is_runtime"""

# `_IS_LLM_FIELDS` plus the AWS figure, split so a rollup can blend it with the price
# map: `aws_cost` is what AgentCore priced (every span kind), `fb_*` the LLM-call tokens
# AgentCore did NOT price (non-Bedrock providers, Claude-SDK manual telemetry, spans
# from before cost visibility) — only those are priced from the `model_prices` map.
_COST_FIELDS = f"""{_IS_LLM_FIELDS}
| {_AWS_PRICED_FIELDS}
| fields coalesce(aws_cost_num, 0) * s_aws_priced as s_aws_cost,
         coalesce(aws_cost_num, 0) * s_aws_priced * is_llm as s_aws_llm_cost,
         coalesce(aws_cost_num, 0) * s_aws_priced * s_is_runtime as s_aws_runtime_cost,
         llm_in * (1 - s_aws_priced) as s_fb_in,
         llm_out * (1 - s_aws_priced) as s_fb_out,
         llm_cache_read * (1 - s_aws_priced) as s_fb_cache_read,
         llm_cache_write * (1 - s_aws_priced) as s_fb_cache_write"""
_COST_STATS = """sum(s_aws_cost) as aws_cost, sum(s_aws_llm_cost) as aws_llm_cost,
        sum(s_aws_runtime_cost) as aws_runtime_cost,
        sum(s_aws_priced) as aws_priced, sum(s_aws_unavailable) as aws_unavailable,
        sum(s_fb_in) as fb_in, sum(s_fb_out) as fb_out,
        sum(s_fb_cache_read) as fb_cache_read, sum(s_fb_cache_write) as fb_cache_write"""


def q_trace_aggregates(session_id: str | None = None, limit: int = TRACE_LIMIT) -> str:
    if session_id is not None:
        _require(SESSION_ID_RE, session_id, "session id")
    filters = ["ispresent(startTimeUnixNano)"]
    if session_id:
        filters.append(f'attributes.session.id = "{session_id}"')
    return f"""
{SPANS_SOURCE}
| filter {" and ".join(filters)}
| {_COST_FIELDS}
| fields {MEMORY_SPAN_FIELD} as s_is_memory
| stats count(*) as span_count, sum(is_llm) as llm_count,
        sum(llm_in) as tokens_in,
        sum(llm_out) as tokens_out,
        sum(llm_cache_read) as cache_read,
        sum(llm_cache_write) as cache_write,
        {_COST_STATS},
        sum(is_error) as error_count,
        min(startTimeUnixNano) as start_ns, max(endTimeUnixNano) as end_ns,
        latest(attributes.session.id) as session_id,
        latest(resource.attributes.service.name) as service,
        latest(resource.attributes.{SPAN_PROJECT_ATTR}) as project,
        latest(telemetry_model) as model,
        count_distinct(telemetry_model) as model_count,
        sum(s_is_memory) as memory_spans
  by traceId
| filter memory_spans < span_count
| sort start_ns desc
| limit {limit}
"""


def q_traces_for_sessions(session_ids: list[str]) -> str:
    """Per-trace aggregates for an explicit set of sessions (an evaluation run's)."""
    for session_id in session_ids:
        _require(SESSION_ID_RE, session_id, "session id")
    quoted = ", ".join(f'"{sid}"' for sid in session_ids)
    return f"""
{SPANS_SOURCE}
| filter ispresent(startTimeUnixNano) and attributes.session.id in [{quoted}]
| {_COST_FIELDS}
| stats sum(llm_in) as tokens_in, sum(llm_out) as tokens_out,
        sum(llm_cache_read) as cache_read, sum(llm_cache_write) as cache_write,
        {_COST_STATS},
        min(startTimeUnixNano) as start_ns, max(endTimeUnixNano) as end_ns,
        latest(attributes.session.id) as session_id,
        latest(telemetry_model) as model
  by traceId
| limit 10000
"""


SESSION_METRICS_BATCH = 50


def session_metrics_bulk(
    session_ids: list[str], workspace: WorkspaceContext, *, hours: int = 168
) -> dict[str, dict[str, float | None]]:
    """latency (mean trace duration, ms), tokens and estimated cost per session.

    One Logs Insights query per 50 sessions — what the Agent-DLC metric criteria read
    (performance: latency; cost: tokens and cost per session). A session with no spans
    yet maps to an empty dict, which the criterion engine reports as a metric gap.
    """
    out: dict[str, dict[str, float | None]] = {sid: {} for sid in session_ids}
    valid = [sid for sid in session_ids if SESSION_ID_RE.match(sid or "")]
    logs = logs_client(workspace)
    per_session: dict[str, dict[str, Any]] = {}
    for start in range(0, len(valid), SESSION_METRICS_BATCH):
        batch = valid[start:start + SESSION_METRICS_BATCH]
        rows = run_insights_queries(
            {"traces": q_traces_for_sessions(batch)}, hours=hours, logs=logs
        ).get("traces") or []
        for row in rows:
            sid = row.get("session_id")
            if not sid:
                continue
            acc = per_session.setdefault(sid, {
                "durations": [], "tokens": 0.0, "cost": 0.0, "priced": True,
                "runtime": 0.0, "runtime_priced": False, "sources": set(),
            })
            start_ns, end_ns = _num(row, "start_ns"), _num(row, "end_ns")
            # AgentCore's compute span is a zero-length trace of its own — not a turn
            if end_ns > start_ns:
                acc["durations"].append((end_ns - start_ns) / NANOS_PER_MS)
            tin, tout = _num(row, "tokens_in"), _num(row, "tokens_out")
            acc["tokens"] += tin + tout
            # Runtime compute stays out of `cost_usd` (the agent's spend per session the
            # criteria and history compare against); it is reported on its own.
            cost = blended_cost(row, row.get("model") or None, exclude_runtime=True)
            if _num(row, "aws_runtime_cost") > 0:
                acc["runtime"] += _num(row, "aws_runtime_cost")
                acc["runtime_priced"] = True
            if cost["usd"] is None:
                # a trace with no LLM tokens (AgentCore's compute span, a tool-only
                # turn) has nothing to price; only unpriced tokens make the session so
                if tin + tout > 0:
                    acc["priced"] = False
            else:
                acc["cost"] += cost["usd"]
                acc["sources"].add(cost["source"])
    for sid, acc in per_session.items():
        durations = acc["durations"]
        out[sid] = {
            "latency_ms": (sum(durations) / len(durations)) if durations else None,
            "tokens": acc["tokens"],
            "cost_usd": round(acc["cost"], 6) if acc["priced"] else None,
            "cost_source": merge_cost_sources(acc["sources"]) if acc["priced"] else None,
            # AgentCore-priced Runtime compute (None: not reported for this session)
            "runtime_cost_usd": round(acc["runtime"], 6) if acc["runtime_priced"] else None,
        }
    return out


def q_root_spans(trace_ids: list[str] | None = None, limit: int = 3 * TRACE_LIMIT) -> str:
    # No session variant: root spans don't reliably carry session.id, so session
    # views join roots by traceId against the session-filtered aggregates —
    # `trace_ids` narrows the scan to those traces (an unfiltered roots query
    # over 7d is the slow half of a session view, and its newest-N cap can miss
    # an older session's roots entirely).
    # A trace may have two root rows; the consumer keys them by traceId over this
    # newest-first list, so the earliest-starting (outermost) root wins.
    filters = ["ispresent(startTimeUnixNano)", ROOT_SPAN_FILTER]
    if trace_ids is not None:
        for trace_id in trace_ids:
            _require(TRACE_ID_RE, trace_id, "trace id")
        quoted = ", ".join(f'"{t}"' for t in trace_ids)
        filters.insert(0, f"traceId in [{quoted}]")
    return f"""
{SPANS_SOURCE}
| filter {" and ".join(filters)}
| fields name, traceId, resource.attributes.service.name as service,
         durationNano, startTimeUnixNano, status.code as status_code
| sort startTimeUnixNano desc
| limit {limit}
"""


# Which of a session's spans may say who ran it and when. Every span AgentCore writes
# itself carries `aws.resource.type = AWS::BedrockAgentCore::*` and the session's
# `session.id`, but none of them is a turn of the conversation:
# - a side span (Memory, Gateway, ...) is not even the agent's: the platform's own
#   chat-history read is a Memory `ListEvents` span stamped with the session id, so
#   letting it count made a session the playground had just shown belong to
#   `launchpad_memory-*`, move its "last active" to the read, and gain a trace per read;
# - an `AgentCore.Runtime` span is the agent's compute meter: it names the agent's
#   runtime (a fair `service`), but AgentCore writes one per metering interval, each in
#   a trace of its own, for as long as the runtime session lives — 33-37 of them for a
#   one- or two-turn chat with a ~35 min idle tail (measured live, 2026-12-08), which
#   made every Runtime-backed session "multi-turn" and active long after its last turn.
# So `service` skips side spans, and first/last/traces read the agent's own spans (the
# container's telemetry and `POST /invocations`). Each falls back a tier when a session
# has none of those spans (e.g. an agent exporting no telemetry of its own). Cost,
# tokens and errors still sum every span.
_SPAN_ROLE_FIELDS = """fields
           strcontains(coalesce(attributes.aws.resource.type, ""), "AWS::BedrockAgentCore::")
           as s_agentcore,
         s_agentcore - strcontains(coalesce(attributes.aws.resource.type, ""), "::Runtime")
           as s_side
| fields if(s_side > 0, null, resource.attributes.service.name) as s_agent_service,
         if(s_side > 0, null, startTimeUnixNano) as s_agent_start,
         if(s_side > 0, null, endTimeUnixNano) as s_agent_end,
         if(s_side > 0, null, traceId) as s_agent_trace,
         if(s_agentcore > 0, null, startTimeUnixNano) as s_own_start,
         if(s_agentcore > 0, null, endTimeUnixNano) as s_own_end,
         if(s_agentcore > 0, null, traceId) as s_own_trace"""


def q_session_aggregates(limit: int = SESSION_LIMIT) -> str:
    # `latest`/`min`/`max`/`count_distinct` skip the nulls the role fields leave
    # (verified live, 2026-12-08).
    return f"""
{SPANS_SOURCE}
| filter ispresent(startTimeUnixNano) and ispresent(attributes.session.id)
| {_COST_FIELDS}
| {_SPAN_ROLE_FIELDS}
| fields {MEMORY_SPAN_FIELD} as s_is_memory
| stats count_distinct(s_own_trace) as own_traces,
        count_distinct(s_agent_trace) as agent_traces, count_distinct(traceId) as any_traces,
        sum(is_llm) as llm_calls,
        sum(llm_in) as tokens_in,
        sum(llm_out) as tokens_out,
        sum(llm_cache_read) as cache_read, sum(llm_cache_write) as cache_write,
        {_COST_STATS},
        sum(is_error) as errors,
        min(s_own_start) as own_first_ns, max(s_own_end) as own_last_ns,
        min(s_agent_start) as agent_first_ns, max(s_agent_end) as agent_last_ns,
        min(startTimeUnixNano) as any_first_ns, max(endTimeUnixNano) as any_last_ns,
        latest(s_agent_service) as agent_service,
        latest(resource.attributes.service.name) as any_service,
        latest(resource.attributes.{SPAN_PROJECT_ATTR}) as project,
        latest(telemetry_model) as model,
        count(*) as span_count, sum(s_is_memory) as memory_spans
  by attributes.session.id as session_id
| filter memory_spans < span_count
| fields coalesce(agent_service, any_service) as service,
         coalesce(own_first_ns, agent_first_ns, any_first_ns) as first_ns,
         coalesce(own_last_ns, agent_last_ns, any_last_ns) as last_ns,
         if(own_traces > 0, own_traces, if(agent_traces > 0, agent_traces, any_traces))
           as traces
| sort last_ns desc
| limit {limit}
"""


def q_dashboard_series(range_key: str, scope: str = "") -> str:
    return f"""
{SPANS_SOURCE}{scope}
| filter ispresent(startTimeUnixNano) and {ROOT_SPAN_FILTER}
| fields strcontains(status.code, "ERROR") as is_error
| stats max(durationNano) as dur, max(is_error) as err
  by traceId, bin({BIN_BY_RANGE[range_key]}) as bucket
| stats count(*) as traces, sum(err) as errors,
        pct(dur, 50) as p50_nano, pct(dur, 95) as p95_nano
  by bucket
| sort bucket asc
| limit 200
"""


def q_dashboard_totals(scope: str = "") -> str:
    return f"""
{SPANS_SOURCE}{scope}
| filter ispresent(startTimeUnixNano) and {ROOT_SPAN_FILTER}
| fields strcontains(status.code, "ERROR") as is_error
| stats max(durationNano) as dur, max(is_error) as err by traceId
| stats count(*) as traces, sum(err) as errors,
        pct(dur, 50) as p50_nano, pct(dur, 95) as p95_nano
"""


def q_dashboard_distincts(scope: str = "") -> str:
    return f"""
{SPANS_SOURCE}{scope}
| filter ispresent(startTimeUnixNano) and ispresent(attributes.session.id)
| {_SPAN_ROLE_FIELDS}
| stats count_distinct(attributes.session.id) as sessions,
        count_distinct(s_agent_service) as agents
"""


def q_top_tools(limit: int = 10, scope: str = "") -> str:
    return f"""
{SPANS_SOURCE}{scope}
| filter ispresent(startTimeUnixNano)
    and (ispresent(attributes.gen_ai.tool.name) or ispresent(attributes.tool.name))
| fields coalesce(attributes.gen_ai.tool.name, attributes.tool.name) as tool,
         strcontains(status.code, "ERROR") as is_error
| stats count(*) as calls, sum(is_error) as errors
  by tool
| sort calls desc
| limit {limit}
"""


def q_tokens_by_model(limit: int = 25, scope: str = "") -> str:
    """Per-model token sums from spans — the one source every agent kind feeds.

    Sums provider (non-wrapper) LLM spans, but also carries the Strands wrapper
    sums per model: non-Bedrock providers (e.g. Mantle ``openai.*`` models) emit
    the wrapper span ONLY, so a model whose provider sums are zero falls back to
    its wrapper sums in ``_tokens_by_model_rows`` — the group-by mirror of the
    per-trace "prefer non-wrapper, fall back to wrapper" rollup rule.
    """
    return f"""
{SPANS_SOURCE}{scope}
| filter ispresent(startTimeUnixNano)
    and (ispresent(attributes.gen_ai.request.model) or ispresent(attributes.llm.model_name))
| fields {_MODEL_FIELD} as telemetry_model,
       ((strcontains({_OPERATION_FIELD}, "chat")
        + strcontains({_OPERATION_FIELD}, "text_completion")
        + strcontains({_OPERATION_FIELD}, "generate_content")
        ) * (1 - {_NATIVE_AGENT_FIELD})
        + {_NATIVE_AGENT_FIELD}) as is_call,
       strcontains(coalesce(attributes.gen_ai.system, ""), "strands-agents") as is_wrapper
| {_AWS_PRICED_FIELDS}
| fields {_INPUT_TOKENS_FIELD} * is_call * (1 - is_wrapper) as llm_in,
         {_OUTPUT_TOKENS_FIELD} * is_call * (1 - is_wrapper) as llm_out,
         {_INPUT_TOKENS_FIELD} * is_call * is_wrapper as wrap_in,
         {_OUTPUT_TOKENS_FIELD} * is_call * is_wrapper as wrap_out,
         coalesce(aws_cost_num, 0) * s_aws_priced as s_aws_cost
| fields llm_in * (1 - s_aws_priced) as s_fb_in, llm_out * (1 - s_aws_priced) as s_fb_out
| stats sum(llm_in) as tokens_in, sum(llm_out) as tokens_out,
        sum(wrap_in) as wrapper_in, sum(wrap_out) as wrapper_out,
        sum(s_aws_cost) as aws_cost, sum(s_aws_priced) as aws_priced,
        sum(s_aws_unavailable) as aws_unavailable,
        sum(s_fb_in) as fb_in, sum(s_fb_out) as fb_out
  by telemetry_model as model
| limit {limit}
"""


def q_cost_by_resource(scope: str = "") -> str:
    """AgentCore's priced spans by resource type (Runtime compute, Gateway, Memory,
    Browser, Code Interpreter…; model calls carry no type → `inference`)."""
    return f"""
{SPANS_SOURCE}{scope}
| filter ispresent(startTimeUnixNano) and ispresent(attributes.aws.cost.total)
| {_AWS_PRICED_FIELDS}
| fields coalesce(attributes.aws.resource.type, "inference") as resource_type,
         coalesce(aws_cost_num, 0) * s_aws_priced as s_aws_cost
| stats sum(s_aws_cost) as usd, sum(s_aws_priced) as priced,
        sum(s_aws_unavailable) as unavailable
  by resource_type
| limit 50
"""


def _tokens_by_model_rows(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Project q_tokens_by_model rows into the tokens_by_model response shape."""
    prices = get_settings().model_prices
    out: list[dict[str, Any]] = []
    for row in rows:
        tokens_in, tokens_out = _num(row, "tokens_in"), _num(row, "tokens_out")
        priced_row: dict[str, Any] = dict(row)
        if not (tokens_in or tokens_out):  # wrapper-only provider (see builder)
            tokens_in, tokens_out = _num(row, "wrapper_in"), _num(row, "wrapper_out")
            # AgentCore never prices the wrapper span: all of it is fallback
            priced_row.update(tokens_in=tokens_in, tokens_out=tokens_out,
                              fb_in=tokens_in, fb_out=tokens_out)
        if not (tokens_in or tokens_out):
            continue
        model = row.get("model") or "unknown"
        cost = blended_cost(priced_row, model, prices)
        out.append(
            {
                "model": model,
                "input": round(tokens_in),
                "output": round(tokens_out),
                "total": round(tokens_in + tokens_out),
                "est_cost_usd": cost["usd"],
                "cost_source": cost["source"],
            }
        )
    out.sort(key=lambda r: -r["total"])
    return out


RESOURCE_TYPE_PREFIX = "AWS::BedrockAgentCore::"


def _cost_by_resource_rows(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """q_cost_by_resource rows → `[{resource_type, usd, priced_spans, unavailable_spans}]`
    (`resource_type` short: `Runtime`, `Gateway`, … or `inference`), costliest first."""
    out = []
    for row in rows:
        kind = str(row.get("resource_type") or "inference")
        out.append({
            "resource_type": kind.removeprefix(RESOURCE_TYPE_PREFIX),
            "usd": round(_num(row, "usd"), 6),
            "priced_spans": int(_num(row, "priced")),
            "unavailable_spans": int(_num(row, "unavailable")),
        })
    out.sort(key=lambda r: -r["usd"])
    return out


def q_trace_spans(trace_id: str) -> str:
    _require(TRACE_ID_RE, trace_id, "trace id")
    return f"""
{SPANS_SOURCE}
| filter traceId = "{trace_id}" and ispresent(startTimeUnixNano)
| fields @message
| limit {SPANS_PER_TRACE}
"""


def q_session_spans(session_id: str) -> str:
    """Raw span records of one session, oldest first — the exact per-session
    query the AgentCore on-demand evaluation guide prescribes, over both
    telemetry layouts. Records without ``scope.name`` are correlated logs, not
    spans, and Evaluate rejects them."""
    _require(SESSION_ID_RE, session_id, "session id")
    return f"""
{SPANS_SOURCE}
| filter ispresent(scope.name) and ispresent(attributes.session.id)
    and attributes.session.id = "{session_id}"
| fields @message
| sort @timestamp asc
| limit {SESSION_SPANS_LIMIT}
"""


def q_trace_message_events(trace_id: str) -> str:
    # Runs against the agents' runtime log groups (otel-rt-logs), where the
    # SDKs emit gen_ai message events (prompts/completions) as OTel log
    # records correlated to spans via traceId/spanId.
    _require(TRACE_ID_RE, trace_id, "trace id")
    event_names = json.dumps(GEN_AI_MESSAGE_EVENTS)
    return f"""
filter traceId = "{trace_id}"
| fields jsonParse(@message) as record
| filter ispresent(record.body.input.messages) or ispresent(record.body.output.messages)
    or record.eventName in {event_names} or record.attributes.`event.name` in {event_names}
| fields @message, spanId, @timestamp
| sort @timestamp asc
| limit 200
"""


# ── Row helpers ─────────────────────────────────────────────────────────────


def _num(row: dict[str, str], key: str, default: float = 0.0) -> float:
    try:
        return float(row.get(key) or default)
    except (TypeError, ValueError):
        return default


def _ns_to_iso(ns: float | None) -> str | None:
    if not ns:
        return None
    return datetime.fromtimestamp(ns / 1e9, tz=UTC).isoformat(timespec="seconds")


# ── Cost estimator ──────────────────────────────────────────────────────────


def match_price(model: str | None, prices: dict[str, Any]) -> dict[str, float] | None:
    """Longest price-map key that is a substring of the model id. A project's
    application inference profile (its ARN is the span's model id, design §10.8) is
    priced as the model it was copied from."""
    if not model:
        return None
    model = inference_profiles.price_model(model) or model
    best: tuple[int, dict[str, float]] | None = None
    for key, entry in prices.items():
        if key in model and isinstance(entry, dict):
            if best is None or len(key) > best[0]:
                best = (len(key), entry)
    return best[1] if best else None


def estimate_cost(
    model: str | None,
    tokens_in: float,
    tokens_out: float,
    cache_read: float = 0.0,
    cache_write: float = 0.0,
    prices: dict[str, Any] | None = None,
) -> float | None:
    prices = get_settings().model_prices if prices is None else prices
    entry = match_price(model, prices)
    if not entry:
        return None
    rate_in = float(entry.get("input", 0.0))
    rate_out = float(entry.get("output", 0.0))
    rate_cache_read = float(entry.get("cache_read", rate_in * CACHE_READ_FACTOR))
    rate_cache_write = float(entry.get("cache_write", rate_in * CACHE_WRITE_FACTOR))
    cost = (
        tokens_in * rate_in
        + tokens_out * rate_out
        + cache_read * rate_cache_read
        + cache_write * rate_cache_write
    ) / 1e6
    return round(cost, 6)


# Where a cost figure came from: AgentCore's own span estimate (`aws`), the
# `model_prices` map over token counts (`estimate`), or both in one rollup (`mixed`).
COST_SOURCES = ("aws", "estimate", "mixed")


def blended_cost(
    row: dict[str, Any],
    model: str | None,
    prices: dict[str, Any] | None = None,
    *,
    exclude_runtime: bool = False,
) -> dict[str, Any]:
    """`{usd, source, partial}` for one aggregate row carrying `_COST_STATS`.

    AgentCore's figure wins wherever it exists; the price map prices only the LLM-call
    tokens AgentCore left unpriced (`fb_*`). `partial` says the total is known to be
    low: AgentCore marked spans `unavailable`, or fallback tokens hit an unpriced model.
    A row without the AWS columns (a cache entry or caller predating them) is priced
    from its tokens exactly as before. `exclude_runtime` drops AgentCore Runtime
    compute, for callers that price compute on their own basis.
    """
    def num(key: str) -> float:
        return _num(row, key)

    if "aws_priced" not in row:
        usd = estimate_cost(model, num("tokens_in"), num("tokens_out"),
                            num("cache_read"), num("cache_write"), prices=prices)
        return {"usd": usd, "source": "estimate" if usd is not None else None,
                "partial": False}
    fallback = (num("fb_in"), num("fb_out"), num("fb_cache_read"), num("fb_cache_write"))
    has_fallback = any(fallback)
    estimate = estimate_cost(model, *fallback, prices=prices) if has_fallback else None
    partial = (has_fallback and estimate is None) or num("aws_unavailable") > 0
    aws = num("aws_cost")
    priced = num("aws_priced") > 0
    if exclude_runtime and num("aws_runtime_cost") > 0:
        aws -= num("aws_runtime_cost")
        priced = aws > 1e-12  # only compute was priced: nothing AWS left to report
    if not priced:
        if not has_fallback:  # no tokens and nothing AWS priced: today's figure
            estimate = estimate_cost(model, 0.0, 0.0, prices=prices)
        return {"usd": estimate, "source": "estimate" if estimate is not None else None,
                "partial": partial}
    return {
        "usd": round(max(aws, 0.0) + (estimate or 0.0), 6),
        "source": "mixed" if estimate is not None else "aws",
        "partial": partial,
    }


def merge_cost_sources(sources: Iterable[str | None]) -> str | None:
    """One label for a sum of figures: `aws` / `estimate` when every part agrees."""
    seen = {s for s in sources if s}
    if not seen:
        return None
    return seen.pop() if len(seen) == 1 else "mixed"


def span_aws_cost(attrs: dict[str, Any]) -> tuple[float | None, bool]:
    """(AgentCore's USD figure for one raw span or None, whether it is `unavailable`)."""
    value = attrs.get("aws.cost.total")
    if value is None or str(attrs.get("aws.cost.currency") or "USD") != "USD":
        return None, False
    if isinstance(value, bool):
        return None, False
    try:
        return float(value), False
    except (TypeError, ValueError):
        return None, str(value).strip().lower() == "unavailable"


# ── Category mapper (mockup contract: llm/tool/memory/gateway/http/agent) ──

_MEMORY_NEEDLES = (
    "createevent", "listevents", "retrievememoryrecords", "listmemoryrecords",
    "listactors", "listsessions", "memory",
)
_GATEWAY_NEEDLES = ("tools/call", "getresourceoauth2token", "mcp", "gateway",
                    "oauth", "authorizeaction")
_AGENT_NEEDLES = ("invoke_agent", "event_loop", "invoke_harness", "agent")
_LLM_OPS = ("chat", "text_completion", "generate_content")


def _attr(attrs: dict[str, Any], *names: str) -> Any:
    for name in names:
        value = attrs.get(name)
        if value is not None and value != "":
            return value
    return None


def _openinference_kind(attrs: dict[str, Any]) -> str:
    return str(attrs.get("openinference.span.kind") or "").upper()


def categorize_span(name: str, attributes: dict[str, Any] | None = None,
                    kind: str | None = None) -> str:
    """Order matters: strong signals (execute_tool prefix, operation.name)
    before substring needles, so e.g. `execute_tool search_memory` is a tool
    and an LLM chat span whose name mentions "agent" still counts as llm."""
    attrs = attributes or {}
    lowered = name.lower()
    operation = str(attrs.get("gen_ai.operation.name", ""))
    openinference_kind = _openinference_kind(attrs)
    if (
        lowered.startswith("execute_tool")
        or operation == "execute_tool"
        or openinference_kind == "TOOL"
    ):
        return "tool"
    if openinference_kind == "AGENT":
        return "agent"
    if operation in _LLM_OPS:
        return "llm"
    if operation == "invoke_agent":
        return "agent"
    if any(n in lowered for n in _GATEWAY_NEEDLES):
        return "gateway"
    if any(n in lowered for n in _MEMORY_NEEDLES):
        return "memory"
    if "gen_ai.tool.name" in attrs or "tool.name" in attrs:
        return "tool"
    if any(n in lowered for n in _AGENT_NEEDLES):
        return "agent"
    if lowered.startswith("chat") or "converse" in lowered or "invoke_model" in lowered:
        return "llm"
    if kind == "SERVER" or "http.method" in attrs or "http.request.method" in attrs:
        return "http"
    return "other"


# ── Agent-name mapper (service.name → platform agent display name) ─────────


def build_agent_resolver(
    db: Session, workspace_id: str, *, all_projects: bool = False
) -> Callable[[str | None], Agent | None]:
    """service.name (from a span) → the Agent row that owns that runtime.

    The transcript fallback needs the agent *id* (to build scoped memory actor
    candidates), so the matching lives here and `build_agent_mapper` is a thin
    display wrapper over it — one set of rules for both.

    Only this workspace's agents are candidates: the spans came from its region,
    and a resource-id match against another environment's row would label a trace
    with an agent that never produced it.

    Display reads the current project's agents (plus platform presets). Attribution
    — which project a span belongs to (`ProjectAgents`, costs) — passes
    `all_projects`, so another project's span resolves to *its* agent instead of
    falling to "unknown" or to a fuzzy match on one of ours.
    """
    with project_context(None) if all_projects else nullcontext():
        rows = (
            db.query(Agent)
            .filter(Agent.workspace_id == workspace_id, Agent.resource_id.isnot(None))
            .order_by(Agent.updated_at.asc())
            .all()
        )
    # Later (fresher) rows win; active rows win over deleted ones.
    candidates: list[tuple[str, Agent]] = []
    for agent in sorted(rows, key=lambda a: a.status == "active"):
        base = (agent.resource_id or "").rsplit("-", 1)[0]
        if base:
            candidates.append((base, agent))

    def resolve_service(service: str | None) -> Agent | None:
        if not service:
            return None
        service_base = service.split(".")[0]
        matched = None
        for base, agent in candidates:
            if service_base in (base, f"harness_{base}") or service_base.endswith(base):
                matched = agent
        return matched

    return resolve_service


def build_agent_mapper(db: Session, workspace_id: str) -> Callable[[str | None], str]:
    resolve = build_agent_resolver(db, workspace_id)

    def map_service(service: str | None) -> str:
        if not service:
            return "unknown"
        agent = resolve(service)
        return agent.name if agent is not None else service

    return map_service


# ── Project attribution (design §5.9) ─────────────────────────────────────


# a runtime base name that is safe to embed in a Logs Insights regex literal
_SERVICE_BASE_RE = re.compile(r"^[A-Za-z0-9_-]{1,100}$")


def several_projects(db: Session, workspace_id: str | None) -> bool:
    """Whether the workspace is bound to more than one project — the only case in
    which observability rows need a project allow-check at all."""
    from app.services import access

    return bool(workspace_id) and len(access.workspace_bindings(db, workspace_id)) > 1


class ProjectAgents:
    """What one project may see of the account-wide telemetry: an **allow-set**.

    A row is attributed by its spans' `launchpad.project` resource attribute when
    they carry one (an isolated project's agents, design §10.8); otherwise through
    the ledger — its session (a chat, eval-run, assistant or experiment session id →
    that row's project), else its span `service.name` → the agent that owns the
    runtime (`build_agent_resolver(all_projects=True)`) → `agents.project_id`. A row is kept
    when it is attributed to the current project or to a platform preset (NULL);
    one that cannot be attributed is kept only for an administrator (`bypass`).

    Inert (``active`` False, no query) with no current project or in a workspace
    bound to one project, so a single-project console keeps today's views exactly.
    Applied after the per-(workspace, project) caches; workspace isolation inside the
    project stays `HiddenAgents`.
    """

    def __init__(
        self,
        db: Session,
        workspace_id: str | None,
        project_id: str | None = None,
        *,
        bypass: bool = False,
    ):
        self._db = db
        self.workspace_id = workspace_id
        self.project_id = project_id if project_id is not None else current_project()
        self.bypass = bypass
        self.active = self.project_id is not None and several_projects(db, workspace_id)

    def __bool__(self) -> bool:
        return self.active

    # ── agents ──────────────────────────────────────────────────────────────

    @cached_property
    def _agents(self) -> list[Agent]:
        with project_context(None):
            return list(
                self._db.query(Agent).filter(Agent.workspace_id == self.workspace_id).all()
            )

    @cached_property
    def _resolve(self) -> Callable[[str | None], Agent | None]:
        return build_agent_resolver(self._db, self.workspace_id or "", all_projects=True)

    def allows_agent(self, agent: Agent | None) -> bool:
        return agent is not None and agent.project_id in (self.project_id, None)

    def allows_agent_id(self, agent_id: str | None) -> bool:
        if not self.active:
            return True
        return any(a.id == agent_id and self.allows_agent(a) for a in self._agents)

    @cached_property
    def record_ids(self) -> frozenset[str]:
        """Registry record ids of this project's (and the presets') agents."""
        return frozenset(
            a.registry_record_id for a in self._agents
            if a.registry_record_id and self.allows_agent(a)
        )

    @cached_property
    def known_record_ids(self) -> frozenset[str]:
        """Registry record ids of every agent in the workspace, any project."""
        return frozenset(a.registry_record_id for a in self._agents if a.registry_record_id)

    def service_bases(self) -> list[str]:
        """Runtime base names of the allowed agents — the same `<runtime>-<suffix>`
        split `build_agent_resolver` matches spans on."""
        bases = {
            (a.resource_id or "").rsplit("-", 1)[0]
            for a in self._agents
            if a.resource_id and self.allows_agent(a)
        }
        return sorted(b for b in bases if b and _SERVICE_BASE_RE.fullmatch(b))

    @cached_property
    def stamped(self) -> bool:
        """Whether this project's agents stamp their spans with the project (it is
        isolated, §10.8) — the filter then names the attribute first."""
        from app.services.project_telemetry import attributed

        return bool(self.project_id) and attributed(self.project_id)

    def service_filter(self) -> str | None:
        """A Logs Insights line keeping only the allowed agents' spans (symmetric with
        the resolver: `<base>`, `harness_<base>` or any `…<base>` before the first
        dot); "" when no filter is needed; None when the project has no runtime at
        all, so the query can be skipped.

        For an isolated project the line keeps the spans stamped with the project
        (`launchpad.project`), plus the unstamped spans of its runtimes (published
        before isolation, or BYOC code that replaced the OTEL resource); a span
        stamped with another project never passes on its service name."""
        if not self.active:
            return ""
        bases = self.service_bases()
        if not self.stamped or not _PROJECT_RE.fullmatch(self.project_id or ""):
            if not bases:
                return None
            alternatives = "|".join(bases)
            return (
                "\n| filter resource.attributes.service.name like "
                f"/^[^.]*({alternatives})(\\.|$)/"
            )
        attr = f"resource.attributes.{SPAN_PROJECT_ATTR}"
        stamped = f'{attr} = "{self.project_id}"'
        if not bases:
            return f"\n| filter {stamped}"
        alternatives = "|".join(bases)
        return (
            f"\n| filter {stamped} or (not ispresent({attr}) and "
            f"resource.attributes.service.name like /^[^.]*({alternatives})(\\.|$)/)"
        )

    # ── sessions ────────────────────────────────────────────────────────────

    def session_owners(self, session_ids: Iterable[str | None]) -> dict[str, str | None]:
        """`session id → project id` for the ids some ledger row claims (any project)."""
        wanted = sorted({s for s in session_ids if s})
        if not wanted or not self.active:
            return {}
        from app.models.assistant import AssistantMessage

        ws = self.workspace_id
        owners: dict[str, str | None] = {}
        with project_context(None):
            for start in range(0, len(wanted), 500):
                chunk = wanted[start:start + 500]
                for sid, pid in self._db.query(
                    ChatSession.session_id, ChatSession.project_id
                ).filter(ChatSession.workspace_id == ws, ChatSession.session_id.in_(chunk)):
                    owners[sid] = pid
                for sid, pid in self._db.query(
                    AssistantMessage.runtime_session_id, AssistantMessage.project_id
                ).filter(
                    AssistantMessage.workspace_id == ws,
                    AssistantMessage.runtime_session_id.in_(chunk),
                ):
                    owners.setdefault(sid, pid)
            rest = set(wanted) - set(owners)
            if rest:
                for pid, sids in self._db.query(EvalRun.project_id, EvalRun.session_ids).filter(
                    EvalRun.workspace_id == ws
                ):
                    for sid in sids or []:
                        if sid in rest:
                            owners.setdefault(sid, pid)
            rest = set(wanted) - set(owners)
            if rest:
                for pid, artifacts in (
                    self._db.query(Experiment.project_id, Experiment.artifacts)
                    .filter(Experiment.workspace_id == ws)
                    .order_by(Experiment.created_at.desc())
                    .limit(200)
                ):
                    traffic = (artifacts or {}).get("traffic")
                    if isinstance(traffic, dict):
                        for sid in traffic.get("session_ids") or []:
                            if sid in rest:
                                owners.setdefault(sid, pid)
        return owners

    def session_verdict(self, session_id: str | None) -> bool | None:
        """True / False for a ledger-attributed session (ours / another project's),
        None when no ledger row claims it."""
        if not self.active:
            return True
        if not session_id:
            return None
        owners = self.session_owners([session_id])
        if session_id not in owners:
            return None
        return owners[session_id] == self.project_id

    def owns_session(self, session_id: str | None) -> bool:
        """The before-any-query check of a session detail: another project's session
        is refused; an unattributed one is decided later from its spans."""
        return self.session_verdict(session_id) is not False

    # ── rows and payloads ───────────────────────────────────────────────────

    def _keeps(
        self, service: str | None, session_ids: Iterable[str | None],
        owners: dict[str, str | None], span_project: str | None = None,
    ) -> bool:
        if span_project:  # the spans named their project: nothing else decides
            return span_project == self.project_id
        claimed = [owners[s] for s in session_ids if s and s in owners]
        if claimed:
            return all(pid == self.project_id for pid in claimed)
        agent = self._resolve(service) if service else None
        if agent is not None:
            return self.allows_agent(agent)
        return self.bypass

    def keep_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Trace / session list rows (`project`, `service`, `session_id`) this project
        may see."""
        if not self.active:
            return rows
        owners = self.session_owners(r.get("session_id") for r in rows if not r.get("project"))
        return [
            r for r in rows
            if self._keeps(r.get("service"), [r.get("session_id")], owners, r.get("project"))
        ]

    def keeps_trace(self, payload: dict[str, Any]) -> bool:
        """A trace detail: its sessions decide, else its runtime."""
        if not self.active:
            return True
        meta = payload.get("meta") or {}
        if meta.get("project"):
            return meta["project"] == self.project_id
        sids = [meta.get("session_id"), *(meta.get("session_ids") or [])]
        return self._keeps(meta.get("service"), sids, self.session_owners(sids))

    def keeps_session(self, session_id: str, payload: dict[str, Any]) -> bool:
        """A session detail: the ledger decides; an unattributed session is ours when
        a trace's runtime is ours (and none is another project's)."""
        if not self.active:
            return True
        stamped = {t.get("project") for t in payload.get("traces") or [] if t.get("project")}
        if stamped:
            return stamped == {self.project_id}
        verdict = self.session_verdict(session_id)
        if verdict is not None:
            return verdict
        agents = [self._resolve(t.get("service")) for t in payload.get("traces") or []]
        agents = [a for a in agents if a is not None]
        if agents:
            return all(self.allows_agent(a) for a in agents)
        return self.bypass


# ── Span tree builder ───────────────────────────────────────────────────────


def _span_ns(span: dict[str, Any], key: str) -> float | None:
    value = span.get(key)
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _token_usage(attrs: dict[str, Any]) -> dict[str, float] | None:
    values = {
        "input": _attr(
            attrs,
            "gen_ai.usage.input_tokens",
            "llm.token_count.prompt",
        ),
        "output": _attr(
            attrs,
            "gen_ai.usage.output_tokens",
            "llm.token_count.completion",
        ),
        "cache_read": _attr(
            attrs,
            "gen_ai.usage.cache_read_input_tokens",
            "llm.token_count.prompt_details.cache_read",
        ),
        "cache_write": _attr(
            attrs,
            "gen_ai.usage.cache_write_input_tokens",
            "llm.token_count.prompt_details.cache_write",
        ),
    }
    if all(value is None for value in values.values()):
        return None
    return {key: float(value or 0) for key, value in values.items()}


def build_span_tree(raw_spans: list[dict[str, Any]],
                    prices: dict[str, Any] | None = None) -> dict[str, Any]:
    """Nest spans by parentSpanId; annotate offsets/durations as ms + percentages."""
    starts = [s for s in (_span_ns(sp, "startTimeUnixNano") for sp in raw_spans) if s]
    ends = [e for e in (_span_ns(sp, "endTimeUnixNano") for sp in raw_spans) if e]
    trace_start = min(starts) if starts else 0.0
    trace_end = max(ends) if ends else trace_start
    total_ns = max(trace_end - trace_start, 1.0)

    flat: list[dict[str, Any]] = []
    nodes: dict[str, dict[str, Any]] = {}
    for span in raw_spans:
        attrs = span.get("attributes") or {}
        name = str(span.get("name") or "span")
        kind = span.get("kind")
        start = _span_ns(span, "startTimeUnixNano")
        end = _span_ns(span, "endTimeUnixNano")
        duration_ns = (end - start) if start and end else _span_ns(span, "durationNano") or 0.0
        offset_ns = (start - trace_start) if start else 0.0
        tokens = _token_usage(attrs)
        model = _attr(attrs, "gen_ai.request.model", "llm.model_name")
        finish = attrs.get("gen_ai.response.finish_reasons") or attrs.get(
            "gen_ai.response.finish_reason"
        )
        # AgentCore's figure for this span (any kind), else the price map (LLM spans)
        aws_usd, unavailable = span_aws_cost(attrs)
        if aws_usd is not None:
            span_usd, span_source = round(aws_usd, 6), "aws"
        else:
            span_usd = (
                estimate_cost(model, tokens["input"], tokens["output"],
                              tokens["cache_read"], tokens["cache_write"], prices=prices)
                if tokens and model else None
            )
            span_source = "estimate" if span_usd is not None else None
        row = {
            "span_id": span.get("spanId"),
            "parent_span_id": span.get("parentSpanId"),
            "name": name[:120],
            "category": categorize_span(name, attrs, kind),
            "kind": kind,
            "status": (span.get("status") or {}).get("code", "UNSET"),
            "start_offset_ms": round(offset_ns / NANOS_PER_MS, 1),
            "duration_ms": round(duration_ns / NANOS_PER_MS, 1),
            "offset_pct": round(offset_ns / total_ns * 100, 2),
            "width_pct": round(duration_ns / total_ns * 100, 2),
            "model": model,
            "finish_reason": finish,
            "tool_name": _attr(attrs, "gen_ai.tool.name", "tool.name"),
            "tokens": tokens,
            "est_cost_usd": span_usd,
            "cost_source": span_source,
            "cost_unavailable": unavailable,
            "resource_type": (
                str(attrs["aws.resource.type"]).removeprefix(RESOURCE_TYPE_PREFIX)
                if attrs.get("aws.resource.type") else None
            ),
            "attributes": attrs,
        }
        flat.append(row)
        if row["span_id"]:
            nodes[row["span_id"]] = {**row, "children": [], "depth": 0}
            nodes[row["span_id"]].pop("attributes")

    roots: list[dict[str, Any]] = []
    for node in nodes.values():
        parent = nodes.get(node["parent_span_id"] or "")
        if parent is not None and parent is not node:
            parent["children"].append(node)
        else:
            roots.append(node)

    def annotate(node: dict[str, Any], depth: int) -> None:
        node["depth"] = depth
        node["children"].sort(key=lambda c: c["start_offset_ms"])
        for child in node["children"]:
            annotate(child, depth + 1)

    roots.sort(key=lambda r: r["start_offset_ms"])
    for root in roots:
        annotate(root, 0)
    flat.sort(key=lambda r: r["start_offset_ms"])
    return {
        "start": _ns_to_iso(trace_start),
        "duration_ms": round(total_ns / NANOS_PER_MS, 1),
        "tree": roots,
        "spans": flat,
    }


def _span_log_groups(raw_spans: list[dict[str, Any]]) -> list[str]:
    groups: set[str] = set()
    for span in raw_spans:
        names = ((span.get("resource") or {}).get("attributes") or {}).get(
            "aws.log.group.names"
        )
        if isinstance(names, str):
            groups.update(g.strip() for g in names.split(",") if g.strip())
    return sorted(groups)[:5]


# ── Metrics (bedrock-agentcore namespace) ───────────────────────────────────


def query_token_usage_metrics(
    hours: int, workspace: WorkspaceContext, cw: Any = None
) -> list[dict[str, Any]]:
    """gen_ai.client.token.usage summed over the range, grouped by model.

    Fallback source only: verified live (us-east-1 + us-west-2, 2026-08-11)
    that just managed-Harness runtimes publish this CloudWatch metric — zip/
    Strands runtimes emit spans but no metric, so span aggregation
    (q_tokens_by_model) is the primary tokens-by-model source.
    """
    cw = cw or cw_client(workspace)
    metrics: list[dict[str, Any]] = []
    for page in cw.get_paginator("list_metrics").paginate(
        Namespace="bedrock-agentcore", MetricName="gen_ai.client.token.usage"
    ):
        metrics.extend(page["Metrics"])
    if not metrics:
        return []
    period = max(hours * 3600, 60)
    queries, keys = [], []
    for i, metric in enumerate(metrics[:100]):
        dims = {d["Name"]: d["Value"] for d in metric["Dimensions"]}
        queries.append(
            {
                "Id": f"m{i}",
                "MetricStat": {"Metric": metric, "Period": period, "Stat": "Sum"},
                "ReturnData": True,
            }
        )
        keys.append((dims.get("gen_ai.request.model", "unknown"),
                     dims.get("gen_ai.token.type", "input")))
    end = datetime.fromtimestamp(_now(), tz=UTC)
    start = datetime.fromtimestamp(_now() - hours * 3600, tz=UTC)
    response = cw.get_metric_data(MetricDataQueries=queries, StartTime=start, EndTime=end)
    per_model: dict[str, dict[str, float]] = {}
    for result in response.get("MetricDataResults", []):
        index = int(result["Id"][1:])
        model, token_type = keys[index]
        total = sum(result.get("Values") or [])
        if total:
            per_model.setdefault(model, {})[token_type] = (
                per_model.get(model, {}).get(token_type, 0.0) + total
            )
    prices = get_settings().model_prices
    rows = []
    for model, usage in per_model.items():
        tokens_in, tokens_out = usage.get("input", 0.0), usage.get("output", 0.0)
        usd = estimate_cost(model, tokens_in, tokens_out, prices=prices)
        rows.append(
            {
                "model": model,
                "input": round(tokens_in),
                "output": round(tokens_out),
                "total": round(tokens_in + tokens_out),
                "est_cost_usd": usd,
                "cost_source": "estimate" if usd is not None else None,
            }
        )
    rows.sort(key=lambda r: -r["total"])
    return rows


# ── Row composers ───────────────────────────────────────────────────────────


def _span_project(row: dict[str, Any]) -> dict[str, str]:
    """`{"project": <id>}` when the spans named their project (§10.8), else {} — a
    row of today's spans keeps today's shape."""
    project = row.get("project")
    if isinstance(project, str) and _PROJECT_RE.fullmatch(project):
        return {"project": project}
    return {}


def _trace_row(
    agg: dict[str, str],
    root: dict[str, str] | None,
    map_agent: Callable[[str | None], str],
) -> dict[str, Any]:
    start_ns, end_ns = _num(agg, "start_ns"), _num(agg, "end_ns")
    tokens = {
        "input": round(_num(agg, "tokens_in")),
        "output": round(_num(agg, "tokens_out")),
        "cache_read": round(_num(agg, "cache_read")),
        "cache_write": round(_num(agg, "cache_write")),
    }
    tokens["total"] = tokens["input"] + tokens["output"]
    model = agg.get("model") or None
    service = agg.get("service") or (root or {}).get("service")
    duration_ns = _num(root or {}, "durationNano") or (end_ns - start_ns)
    cost = blended_cost(agg, model)
    return {
        **_span_project(agg),
        "trace_id": agg.get("traceId"),
        "time": _ns_to_iso(start_ns),
        "root_operation": (root or {}).get("name") or "trace",
        "service": service,
        "agent": map_agent(service),
        "session_id": agg.get("session_id"),
        "duration_ms": round(duration_ns / NANOS_PER_MS, 1),
        "span_count": int(_num(agg, "span_count")),
        "llm_count": int(_num(agg, "llm_count")),
        "error_count": int(_num(agg, "error_count")),
        "status": "error" if _num(agg, "error_count") > 0 else "ok",
        "model": model,
        "multi_model": _num(agg, "model_count") > 1,
        "tokens": tokens,
        "est_cost_usd": cost["usd"],
        "cost_source": cost["source"],
        "cost_partial": cost["partial"],
    }


def _session_row(row: dict[str, str], map_agent: Callable[[str | None], str],
                 platform_ids: set[str]) -> dict[str, Any]:
    tokens_in, tokens_out = _num(row, "tokens_in"), _num(row, "tokens_out")
    model = row.get("model") or None
    service = row.get("service")
    session_id = row.get("session_id") or ""
    cost = blended_cost(row, model)
    return {
        **_span_project(row),
        "session_id": session_id,
        "service": service,
        "agent": map_agent(service),
        "traces": int(_num(row, "traces")),
        "llm_calls": int(_num(row, "llm_calls")),
        "errors": int(_num(row, "errors")),
        "tokens": {
            "input": round(tokens_in),
            "output": round(tokens_out),
            "total": round(tokens_in + tokens_out),
        },
        "est_cost_usd": cost["usd"],
        "cost_source": cost["source"],
        "cost_partial": cost["partial"],
        "first": _ns_to_iso(_num(row, "first_ns")),
        "last": _ns_to_iso(_num(row, "last_ns")),
        "platform": session_id in platform_ids,
    }


# ── Public views ────────────────────────────────────────────────────────────


def _dashboard_scope(db: Session | None, workspace: WorkspaceContext) -> str | None:
    """The current project's span filter for the account-wide dashboard queries:
    "" (no filter: no project, or a single-project workspace), a service filter
    line, or None when the project runs no runtime yet (nothing to count)."""
    if current_project() is None:
        return ""
    if db is not None:
        return ProjectAgents(db, workspace.id).service_filter()
    from app.core.db import SessionLocal

    own = SessionLocal()
    try:
        return ProjectAgents(own, workspace.id).service_filter()
    finally:
        own.close()


def get_dashboard(range_key: str, workspace: WorkspaceContext, force: bool = False,
                  logs: Any = None, cw: Any = None, *,
                  db: Session | None = None) -> dict[str, Any]:
    """The account's traffic tiles — or, in a workspace bound to several projects,
    the current project's: every query is narrowed to its agents' runtimes
    (`ProjectAgents.service_filter`) and the entry is cached per project."""
    hours = RANGE_HOURS[range_key]
    scope = _dashboard_scope(db, workspace)
    queries = {
        "series": q_dashboard_series(range_key, scope or ""),
        "totals": q_dashboard_totals(scope or ""),
        "distincts": q_dashboard_distincts(scope or ""),
        "tools": q_top_tools(scope=scope or ""),
        "tokens_by_model": q_tokens_by_model(scope=scope or ""),
        "cost_by_resource": q_cost_by_resource(scope or ""),
    }

    def build() -> dict[str, Any]:
        if scope is None:  # a project with no runtime: no span is its
            results: dict[str, list[dict[str, str]]] = {key: [] for key in queries}
        else:
            results = run_insights_queries(queries, hours, logs=logs, workspace=workspace)
        totals = results["totals"][0] if results["totals"] else {}
        distincts = results["distincts"][0] if results["distincts"] else {}
        trace_total = int(_num(totals, "traces"))
        errors = int(_num(totals, "errors"))
        # Spans are the primary source (every agent kind emits them); the
        # CloudWatch metric only covers managed-Harness runtimes and remains a
        # fallback for windows where the span aggregation comes back empty.
        tokens_by_model = _tokens_by_model_rows(results.get("tokens_by_model") or [])
        # the CloudWatch metric cannot be narrowed to a project's runtimes
        if not tokens_by_model and scope == "":
            try:
                tokens_by_model = query_token_usage_metrics(hours, workspace, cw=cw)
            except ClientError:
                # Metrics are one tile/chart — a CloudWatch failure must not
                # take down the dashboard when the Logs Insights data succeeded.
                tokens_by_model = []
        tokens_in = sum(r["input"] for r in tokens_by_model)
        tokens_out = sum(r["output"] for r in tokens_by_model)
        costs = [r["est_cost_usd"] for r in tokens_by_model if r["est_cost_usd"] is not None]
        # Model spend is per model above (AgentCore's figure, else the price map); the
        # rest of AgentCore's priced spans — Runtime compute, Gateway, Memory, tools —
        # adds on top. The `inference` row is the model part again, so it is not added.
        cost_by_resource = _cost_by_resource_rows(results.get("cost_by_resource") or [])
        components = [r for r in cost_by_resource if r["resource_type"] != "inference"]
        cost_sources = [r.get("cost_source") for r in tokens_by_model
                        if r["est_cost_usd"] is not None]
        if any(r["priced_spans"] for r in components):
            costs.append(sum(r["usd"] for r in components))
            cost_sources.append("aws")
        series = [
            {
                "bucket": row.get("bucket"),
                "traces": int(_num(row, "traces")),
                "errors": int(_num(row, "errors")),
                "p50_ms": round(_num(row, "p50_nano") / NANOS_PER_MS, 1),
                "p95_ms": round(_num(row, "p95_nano") / NANOS_PER_MS, 1),
            }
            for row in results["series"]
        ]
        tools = [
            {
                "tool": row.get("tool"),
                "calls": int(_num(row, "calls")),
                "errors": int(_num(row, "errors")),
                "success_rate": round(
                    (1 - _num(row, "errors") / _num(row, "calls")) * 100, 1
                ) if _num(row, "calls") else None,
            }
            for row in results["tools"]
        ]
        return {
            "range": range_key,
            "prices_meta": get_settings().model_prices_meta or None,
            "tiles": {
                "traces": {"total": trace_total, "ok": trace_total - errors, "error": errors},
                "sessions": {
                    "total": int(_num(distincts, "sessions")),
                    "agents": int(_num(distincts, "agents")),
                },
                "error_rate": round(errors / trace_total, 4) if trace_total else 0.0,
                "latency": {
                    "p50_ms": round(_num(totals, "p50_nano") / NANOS_PER_MS, 1),
                    "p95_ms": round(_num(totals, "p95_nano") / NANOS_PER_MS, 1),
                },
                "tokens": {
                    "input": tokens_in,
                    "output": tokens_out,
                    "total": tokens_in + tokens_out,
                    "est_cost_usd": round(sum(costs), 4) if costs else None,
                    "cost_source": merge_cost_sources(cost_sources),
                    "cost_partial": any(r["unavailable_spans"] for r in cost_by_resource),
                },
            },
            "series": series,
            "tokens_by_model": tokens_by_model,
            "cost_by_resource": cost_by_resource,
            "top_tools": tools,
        }

    # Every cache key carries the workspace: the same range in two environments
    # is two different answers — and, once narrowed, the project.
    narrowed = f"{current_project()}:" if scope != "" else ""
    return cached(f"dashboard:{workspace.id}:{narrowed}{range_key}", force, build)


def _project_key() -> str:
    """The cache-key segment of the current project: the views below map services
    to agent names and read ledger rows through the project filter, so one
    project's entry must never answer another's. Empty with no project (workers)."""
    pid = current_project()
    return f"{pid}:" if pid else ""


def list_traces(range_key: str, db: Session, workspace: WorkspaceContext,
                force: bool = False, logs: Any = None) -> dict[str, Any]:
    hours = RANGE_HOURS[range_key]

    def build() -> dict[str, Any]:
        results = run_insights_queries(
            {"aggregates": q_trace_aggregates(), "roots": q_root_spans()},
            hours,
            logs=logs,
            workspace=workspace,
        )
        roots = {row.get("traceId"): row for row in results["roots"]}
        map_agent = build_agent_mapper(db, workspace.id)
        rows = [
            _trace_row(agg, roots.get(agg.get("traceId")), map_agent)
            for agg in results["aggregates"]
        ]
        return {"range": range_key, "traces": rows, "count": len(rows), "limit": TRACE_LIMIT}

    return cached(f"traces:{workspace.id}:{_project_key()}{range_key}", force, build)


def get_trace(trace_id: str, range_key: str, db: Session, workspace: WorkspaceContext,
              force: bool = False, logs: Any = None) -> dict[str, Any]:
    hours = RANGE_HOURS[range_key]

    def build() -> dict[str, Any]:
        results = run_insights_queries(
            {"spans": q_trace_spans(trace_id)}, hours, logs=logs, workspace=workspace
        )
        raw_spans = []
        for row in results["spans"]:
            try:
                raw_spans.append(json.loads(row.get("@message", "")))
            except (TypeError, ValueError):
                continue
        tree = build_span_tree(raw_spans)
        spans = tree["spans"]
        # gen_ai message events (prompts/completions) live in the agents' own
        # runtime log groups, referenced by the spans themselves; best-effort.
        messages_by_span: dict[str, dict[str, Any]] = {}
        event_session_ids: set[str] = set()
        log_groups = _span_log_groups(raw_spans)
        if log_groups:
            try:
                event_rows = run_insights_queries(
                    {"events": q_trace_message_events(trace_id)},
                    hours, logs=logs, log_groups=log_groups, workspace=workspace,
                )["events"]
                event_session_ids = message_event_session_ids(event_rows)
                messages_by_span = parse_message_events(event_rows)
            except Exception:  # best-effort enrichment — never fail the trace
                messages_by_span = {}
        message_span_ids = set(messages_by_span)
        for span in spans:
            messages = dict(messages_by_span.get(span["span_id"] or "") or {})
            if messages or len(message_span_ids) < MESSAGE_SPANS_CAP:
                for side, payload in span_attribute_messages(span["attributes"]).items():
                    if not messages.get(side):
                        messages[side] = payload
                if messages:
                    message_span_ids.add(span["span_id"])
            span["messages"] = messages or None
        # Every session id this trace's spans OR content events were recorded under.
        session_ids = sorted({
            sid for sid in (
                [s["attributes"].get("session.id") for s in spans]
                + list(event_session_ids)
            ) if isinstance(sid, str) and sid
        })
        # Strands emits each LLM call as a wrapper span (system=strands-agents)
        # plus a terminal provider span with identical tokens; native Claude
        # instead carries aggregate usage on its AGENT root. Sum those call
        # spans, preferring Strands terminal providers over wrappers.
        with_tokens = [
            s
            for s in spans
            if s["tokens"]
            and (
                s["category"] == "llm"
                or _openinference_kind(s["attributes"]) == "AGENT"
            )
        ]
        llm_spans = [
            s for s in with_tokens
            if s["attributes"].get("gen_ai.system") != "strands-agents"
        ] or with_tokens
        tokens = {
            "input": round(sum(s["tokens"]["input"] for s in llm_spans)),
            "output": round(sum(s["tokens"]["output"] for s in llm_spans)),
            "cache_read": round(sum(s["tokens"]["cache_read"] for s in llm_spans)),
            "cache_write": round(sum(s["tokens"]["cache_write"] for s in llm_spans)),
        }
        tokens["total"] = tokens["input"] + tokens["output"]
        # Every span AgentCore priced (model calls, Gateway, Memory, tools…) once, plus
        # the price-map figure of the counted LLM spans AgentCore did not price.
        aws_costed = [s for s in spans if s["cost_source"] == "aws"]
        fallback = [s for s in llm_spans
                    if s["cost_source"] == "estimate" and s["est_cost_usd"] is not None]
        costs = [s["est_cost_usd"] for s in (*aws_costed, *fallback)]
        cost_source = merge_cost_sources(s["cost_source"] for s in (*aws_costed, *fallback))
        cost_partial = any(s["cost_unavailable"] for s in spans) or any(
            s["cost_source"] is None for s in llm_spans
        )
        service = next(
            (
                (sp.get("resource") or {}).get("attributes", {}).get("service.name")
                for sp in raw_spans
                if (sp.get("resource") or {}).get("attributes", {}).get("service.name")
            ),
            None,
        )
        session_id = next(
            (s["attributes"].get("session.id") for s in spans
             if s["attributes"].get("session.id")),
            None,
        )
        project = next(
            (
                (sp.get("resource") or {}).get("attributes", {}).get(SPAN_PROJECT_ATTR)
                for sp in raw_spans
                if (sp.get("resource") or {}).get("attributes", {}).get(SPAN_PROJECT_ATTR)
            ),
            None,
        )
        map_agent = build_agent_mapper(db, workspace.id)
        root = tree["tree"][0] if tree["tree"] else None
        return {
            "trace_id": trace_id,
            "range": range_key,
            "meta": {
                **_span_project({"project": project}),
                "root_operation": root["name"] if root else None,
                "service": service,
                "agent": map_agent(service),
                "session_id": session_id,
                "session_ids": session_ids,
                "start": tree["start"],
                "duration_ms": tree["duration_ms"],
                "span_count": len(spans),
                "llm_count": len(llm_spans),
                "status": "error" if any(s["status"] == "ERROR" for s in spans) else "ok",
                "tokens": tokens,
                "est_cost_usd": round(sum(costs), 6) if costs else None,
                "cost_source": cost_source,
                "cost_partial": cost_partial,
            },
            "tree": tree["tree"],
            "spans": spans,
        }

    return cached(f"trace:{workspace.id}:{_project_key()}{trace_id}:{range_key}", force, build)


def list_sessions(range_key: str, db: Session, workspace: WorkspaceContext,
                  force: bool = False, logs: Any = None) -> dict[str, Any]:
    hours = RANGE_HOURS[range_key]
    workspace_id = workspace.id

    def build() -> dict[str, Any]:
        results = run_insights_queries(
            {"sessions": q_session_aggregates()}, hours, logs=logs, workspace=workspace
        )
        map_agent = build_agent_mapper(db, workspace_id)
        # "Is this one of our chat sessions" is answered per workspace: a bare
        # session_id match would claim another environment's session as ours.
        platform_ids = {
            row.session_id
            for row in db.query(ChatSession.session_id)
            .filter(ChatSession.workspace_id == workspace_id)
            .all()
        }
        rows = [_session_row(r, map_agent, platform_ids) for r in results["sessions"]]
        return {"range": range_key, "sessions": rows, "count": len(rows),
                "limit": SESSION_LIMIT}

    return cached(f"sessions:{workspace_id}:{_project_key()}{range_key}", force, build)


def _agent_from_traces(
    db: Session, workspace_id: str, traces: list[dict[str, Any]]
) -> Agent | None:
    """The agent behind a session's spans — the only agent signal a session with
    no platform ledger row has."""
    resolve = build_agent_resolver(db, workspace_id)
    for trace in traces:
        agent = resolve(trace.get("service"))
        if agent is not None:
            return agent
    return None


def get_session(session_id: str, range_key: str, db: Session,
                workspace: WorkspaceContext, force: bool = False,
                logs: Any = None) -> dict[str, Any]:
    hours = RANGE_HOURS[range_key]

    def build() -> dict[str, Any]:
        aggregates = run_insights_queries(
            {"aggregates": q_trace_aggregates(session_id=session_id)},
            hours,
            logs=logs,
            workspace=workspace,
        )["aggregates"]
        trace_ids = [row["traceId"] for row in aggregates if row.get("traceId")]
        # Second pass, roots of THESE traces only; chunked so each query string
        # stays well under the Logs Insights length cap, chunks run concurrently.
        chunks = {
            f"roots{i}": q_root_spans(trace_ids[i:i + ROOT_TRACE_CHUNK])
            for i in range(0, len(trace_ids), ROOT_TRACE_CHUNK)
        }
        root_rows = run_insights_queries(
            chunks, hours, logs=logs, workspace=workspace
        ) if chunks else {}
        roots = {
            row.get("traceId"): row for rows in root_rows.values() for row in rows
        }
        map_agent = build_agent_mapper(db, workspace.id)
        rows = [
            _trace_row(agg, roots.get(agg.get("traceId")), map_agent)
            for agg in aggregates
        ]
        tokens = {
            "input": sum(r["tokens"]["input"] for r in rows),
            "output": sum(r["tokens"]["output"] for r in rows),
        }
        tokens["total"] = tokens["input"] + tokens["output"]
        costs = [r["est_cost_usd"] for r in rows if r["est_cost_usd"] is not None]
        cost_source = merge_cost_sources(
            r["cost_source"] for r in rows if r["est_cost_usd"] is not None
        )
        times = [r["time"] for r in rows if r["time"]]
        # Online evaluation scores ride along in the same cache entry but run
        # as their own Logs Insights call: a failure there degrades to
        # {unavailable: true} instead of taking the traces down. Local import —
        # the online module imports this one for the query runner.
        from app.evaluation import online as online_eval

        online_scores = online_eval.session_online_scores(
            db, workspace, session_id, hours, logs=logs
        )
        return {
            "session_id": session_id,
            "range": range_key,
            "summary": {
                "agent": rows[0]["agent"] if rows else None,
                "traces": len(rows),
                "llm_calls": sum(r["llm_count"] for r in rows),
                "errors": sum(r["error_count"] for r in rows),
                "tokens": tokens,
                "est_cost_usd": round(sum(costs), 6) if costs else None,
                "cost_source": cost_source,
                "cost_partial": any(r.get("cost_partial") for r in rows),
                "first": min(times) if times else None,
                "last": max(times) if times else None,
            },
            "traces": rows,
            "online_scores": online_scores,
        }

    payload = cached(
        f"session:{workspace.id}:{_project_key()}{session_id}:{range_key}", force, build
    )
    # Transcript is attached outside the cache: memory errors must degrade to
    # {available: false} on every request, never poison the cached span data.
    # It runs AFTER the trace query because sessions with no ledger row carry
    # their only agent signal in the spans (service.name → Agent).
    transcript = session_transcript(
        db,
        session_id,
        workspace,
        agent=_agent_from_traces(db, workspace.id, payload["traces"]),
        started_at=_iso_datetime(payload["summary"]["first"]),
    )
    return {**payload, "transcript": transcript}


def _iso_datetime(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def get_session_transcript(
    session_id: str,
    db: Session,
    workspace: WorkspaceContext,
    agent_id: str | None = None,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    """The session's conversation alone — no Logs Insights pass.

    For views that already know the session's agent (an evaluation result row):
    `get_session` would spend seconds on span aggregates just to recover the
    agent that `session_transcript` falls back on for unattributed sessions.
    """
    agent = None
    if agent_id:
        agent = db.get(Agent, agent_id)
        if agent is not None and agent.workspace_id != workspace.id:
            agent = None
    return {
        "session_id": session_id,
        "transcript": session_transcript(
            db, session_id, workspace, agent=agent, started_at=started_at
        ),
    }


# ── Memory transcript (platform sessions only) ──────────────────────────────


def _turn_text(raw: str) -> str | None:
    """Extract display text from a memory event.

    Harness agents persist whole message envelopes as the event text
    ({"message": {"role", "content": [{"text"|"toolUse"|"toolResult"...}]}});
    platform-written events are already plain text. Tool-only turns (no text
    parts) return None and are dropped from the transcript.
    """
    text = raw.strip()
    if not text.startswith("{"):
        return raw
    try:
        envelope = json.loads(text)
    except ValueError:
        return raw
    content = (envelope.get("message") or {}).get("content")
    if not isinstance(content, list):
        return raw
    parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("text")]
    return "\n".join(parts) if parts else None


def _event_iso(value: Any) -> str:
    """boto3 event timestamps are tz-aware datetimes in the SERVER's local tz;
    normalize to UTC ISO so the frontend can render in the browser's tz."""
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat(timespec="seconds")
    return str(value or "")


def _chat_ledger_turns(
    db: Session, workspace_id: str, agent_id: str, session_id: str
) -> list[dict[str, Any]]:
    rows = (
        db.query(ChatMessage)
        .filter(
            ChatMessage.workspace_id == workspace_id,
            ChatMessage.agent_id == agent_id,
            ChatMessage.session_id == session_id,
            ChatMessage.role.in_(("user", "agent")),
        )
        .order_by(ChatMessage.id.asc())
        .limit(500)
        .all()
    )
    return [
        {
            "role": "USER" if message.role == "user" else "ASSISTANT",
            "text": message.text[:4000],
            "at": _event_iso(message.created_at),
        }
        for message in rows
    ]


def _eval_run_for_session(
    db: Session, workspace_id: str, session_id: str
) -> EvalRun | None:
    """The eval run that PRODUCED this session, if any. Insights re-runs reuse
    an earlier run's session_ids, so the oldest match is the creator (its
    created_at anchors the content-log time window). session_ids is a JSON
    column, so membership is checked in Python over recent runs (small table)."""
    rows = (
        db.query(EvalRun)
        .filter(EvalRun.workspace_id == workspace_id)
        .order_by(EvalRun.created_at.desc())
        .limit(500)
        .all()
    )
    matches = [r for r in rows if session_id in (r.session_ids or [])]
    return matches[-1] if matches else None  # desc scan → last match is the oldest


# ── Eval transcript from OTEL content logs (runtime-backed agents) ───────────
# Runtime methods write no memory events during eval runs, but their ADOT
# sidecar streams per-span gen_ai content records into the runtime log group
# (stream otel-rt-logs) — the same content StartBatchEvaluation reads.
# byoc included: its runtime writes the same log group; whether the member's own
# code emits gen_ai content records is up to their instrumentation.
RUNTIME_LOG_METHODS = {"zip_runtime", "studio", "container", "byoc"}


def _eval_content_log_group(agent: Agent, workspace: WorkspaceContext) -> str | None:
    """The log group holding an agent's otel-rt-logs content records, or None.

    A harness logs under its hidden BACKING runtime (id ≠ harnessId), found by
    prefix in `resolve_telemetry`; without memory enabled that is the only copy
    of its eval conversations. No telemetry group yet degrades to None.
    """
    if not agent.resource_id:
        return None
    if agent.method in RUNTIME_LOG_METHODS:
        from app.evaluation.service import telemetry_endpoint

        return (f"/aws/bedrock-agentcore/runtimes/{agent.resource_id}-"
                f"{telemetry_endpoint(agent)}")
    if agent.method != "harness":
        return None
    # Local import — the evaluation service sits above this module.
    from app.evaluation.service import resolve_telemetry

    try:
        return resolve_telemetry(agent, workspace)[1]
    except (AppError, ClientError):
        return None


def _part_list_text(raw: Any) -> str | None:
    """Content strings in otel-rt-logs records are polymorphic: plain text or
    a JSON-encoded list of parts ([{"text"}|{"toolUse"}|{"toolResult"}]).
    Returns the joined text parts — None for tool-only content."""
    if not isinstance(raw, str) or not raw:
        return None
    s = raw.strip()
    if s.startswith("["):
        try:
            parts = json.loads(s)
        except ValueError:
            return raw
        if isinstance(parts, list):
            texts = [
                p.get("text") for p in parts if isinstance(p, dict) and p.get("text")
            ]
            return "\n".join(texts) if texts else None
    return raw


def _iter_body_messages(body: dict[str, Any]):
    """(kind, role, text, finish_reason) for each message of a content record.

    A message's ``content`` is either the raw string or a wrapper dict whose
    text sits under ``message`` (outputs) / ``content`` (inputs)."""
    for kind in ("input", "output"):
        for msg in (body.get(kind) or {}).get("messages") or []:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            finish = None
            if isinstance(content, dict):
                finish = content.get("finish_reason")
                raw = content.get("message") if "message" in content else content.get("content")
            else:
                raw = content
            yield kind, msg.get("role"), _part_list_text(raw), finish


def _ns_iso(ns: int) -> str:
    return datetime.fromtimestamp((ns or 0) / 1e9, UTC).isoformat(timespec="seconds")


def _content_records(
    log_group: str,
    session_id: str,
    started_at: datetime | None,
    workspace: WorkspaceContext,
    logs: Any = None,
) -> list[dict[str, Any]]:
    """The session's gen_ai content records (otel-rt-logs), oldest first.

    Shared by the text-turn and the tool-turn extractors. filter_log_events
    scans oldest-first, so startTime (the run's creation time) is load-bearing —
    without it the scan exhausts its page budget on old log data and returns
    nothing. A missing group / permission error degrades to ``[]``.
    """
    logs = logs or logs_client(workspace)
    started = started_at or datetime.now(UTC)
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    start_ms = int((started - timedelta(minutes=10)).timestamp() * 1000)
    kwargs: dict[str, Any] = {
        "logGroupName": log_group,
        "filterPattern": f'"{session_id}"',
        "startTime": start_ms,
        "endTime": start_ms + 26 * 3600 * 1000,  # runs settle well within a day
        "limit": 500,
    }
    records: list[dict[str, Any]] = []
    for _ in range(5):  # page cap — a session yields tens of records
        try:
            resp = logs.filter_log_events(**kwargs)
        except ClientError:
            return []
        for event in resp.get("events", []):
            try:
                rec = json.loads(event["message"])
            except ValueError:
                continue
            if (rec.get("attributes") or {}).get("session.id") == session_id:
                records.append(rec)
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return sorted(records, key=lambda r: r.get("timeUnixNano") or 0)


def _iter_body_parts(body: dict[str, Any]):
    """(kind, role, parts) for each message of a content record whose content is
    a JSON-encoded part list — the shape tool calls arrive in. Plain-string
    content (text-only messages) yields nothing here; `_iter_body_messages`
    covers those."""
    for kind in ("input", "output"):
        for msg in (body.get(kind) or {}).get("messages") or []:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, dict):
                raw = content.get("message") if "message" in content else content.get("content")
            else:
                raw = content
            if not isinstance(raw, str) or not raw.lstrip().startswith("["):
                continue
            try:
                parts = json.loads(raw)
            except ValueError:
                continue
            if isinstance(parts, list):
                yield kind, msg.get("role"), [p for p in parts if isinstance(p, dict)]


def eval_tool_turns_from_content_logs(
    log_group: str,
    session_id: str,
    started_at: datetime | None,
    workspace: WorkspaceContext,
    logs: Any = None,
) -> list[dict[str, Any]]:
    """TOOL_CALL / TOOL_RESULT turns for an eval session, from content logs.

    Strands runtimes record the model's ``toolUse`` parts on output/assistant
    messages and the ``toolResult`` parts on the next input/tool message (and
    echo the result on the output too). Every record carries the FULL history
    so far, so the same call appears in many records — deduped by
    ``toolUseId``, first sighting wins for time, the input/tool copy wins for
    the result body. Ordered by first sighting; a call precedes its result.
    Companion of `eval_turns_from_content_logs` (which keeps text turns only).
    """
    records = _content_records(log_group, session_id, started_at, workspace, logs)
    calls: dict[str, dict[str, Any]] = {}
    results: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for rec in records:
        ts = rec.get("timeUnixNano") or 0
        trace_id = rec.get("traceId")
        for kind, _role, parts in _iter_body_parts(rec.get("body") or {}):
            for part in parts:
                use = part.get("toolUse")
                if isinstance(use, dict) and use.get("toolUseId"):
                    tid = str(use["toolUseId"])
                    if tid not in calls:
                        calls[tid] = {
                            "role": "TOOL_CALL", "id": tid,
                            "name": str(use.get("name") or ""),
                            "input": use.get("input"),
                            "at": _ns_iso(ts), "trace_id": trace_id,
                        }
                        order.append(tid)
                    continue
                res = part.get("toolResult")
                if isinstance(res, dict) and res.get("toolUseId"):
                    tid = str(res["toolUseId"])
                    texts = [
                        c.get("text") for c in (res.get("content") or [])
                        if isinstance(c, dict) and c.get("text")
                    ]
                    entry = {
                        "role": "TOOL_RESULT", "id": tid,
                        "name": calls.get(tid, {}).get("name", ""),
                        "status": str(res.get("status") or ""),
                        "text": "\n".join(str(t) for t in texts),
                        "at": _ns_iso(ts), "trace_id": trace_id,
                    }
                    # the input/tool copy is the one the model actually consumed
                    if tid not in results or kind == "input":
                        results[tid] = entry
                    if tid not in calls:
                        order.append(tid)
    turns: list[dict[str, Any]] = []
    for tid in order:
        if tid in calls:
            turns.append(calls[tid])
        if tid in results:
            res = results[tid]
            if not res["name"] and tid in calls:
                res["name"] = calls[tid]["name"]
            turns.append(res)
    return turns


def eval_turns_from_content_logs(
    log_group: str,
    session_id: str,
    started_at: datetime | None,
    workspace: WorkspaceContext,
    logs: Any = None,
) -> list[dict[str, Any]]:
    """USER/ASSISTANT turns for an eval session, rebuilt from content logs
    (`content_records_turns`). filter_log_events scans oldest-first, so
    startTime (the run's creation time) is load-bearing — without it the scan
    exhausts its page budget on old log data and returns nothing.
    """
    return content_records_turns(
        _content_records(log_group, session_id, started_at, workspace, logs)
    )


def content_records_turns(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """USER/ASSISTANT turns from one session's gen_ai content records (any order).

    One invocation = one traceId: its USER turn is the latest input user message
    (records repeat the history so far), its ASSISTANT turn the ``end_turn``
    output, falling back to the last assistant text. Also the 运行日志 pipeline
    source's ``genai`` preset."""
    invocations: dict[str, dict[str, Any]] = {}
    for rec in sorted(records, key=lambda r: r.get("timeUnixNano") or 0):
        ts = rec.get("timeUnixNano") or 0
        inv = invocations.setdefault(rec.get("traceId") or "?", {"ts": ts})
        for kind, role, text, finish in _iter_body_messages(rec.get("body") or {}):
            if text is None:
                continue
            if kind == "input" and role == "user":
                inv["user"] = text
            elif kind == "output" and role == "assistant":
                if finish == "end_turn":
                    inv["final"], inv["final_ts"] = text, ts
                else:
                    inv.setdefault("final_ts", ts)
                    inv["last_assistant"] = text

    turns: list[dict[str, Any]] = []
    for inv in sorted(invocations.values(), key=lambda i: i["ts"]):
        if inv.get("user"):
            turns.append({"role": "USER", "text": inv["user"][:4000], "at": _ns_iso(inv["ts"])})
        answer = inv.get("final") or inv.get("last_assistant")
        if answer:
            turns.append({
                "role": "ASSISTANT",
                "text": answer[:4000],
                "at": _ns_iso(inv.get("final_ts") or inv["ts"]),
            })
    return turns


def _turns_from_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Conversational turns from memory events, oldest first.

    Tool-only turns (no text part) are dropped — see `_turn_text`.
    """
    turns = []
    for event in sorted(events, key=lambda e: str(e.get("eventTimestamp", ""))):
        for part in event.get("payload", []):
            conv = part.get("conversational")
            if not conv:
                continue
            text = _turn_text(conv.get("content", {}).get("text", ""))
            if text is None:
                continue  # tool-use/tool-result turn — not conversational display
            turns.append(
                {
                    "role": conv.get("role"),
                    "text": text[:4000],
                    "at": _event_iso(event.get("eventTimestamp")),
                }
            )
    return turns


NOT_PLATFORM_SESSION = {"available": False, "reason": "not_platform_session"}


def _experiment_for_session(
    db: Session, workspace_id: str, session_id: str
) -> Experiment | None:
    """The experiment whose gateway traffic minted this session id, if still
    recorded. Stepwise re-runs OVERWRITE artifacts["traffic"], so a miss means
    "not attributable", never "not experiment traffic" — labeling only."""
    rows = (
        db.query(Experiment)
        .filter(Experiment.workspace_id == workspace_id)
        .order_by(Experiment.created_at.desc())
        .limit(200)
        .all()
    )
    for experiment in rows:
        traffic = (experiment.artifacts or {}).get("traffic")
        if isinstance(traffic, dict) and session_id in (traffic.get("session_ids") or []):
            return experiment
    return None


def _external_transcript(
    db: Session,
    session_id: str,
    workspace: WorkspaceContext,
    agent: Agent | None,
    started_at: datetime | None = None,
) -> dict[str, Any]:
    """Transcript for a session that is in NO platform ledger — experiment
    gateway traffic, a `/v1` caller, or any other direct runtime invoke.

    Memory has no "which actor owns this session" lookup, so probe a bounded
    candidate set: the traced agent's scoped actors first (unambiguous), then
    the bare "default" actor that the gateway→runtime hop leaves in place.
    Nothing in Memory (a harness with memory disabled, a runtime-backed agent)
    and the session's start known: the agent's runtime content logs, the same
    records StartBatchEvaluation reads.
    """
    turns: list[dict[str, Any]] = []
    actor_id: str | None = None
    origin = "memory"
    try:
        candidates = (
            memory.list_actor_ids(workspace, prefix=f"{agent.id}{memory.SCOPE_SEP}")
            if agent is not None
            else []
        )
        candidates.append("default")
        for candidate in candidates:
            turns = _turns_from_events(
                memory.list_events(workspace, candidate, session_id, 100)
            )
            if turns:
                actor_id = candidate
                break
    except Exception:
        # Memory unreachable / not bootstrapped: the session was already
        # unattributable — only the content logs below can still say something.
        turns = []
    if not turns and agent is not None and started_at is not None:
        try:
            log_group = _eval_content_log_group(agent, workspace)
            if log_group:
                turns = eval_turns_from_content_logs(
                    log_group, session_id, started_at, workspace
                )
                origin = "logs"
        except Exception:
            turns = []
    if not turns:
        return dict(NOT_PLATFORM_SESSION)
    experiment = _experiment_for_session(db, workspace.id, session_id)
    return {
        "available": True,
        "actor_id": actor_id,
        "agent_id": agent.id if agent else None,
        "agent_name": agent.name if agent else None,
        "source": "experiment" if experiment else "external",
        "origin": origin,
        "run_id": None,
        "experiment_id": experiment.id if experiment else None,
        "experiment_name": experiment.name if experiment else None,
        "turns": turns,
        # Long-term namespaces are keyed on the actor alone, and these
        # actors are shared across agents/runs — the count would say
        # nothing about this session (same reason eval skips it).
        "long_term_records": None,
    }


def session_transcript(
    db: Session,
    session_id: str,
    workspace: WorkspaceContext,
    agent: Agent | None = None,
    *,
    started_at: datetime | None = None,
    long_term: bool = True,
) -> dict[str, Any]:
    """`started_at` — the session's first span — lets a session no ledger row
    claims fall back to the agent's content logs; `long_term=False` skips the
    chat session's long-term record count (two Memory reads a preview row does
    not show)."""
    row = (
        db.query(ChatSession)
        .filter(
            ChatSession.workspace_id == workspace.id,
            ChatSession.session_id == session_id,
        )
        .first()
    )
    run = None if row else _eval_run_for_session(db, workspace.id, session_id)
    if row is None and run is None:
        # Not chat, not eval — try memory directly (`agent` comes from the
        # session's traces, which is the only agent signal such sessions carry).
        return _external_transcript(db, session_id, workspace, agent, started_at)
    if row is not None:
        agent = db.get(Agent, row.agent_id)
        # Memory is written under an agent-scoped actor (memory.scoped_actor);
        # the ledger stores the bare human actor, so re-scope for the read.
        mem_actor = memory.scoped_actor(row.agent_id, row.actor_id)
        agent_id, actor_display = row.agent_id, row.actor_id
    else:
        # Eval-run sessions: each replayed session is invoked under its own
        # agent-scoped actor (`eval_actor`); an A2A agent's template keys it on the
        # session (`a2a_session_actor`); older runs used the bare "default" one.
        # `eval_session_actors` lists the candidates the writer may have used,
        # likeliest first.
        from app.evaluation.service import eval_session_actors

        agent = db.get(Agent, run.agent_id)
        protocol = ((agent.spec or {}) if agent else {}).get("protocol")
        mem_actors = eval_session_actors(run, session_id, protocol=protocol)
        mem_actor = mem_actors[0]
        agent_id, actor_display = run.agent_id, mem_actor
    memory_error: Exception | None = None
    events: list[dict[str, Any]] = []
    # an agent whose spec pins its own memory writes its turns there — read only
    # from a memory this workspace manages (issue #55)
    mem_override: str | None = None
    try:
        mem_override = memory_ownership.readable_spec_memory_id(
            db, workspace, agent.spec if agent else None
        )
        readable = True
    except AppError as exc:
        memory_error, readable = exc, False
    if readable:
        try:
            for candidate in [mem_actor] if row is not None else mem_actors:
                events = memory.list_events(
                    workspace, candidate, session_id, max_results=100,
                    memory_id=mem_override,
                )
                if _turns_from_events(events):
                    mem_actor = candidate
                    if row is None:
                        actor_display = candidate
                    break
        except Exception as exc:
            memory_error = exc  # chat may fall back to its ledger; eval to content logs
    turns = _turns_from_events(events)
    origin = "memory"
    if row is not None:
        ledger_turns = _chat_ledger_turns(db, workspace.id, row.agent_id, session_id)
        memory_signature = [(turn["role"], turn["text"]) for turn in turns]
        ledger_signature = [(turn["role"], turn["text"]) for turn in ledger_turns]
        if ledger_turns and ledger_signature != memory_signature:
            # ChatMessage is the exact rendered conversation. Reconcile from it
            # when eventual consistency or actor drift leaves Memory incomplete.
            turns = ledger_turns
            origin = "ledger"
        elif memory_error is not None:
            return {
                "available": False,
                "reason": "memory_unavailable",
                "detail": f"{type(memory_error).__name__}: {memory_error}"[:200],
                "actor_id": actor_display,
            }

    # Runtime-backed agents (and harnesses with memory disabled) write no memory
    # events during eval runs — rebuild the conversation from the runtime's OTEL
    # content logs instead.
    if not turns and run is not None and agent is not None:
        log_group = _eval_content_log_group(agent, workspace)
        if log_group:
            turns = eval_turns_from_content_logs(
                log_group, session_id, run.created_at, workspace
            )
            if turns:
                origin = "logs"
    # Long-term records only make sense for chat sessions — an eval scenario's
    # actor lives for one replay (and legacy runs shared the bare "default"
    # actor across every agent's runs), so a count would say nothing useful.
    long_term_records = None
    if row is not None and readable and long_term:
        try:
            long_term_records = sum(
                len(
                    memory.list_records(
                        workspace,
                        f"{ns}/{mem_actor}",
                        max_results=20,
                        memory_id=mem_override,
                    )
                )
                for ns in ("/preferences", "/facts")
            )
        except Exception:
            pass
    return {
        "available": True,
        "actor_id": actor_display,
        "agent_id": agent_id,
        "agent_name": agent.name if agent else (run.agent_name if run else None),
        "source": "chat" if row else "eval",
        "origin": origin,
        "run_id": run.id if run else None,
        "turns": turns,
        "long_term_records": long_term_records,
    }


# ── Session previews (the task wizard's trajectory picker) ──────────────────

MAX_PREVIEW_SESSIONS = 20
PREVIEW_WORKERS = 8
PREVIEW_TEXT_CAP = 600


def session_transcripts(
    sessions: dict[str, datetime | None],
    workspace: WorkspaceContext,
    agent_id: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Each session's transcript (no long-term count), read in parallel.

    `sessions` maps a session id to its first span time (the content-log
    fallback's start, see `session_transcript`). Same sources as the single
    read — chat ledger, Memory, content logs — one worker per session with its
    own DB session (a SQLAlchemy Session is not thread-safe). `agent_id`
    attributes sessions no ledger row claims; another workspace's id is dropped.
    One session's failed read degrades to an unavailable transcript, never
    fails the batch.
    """
    def one(session_id: str) -> dict[str, Any]:
        db = SessionLocal()
        try:
            agent = db.get(Agent, agent_id) if agent_id else None
            if agent is not None and agent.workspace_id != workspace.id:
                agent = None
            return session_transcript(
                db, session_id, workspace, agent=agent,
                started_at=sessions[session_id], long_term=False,
            )
        except Exception:
            return {"available": False, "reason": "read_failed"}
        finally:
            db.close()

    ids = list(sessions)
    if not ids:
        return {}
    with ThreadPoolExecutor(max_workers=min(PREVIEW_WORKERS, len(ids))) as pool:
        return dict(zip(ids, pool.map(one, ids), strict=True))


def transcript_preview(session_id: str, transcript: dict[str, Any]) -> dict[str, Any]:
    """One picker row: the first user input and the last agent reply (a thread
    list's "first input / last output"), clipped, plus the user-turn count."""
    turns = (transcript.get("turns") or []) if transcript.get("available") else []

    def texts(role: str) -> list[str]:
        return [
            str(turn.get("text") or "").strip()
            for turn in turns
            if str(turn.get("role") or "").lower() == role and str(turn.get("text") or "").strip()
        ]

    inputs, replies = texts("user"), texts("assistant")
    reason = None
    if not inputs and not replies:
        reason = transcript.get("reason") or "no_turns"
    return {
        "session_id": session_id,
        "available": reason is None,
        "reason": reason,
        "input": inputs[0][:PREVIEW_TEXT_CAP] if inputs else None,
        "output": replies[-1][:PREVIEW_TEXT_CAP] if replies else None,
        "user_turns": len(inputs),
    }


# ── On-demand session scoring (data-plane Evaluate) ────────────────────────


def fetch_session_spans(
    session_id: str, hours: int, *, logs: Any = None,
    workspace: WorkspaceContext | None = None,
) -> list[dict[str, Any]]:
    """The session's raw span documents, parsed from ``@message``.

    Rows whose message is not a JSON object (structured log lines, stdout that
    shares a unified log group) are skipped — Evaluate accepts span documents
    only.
    """
    rows = run_insights_queries(
        {"spans": q_session_spans(session_id)}, hours, logs=logs, workspace=workspace
    )["spans"]
    spans: list[dict[str, Any]] = []
    for row in rows:
        raw = row.get("@message")
        if not raw:
            continue
        try:
            doc = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(doc, dict):
            spans.append(doc)
    return spans


def evaluate_session(
    session_id: str, range_key: str, evaluator_ids: list[str],
    workspace: WorkspaceContext, *, logs: Any = None, data: Any = None,
) -> dict[str, Any]:
    """Score one session synchronously with each evaluator via ``Evaluate``.

    Not cached and not persisted: every call re-reads the spans and re-runs the
    judges (one model inference per evaluator). A result carrying
    ``errorCode`` is returned as an error row; an AWS ``ClientError`` from
    ``Evaluate`` (e.g. ``ValidationException`` on unsupported spans) propagates
    to the shared 4xx envelope handler.
    """
    hours = RANGE_HOURS[range_key]
    ids = list(dict.fromkeys(evaluator_ids))  # de-dupe, keep order
    # a managed code evaluator whose rules read reference inputs cannot score a live
    # session (no ground truth here) — refused before any span read or Evaluate call
    from app.assistant.evaluation_assets import managed_reference_gap
    from app.evaluation.agentcore_eval import FAILURE_ANALYSIS

    if any(evaluator.rsplit("/", 1)[-1] == FAILURE_ANALYSIS for evaluator in ids):
        raise AppError(
            "observability.evaluator_not_supported",
            "Failure Analysis is supported in batch and online evaluations.",
            status_code=422,
        )

    _db = SessionLocal()
    try:
        gap = managed_reference_gap(_db, getattr(workspace, "id", None), ids, set())
    finally:
        _db.close()
    if gap:
        raise AppError(
            "observability.evaluator_needs_ground_truth",
            "; ".join(f"{e} reads " + ", ".join(f"{{{p}}}" for p in g) for e, g in gap.items())
            + " — a live session carries no such reference; run it on its Dataset instead",
            {"evaluators": gap}, status_code=422,
        )
    if not ids or len(ids) > MAX_ON_DEMAND_EVALUATORS:
        raise AppError(
            "observability.too_many_evaluators",
            f"choose between 1 and {MAX_ON_DEMAND_EVALUATORS} evaluators",
            status_code=422,
        )
    spans = fetch_session_spans(session_id, hours, logs=logs, workspace=workspace)
    if not spans:
        raise AppError(
            "observability.session_spans_missing",
            f"no span records found for session {session_id} in the last {range_key}",
            detail={
                "session_id": session_id,
                "range": range_key,
                "hint": (
                    "Spans reach CloudWatch a couple of minutes after the invoke "
                    "completes; retry shortly or widen the time range."
                ),
            },
            status_code=409,
        )
    client = data if data is not None else data_client(workspace)
    results: list[dict[str, Any]] = []
    for evaluator_id in ids:
        raw_results = agentcore_evaluation.evaluate_session_spans(
            client, evaluator_id=evaluator_id, spans=spans
        )
        if not raw_results:
            results.append(
                agentcore_evaluation.normalize_result(
                    {"errorCode": "NoResult",
                     "errorMessage": "Evaluate returned no result for this evaluator"},
                    evaluator_id=evaluator_id,
                )
            )
            continue
        results.extend(
            agentcore_evaluation.normalize_result(r, evaluator_id=evaluator_id)
            for r in raw_results
        )
    return {
        "session_id": session_id,
        "range": range_key,
        "span_count": len(spans),
        "results": results,
    }
