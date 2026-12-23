"""The Greenlight steward's dedicated AgentCore Memory.

The steward is a Harness, and a Harness session lives in a Runtime session that AgentCore
reclaims after 15 minutes idle (8 hours at the longest). Without a Memory the model's
context goes with it. With one, the Harness writes each turn to the Memory under
``actorId`` + ``runtimeSessionId`` and, on the next invoke of the same session id,
loads that history before it reasons (devguide "harness-memory").

So the steward gets a Memory of its own, never the workspace-shared one (that Memory
carries long-term strategies and drops events after 30 days):

* short-term events only: no memory strategy, so nothing is extracted or retrieved;
* events expire after ``EVENT_EXPIRY_DAYS`` (90), the same horizon as the ledger rows
  (``retention``);
* named ``launchpad_greenlight_memory``, created by the steward's install / repair job
  (``deployer.harness._stage_provision``), and its id and ARN kept in the workspace's
  resource map (``greenlight_memory_id`` / ``greenlight_memory_arn``) next to the other
  lazily provisioned resources.

Everything here fails soft: a Memory that cannot be created, read or written never
blocks the steward. Without it the Harness runs with memory disabled and a conversation
cannot resume after its session is reclaimed (``service.context_note``).
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from app.services.workspace import WorkspaceContext, merge_workspace_resources

logger = logging.getLogger(__name__)

MEMORY_NAME = "launchpad_greenlight_memory"  # AgentCore memory names disallow hyphens
EVENT_EXPIRY_DAYS = 90
ID_KEY = "greenlight_memory_id"
ARN_KEY = "greenlight_memory_arn"
# the Runtime session's default idle timeout: past it, the session (and the model's
# context in it) is gone unless the Memory holds the history
RUNTIME_IDLE_S = 15 * 60
STATUS_TTL_S = 60.0
ACTIVE_WAIT_S = 300
# AgentCore's DeleteEvent quota is 5 a second per actor and session (20 a second overall);
# a few turns already write a few hundred events, so deletes are paced under it
DELETE_INTERVAL_S = 0.25
THROTTLE_RETRIES = 6
THROTTLE_CODES = frozenset(
    {"ThrottledException", "ThrottlingException", "TooManyRequestsException"})

_sleep = time.sleep  # tests replace both
_clock = time.monotonic

_STATUS: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_STATUS_LOCK = threading.Lock()


def memory_of(workspace: WorkspaceContext) -> tuple[str, str] | None:
    """``(id, arn)`` of the steward's Memory in this workspace's resource map, or ``None``
    when it was never created (the preset has not been installed or upgraded since)."""
    resources = workspace.resources or {}
    memory_id = str(resources.get(ID_KEY) or "")
    if not memory_id:
        return None
    arn = str(resources.get(ARN_KEY) or "")
    if not arn:
        from app.services.memory import memory_arn_for

        arn = memory_arn_for(workspace, memory_id)
    return memory_id, arn


def _wait_active(control: Any, memory_id: str, timeout_s: int,
                 sleep: Callable[[float], None] = time.sleep) -> None:
    deadline = time.monotonic() + timeout_s
    while True:
        status = control.get_memory(memoryId=memory_id)["memory"]["status"]
        if status == "ACTIVE":
            return
        if status == "FAILED":
            raise RuntimeError(f"memory {memory_id} entered FAILED state")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"memory {memory_id} not ACTIVE after {timeout_s}s")
        sleep(5)


def _find(control: Any) -> dict[str, Any] | None:
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        page = control.list_memories(**kwargs)
        for mem in page.get("memories", []):
            mem_id = mem.get("id") or mem.get("memoryId") or ""
            if mem_id.startswith(f"{MEMORY_NAME}-"):
                return {"id": mem_id, "arn": mem.get("arn", "")}
        token = page.get("nextToken")
        if not token:
            return None


def ensure(
    workspace: WorkspaceContext,
    control: Any,
    log: Callable[[str], None] | None = None,
    *,
    wait_s: int = ACTIVE_WAIT_S,
) -> tuple[str, str] | None:
    """Make sure the workspace has the steward's Memory and record it; ``(id, arn)``,
    or ``None`` (logged) when it cannot be had: the caller then deploys the Harness
    without memory, and the steward still works."""
    from app.services.project_telemetry import shared_tags

    log = log or (lambda _message: None)
    try:
        found = _find(control)
        created = False
        if found is None:
            made = control.create_memory(
                name=MEMORY_NAME,
                description="Launchpad Greenlight steward: short-term conversation events only",
                eventExpiryDuration=EVENT_EXPIRY_DAYS,
                tags=shared_tags(workspace.id),
            )["memory"]
            found = {"id": made["id"], "arn": made["arn"]}
            created = True
        _wait_active(control, found["id"], wait_s)
        if not created:
            _converge(control, found["id"], log)
        arn = found["arn"] or _arn(workspace, found["id"])
        merge_workspace_resources(workspace, {ID_KEY: found["id"], ARN_KEY: arn})
        log(f"greenlight memory {found['id']} ready · events kept {EVENT_EXPIRY_DAYS} days")
        return found["id"], arn
    except Exception as exc:  # noqa: BLE001 — the steward works without it
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        log(f"greenlight memory unavailable ({type(exc).__name__}{' ' + code if code else ''}): "
            "the steward is deployed without memory and cannot resume after its session is "
            "reclaimed")
        logger.warning("greenlight memory could not be ensured: %s", type(exc).__name__)
        return None


def _arn(workspace: WorkspaceContext, memory_id: str) -> str:
    from app.services.memory import memory_arn_for

    return memory_arn_for(workspace, memory_id)


def _converge(control: Any, memory_id: str, log: Callable[[str], None]) -> None:
    """An existing Memory keeps the contract: 90-day expiry. (Strategies are never
    added by this module; one added by hand is left alone.)"""
    try:
        got = control.get_memory(memoryId=memory_id)["memory"]
        if got.get("eventExpiryDuration") != EVENT_EXPIRY_DAYS:
            control.update_memory(memoryId=memory_id, eventExpiryDuration=EVENT_EXPIRY_DAYS)
            _wait_active(control, memory_id, ACTIVE_WAIT_S)
            log(f"greenlight memory event expiry set to {EVENT_EXPIRY_DAYS} days")
    except Exception as exc:  # noqa: BLE001 — a drifted expiry is not a failed deploy
        logger.warning("greenlight memory expiry not converged: %s", type(exc).__name__)


# ---------------------------------------------------------------------------
# is it usable now (the page's non-blocking notice)
# ---------------------------------------------------------------------------


def status(
    workspace: WorkspaceContext, control: Any = None, *, now: float | None = None
) -> dict[str, Any]:
    """``{configured, ready}``: whether the steward's Memory exists in this workspace's
    resource map and AgentCore answers ``ACTIVE`` for it. One ``GetMemory`` at most per
    minute and workspace; any failure (missing, access denied, throttled) reads as not
    ready — never an error."""
    found = memory_of(workspace)
    if found is None:
        return {"configured": False, "ready": False}
    moment = time.monotonic() if now is None else now
    key = (workspace.id, found[0])
    with _STATUS_LOCK:
        cached = _STATUS.get(key)
        if cached and moment - cached[0] < STATUS_TTL_S:
            return dict(cached[1])
    ready = False
    try:
        if control is None:
            from app.services.agentcore.client import control_client

            control = control_client(workspace)
        ready = control.get_memory(memoryId=found[0])["memory"].get("status") == "ACTIVE"
    except Exception as exc:  # noqa: BLE001
        logger.info("greenlight memory %s not readable: %s", found[0], type(exc).__name__)
    out = {"configured": True, "ready": ready}
    with _STATUS_LOCK:
        _STATUS[key] = (moment, out)
    return dict(out)


def forget_status_for_tests() -> None:
    with _STATUS_LOCK:
        _STATUS.clear()


# ---------------------------------------------------------------------------
# events of one conversation
# ---------------------------------------------------------------------------


def delete_events(
    workspace: WorkspaceContext, memory_id: str, actor_id: str, session_id: str, client: Any = None,
    *, budget_s: float | None = None,
) -> tuple[int, bool]:
    """Delete the events the Harness wrote for one session, paced under the quota and
    retrying a throttled call with backoff: ``(number deleted, all of them)``. With
    ``budget_s`` it stops after about that long and says so; the caller keeps what
    points at the events and goes on later. Raises on a failure the caller must know
    (it keeps the conversation then, so the events can be removed later)."""
    if client is None:
        from app.services.agentcore.client import memory_data_client

        client = memory_data_client(workspace)
    deadline = None if budget_s is None else _clock() + budget_s
    scope = {"memoryId": memory_id, "actorId": actor_id, "sessionId": session_id}
    ids: list[str] = []
    token: str | None = None
    deleted = 0
    try:
        while True:
            page = _unthrottled(client.list_events, deadline, **scope, maxResults=100,
                                **({"nextToken": token} if token else {}))
            ids.extend(event["eventId"] for event in page.get("events", []))
            token = page.get("nextToken")
            if not token:
                break
        for event_id in ids:  # after the listing: a delete never moves a page under it
            if deadline is not None and _clock() >= deadline:
                return deleted, False
            if deleted:
                _sleep(DELETE_INTERVAL_S)
            try:
                _unthrottled(client.delete_event, deadline, **scope, eventId=event_id)
            except Exception as exc:
                # this one event is already gone; the others still have to go
                if _code(exc) != "ResourceNotFoundException":
                    raise
            deleted += 1
    except _OutOfTime:
        return deleted, False
    return deleted, True


class _OutOfTime(Exception):
    """The next backoff would pass the caller's budget."""


def _code(exc: Exception) -> str:
    return str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or "")


def _unthrottled(call: Callable[..., Any], deadline: float | None, **kwargs: Any) -> Any:
    for attempt in range(THROTTLE_RETRIES + 1):
        try:
            return call(**kwargs)
        except Exception as exc:
            if _code(exc) not in THROTTLE_CODES or attempt == THROTTLE_RETRIES:
                raise
            wait = min(0.5 * 2**attempt, 8.0)
            if deadline is not None and _clock() + wait >= deadline:
                raise _OutOfTime from exc
            _sleep(wait)
    raise AssertionError("unreachable")
