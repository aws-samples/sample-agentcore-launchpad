"""Skill Lab console routes (`/api/skill-lab`)."""

from __future__ import annotations

import logging
import os
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy.orm import Session
from starlette.background import BackgroundTask

from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError, NotFoundError
from app.routers import registry
from app.routers.auth import require_identity
from app.routers.workspaces import WorkspaceScope, require_workspace
from app.services import claude_features
from app.services.agentcore.registry import is_bare_record_id
from app.services.creators import Creator
from app.services.skill_edits import Editor, require_editor
from app.services.visibility import Viewer, require_viewer
from app.skill_lab import artifacts as artifacts_svc
from app.skill_lab import jobs as jobs_svc
from app.skill_lab import runner, vendored_cli, venv
from app.skill_lab import task_assets as asset_svc
from app.skill_lab import tasksets as svc

logger = logging.getLogger(__name__)

# Skill Lab is a Claude-only feature: every route answers 409 while
# claude_only_features_enabled is off (app/services/claude_features.py).
router = APIRouter(
    prefix="/api/skill-lab", tags=["skill-lab"],
    dependencies=[Depends(claude_features.require_skill_lab)],
)

WORKER_RESOURCE_KEYS = (
    "skill_lab_worker_runtime_arn",
    "skill_lab_worker_role_arn",
    "skill_lab_worker_image_digest",
)


class TasksetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=96)  # max matches the ledger column
    description: str = Field(default="", max_length=500)
    mode: str  # single | split (validated by the service)
    tasks_by_split: dict[str, Any]


class TasksetUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=96)
    description: str | None = Field(default=None, max_length=500)
    tasks_by_split: dict[str, Any]


@router.get("/status")
def skill_lab_status(
    request: Request, ws: WorkspaceScope = Depends(require_workspace)
) -> dict[str, Any]:
    """Provisioning state for the page banner: the worker keys are deliberately
    optional resources (a workspace bootstrapped before this feature has none)."""
    resources = ws.context.resources
    settings = get_settings()
    admin = require_identity(request).is_admin
    missing = [key for key in WORKER_RESOURCE_KEYS if not resources.get(key)]
    return {
        "provisioned": not missing,
        "missing": missing,
        "venv_ready": venv.usable(venv.interpreter()),
        "venv": _venv_status() if admin else None,
        # programs of this host that the checks of a task's files cannot run
        "unreachable_programs": vendored_cli.unreachable_programs() if admin else [],
        # What a job runs with when its params omit the models — the wizard
        # prefills these so it can't drift from an operator's config override.
        "default_target_model": settings.skill_lab_target_model_id,
        "default_judge_model": settings.skill_lab_judge_model_id,
        "default_codex_target_model": settings.skill_lab_codex_target_model_id,
        "default_effort": settings.skill_lab_target_effort,
        "efforts": list(runner.EFFORTS),
        "target_backends": list(runner.TARGET_BACKENDS),
        "judge_modes": list(runner.JUDGE_MODES),
        # The SHARED agentic-judge prerequisite only: the sandbox launcher binary
        # must exist here (parsers run under it). It is deliberately not the whole
        # answer — the judge also shells out to the CLI its route resolves to, so
        # a host with bwrap but no judge CLI still fails every artifact task. That
        # is what the two per-CLI probes below are for.
        "agentic_judge_ready": _sandbox_launcher_present(settings),
        # Per-CLI probes, so a client can answer readiness for the judge model the
        # operator actually selected (runner.judge_exec_route decides which one).
        "judge_codex_ready": _which("codex"),
        "judge_claude_ready": _which("claude"),
        # Readiness for the CONFIGURED DEFAULT judge model, for a caller that does
        # not want to reimplement the routing rule — e.g. a bare curl against a
        # host. The wizards use the two probes above because they know the
        # selected model.
        "judge_cli_ready": _which(
            runner.judge_cli_binary(settings.skill_lab_judge_model_id)
        ),
    }


def _venv_status() -> dict[str, Any] | None:
    """Whether the packages on this host are those of the lock file, for administrators."""
    try:
        found = venv.status()
    except (OSError, ValueError):
        logger.warning("cannot compare the Skill Lab environment", exc_info=True)
        return None
    return {"state": found.state, "differences": found.differences}


def _which(binary: str) -> bool:
    import shutil

    return shutil.which(binary) is not None


