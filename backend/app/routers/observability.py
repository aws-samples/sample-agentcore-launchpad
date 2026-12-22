"""Observability API — read-only aggregations over aws/spans + AgentCore metrics.

Read endpoints are GET, cached 60s per (view, range) inside the service layer;
`force=true` bypasses the cache. The one scoring endpoint
(`POST /sessions/{id}/evaluate`) is synchronous, uncached and persists nothing.
Input validation is strict: range whitelist, trace ids are 32 lowercase hex chars,
session ids match the platform id shape.
Violations return the standard {code, message, detail} envelope (422).
"""

from datetime import datetime
from typing import Annotated, Any, Literal

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.assistant.principal import principal_of
from app.assistant.sessions import PrivateSessions
from app.core.config import get_settings
from app.core.db import SessionLocal, get_db
from app.core.errors import NotFoundError
from app.evaluation.online_evaluators import require_visible_evaluators
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import creators, model_prices, observability, visibility
from app.services.agent_access import HiddenAgents
from app.services.observability import ProjectAgents
from app.services.visibility import Viewer, require_viewer

router = APIRouter(prefix="/api/observability", tags=["observability"])

RangeParam = Annotated[str, Query(pattern="^(1h|6h|24h|7d)$")]
TraceIdParam = Annotated[str, Path(pattern="^[0-9a-f]{32}$")]
# Same alphabet as observability.SESSION_ID_RE — external callers compose
# runtimeSessionIds like `<ulid>#feishu#<chat_id>`, so `#` `:` `.` `@` are
# legitimate; quote / backslash / pipe stay excluded (Logs Insights literals).
SessionIdParam = Annotated[str, Path(pattern=r"^[A-Za-z0-9_\-#:.@]{8,256}$")]
AgentParam = Annotated[str | None, Query(max_length=64, pattern=r"^[A-Za-z0-9._-]+$")]
StatusParam = Annotated[str | None, Query(pattern="^(ok|error)$")]
SessionSearchParam = Annotated[
    str | None, Query(max_length=256, pattern=r"^[A-Za-z0-9_\-#:.@]+$")
]


def _private(request: Request, ws: WorkspaceScope, db: Session | None = None) -> PrivateSessions:
    """Assistant sessions of OTHER principals in this workspace: filtered out of
    every view below, after the per-workspace cache (see app.assistant.sessions)."""
    identity = require_identity(request)
    principal, admin = principal_of(identity), identity.is_admin
    if db is not None:
        return PrivateSessions(db, ws.id, principal, admin=admin)
    own = SessionLocal()
    try:
        return PrivateSessions(own, ws.id, principal, admin=admin)
    finally:
        own.close()


def _hidden(db: Session, ws: WorkspaceScope, viewer: Viewer) -> HiddenAgents:
    """Agents workspace isolation hides from the caller: their rows are dropped and
    their details answer 404 — after the per-workspace cache, like `_private`."""
    return HiddenAgents(db, viewer, ws.id)


def _project(request: Request, db: Session, ws: WorkspaceScope) -> ProjectAgents:
    """The current project's allow-set over the account-wide telemetry (design §5.9):
    another project's rows are dropped and its details answer 404, an unattributed
    one is kept for administrators only. Inert in a single-project workspace."""
    scope = getattr(request.state, "project", None)
    return ProjectAgents(db, ws.id, bypass=bool(scope is not None and scope.bypass))


def _session_not_found() -> NotFoundError:
    return NotFoundError("observability.session_not_found", "session not found")


def _drop_hidden(rows: list[dict[str, Any]], hidden: HiddenAgents) -> list[dict[str, Any]]:
    if not hidden:
        return rows
    return [
        r for r in rows
        if not hidden.hides_service(r.get("service"))
        and not hidden.hides_session(r.get("session_id"))
    ]


