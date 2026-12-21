"""Per-call policy decisions read from a Gateway's own APPLICATION_LOGS.

``governance_spans`` needs trace delivery on the Gateway (X-Ray → ``aws/spans``). A
Gateway without it — the refund lab's shop gateway is one — still writes its
APPLICATION_LOGS to a CloudWatch Logs group once log delivery is set up, and every
tool call leaves two kinds of event there. This module is the fallback behind the
Decisions tab for exactly that case: read-only, no resource is created and the Gateway
is not touched.

Format, captured live from real gateways (2026-12-21, us-east-1; every field below is
in a recorded event, none is inferred):

* ``{"body": {"log": "Started processing request", "requestBody":
  "{id=4, method=tools/call, params={name=HelpDesk___lookup_employee, …}}", …},
  "request_id": "<uuid>", "trace_id": "<32 hex>", "event_timestamp": <ms>}`` — a
  Java-map rendering, not JSON. Only the tool name is read from it: the call's
  arguments are never copied out of the log.
* ``{"body": {"log": "Policy evaluation completed" | "Policy evaluation denied
  request", "policy": {"decision": "ALLOW" | "DENY", "reason": "Policy evaluation
  denied due to <policy id>", "policyEngineArn": …, "determiningPolicies": […],
  "logOnlyMatchedPolicies": […], "principal": {"entityType": …, "entityId": …}}}, …},
  "request_id": …}`` — one per ``tools/call``. ``reason`` is on DENY only. The two
  events of one call share the top-level ``request_id`` (``body.id`` is the call's
  JSON-RPC id on most events but the request id on an ALLOW policy event, so it is
  never used to join).
* ``Tool Execution Denied: …`` follows a DENY with no ``policy`` object; it is not a
  decision and is ignored.

The log group is the one the Gateway's APPLICATION_LOGS delivery writes to — read
from ``DescribeDeliverySources`` / ``DescribeDeliveries`` / ``GetDeliveryDestination``
(the refund lab's group is named after the lab, not the Gateway id) — else the
conventional ``/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/<gateway id>``.
"""

import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

log = logging.getLogger(__name__)

VENDED_GATEWAY_LOGS = "/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/"

RANGE_HOURS = {"1h": 1, "6h": 6, "24h": 24, "7d": 168}

STARTED = "Started processing request"
# One decision event per call, plus the Started event (to name the tool) of each
# tools/call. Server-side, so a busy gateway's other events are not paged through.
FILTER_PATTERN = '?"Policy evaluation" ?"method=tools/call"'
PAGE_LIMIT = 5000
MAX_PAGES = 12
MAX_GROUPS = 3
ROW_LIMIT = 200

_TOOL_RE = re.compile(r"method=tools/call,\s*params=\{name=([^,}\s]+)")


def conventional_log_group(gateway_id: str) -> str:
    return f"{VENDED_GATEWAY_LOGS}{gateway_id}"


def _code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code") or "ClientError")
    return type(exc).__name__


# the delivery read pages through every delivery source and delivery of the account
# (~2 s in a busy one), and a Gateway's log group changes rarely: keep a read briefly
_GROUPS_TTL_SECONDS = 300.0
_GROUPS: dict[str, tuple[float, list[str]]] = {}


def reset_cache() -> None:
    _GROUPS.clear()


def delivered_log_groups(logs: Any, gateway_arn: str) -> list[str] | None:
    """The CloudWatch Logs groups this Gateway's APPLICATION_LOGS are delivered to.

    ``None`` when the delivery state cannot be read (the caller then tries the
    conventional name); ``[]`` when it was read and the Gateway delivers nowhere.
    """
    hit = _GROUPS.get(gateway_arn)
    if hit and time.monotonic() - hit[0] < _GROUPS_TTL_SECONDS:
        return list(hit[1])
    found = _read_delivered_log_groups(logs, gateway_arn)
    if found is not None:
        _GROUPS[gateway_arn] = (time.monotonic(), found)
    return found


