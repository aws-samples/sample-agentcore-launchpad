"""Console API for per-agent online evaluation configs (`/api/eval/online`)."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project
from app.evaluation import agentcore_eval as ac
from app.evaluation import online
from app.evaluation.failures import failures_for
from app.evaluation.online_evaluators import ONLINE_EVAL_MAX, refuse_hidden_evaluators
from app.evaluation.service import reject_preview_submission, several_projects
from app.models.ledger import Agent
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import agent_access
from app.services.creators import Creator
from app.services.spec_view import Reader, require_reader
from app.services.visibility import Viewer, require_viewer

router = APIRouter(prefix="/api/eval/online", tags=["evaluation-online"])

Operator = Literal[
    "Equals", "NotEquals", "GreaterThan", "LessThan",
    "GreaterThanOrEqual", "LessThanOrEqual", "Contains", "NotContains",
]


class FilterValue(BaseModel):
    stringValue: str | None = Field(default=None, min_length=1, max_length=1024)
    doubleValue: float | None = None
    booleanValue: bool | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> FilterValue:
        given = [v for v in (self.stringValue, self.doubleValue, self.booleanValue)
                 if v is not None]
        if len(given) != 1:
            raise ValueError("exactly one of stringValue / doubleValue / booleanValue")
        return self


class FilterSpec(BaseModel):
    key: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,256}$")
    operator: Operator
    value: FilterValue

    def payload(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "operator": self.operator,
            "value": self.value.model_dump(exclude_none=True),
        }


class OnlineConfigCreate(BaseModel):
    agent_id: str
    mode: Literal["scores", "insights"] = "scores"
    # Keep the legacy fields parseable so stale clients receive a migration error.
    evaluators: list[str] | None = Field(default=None, max_length=ONLINE_EVAL_MAX)
    insights: list[str] | None = Field(default=None, max_length=3)
    clustering_frequencies: list[str] = Field(default_factory=list, max_length=3)
    # None → 10 (console default)
    sampling_percentage: float | None = Field(default=None, ge=0.01, le=100.0)
    session_timeout_minutes: int = Field(default=15, ge=1, le=1440)
    filters: list[FilterSpec] = Field(default_factory=list, max_length=online.MAX_FILTERS)
    description: str | None = Field(default=None, max_length=200)
    enable_on_create: bool = True
    # eval-cost §1.1: the caller saw the daily estimate above the confirm threshold
    confirm_cost: bool = False

    @model_validator(mode="after")
    def _require_evaluators(self) -> OnlineConfigCreate:
        # Let the authenticated route answer retired payloads with a stable 410.
        if self.mode == "scores" and not (self.evaluators or self.insights
                                          or self.clustering_frequencies):
            raise ValueError("scores mode needs 1..10 evaluators")
        return self


class OnlineConfigPatch(BaseModel):
    description: str | None = Field(default=None, max_length=200)
    evaluators: list[str] | None = Field(default=None, min_length=1, max_length=ONLINE_EVAL_MAX)
    insights: list[str] | None = Field(default=None, min_length=1, max_length=3)
    clustering_frequencies: list[str] | None = Field(default=None, max_length=3)
    sampling_percentage: float | None = Field(default=None, ge=0.01, le=100.0)
    session_timeout_minutes: int | None = Field(default=None, ge=1, le=1440)
    filters: list[FilterSpec] | None = Field(default=None, max_length=online.MAX_FILTERS)


class ReportStart(BaseModel):
    range: Literal["1h", "6h", "24h", "7d"] = "24h"


def _agent_in(
    db: Session, ws: WorkspaceScope, agent_id: str, viewer: Viewer = Viewer.ALL
) -> Agent:
    """An active agent of this workspace the caller may see. A missing, foreign
    (another workspace's or project's) or isolation-hidden id answers 404
    ``agent.not_found`` alike; 400 ``agent.not_active`` is only for a visible
    agent that is not active."""
    agent = agent_access.agent_in(db, ws.id, agent_id, viewer=viewer)
    if agent is None:
        raise NotFoundError("agent.not_found", "agent not found")
    if agent.status != "active":
        raise AppError("agent.not_active", "agent must be active", status_code=400)
    return agent


@router.get("")
def list_configs(
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    configs = online.list_configs(db, ws, viewer=viewer)
    return {"configs": configs, "total": len(configs)}


@router.post("", status_code=201)
def create_config(
    req: OnlineConfigCreate,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    agent = _agent_in(db, ws, req.agent_id, viewer)
    reject_preview_submission(
        req.mode == "insights" or bool(req.insights or req.clustering_frequencies)
        or any(ac.is_preview_evaluator(e) for e in req.evaluators or [])
    )
    refuse_hidden_evaluators(db, ws.id, viewer, req.evaluators, code_prefix="online_eval")
    sampling = 10.0 if req.sampling_percentage is None else req.sampling_percentage
    _assert_daily_cost(db, ws, agent, req, sampling, request)
    return online.create_config(
        db, ws, agent,
        mode=req.mode,
        evaluators=req.evaluators,
        insights=req.insights,
        clustering_frequencies=req.clustering_frequencies,
        sampling_percentage=sampling,
        session_timeout_minutes=req.session_timeout_minutes,
        filters=[f.payload() for f in req.filters],
        description=req.description,
        enable_on_create=req.enable_on_create,
        creator=Creator.of_request(request),
    )


def _assert_daily_cost(
    db: Session, ws: WorkspaceScope, agent: Agent, req: OnlineConfigCreate,
    sampling: float, request: Request,
) -> None:
    """eval-cost §1.1: an online config is priced per day — the sampled share of the
    agent's daily sessions, judged — and held to the workspace's confirm threshold
    and limit like a run (409 `run.cost_confirm_required` / `run.cost_over_limit`)."""
    from app.dlc import cost as cost_svc
    from app.routers.auth import require_identity

    sessions = cost_svc.online_sessions_per_day(
        db, agent, ws.context, sampling_percentage=sampling)
    estimate = cost_svc.estimate(
        db, agent=agent, workspace=ws.row, workspace_ctx=ws.context, items=[],
        evaluators=list(req.evaluators or []), scope="online", sessions=sessions,
        period="day",
    )
    cost_svc.assert_allowed(estimate, confirmed=req.confirm_cost,
                            is_admin=require_identity(request).role == "admin")


@router.get("/{config_id}")
def get_config(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.get_config(db, ws, config_id, viewer=viewer)


@router.patch("/{config_id}")
def patch_config(
    config_id: str,
    req: OnlineConfigPatch,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    patch = req.model_dump(exclude_none=True)
    if "filters" in patch:
        patch["filters"] = [f.payload() for f in req.filters or []]
    return online.patch_config(db, ws, config_id, patch, viewer=viewer)


@router.get("/{config_id}/reports")
def list_reports(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    return online.reports(db, ws, config_id, viewer=viewer, failures=failures_for(db, reader))


@router.post("/{config_id}/reports", status_code=202)
def run_report(
    config_id: str,
    req: ReportStart,
    request: Request,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.start_report(
        db, ws, config_id, req.range, creator=Creator.of_request(request), viewer=viewer
    )


@router.get("/{config_id}/reports/{batch_id}")
def report_detail(
    config_id: str,
    batch_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
    reader: Reader = Depends(require_reader),
) -> dict[str, Any]:
    return online.report_detail(db, ws, config_id, batch_id, viewer=viewer,
                                failures=failures_for(db, reader))


@router.post("/{config_id}/pause")
def pause_config(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.set_execution_status(db, ws, config_id, enabled=False, viewer=viewer)


@router.post("/{config_id}/resume")
def resume_config(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.set_execution_status(db, ws, config_id, enabled=True, viewer=viewer)


@router.delete("/{config_id}")
def delete_config(
    config_id: str,
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return online.delete_config(db, ws, config_id, viewer=viewer)


@router.get("/{config_id}/results")
def config_results(
    config_id: str,
    range: str = Query(default="24h"),  # noqa: A002 — mirrors the observability API
    db: Session = Depends(get_db),
    ws: WorkspaceScope = Depends(require_workspace),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    # An insights-mode config never writes score records, so this is simply empty
    # for it; the console reads `mode` from the detail and shows REPORTS instead.
    if viewer.restricts or (
        current_project() is not None and several_projects(db, ws.id)
    ):
        # workspace isolation / a withheld preset's / another project's config: its
        # results are as absent as the config
        online.get_config(db, ws, config_id, viewer=viewer)
    return online.results(ws, config_id, range)