@router.get("/dashboard")
def dashboard(
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    return observability.get_dashboard(range, ws.context, force=force, db=db)


@router.get("/prices")
def prices() -> dict[str, Any]:
    settings = get_settings()
    return {
        "prices": settings.model_prices,
        "meta": settings.model_prices_meta,
        "source": settings.model_prices_source_url,
        "refresh_hours": settings.model_prices_refresh_hours,
    }


@router.post("/prices/refresh")
def refresh_prices() -> dict[str, Any]:
    """Pull the latest model prices from the configured litellm source.

    Writes only the local config file — no AWS resource is touched."""
    return model_prices.refresh_model_prices()


@router.get("/traces")
def traces(
    request: Request,
    range: RangeParam = "24h",
    agent: AgentParam = None,
    status: StatusParam = None,
    session: SessionSearchParam = None,
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    private = _private(request, ws, db)
    payload = observability.list_traces(range, db, ws.context, force=force)
    rows = _project(request, db, ws).keep_rows(payload["traces"])
    rows = [r for r in rows if private.visible(r.get("session_id"))]
    rows = _drop_hidden(rows, _hidden(db, ws, viewer))
    if agent:
        rows = [r for r in rows if r["agent"] == agent or r["service"] == agent]
    if status:
        rows = [r for r in rows if r["status"] == status]
    if session:
        rows = [
            r for r in rows
            if session in (r["session_id"] or "") or session in (r["trace_id"] or "")
        ]
    return {**payload, "traces": rows, "count": len(rows)}


@router.get("/traces/{trace_id}")
def trace_detail(
    trace_id: TraceIdParam,
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    private = _private(request, ws, db)
    payload = observability.get_trace(trace_id, range, db, ws.context, force=force)
    if not _project(request, db, ws).keeps_trace(payload):
        raise NotFoundError("observability.trace_not_found", "trace not found")
    if private.mentions_hidden(payload) or _hidden(db, ws, viewer).mentions(payload):
        raise NotFoundError("observability.trace_not_found", "trace not found")
    return payload


@router.get("/sessions")
def sessions(
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    private = _private(request, ws, db)
    payload = observability.list_sessions(range, db, ws.context, force=force)
    rows = _project(request, db, ws).keep_rows(payload["sessions"])
    rows = [r for r in rows if private.visible(r.get("session_id"))]
    rows = _drop_hidden(rows, _hidden(db, ws, viewer))
    return {**payload, "sessions": rows, "count": len(rows)}


@router.get("/sessions/{session_id}")
def session_detail(
    session_id: SessionIdParam,
    request: Request,
    range: RangeParam = "24h",
    force: bool = False,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    private = _private(request, ws, db)
    private.require_visible(session_id)  # before any query, cached or not
    project = _project(request, db, ws)
    if not project.owns_session(session_id):  # another project's ledger session
        raise _session_not_found()
    hidden = _hidden(db, ws, viewer)
    if hidden.hides_session(session_id):  # a hidden agent's ledger session
        raise _session_not_found()
    payload = observability.get_session(session_id, range, db, ws.context, force=force)
    if not project.keeps_session(session_id, payload):  # unattributed: its spans decide
        raise _session_not_found()
    if private.mentions_hidden(payload) or hidden.mentions(payload):
        raise NotFoundError("observability.session_not_found", "session not found")
    return payload


@router.get("/sessions/{session_id}/transcript")
def session_transcript(
    session_id: SessionIdParam,
    request: Request,
    agent_id: AgentParam = None,
    since: datetime | None = None,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Conversation only (no span query) — the evaluation result drawer's read;
    `agent_id` attributes a session no ledger row claims, `since` (its first
    span) lets such a session fall back to that agent's content logs."""
    private = _private(request, ws, db)
    private.require_visible(session_id)
    # No span query here, so an unattributed session is ours only through an
    # `agent_id` of this project — never another project's memory turns.
    project = _project(request, db, ws)
    verdict = project.session_verdict(session_id)
    if verdict is False or (
        verdict is None
        and not (agent_id and project.allows_agent_id(agent_id))
        and not project.bypass
    ):
        raise _session_not_found()
    hidden = _hidden(db, ws, viewer)
    if hidden.hides_session(session_id) or hidden.hides(agent_id):
        raise NotFoundError("observability.session_not_found", "session not found")
    payload = observability.get_session_transcript(
        session_id, db, ws.context, agent_id, started_at=since
    )
    if private.mentions_hidden(payload) or hidden.mentions(payload):
        raise NotFoundError("observability.session_not_found", "session not found")
    return payload


class PreviewSession(BaseModel):
    session_id: str = Field(pattern=r"^[A-Za-z0-9_\-#:.@]{8,256}$")
    # the session list's `first` (first span): where a session no ledger row
    # claims starts reading the agent's content logs
    first: datetime | None = None


class SessionPreviewsBody(BaseModel):
    sessions: list[PreviewSession] = Field(
        min_length=1, max_length=observability.MAX_PREVIEW_SESSIONS
    )
    agent_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


@router.post("/session-previews")
def session_previews(
    body: SessionPreviewsBody,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """First input / last output of each session (the task wizard's trajectory
    picker, one page of rows per call; a read, POST only for the per-session
    start times). A session the caller may not see reads as `not_found` — the
    row stays, its content does not."""
    private = _private(request, ws, db)
    hidden = _hidden(db, ws, viewer)
    if hidden.hides(body.agent_id):
        raise NotFoundError("observability.session_not_found", "session not found")
    first: dict[str, datetime | None] = {}
    for item in body.sessions:
        first.setdefault(item.session_id, item.first)
    ids = list(first)
    readable = {
        sid: first[sid] for sid in ids
        if private.visible(sid) and not hidden.hides_session(sid)
    }
    transcripts = observability.session_transcripts(readable, ws.context, body.agent_id)
    gone = {"available": False, "reason": "not_found"}
    previews = []
    for sid in ids:
        transcript = transcripts.get(sid, gone)
        if private.mentions_hidden(transcript) or hidden.mentions(transcript):
            transcript = gone
        previews.append(observability.transcript_preview(sid, transcript))
    return {"previews": previews}


class SessionEvaluateBody(BaseModel):
    """SCORE NOW: 1..5 evaluator ids (built-in `Builtin.*`, third-party
    `ThirdParty.*` or a custom evaluator id) applied to one session's spans."""

    evaluator_ids: list[
        Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")]
    ] = Field(min_length=1, max_length=observability.MAX_ON_DEMAND_EVALUATORS)
    range: Literal["1h", "6h", "24h", "7d"] = "24h"


def _refuse_foreign_evaluators(db: Session, workspace_id: str, ids: list[str]) -> None:
    """A custom evaluator owned by another project answers exactly what a missing
    one does — AWS's `ResourceNotFoundException`, like `require_visible_evaluators`.
    Built-in and third-party ids belong to every project."""
    foreign = visibility.hidden_aws_ids(Viewer.ALL, db, workspace_id, creators.EVALUATOR, ids)
    for evaluator in ids:
        if evaluator in foreign:
            raise ClientError(
                {"Error": {"Code": "ResourceNotFoundException",
                           "Message": f"Evaluator {evaluator} not found"}},
                "GetEvaluator",
            )


@router.post("/sessions/{session_id}/evaluate")
def session_evaluate(
    session_id: SessionIdParam,
    body: SessionEvaluateBody,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Score the session on demand through the data-plane `Evaluate` API.

    Synchronous (one judge inference per evaluator), results are returned
    inline and never written to the ledger; 409
    `observability.session_spans_missing` when no spans have landed yet. Another
    project's session (or, for a non-administrator in a workspace of several
    projects, one no ledger row attributes) answers like a missing one; so does a
    custom evaluator of another project or hidden by workspace isolation."""
    _private(request, ws).require_visible(session_id)  # another principal's turn: 404
    db = SessionLocal()
    try:
        project = _project(request, db, ws)
        verdict = project.session_verdict(session_id)
        if verdict is False or (verdict is None and not project.bypass):
            raise _session_not_found()
        # another project's custom evaluator is a missing one (AWS's own answer)
        _refuse_foreign_evaluators(db, ws.id, body.evaluator_ids)
        if viewer.restricts:
            # a ledger-attributed session of a hidden agent answers like a missing one
            if HiddenAgents(db, viewer, ws.id).hides_session(session_id):
                raise _session_not_found()
            require_visible_evaluators(db, ws.id, viewer, body.evaluator_ids)
    finally:
        db.close()
    return observability.evaluate_session(
        session_id, body.range, body.evaluator_ids, ws.context
    )
