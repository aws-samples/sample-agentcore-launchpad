"""AWS Context: the workspace's Agent Contexts (GLOSSARY.md), read with the workspace's
own credentials, and the console's streaming playground over ``AgenticRetrieveStream``.

AWS Context is a preview service, so every call to it, its response shapes, and its
errors stay inside this module (the same rule as the ``agentcore/`` wrappers). Callers
get plain projections: a summary (list), a detail (get, with each connection
resolved), and SSE text (the playground). AWS is the source of truth; nothing here
is stored in the ledger.

Scope (ADR 0003, design Q6): an Agent Context is listed and read in the workspace's
own account and region. The SDK client is ``context`` (signing name ``context``);
agents reach the same Agent Context over MCP at ``mcpServerUrl`` (signing name
``context-mcp``).

Playground events (``POST /api/aws-context/{id}/playground``, SSE):

=========  =====================================================================
event      data
=========  =====================================================================
step       ``{step, status, message, actions: [{query, sources}]}`` — AWS Context's
           trace events (``Planning`` / ``Retrieval``; message ≤ 300 chars)
token      ``{text}`` — answer text as AWS Context streams it
done       ``{answer, citations: [{start, end, references}], sources (≤ 30),
           source_count, total_ms}``
error      ``{code, message}`` — ``aws_context.*`` codes
=========  =====================================================================

plus a ``: keep-alive`` comment whenever AWS Context is silent for ``HEARTBEAT_S``
(planning can take tens of seconds; proxies drop idle streams). The boto3 event
stream is blocking, so a worker thread reads it into a queue; a client disconnect
(checked per event and per heartbeat) closes the stream.
"""

import asyncio
import contextlib
import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import datetime
from typing import Any

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.errors import AppError, NotFoundError
from app.services.workspace import WorkspaceContext

logger = logging.getLogger("launchpad.aws_context")

SERVICE = "context"
# The MCP endpoint's SigV4 signing name (the SDKs sign as ``context``).
MCP_SIGNING_SERVICE = "context-mcp"

# ``AgentContextIdentifier`` without the ARN form: the console addresses an Agent
# Context of its own workspace by id only (cross-account needs the full ARN; Q6).
AGENT_CONTEXT_ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
AGENT_CONTEXT_ID_MAX = 180
SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}$")
# AgenticRetrieveStream takes ≤ 100 messages of ≤ 35000 chars each.
MAX_MESSAGES = 100
MAX_MESSAGE_CHARS = 35000

# AWS's documented floor for agentic retrieval is 120 s (the SDK default of 60 s is
# too short); the MCP proxy's read timeout is 310 s. Reads use the default client.
STREAM_READ_TIMEOUT_S = 310
HEARTBEAT_S = 15.0
STEP_MESSAGE_MAX = 300
SOURCE_LIMIT = 30
SNIPPET_MAX = 400

def mcp_endpoint(region: str) -> str:
    """The AWS-hosted MCP server for every Agent Context in ``region``."""
    return f"https://context-mcp.{region}.api.aws/mcp"


def agent_context_arn(region: str, account_id: str, agent_context_id: str) -> str:
    return f"arn:aws:context:{region}:{account_id}:agent-context/{agent_context_id}"


def _client(ctx: WorkspaceContext, *, streaming: bool = False) -> Any:
    if not streaming:
        return ctx.client(SERVICE)
    return ctx.client(
        SERVICE,
        cache_token=f"stream;read_timeout={STREAM_READ_TIMEOUT_S};max_attempts=1",
        config=Config(read_timeout=STREAM_READ_TIMEOUT_S,
                      retries={"max_attempts": 1, "mode": "standard"}),
    )