def _sandbox_launcher_present(settings: Any) -> bool:
    import shlex

    argv = shlex.split(settings.skill_lab_judge_sandbox or "")
    return bool(argv) and _which(argv[0])


@router.post("/task-assets", status_code=201)
async def upload_task_assets(
    files: list[UploadFile] = File(...),  # noqa: B008 - FastAPI multipart declaration
    ws: WorkspaceScope = Depends(require_workspace),
) -> dict[str, Any]:
    return {"assets": await asset_svc.stage_uploads(ws.id, files)}


def _gate_taskset(db: Session, ws: WorkspaceScope, taskset_id: str, viewer: Viewer) -> None:
    """Workspace isolation for a by-id task-set route: a hidden task set answers the
    service's own not-found before the service runs (no extra query otherwise)."""
    if viewer.filters:
        svc.get_row(db, ws.id, taskset_id, viewer=viewer)


def _gate_job(db: Session, ws: WorkspaceScope, job_id: str, viewer: Viewer) -> None:
    """Same for a job action whose service resolves the job itself (and keeps its
    own internal loads — e.g. an expansion's target task set — unfiltered)."""
    if viewer.filters:
        jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)


def _record_id(value: Any, name: str) -> str:
    if not is_bare_record_id(value):
        raise AppError(
            "skill_lab.bad_params", f"{name} must be a registry record id, not an ARN",
            status_code=422,
        )
    return value


def _skill_source(ws: WorkspaceScope, viewer: Viewer, source: dict[str, Any]) -> dict[str, Any]:
    """Where a job takes its Skill from, with nothing in it but checked values: only this
    goes on to the services.

    The Registry's own rules apply. A record this caller cannot see (hidden, or another
    project's) is a missing one, and an upload belongs to the workspace and project it was
    inspected in. A `kind` that is neither is refused by the service.
    """
    kind = source.get("kind")
    if kind == "registry":
        checked: dict[str, Any] = {"kind": kind}
        named = []
        if source.get("record_id") is not None:
            checked["record_id"] = _record_id(source["record_id"], "skill_source.record_id")
            named.append(checked["record_id"])
        if (record_ids := source.get("record_ids")) is not None:
            if not isinstance(record_ids, list):
                raise AppError(
                    "skill_lab.bad_params",
                    "skill_source.record_ids must be a list of registry record ids",
                    status_code=422,
                )
            checked["record_ids"] = [
                _record_id(rid, "every skill_source.record_ids entry") for rid in record_ids]
            named += checked["record_ids"]
        if not registry._hidden_record_ids(ws, viewer).isdisjoint(named):
            raise NotFoundError("aws.not_found", "registry record not found")
        return checked
    if kind == "upload":
        staging_id, index = source.get("staging_id"), source.get("index") or 0
        if type(index) is not int:
            raise AppError(
                "skill_lab.bad_params", "skill_source.index must be an integer", status_code=422)
        if not isinstance(staging_id, str) or registry._staged_for(staging_id, ws) is None:
            raise AppError(
                "registry.staging_expired",
                "staging session expired or unknown — re-inspect the source",
                status_code=410,
            )
        return {"kind": kind, "staging_id": staging_id, "index": index}
    return {}