def _read_delivered_log_groups(logs: Any, gateway_arn: str) -> list[str] | None:
    try:
        parts = gateway_arn.split(":")
        prefix = f"arn:{parts[1]}:logs:{parts[3]}:{parts[4]}:log-group:"
        sources: set[str] = set()
        token = None
        while True:
            page = logs.describe_delivery_sources(**({"nextToken": token} if token else {}))
            for source in page.get("deliverySources") or []:
                if (
                    gateway_arn in (source.get("resourceArns") or [])
                    and source.get("logType") == "APPLICATION_LOGS"
                ):
                    sources.add(str(source.get("name")))
            token = page.get("nextToken")
            if not token:
                break
        if not sources:
            return []
        destinations: set[str] = set()
        token = None
        while True:
            page = logs.describe_deliveries(**({"nextToken": token} if token else {}))
            for delivery in page.get("deliveries") or []:
                if delivery.get("deliverySourceName") in sources:
                    arn = str(delivery.get("deliveryDestinationArn") or "")
                    destinations.add(arn.rsplit(":delivery-destination:", 1)[-1])
            token = page.get("nextToken")
            if not token:
                break
        found: set[str] = set()
        for name in sorted(destinations):
            config = (
                logs.get_delivery_destination(name=name).get("deliveryDestination") or {}
            ).get("deliveryDestinationConfiguration") or {}
            arn = str(config.get("destinationResourceArn") or "")
            if arn.startswith(prefix):
                group = arn[len(prefix):]
                found.add(group[:-2] if group.endswith(":*") else group)
        return sorted(found)
    except (ClientError, BotoCoreError, IndexError) as exc:
        log.warning("gateway log delivery unreadable (%s); using the conventional name", _code(exc))
        return None


def _message(event: dict[str, Any]) -> dict[str, Any] | None:
    try:
        value = json.loads(event.get("message") or "")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _iso(ms: Any) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _strings(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v) for v in value if v not in (None, "")]
    return []


def _engine_id(arn: Any) -> str | None:
    if not arn or not isinstance(arn, str) or "/" not in arn:
        return None
    return arn.rsplit("/", 1)[-1]


def parse_events(
    events: list[dict[str, Any]],
    *,
    gateway_id: str | None = None,
    gateway_arn: str | None = None,
    engine_mode: str | None = None,
) -> list[dict[str, Any]]:
    """Decision rows (newest first) from raw ``FilterLogEvents`` events.

    Unreadable events are skipped, never raised: a log line this module does not
    know is not a reason to lose the others.
    """
    tools: dict[str, str] = {}
    decisions: dict[str, list[tuple[int, dict[str, Any], dict[str, Any]]]] = {}
    for event in events:
        message = _message(event)
        body = message.get("body") if message else None
        if not isinstance(body, dict) or not message:
            continue
        request_id = str(message.get("request_id") or "")
        if not request_id:
            continue
        policy = body.get("policy")
        if body.get("log") == STARTED:
            match = _TOOL_RE.search(str(body.get("requestBody") or ""))
            if match:
                tools[request_id] = match.group(1)
        elif isinstance(policy, dict) and policy.get("decision") in ("ALLOW", "DENY"):
            try:
                at = int(event.get("timestamp") or message.get("event_timestamp") or 0)
            except (TypeError, ValueError):
                at = 0
            decisions.setdefault(request_id, []).append((at, message, policy))

    rows: list[dict[str, Any]] = []
    for request_id, found in decisions.items():
        found.sort(key=lambda item: item[0])
        # one call can be evaluated more than once (request, then response): a DENY
        # wins, the policy lists are unioned, everything else keeps the first value
        denied = next((f for f in found if f[2].get("decision") == "DENY"), found[0])
        at, message, policy = denied
        determining: list[str] = []
        log_only: list[str] = []
        for _, _, p in found:
            for pid in _strings(p.get("determiningPolicies")):
                if pid not in determining:
                    determining.append(pid)
            for pid in _strings(p.get("logOnlyMatchedPolicies")):
                if pid not in log_only:
                    log_only.append(pid)
        principal = policy.get("principal")
        rows.append(
            {
                "at": _iso(at),
                "gateway_id": gateway_id,
                "gateway_arn": gateway_arn,
                "engine_id": _engine_id(policy.get("policyEngineArn")),
                "policy_id": determining[0] if determining else None,
                "determining_policies": determining,
                "mismatched_policies": [],
                "log_only_matched_policies": log_only,
                "reason": policy.get("reason") or None,
                "principal": (
                    str(principal.get("entityId"))
                    if isinstance(principal, dict) and principal.get("entityId")
                    else None
                ),
                "action": tools.get(request_id),
                "outcome": policy["decision"],
                # the engine's attachment mode, as the Gateway reports it now: the
                # log line does not carry it, and the per-policy mode is not logged
                "engine_mode": engine_mode,
                "policy_mode": None,
                "trace_id": message.get("trace_id") or message.get("traceId"),
                "span_id": None,
                "session_id": None,
                "evaluation": "invocation",
                "effects": [],
                "guardrail": None,
                "http_status": None,
                "guardrail_scores": [],
                "source": "aws",
                "request_id": request_id,
            }
        )
    rows.sort(key=lambda r: r["at"] or "", reverse=True)
    return rows


