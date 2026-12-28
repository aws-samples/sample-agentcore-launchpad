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
done       ``{answer, citations: [{start, end, references}], sources (≤ 100),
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
from app.core.iam_literals import is_iam_literal
from app.services import project_storage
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
SOURCE_LIMIT = 100
QUERY_LIMIT = 35000
SNIPPET_MAX = 400
RESULT_PREVIEW_LIMIT = 12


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


# ── binding an agent ─────────────────────────────────────────────────────────


MAX_S3_LOCATIONS = 50


def _s3_prefix(location: str) -> str | None:
    """``s3://bucket/key/`` of a table location (a trailing slash so a grant on
    ``prefix*`` never reaches a sibling ``prefix-other/``), or None if not S3."""
    if not location.startswith("s3://"):
        return None
    rest = location[len("s3://"):]
    bucket, _, key = rest.partition("/")
    if not bucket:
        return None
    key = key.rstrip("/")
    return f"s3://{bucket}/{key}/" if key else f"s3://{bucket}/"


def _grantable(ctx: WorkspaceContext, location: str) -> bool:
    """A table's location is whatever its owner typed, and becomes a grant."""
    return is_iam_literal(location) and not project_storage.is_platform_bucket(
        ctx, location.removeprefix("s3://").split("/", 1)[0])


def _glue_source(
    ctx: WorkspaceContext, database: str, skipped: list[str],
) -> dict[str, Any] | None:
    """A Glue database the caller must read: its ARN and its tables' S3 prefixes.
    Lake Formation-managed tables get no IAM grant (Lake Formation hands out their
    credentials) and are reported instead."""
    glue = ctx.client("glue")
    locations: list[str] = []
    governed = refused = 0
    try:
        for page in glue.get_paginator("get_tables").paginate(DatabaseName=database):
            for table in page.get("TableList", []):
                if table.get("IsRegisteredWithLakeFormation"):
                    governed += 1
                    continue
                prefix = _s3_prefix(str((table.get("StorageDescriptor") or {})
                                        .get("Location") or ""))
                if prefix and not _grantable(ctx, prefix):
                    refused += 1
                elif prefix and prefix not in locations:
                    locations.append(prefix)
    except (ClientError, BotoCoreError) as exc:
        skipped.append(f"glue database {database}: tables unreadable ({type(exc).__name__})")
        return None
    if governed:
        skipped.append(
            f"glue database {database}: {governed} Lake Formation table(s) need a Lake "
            "Formation grant to the agent's role"
        )
    if refused:
        skipped.append(
            f"glue database {database}: {refused} table(s) have a location no agent is given "
            "access to (a wildcard, or a bucket of the platform)"
        )
    if len(locations) > MAX_S3_LOCATIONS:
        # too many tables to list: grant their buckets' common roots instead
        locations = sorted({loc.split("/", 3)[0] + "//" + loc.split("/", 3)[2] + "/"
                            for loc in locations})[:MAX_S3_LOCATIONS]
    return {
        "kind": "glue_database",
        "arn": f"arn:{ctx.partition}:glue:{ctx.region}:{ctx.account_id}:database/{database}",
        "s3_locations": locations,
    }


def _dynamo_tables(ctx: WorkspaceContext, arn: str, mapping: dict, conn: dict) -> list[str]:
    """Only explicit local DynamoDB tables in both connection and mapping scope."""
    glue = f"arn:{ctx.partition}:glue:{ctx.region}:{ctx.account_id}:connection/"
    table = f"arn:{ctx.partition}:dynamodb:{ctx.region}:{ctx.account_id}:table/"
    if not arn.startswith(glue) or not re.fullmatch(r"[A-Za-z0-9_.-]+", arn[len(glue):]):
        return []
    mapped = mapping.get("pathSegments") or []
    tables = set()
    for selector in (conn.get("scope") or {}).get("selectors") or []:
        path = selector.get("path") or []
        if len(path) != 2 or path[0].get("level") != "glueService" or (
            path[0].get("id") != "DYNAMODB" or path[1].get("level") != "dynamoDbTable"
        ):
            continue
        if mapped and mapped != path[:len(mapped)]:
            continue
        ident = path[1].get("id") or ""
        if ident.startswith(table) and re.fullmatch(r"[A-Za-z0-9_.-]{3,255}", ident[len(table):]):
            tables.add(ident)
    return sorted(tables)


def unique(notes: list[str]) -> list[str]:
    """``notes`` without repeats, in the order they first appeared."""
    return list(dict.fromkeys(notes))


def resolve_sources(
    ctx: WorkspaceContext, detail: dict[str, Any], *, gateway: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """The data sources the Agent Context reads with the caller's credentials, so the
    bound agent's role must read them too (AWS Context reads a connection without a
    data access role through forward access sessions; design: hybrid grants), and a
    note for every connection that gets no grant."""
    control = _client(ctx)
    sources: list[dict[str, Any]] = []
    skipped: list[str] = []
    for mapping in detail.get("connectionMappings") or []:
        connection_id = str(mapping.get("connectionId") or "")
        label = connection_id.rsplit("/", 1)[-1]
        try:
            conn = control.get_connection(connectionId=connection_id)
        except (ClientError, BotoCoreError) as exc:
            skipped.append(f"{label}: connection unreadable ({type(exc).__name__})")
            continue
        label = str(conn.get("name") or label)
        if ((conn.get("accessConfig") or {}).get("iamRole") or {}).get("roleArn"):
            skipped.append(f"{label}: read by its data access role")
            continue
        kind = (conn.get("dataSource") or {}).get("type") or mapping.get("type")
        arn = str(((conn.get("dataSource") or {}).get("location") or {}).get("arn") or "")
        if kind == "BEDROCK_KNOWLEDGE_BASE" and ":knowledge-base/" in arn:
            sources.append({"kind": "knowledge_base", "arn": arn})
        elif kind == "GLUE_DATA_CATALOG":
            if gateway and (tables := _dynamo_tables(ctx, arn, mapping, conn)):
                sources.append({"kind": "dynamodb", "arn": arn, "tables": tables})
                continue
            segments = mapping.get("pathSegments") or [
                seg for sel in (conn.get("scope") or {}).get("selectors") or []
                for seg in sel.get("path") or []
            ]
            databases = [str(seg.get("id")) for seg in segments
                         if seg.get("level") == "glueDatabase" and seg.get("id")]
            if not databases:
                skipped.append(f"{label}: no Glue database in scope, no grant")
            for database in dict.fromkeys(databases):
                source = _glue_source(ctx, database, skipped)
                if source is not None:
                    sources.append(source)
        else:
            skipped.append(f"{label}: {kind} sources read as the signed-in user, no grant")
    # one note per connection and reason: a connection mapped table by table (eight
    # mappings of one Glue connection) would otherwise repeat the same line eight times
    return sources[:20], unique(skipped)[:20]


def mapped_connection_ids(detail: dict[str, Any]) -> list[str]:
    """Preserve missing and repeated mappings when verifying a single source."""
    return [m.get("connectionId") or "" for m in detail.get("connectionMappings") or []]


def active_detail(ctx: WorkspaceContext, cid: str) -> dict[str, Any]:
    try:
        detail = _client(ctx).get_agent_context(agentContextId=cid)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
            raise AppError(
                "agent_context.not_found",
                f"Agent Context '{cid}' does not exist in "
                f"{ctx.account_id} / {ctx.region}",
                {"agent_context_id": cid, "region": ctx.region},
                status_code=422,
            ) from exc
        raise _error(exc, cid) from exc
    except BotoCoreError as exc:
        raise _error(exc, cid) from exc
    status = detail.get("status")
    if status != "ACTIVE":
        raise AppError(
            "agent_context.not_active",
            f"Agent Context '{cid}' is {status}, not ACTIVE",
            {"agent_context_id": cid, "status": status}, status_code=422,
        )
    return detail


def bind_agent_context(ctx: WorkspaceContext, spec: Any, *, per_agent_roles: bool) -> Any:
    """The save-time check of a spec's Agent Context (design Q14, Q16), before any row
    or job: the agent must run on its own execution role (a shared role would open the
    Agent Context to every agent — 422 ``agent_context.shared_role``), and the Agent
    Context must exist ACTIVE in the workspace's account and region (422
    ``agent_context.not_found`` / ``agent_context.not_active``). Returns the spec with
    the Agent Context's current name and its resolved, server-owned ``sources`` /
    ``skipped`` (whatever a client sent there is replaced); a spec without one passes
    through untouched."""
    ref = getattr(spec, "agent_context", None)
    if ref is None:
        return spec
    if not per_agent_roles:
        raise AppError(
            "agent_context.shared_role",
            "binding an Agent Context needs per-agent execution roles: on the shared role "
            "the grant would let every agent read it",
            {"agent_context_id": ref.agent_context_id}, status_code=422,
        )
    detail = active_detail(ctx, ref.agent_context_id)
    name = str(detail.get("name") or ref.name or "")[:256]
    sources, skipped = resolve_sources(ctx, detail)
    bound = type(ref).model_validate({
        **ref.model_dump(), "name": name, "sources": sources, "skipped": skipped,
    })
    return spec.model_copy(update={"agent_context": bound})


# ── playground ───────────────────────────────────────────────────────────────


def sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


def _step(event: dict[str, Any], started: float) -> dict[str, Any]:
    attrs = event.get("attributes") or {}
    actions = []
    for action in attrs.get("actions") or []:
        actions.append({
            "query": str(action.get("inputQuery") or "")[:QUERY_LIMIT],
            "sources": [str(s.get("identifier")) for s in action.get("sourceRetrievers") or []
                        if s.get("identifier")],
        })
    return {
        "id": event.get("id"),
        "occurred_at": _iso(event.get("occurredAt")),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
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


def _connection_ids(item: dict[str, Any]) -> list[str]:
    value = _property((item.get("properties") or {}).get("aws:context:connection-arns"))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    if not isinstance(value, list):
        return []
    return [s for s in value if isinstance(s, str) and s]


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
            props.get("description") or props.get("definition") or "")
    # Preserve only display metadata. Never forward arbitrary properties or binary content.
    source = {"kind": kind, "id": ident, "label": label[:200],
              "snippet": str(text)[:SNIPPET_MAX]}
    for key in ("nodeType", "vendor", "databaseName", "tableName", "dataType", "schemaName"):
        if isinstance(props.get(key), str) and props[key]:
            source[key] = props[key][:200]
    if isinstance(props.get("tableNodeId"), str):
        source["tableNodeId"] = props["tableNodeId"]
    ids = _connection_ids(item)
    if ids:
        source["connectionIds"] = [s[:2048] for s in ids[:10]]
    if isinstance(props.get("tableArn"), str):
        source["tableArn"] = props["tableArn"][:2048]
    if props.get("source") == "ONTOLOGY" or "ONTOLOGY" in str(source.get("nodeType")):
        source["ontology"] = True
    if kind == "edge" and edge.get("from") and edge.get("to"):
        source.update(fromId=edge["from"], toId=edge["to"])
    return source


_TABLE = "AWS::CONTEXT::TABLE"
_COLUMN = "AWS::CONTEXT::COLUMN"
_DOCUMENT = "AWS::BEDROCK_KNOWLEDGE_BASE::DOCUMENT"
_SCHEMA_PAGES = 5


def _belongs_to(item: dict[str, Any], connection_id: str) -> bool:
    """Join on the actual Context connection ARN, never on a display name."""
    return connection_id in _connection_ids(item)


def _schema_nodes(
    client: Any, context_id: str, connection_id: str, kind: str, table_id: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Bounded graph reads. Search is ranked discovery, not a catalog inventory."""
    args: dict[str, Any] = {"agentContextId": context_id}
    if table_id:
        read = client.traverse_agent_context
        args.update(nodeId=table_id, maxResults=200, traversalStrategy={
            "direction": "OUTGOING", "maxDepth": 1, "edgeTypes": ["AWS::CONTEXT::HAS_COLUMN"],
        })
    else:
        read = client.search_agent_context
        args.update(query="document" if kind == _DOCUMENT else "table", searchType="AUTO",
                    maxResults=50, filter={"equalTo": {
                        "key": "nodeType", "value": {"stringValue": kind},
                    }})
    found: dict[str, dict[str, Any]] = {}
    for _ in range(_SCHEMA_PAGES):
        page = read(**args)
        if page.get("authorizationRequired"):
            raise AppError("aws_context.access_denied", "Source requires sign-in", status_code=403)
        items = page.get("items") or []
        for item in items:
            if not item.get("nodeId") or not _belongs_to(item, connection_id):
                continue
            source = _source(item)
            if source.get("nodeType") != kind:
                continue
            if table_id and source.get("tableNodeId") != table_id:
                continue
            found[source["id"]] = source
        token = page.get("nextToken")
        # AUTO can continue issuing tokens on empty pages after the last hit.
        if not token or not items or token == args.get("nextToken"):
            break
        args["nextToken"] = token
    return sorted(found.values(), key=lambda s: s["label"].casefold()), bool(token and items)


def _table_storage(
    ctx: WorkspaceContext, mapping: dict[str, Any], table: dict[str, Any],
) -> dict[str, str] | None:
    """Only resolve a verified, local Glue table. Never follow resource links or read S3."""
    database, name = table.get("databaseName"), table.get("tableName")
    databases = [s.get("id") for s in mapping.get("pathSegments") or []
                 if s.get("level") == "glueDatabase"]
    if (mapping.get("type") != "GLUE_DATA_CATALOG" or not database or not name
            or database not in databases or "/" in name or "/" in database):
        return None
    arn = f"arn:{ctx.partition}:glue:{ctx.region}:{ctx.account_id}:table/{database}/{name}"
    if table.get("tableArn") != arn:
        return None
    data = ctx.client("glue").get_table(
        CatalogId=ctx.account_id, DatabaseName=database, Name=name,
    ).get("Table") or {}
    if (data.get("TargetTable") or data.get("DatabaseName") != database
            or data.get("Name") != name or data.get("CatalogId") != ctx.account_id):
        return None
    descriptor = data.get("StorageDescriptor") or {}
    location = descriptor.get("Location") or ""
    if not re.fullmatch(r"s3://[a-z0-9.-]+/[^?#\r\n]*", location):
        return None
    fmt = (data.get("Parameters") or {}).get("classification") or descriptor.get("InputFormat")
    return {"location": location, "format": str(fmt or "").split(".")[-1][:80]}


def browse_schema(
    ctx: WorkspaceContext, agent_context_id: str, connection_id: str, table_id: str | None,
    *, storage_only: bool = False,
) -> dict[str, Any]:
    """Only browse nodes of a connection mapped to this workspace's Agent Context."""
    client = _client(ctx)
    missing = NotFoundError("aws_context.schema_not_found", "Unknown connection or table")
    try:
        context = client.get_agent_context(agentContextId=agent_context_id)
        mapping = next((m for m in context.get("connectionMappings") or []
                        if m.get("connectionId") == connection_id), None)
        if not mapping or (storage_only and not table_id):
            raise missing
        documents = mapping.get("type") == "BEDROCK_KNOWLEDGE_BASE"
        nodes, limited = _schema_nodes(client, agent_context_id, connection_id,
                                       _DOCUMENT if documents else _TABLE)
        if table_id:
            table = next((node for node in nodes if node["id"] == table_id), None)
            if documents or not table:
                raise missing
            if storage_only:
                return {"storage": _table_storage(ctx, mapping, table)}
            nodes, limited = _schema_nodes(client, agent_context_id, connection_id,
                                           _COLUMN, table_id)
    except (ClientError, BotoCoreError) as exc:
        raise _error(exc, agent_context_id) from exc
    return {"items": nodes, "limited": limited}


def done_data(result: dict[str, Any], total_ms: int) -> dict[str, Any]:
    retrieved = result.get("retrievedContext") or []
    citations = [
        {"start": c.get("startIndex"), "end": c.get("endIndex"),
         "references": [_reference(r) for r in c.get("references") or []]}
        for c in result.get("citations") or []
    ]
    cited = {(r["kind"], r["id"]) for c in citations for r in c["references"]}
    sources = {}
    previews = []
    result_count = 0
    for item in retrieved:
        source = _source(item)
        entry = sources.setdefault((source["kind"], source["id"]), source)
        if source["kind"] == "document":
            text = (item.get("content") or {}).get("text")
            if text and not entry.get("fragmentCount"):
                entry["snippet"] = source["snippet"]
            entry["fragmentCount"] = entry.get("fragmentCount", 0) + int(bool(text))
        if entry.get("queryResult") and source.get("nodeType") == _TABLE:
            # DynamoDB can use the same node ID for the indexed table and SQL rows.
            entry.update(source)
        # A table ARN can occur more than once with different queries. Keep those
        # results separate even though citations can only address the shared ID.
        query = _property((item.get("properties") or {}).get("sourceQuery"))
        if source["kind"] != "node" or not isinstance(query, str) or not query.strip():
            continue
        entry["queryResult"] = True
        result_count += 1
        if len(previews) < RESULT_PREVIEW_LIMIT:
            summary = str(item.get("summary") or "")
            footer = re.search(r"(?:^|\n)\((\d{1,12}) rows?\)\s*$", summary)
            previews.append({
                "id": source["id"], "query": query[:4000],
                "summary": summary[:SNIPPET_MAX],
                "row_count": int(footer[1]) if footer else None,
                "truncated": len(summary) > SNIPPET_MAX,
                "query_truncated": len(query) > 4000,
            })
    # When capped, reserve room for cited entries, preserving rank within each group.
    keys = list(sources)
    if len(keys) > SOURCE_LIMIT:
        keys.sort(key=lambda key: key not in cited)
    return {
        "answer": result.get("answer") or "",
        "citations": citations,
        "sources": [sources[k] for k in keys[:SOURCE_LIMIT]],
        "source_count": len(sources),
        "query_results": previews,
        "query_result_count": result_count,
        "total_ms": total_ms,
    }


def stream_error(code: str, message: str) -> dict[str, Any]:
    return {"code": code, "message": message[:300]}


def normalize(event: dict[str, Any], started: float) -> list[tuple[str, dict[str, Any]]]:
    """One boto3 stream event → zero or more (SSE event, data) pairs."""
    out: list[tuple[str, dict[str, Any]]] = []
    if "traceEvent" in event:
        out.append(("step", _step(event["traceEvent"], started)))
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