@router.get("/tasksets")
def list_tasksets(
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> list[dict[str, Any]]:
    return svc.list_tasksets(db, ws.id, viewer=viewer)


@router.post("/tasksets", status_code=201)
def create_taskset(
    body: TasksetCreate,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return svc.create_taskset(
        db,
        ws.id,
        name=body.name,
        description=body.description,
        mode=body.mode,
        tasks_by_split=body.tasks_by_split,
        creator=Creator.of_request(request),
    )


@router.get("/tasksets/{taskset_id}")
def get_taskset(
    taskset_id: str,
    full: bool = False,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _gate_taskset(db, ws, taskset_id, viewer)
    return svc.read_taskset(db, ws.id, taskset_id, full=full)


@router.put("/tasksets/{taskset_id}")
def update_taskset(
    taskset_id: str,
    body: TasksetUpdate,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _gate_taskset(db, ws, taskset_id, viewer)
    return svc.update_taskset(
        db,
        ws.id,
        taskset_id,
        name=body.name,
        description=body.description,
        tasks_by_split=body.tasks_by_split,
    )


@router.delete("/tasksets/{taskset_id}")
def delete_taskset(
    taskset_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _gate_taskset(db, ws, taskset_id, viewer)
    svc.delete_taskset(db, ws.id, taskset_id)
    return {"ok": True}


# ── jobs ───────────────────────────────────────────────────────────────────


class JobCreate(BaseModel):
    type: str = "eval"  # eval | train | taskgen
    skill_source: dict[str, Any]
    # required for eval/train; optional for taskgen (expansion target only)
    taskset_id: str | None = None
    split: str | None = None
    # taskgen expansion only: which split the generated tasks will extend
    target_split: str | None = None
    # taskgen only: staged asset tokens the generation agent authors against
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    params: dict[str, Any] = Field(default_factory=dict)


@router.get("/jobs")
def list_jobs(
    type: str | None = None,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> list[dict[str, Any]]:
    return jobs_svc.list_jobs(db, ws.id, type_filter=type, viewer=viewer)


@router.post("/jobs", status_code=201)
def create_job(
    body: JobCreate,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    creator = Creator.of_request(request)
    if body.type in ("eval", "train") and not body.taskset_id:
        raise AppError("skill_lab.bad_params", "taskset_id is required", status_code=422)
    skill_source = _skill_source(ws, viewer, body.skill_source)
    if body.type == "eval":
        return jobs_svc.submit_eval_job(
            db,
            ws.id,
            ws.context,
            skill_source=skill_source,
            taskset_id=body.taskset_id,
            split=body.split,
            params=body.params,
            creator=creator,
            viewer=viewer,  # a task set the caller cannot see is a missing one
        )
    if body.type == "train":
        if body.split:
            raise AppError(
                "skill_lab.bad_params",
                "training uses the whole task set — omit `split`",
                status_code=422,
            )
        return jobs_svc.submit_train_job(
            db,
            ws.id,
            ws.context,
            skill_source=skill_source,
            taskset_id=body.taskset_id,
            params=body.params,
            creator=creator,
            viewer=viewer,
        )
    if body.type == "taskgen":
        if body.split:
            raise AppError(
                "skill_lab.bad_params",
                "taskgen expansion uses `target_split`, not `split`",
                status_code=422,
            )
        return jobs_svc.submit_taskgen_job(
            db,
            ws.id,
            ws.context,
            skill_source=skill_source,
            taskset_id=body.taskset_id,
            target_split=body.target_split,
            params=body.params,
            attachments=body.attachments,
            creator=creator,
            viewer=viewer,
        )
    raise AppError("skill_lab.bad_params", "type must be 'eval' or 'train'", status_code=422)


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    return jobs_svc.job_out(jobs_svc.get_job(db, ws.id, job_id, viewer=viewer))


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _gate_job(db, ws, job_id, viewer)
    return jobs_svc.cancel_job(db, ws.id, job_id)


@router.delete("/jobs/{job_id}")
def delete_job(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _gate_job(db, ws, job_id, viewer)
    jobs_svc.delete_job(db, ws.id, job_id)
    return {"ok": True}


@router.get("/jobs/{job_id}/log")
def job_log(
    job_id: str,
    offset: int = 0,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)  # workspace ownership gate
    return artifacts_svc.read_log(job_id, offset)


@router.get("/jobs/{job_id}/results")
def job_results(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    row = jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)
    results = (
        artifacts_svc.taskgen_results(job_id)
        if row.type == "taskgen"
        else artifacts_svc.eval_results(job_id)
    )
    if results is None:
        raise AppError(
            "skill_lab.results_pending",
            f"results not available yet (job status: {row.status})",
            status_code=404,
        )
    return {"type": row.type, **results} if row.type == "taskgen" else results


def _not_blank(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    return value


# One reviewed row: WHICH generated row (by its index in generated_tasks.json) plus
# the author fields the reviewer may change. `extra="forbid"` is the security
# boundary — a client can never smuggle `files`, `attachments` or any other key;
# the server rebuilds those from the job's own artifacts. `index` is strict so a
# bool / "1" / 1.0 cannot select a row by coercion.
_TaskgenId = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=jobs_svc.TASKGEN_EDIT_ID_MAX_CHARS
    ),
]
_TaskgenText = Annotated[
    str,
    StringConstraints(min_length=1, max_length=jobs_svc.TASKGEN_EDIT_TEXT_MAX_CHARS),
    AfterValidator(_not_blank),
]
_TaskgenType = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=jobs_svc.TASKGEN_EDIT_TYPE_MAX_CHARS)
]


class TaskgenRowEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(strict=True, ge=0, le=svc.MAX_TASKS_PER_SPLIT - 1)
    id: _TaskgenId | None = None
    question: _TaskgenText | None = None
    rubric: _TaskgenText | None = None
    # "" clears the field (loader default applies); None keeps the generated value.
    task_type: _TaskgenType | None = None


_TaskgenSelection = Annotated[
    list[TaskgenRowEdit] | None, Field(max_length=svc.MAX_TASKS_PER_SPLIT)
]


class ImportTasksetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    # Omitted/null → every generated row verbatim (legacy full import).
    tasks: _TaskgenSelection = None


class ApplyExpansionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: _TaskgenSelection = None


def _edits(selection: list[TaskgenRowEdit] | None) -> list[dict[str, Any]] | None:
    return None if selection is None else [row.model_dump() for row in selection]


@router.post("/jobs/{job_id}/import-taskset", status_code=201)
def import_taskgen_taskset(
    job_id: str,
    body: ImportTasksetRequest,
    request: Request,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Save a succeeded taskgen job's reviewed tasks as a new task set (created by
    whoever imports it)."""
    _gate_job(db, ws, job_id, viewer)
    return jobs_svc.import_taskgen_taskset(
        db, ws.id, job_id, name=body.name, edits=_edits(body.tasks),
        creator=Creator.of_request(request),
    )


@router.post("/jobs/{job_id}/apply-expansion")
def apply_taskgen_expansion(
    job_id: str,
    body: ApplyExpansionRequest | None = None,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    """Append a succeeded expansion job's tasks to its target task set/split.
    The body is optional: no body (or no `tasks`) appends every generated row."""
    _gate_job(db, ws, job_id, viewer)
    return jobs_svc.apply_taskgen_expansion(
        db, ws.id, job_id, edits=_edits(body.tasks) if body is not None else None
    )


class PublishRequest(BaseModel):
    reapprove: bool = False


@router.post("/jobs/{job_id}/resume")
def resume_job(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    _gate_job(db, ws, job_id, viewer)
    return jobs_svc.resume_job(db, ws.id, ws.context, job_id)


@router.post("/jobs/{job_id}/publish")
def publish_job(
    job_id: str,
    body: PublishRequest,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
    editor: Editor = Depends(require_editor),
) -> dict[str, Any]:
    # The job's own Skill: its record may have moved out of sight since it was submitted.
    row = jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)
    if (record_id := (row.skill_source or {}).get("record_id")) is not None:
        _skill_source(ws, viewer, {"kind": "registry", "record_id": record_id})
    return jobs_svc.publish_job(
        db, ws.id, ws.context, job_id, reapprove=body.reapprove, editor=editor)


@router.get("/jobs/{job_id}/train-summary")
def job_train_summary(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    row = jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)
    summary = artifacts_svc.train_summary(job_id)
    if summary is None:
        raise AppError(
            "skill_lab.results_pending",
            f"no training steps recorded yet (job status: {row.status})",
            status_code=404,
        )
    return summary


@router.get("/jobs/{job_id}/diff")
def job_skill_diff(
    job_id: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    row = jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)
    diff = artifacts_svc.skill_diff(job_id)
    if diff is None:
        raise AppError(
            "skill_lab.results_pending",
            f"skill versions not written yet (job status: {row.status})",
            status_code=404,
        )
    return diff


@router.get("/jobs/{job_id}/artifacts")
def job_artifacts(
    job_id: str,
    path: str = "",
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> dict[str, Any]:
    jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)
    return artifacts_svc.list_artifacts(job_id, path)


@router.get("/jobs/{job_id}/artifacts/raw")
def job_artifact_raw(
    job_id: str,
    path: str,
    ws: WorkspaceScope = Depends(require_workspace),
    db: Session = Depends(get_db),
    viewer: Viewer = Depends(require_viewer),
) -> FileResponse:
    jobs_svc.get_job(db, ws.id, job_id, viewer=viewer)
    handle, name = artifacts_svc.artifact_file(job_id, path)
    # /dev/fd: the file that was checked, whatever is at its path by now.
    return FileResponse(
        f"/dev/fd/{handle.fileno()}",
        filename=name,
        stat_result=os.fstat(handle.fileno()),
        background=BackgroundTask(handle.close),
    )