def _scan(logs: Any, group: str, start_ms: int, end_ms: int) -> tuple[list[dict[str, Any]], bool]:
    events: list[dict[str, Any]] = []
    token: str | None = None
    for _ in range(MAX_PAGES):
        kwargs: dict[str, Any] = {
            "logGroupName": group,
            "filterPattern": FILTER_PATTERN,
            "startTime": start_ms,
            "endTime": end_ms,
            "limit": PAGE_LIMIT,
        }
        if token:
            kwargs["nextToken"] = token
        page = logs.filter_log_events(**kwargs)
        events.extend(page.get("events") or [])
        token = page.get("nextToken")
        if not token:
            return events, False
    return events, True


def gateway_decision_rows(
    logs: Any,
    gateway_id: str,
    gateway_arn: str,
    range_key: str,
    policy_id: str | None = None,
    *,
    engine_mode: str | None = None,
) -> dict[str, Any]:
    """Per-call decision rows for one Gateway and window, from its application logs.

    Never raises: a failure comes back as ``unavailable_reason`` (the AWS error code,
    ``log_group_missing`` when no group exists) so the Decisions tab can say so and
    keep its counts.
    """
    hours = RANGE_HOURS.get(range_key, 24)
    end_ms = int(time.time() * 1000)
    start_ms = end_ms - hours * 3600 * 1000

    delivered = delivered_log_groups(logs, gateway_arn)
    groups = list(delivered or [])
    if not groups:
        groups = [conventional_log_group(gateway_id)]
    groups = groups[:MAX_GROUPS]

    events: list[dict[str, Any]] = []
    truncated = False
    found_group = False
    for group in groups:
        try:
            got, more = _scan(logs, group, start_ms, end_ms)
        except ClientError as exc:
            code = _code(exc)
            if code == "ResourceNotFoundException":
                continue
            log.warning("gateway application logs unreadable for %s: %s", gateway_id, code)
            return {
                "decisions": [], "unavailable_reason": code, "truncated": False,
                "log_groups": groups,
            }
        except BotoCoreError as exc:
            return {
                "decisions": [], "unavailable_reason": _code(exc), "truncated": False,
                "log_groups": groups,
            }
        found_group = True
        events.extend(got)
        truncated = truncated or more
    if not found_group:
        return {
            "decisions": [], "unavailable_reason": "log_group_missing", "truncated": False,
            "log_groups": groups,
        }

    rows = parse_events(
        events, gateway_id=gateway_id, gateway_arn=gateway_arn, engine_mode=engine_mode
    )
    if policy_id:
        rows = [r for r in rows if policy_id in r["determining_policies"]]
    truncated = truncated or len(rows) > ROW_LIMIT
    return {
        "decisions": rows[:ROW_LIMIT],
        "unavailable_reason": None,
        "truncated": truncated,
        "log_groups": groups,
    }