def _iso(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value else None


def _error(exc: Exception, agent_context_id: str | None = None) -> AppError:
    """One AppError for an AWS Context failure: not found (404), denied (403), or
    unavailable (502 — including a region AWS Context does not serve)."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")
        message = str(exc.response.get("Error", {}).get("Message", ""))[:300]
        if code == "ResourceNotFoundException":
            return NotFoundError(
                "aws_context.not_found",
                f"Agent Context '{agent_context_id}' not found in this workspace's "
                "account and region",
                {"agent_context_id": agent_context_id},
            )
        if code in {"AccessDeniedException", "AccessDenied", "UnauthorizedException"}:
            return AppError("aws_context.access_denied",
                            f"AWS Context refused the workspace's credentials: {message}",
                            {"aws_code": code}, status_code=403)
        return AppError("aws_context.unavailable", f"AWS Context failed: {code} {message}",
                        {"aws_code": code}, status_code=502)
    return AppError("aws_context.unavailable",
                    f"AWS Context is unreachable in this region: {type(exc).__name__}",
                    {}, status_code=502)


# ── reads ────────────────────────────────────────────────────────────────────


def summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "arn": item.get("arn"),
        "name": item.get("name") or item.get("id"),
        "description": item.get("description") or "",
        "status": item.get("status") or "UNKNOWN",
        "created_at": _iso(item.get("createdAt")),
        "updated_at": _iso(item.get("updatedAt")),
    }


def list_agent_contexts(ctx: WorkspaceContext) -> list[dict[str, Any]]:
    """Every Agent Context in the workspace's account and region, newest first."""
    try:
        pages = _client(ctx).get_paginator("list_agent_contexts").paginate()
        items = [summary(item) for page in pages for item in page.get("items", [])]
    except (ClientError, BotoCoreError) as exc:
        raise _error(exc) from exc
    return sorted(items, key=lambda i: i.get("created_at") or "", reverse=True)


def _connection(control: Any, mapping: dict[str, Any]) -> dict[str, Any]:
    """One connection mapping with its connection resolved (name, status, source).
    A connection that cannot be read keeps its mapping and says why."""
    connection_id = mapping.get("connectionId") or ""
    out: dict[str, Any] = {
        "connection_id": connection_id,
        "type": mapping.get("type"),
        "ontology_ids": [m.get("ontologyId") for m in mapping.get("ontologyMappings") or []
                         if m.get("ontologyId")],
        "path": [f"{seg.get('level')}:{seg.get('id')}"
                 for seg in mapping.get("pathSegments") or []],
        "name": None, "status": None, "source_arn": None, "error": None,
    }
    try:
        detail = control.get_connection(connectionId=connection_id)
    except (ClientError, BotoCoreError) as exc:
        out["error"] = type(exc).__name__ if not isinstance(exc, ClientError) else (
            exc.response.get("Error", {}).get("Code") or "ClientError")
        return out
    out.update(
        name=detail.get("name"),
        status=detail.get("status"),
        source_arn=((detail.get("dataSource") or {}).get("location") or {}).get("arn"),
        type=out["type"] or (detail.get("dataSource") or {}).get("type"),
    )
    return out


def get_agent_context(ctx: WorkspaceContext, agent_context_id: str) -> dict[str, Any]:
    """One Agent Context: its summary, where agents reach it, and its connections."""
    control = _client(ctx)
    try:
        detail = control.get_agent_context(agentContextId=agent_context_id)
    except (ClientError, BotoCoreError) as exc:
        raise _error(exc, agent_context_id) from exc
    return {
        **summary(detail),
        "mcp_server_url": detail.get("mcpServerUrl") or mcp_endpoint(ctx.region),
        "region": ctx.region,
        "entity_resolution": (detail.get("entityResolutionConfig") or {}).get("status"),
        "trace_analysis": (detail.get("traceAnalysisConfig") or {}).get("status"),
        "workforce_sign_in": (detail.get("workforceSignInConfig") or {}).get("status"),
        "encryption": (detail.get("encryptionConfig") or {}).get("encryptionMode"),
        "connections": [_connection(control, m) for m in detail.get("connectionMappings") or []],
    }


# ── playground ───────────────────────────────────────────────────────────────


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _step(event: dict[str, Any]) -> dict[str, Any]:
    attrs = event.get("attributes") or {}
    actions = []
    for action in attrs.get("actions") or []:
        actions.append({
            "query": str(action.get("inputQuery") or "")[:STEP_MESSAGE_MAX],
            "sources": [str(s.get("identifier")) for s in action.get("sourceRetrievers") or []
                        if s.get("identifier")],
        })
    return {
        "step": attrs.get("step"),
        "status": attrs.get("status"),
        "message": str(attrs.get("message") or "")[:STEP_MESSAGE_MAX],
        "actions": actions,
        "warnings": [str(w.get("message") or "")[:STEP_MESSAGE_MAX]
                     for w in attrs.get("warnings") or []],
        "failures": [str(f.get("message") or "")[:STEP_MESSAGE_MAX]
                     for f in attrs.get("failures") or []],
    }


def _reference(ref: dict[str, Any]) -> dict[str, Any]:
    if ref.get("documentId"):
        return {"kind": "document", "id": ref["documentId"]}
    if ref.get("nodeId"):
        return {"kind": "node", "id": ref["nodeId"]}
    edge = ref.get("edgeId") or {}
    return {"kind": "edge", "id": f"{edge.get('from')} → {edge.get('to')}"}


def _property(value: Any) -> Any:
    """An ``AnyValue`` union member's plain value."""
    if isinstance(value, dict) and len(value) == 1:
        return next(iter(value.values()))
    return value


def _source(item: dict[str, Any]) -> dict[str, Any]:
    kind = str(item.get("entityType") or "").lower() or "node"
    props = {k: _property(v) for k, v in (item.get("properties") or {}).items()}
    if kind == "document":
        ident = item.get("documentId") or ""
        label = ident.rsplit("/", 1)[-1] or ident
    elif kind == "edge":
        edge = item.get("edgeId") or {}
        ident = f"{edge.get('from')} → {edge.get('to')}"
        label = str(props.get("edgeType") or props.get("label") or ident)
    else:
        ident = item.get("nodeId") or ""
        label = str(props.get("name") or props.get("classLabel") or props.get("tableName")
                    or ident)
    text = ((item.get("content") or {}).get("text") or item.get("summary") or
            props.get("description") or "")
    return {"kind": kind, "id": ident, "label": label[:200],
            "snippet": str(text)[:SNIPPET_MAX]}


def done_data(result: dict[str, Any], total_ms: int) -> dict[str, Any]:
    retrieved = result.get("retrievedContext") or []
    seen: set[str] = set()
    sources = []
    for item in retrieved:
        source = _source(item)
        if source["id"] in seen:
            continue
        seen.add(source["id"])
        sources.append(source)
    return {
        "answer": result.get("answer") or "",
        "citations": [
            {"start": c.get("startIndex"), "end": c.get("endIndex"),
             "references": [_reference(r) for r in c.get("references") or []]}
            for c in result.get("citations") or []
        ],
        "sources": sources[:SOURCE_LIMIT],
        "source_count": len(sources),
        "total_ms": total_ms,
    }


def stream_error(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message[:300]}


def normalize(event: dict[str, Any], started: float) -> list[tuple[str, dict[str, Any]]]:
    """One boto3 stream event → zero or more (SSE event, data) pairs."""
    out: list[tuple[str, dict[str, Any]]] = []
    if "traceEvent" in event:
        out.append(("step", _step(event["traceEvent"])))
    if "responseEvent" in event:
        text = (event["responseEvent"] or {}).get("text") or ""
        if text:
            out.append(("token", {"text": text}))
    if "result" in event:
        out.append(("done", done_data(event["result"] or {},
                                       int((time.monotonic() - started) * 1000))))
    for key, code in (("accessDeniedException", "aws_context.access_denied"),
                      ("resourceNotFoundException", "aws_context.not_found"),
                      ("internalServerException", "aws_context.unavailable")):
        if key in event:
            out.append(("error", stream_error(code, str((event[key] or {}).get("message")))))
    return out


def messages_for(query: str, history: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    """The conversation AgenticRetrieveStream answers: earlier turns, then ``query``."""
    turns = [{"role": "ASSISTANT" if t.get("role") == "assistant" else "USER",
              "content": str(t.get("content") or "")[:MAX_MESSAGE_CHARS]}
             for t in history if str(t.get("content") or "").strip()]
    turns.append({"role": "USER", "content": query[:MAX_MESSAGE_CHARS]})
    return turns[-MAX_MESSAGES:]


_END = object()


def _reader(open_stream: Callable[[], Any], put: Callable[[Any], None],
            stop: threading.Event) -> None:
    """Worker thread: open the boto3 stream and forward each event (or the failure)."""
    stream = None
    try:
        response = open_stream()
        stream = response.get("stream")
        for event in stream or []:
            if stop.is_set():
                break
            put(event)
    except (ClientError, BotoCoreError) as exc:
        put(exc)
    except Exception as exc:  # noqa: BLE001 — the stream must always end with a frame
        logger.warning("aws_context playground stream failed: %s", type(exc).__name__)
        put(exc)
    finally:
        if stream is not None:
            with contextlib.suppress(Exception):
                stream.close()
        put(_END)


async def stream(
    ctx: WorkspaceContext,
    *,
    agent_context_id: str,
    query: str,
    history: list[dict[str, str]] | None = None,
    session_id: str | None = None,
    is_disconnected: Callable[[], Awaitable[bool]] | None = None,
    heartbeat_s: float = HEARTBEAT_S,
) -> AsyncIterator[str]:
    """Ask one question of an Agent Context with the workspace's credentials; SSE."""
    client = _client(ctx, streaming=True)
    params: dict[str, Any] = {
        "agentContextId": agent_context_id,
        "messages": messages_for(query, history or []),
    }
    if session_id:
        params["sessionId"] = session_id
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[Any] = asyncio.Queue()
    stop = threading.Event()

    def put(item: Any) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, item)

    started = time.monotonic()
    worker = threading.Thread(
        target=_reader, args=(lambda: client.agentic_retrieve_stream(**params), put, stop),
        name="aws-context-playground", daemon=True,
    )
    worker.start()
    finished = False
    try:
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=heartbeat_s)
            except TimeoutError:
                if is_disconnected is not None and await is_disconnected():
                    return
                yield ": keep-alive\n\n"
                continue
            if item is _END:
                break
            if isinstance(item, Exception):
                err = _error(item, agent_context_id)
                yield sse("error", stream_error(err.code, err.message))
                finished = True
                break
            for name, data in normalize(item, started):
                finished = finished or name in {"done", "error"}
                yield sse(name, data)
            if is_disconnected is not None and await is_disconnected():
                return
        if not finished:
            yield sse("error", stream_error("aws_context.incomplete",
                                            "AWS Context ended the stream without a result"))
    finally:
        stop.set()
