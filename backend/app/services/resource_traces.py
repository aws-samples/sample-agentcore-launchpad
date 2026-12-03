"""Trace delivery ("Enable tracing") for the agent runtimes and memories Launchpad owns.

AgentCore agent cost visibility prices a span only for a resource whose *tracing* is
on: without it only the agent's ADOT model-call spans reach ``aws/spans``, so Runtime
compute, Memory, Gateway and built-in tool cost never appears (devguide
"Check your setup is ready for cost"). Tracing is not a resource field but a
CloudWatch vended-log delivery — source (``logType=TRACES``, the resource ARN) →
destination (``XRAY``) → delivery — the same channel ``policy_bootstrap`` opens for
the Gateway. The console's **Enable tracing** and the AgentCore CLI both name it
``<resourceId>-traces-source`` / ``-traces-destination``; so does this module, as long
as the name fits CloudWatch's 60-character limit (a longer id is cut and given a hash).

Facts it relies on (live, dev us-west-2, 2026-12-03):

* A **Harness ARN is refused** as a TRACES source (ValidationException: "This
  resource is not allowed for this LogType"); its hidden backing runtime
  ``harness_<name>-<suffix>`` is accepted, so a Harness agent's tracing is opened
  on the backing runtime.
* **AWS does not remove a delivery source when its resource is deleted** (orphaned
  ``…-traces-source`` entries of deleted memories were found), so agent deletion
  removes it here.
* A resource can already carry a TRACES source under another name (the console's
  ``WdDeliverySource-<n>``); that one is adopted, never duplicated.

Telemetry never blocks a deploy or a delete: every entry point returns a status
(``created`` / ``present`` / ``skipped`` / ``failed`` / ``removed`` / ``absent``)
instead of raising, and a failure is reported, never called success.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from typing import Any

from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)

SOURCE_SUFFIX = "-traces-source"
DEST_SUFFIX = "-traces-destination"
# Launchpad-created runtimes. A discovered (imported) runtime is not Launchpad's to
# reconfigure; a Harness is handled through its backing runtime.
RUNTIME_METHODS = frozenset({"zip_runtime", "studio", "container", "byoc"})
HARNESS_METHOD = "harness"
# Transaction Search is an account+Region switch that rarely changes; one read per
# workspace per window is enough for a deploy burst.
TX_CACHE_TTL_S = 600.0

_tx_cache: dict[tuple[str, str], tuple[float, bool]] = {}
_tx_lock = threading.Lock()


# CloudWatch Logs caps delivery source and destination names at 60 characters
# ([\w-]*); `<runtimeId>-traces-destination` passes it for a runtime id over 41
# characters (live on prod: every `harness_<long name>-<suffix>` and a long zip id
# got ValidationException).
NAME_MAX = 60


def _name(resource_id: str, suffix: str) -> str:
    full = f"{resource_id}{suffix}"
    if len(full) <= NAME_MAX:
        return full  # the console's / CLI's name
    digest = hashlib.sha256(resource_id.encode()).hexdigest()[:8]
    keep = NAME_MAX - len(suffix) - len(digest) - 1
    return f"{resource_id[:keep]}-{digest}{suffix}"


def names(resource_id: str) -> tuple[str, str]:
    return _name(resource_id, SOURCE_SUFFIX), _name(resource_id, DEST_SUFFIX)


def _code(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        return str(exc.response.get("Error", {}).get("Code") or "ClientError")
    return type(exc).__name__


def _paged(call: Any, key: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    token: str | None = None
    while True:
        page = call(**({"nextToken": token} if token else {}))
        items.extend(page.get(key) or [])
        token = page.get("nextToken")
        if not token:
            return items


def transaction_search_active(xray: Any) -> bool:
    """Read-only: X-Ray segments are routed to CloudWatch Logs and ACTIVE."""
    state = xray.get_trace_segment_destination()
    return state.get("Destination") == "CloudWatchLogs" and state.get("Status") == "ACTIVE"


def _cached_transaction_search(workspace: Any) -> bool:
    key = (str(workspace.account_id), str(workspace.region))
    now = time.monotonic()
    with _tx_lock:
        hit = _tx_cache.get(key)
        if hit and now - hit[0] < TX_CACHE_TTL_S:
            return hit[1]
    active = transaction_search_active(workspace.client("xray"))
    with _tx_lock:
        _tx_cache[key] = (now, active)
    return active


def reset_cache_for_tests() -> None:
    with _tx_lock:
        _tx_cache.clear()


def _traces_sources_for(logs: Any, resource_arn: str) -> list[dict[str, Any]]:
    return [
        source for source in _paged(logs.describe_delivery_sources, "deliverySources")
        if source.get("logType") == "TRACES" and resource_arn in (source.get("resourceArns") or [])
    ]


def ensure_traces(
    logs: Any, resource_arn: str, resource_id: str, *, transaction_search_enabled: bool
) -> dict[str, Any]:
    """Idempotently open the TRACES → XRAY delivery for one AgentCore resource."""
    source_name, dest_name = names(resource_id)
    out: dict[str, Any] = {"resource_arn": resource_arn, "source": source_name,
                           "destination": dest_name, "changed": False}
    if not transaction_search_enabled:
        # AWS documents Transaction Search as a hard prerequisite for tracing.
        return {**out, "status": "skipped", "reason": "transaction_search_disabled"}
    changed = False
    try:
        existing = _traces_sources_for(logs, resource_arn)
        if existing:
            # adopt the console's / CLI's source rather than adding a second one
            source_name = str(existing[0]["name"])
            out["source"] = source_name
        else:
            logs.put_delivery_source(
                name=source_name, logType="TRACES", resourceArn=resource_arn
            )
            changed = True
        deliveries = [d for d in _paged(logs.describe_deliveries, "deliveries")
                      if d.get("deliverySourceName") == source_name]
        if any(d.get("deliveryDestinationType") == "XRAY" for d in deliveries):
            return {**out, "status": "created" if changed else "present", "changed": changed}
        try:
            dest_arn = logs.get_delivery_destination(name=dest_name)[
                "deliveryDestination"]["arn"]
        except ClientError as exc:
            if _code(exc) != "ResourceNotFoundException":
                raise
            # XRAY destinations carry no destinationResourceArn — spans are routed to
            # the shared aws/spans group.
            dest_arn = logs.put_delivery_destination(
                name=dest_name, deliveryDestinationType="XRAY"
            )["deliveryDestination"]["arn"]
        logs.create_delivery(deliverySourceName=source_name, deliveryDestinationArn=dest_arn)
        changed = True
    except ClientError as exc:
        if _code(exc) == "ConflictException":
            # a concurrent run won the race — the desired end state
            return {**out, "status": "present", "changed": changed}
        return {**out, "status": "failed", "reason": _code(exc), "changed": changed}
    except BotoCoreError as exc:
        return {**out, "status": "failed", "reason": _code(exc), "changed": changed}
    return {**out, "status": "created", "changed": changed}


def remove_traces(logs: Any, resource_arn: str, resource_id: str) -> dict[str, Any]:
    """Delete the TRACES deliveries, sources and Launchpad's destination for a resource
    that is going away (AWS leaves them behind). Idempotent; never raises."""
    _source_name, dest_name = names(resource_id)
    removed: list[str] = []
    try:
        sources = _traces_sources_for(logs, resource_arn)
        source_names = {str(s["name"]) for s in sources}
        for delivery in _paged(logs.describe_deliveries, "deliveries"):
            if delivery.get("deliverySourceName") in source_names:
                _delete_quietly(logs.delete_delivery, id=delivery["id"])
                removed.append(f"delivery:{delivery['id']}")
        for name in sorted(source_names):
            _delete_quietly(logs.delete_delivery_source, name=name)
            removed.append(f"source:{name}")
        if _delete_quietly(logs.delete_delivery_destination, name=dest_name):
            removed.append(f"destination:{dest_name}")
    except (ClientError, BotoCoreError) as exc:
        return {"status": "failed", "reason": _code(exc), "removed": removed}
    return {"status": "removed" if removed else "absent", "removed": removed}


def _delete_quietly(fn: Any, **kwargs: Any) -> bool:
    try:
        fn(**kwargs)
    except ClientError as exc:
        if _code(exc) == "ResourceNotFoundException":
            return False
        raise
    return True


# ─── agents ───────────────────────────────────────────────────────────────────


def agent_trace_target(agent: Any, control: Any) -> tuple[str, str] | None:
    """(runtime ARN, runtime id) whose tracing carries this agent's cost, or None.

    A Harness is refused as a TRACES source, so its backing runtime is used."""
    if not getattr(agent, "resource_id", None):
        return None
    if agent.method in RUNTIME_METHODS:
        arn = getattr(agent, "arn", None)
        return (str(arn), str(agent.resource_id)) if arn else None
    if agent.method == HARNESS_METHOD:
        from app.optimization.canary_harness import backing_runtime_id
        from app.services.agentcore import harness as hc
        from app.services.agentcore import runtime as rt

        backing = backing_runtime_id(hc.get_harness(control, str(agent.resource_id)))
        detail = rt.get_runtime(control, backing)
        return str(detail["agentRuntimeArn"]), backing
    return None


def _enabled() -> bool:
    from app.core.config import get_settings

    return bool(getattr(get_settings(), "agent_trace_delivery", True))


def ensure_agent_traces(workspace: Any, agent: Any) -> dict[str, Any]:
    """Open tracing for a deployed agent's runtime. Reports; never raises."""
    if not _enabled():
        return {"status": "skipped", "reason": "disabled"}
    try:
        from app.services.agentcore.client import control_client

        target = agent_trace_target(agent, control_client(workspace))
        if target is None:
            return {"status": "skipped", "reason": "not_a_launchpad_runtime"}
        arn, runtime_id = target
        return ensure_traces(
            workspace.client("logs"), arn, runtime_id,
            transaction_search_enabled=_cached_transaction_search(workspace),
        )
    except Exception as exc:  # noqa: BLE001 — telemetry must not fail a deploy
        logger.warning("agent %s: trace delivery not opened: %s", agent.id, exc)
        return {"status": "failed", "reason": _code(exc)}


def remove_agent_traces(workspace: Any, agent: Any) -> dict[str, Any]:
    """Drop the agent runtime's trace delivery before the runtime is deleted (the
    Harness backing runtime is only resolvable while the Harness exists)."""
    try:
        from app.services.agentcore.client import control_client

        target = agent_trace_target(agent, control_client(workspace))
        if target is None:
            return {"status": "skipped", "reason": "not_a_launchpad_runtime"}
        arn, runtime_id = target
        return remove_traces(workspace.client("logs"), arn, runtime_id)
    except Exception as exc:  # noqa: BLE001 — a leftover source must not block deletion
        logger.warning("agent %s: trace delivery not removed: %s", agent.id, exc)
        return {"status": "failed", "reason": _code(exc)}


def stage_note(result: dict[str, Any]) -> str:
    """The register stage's one-line summary of the tracing outcome."""
    status = result.get("status")
    if status in ("created", "present"):
        return f"tracing {status}"
    reason = result.get("reason")
    return f"tracing {status}" + (f" ({reason})" if reason else "")
