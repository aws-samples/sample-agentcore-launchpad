"""Pre-restart in-flight inventory: what a backend restart will do to background work.

Every prod update restarts the backend, and ten startup hooks in `create_app`
(plus two read-time reapers) give in-flight rows four different fates. This module
reads the ledger once and names each in-flight row with the fate the restart gives
it, so an operator can decide *before* `systemctl restart` whether to wait.

Ledger-only on purpose: it answers "what will THIS process's restart do", not "what
is the AWS resource state" — no AWS client, no write. It selects only the columns it
needs and skips a table or column the database does not have yet, so it also works
when the checkout is ahead of the ledger (after `git merge`, before the restart
runs `_migrate`).

`STARTUP_HOOKS` and `resumable_job_types()` are drift-guarded against the source
of `create_app` and `resume_pending_jobs` (tests/test_inflight.py): a new startup
hook or job starter fails the suite until this inventory knows about it.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.coding.models import CodingRepo
from app.evaluation.agentcore_eval import REC_TERMINAL
from app.evaluation.models import EvalPipeline, EvalRecommendation, EvalRun
from app.evaluation.recommendations import PROVIDER_JOB_PREFIX
from app.evaluation.service import INTERRUPTED_STATUSES
from app.models.assistant import AssistantConversation, EvaluationAssetOperation
from app.models.greenlight import GreenlightConversation
from app.models.lambda_tools import McpServerState
from app.models.ledger import Agent, Job, PolicyChange
from app.models.skill_path import SkillEdit
from app.models.system_update import PREPARING as SYSTEM_UPDATE_PREPARING
from app.models.system_update import SystemUpdate
from app.optimization.models import Experiment, RuntimeCanary
from app.skill_lab.models import SkillLabJob

# --- the closed set of restart outcomes ------------------------------------------
RESUMES = "resumes"  # a startup hook re-runs it from its last checkpoint
RECONCILES = "reconciles"  # a startup hook settles it from AWS (re-poll, no replay)
FAILS_INTERRUPTED = "fails_interrupted"  # a startup hook fails it as interrupted
FAILS_ON_READ = "fails_on_read"  # the next read of the row fails it (journal is silent)
CLEARED_RETRY = "cleared_retry"  # an action flag is cleared; the user must retry
RESTART_SAFE = "restart_safe"  # the work lives on AWS; the next read refreshes it
UNHANDLED = "unhandled"  # nothing picks it up: a restart strands the row

OUTCOMES = (RESUMES, RECONCILES, FAILS_INTERRUPTED, FAILS_ON_READ, CLEARED_RETRY,
            RESTART_SAFE, UNHANDLED)
# outcomes after which nothing is lost — the restart may proceed
BENIGN_OUTCOMES = frozenset({RESUMES, RECONCILES, RESTART_SAFE})

EXIT_NOTHING = 0  # nothing in flight (or only restart_safe work)
EXIT_RESUMES = 2  # only resumes/reconciles: restart is fine, expect resume lines
EXIT_DISRUPTS = 3  # something would be failed, cleared or stranded

# --- inventory kinds --------------------------------------------------------------
JOB = "job"
EVAL_ASSET_OPERATION = "evaluation_asset_operation"
EVAL_RUN = "eval_run"
EXPERIMENT_ACTION = "experiment_action"
CANARY_ACTION = "canary_action"
SKILL_LAB_JOB = "skill_lab_job"
POLICY_CHANGE = "policy_change"
EVAL_PIPELINE = "eval_pipeline"
EVAL_RECOMMENDATION = "eval_recommendation"
ASSISTANT_TURN = "assistant_turn"
ASSISTANT_PREPARATION = "assistant_preparation"
# online update (OU-1): the prepare job lives on its `system_updates` row, not in `jobs`
SYSTEM_UPDATE_PREPARE = "system_update_prepare"
# a deleted agent whose AWS teardown was deferred (`agents.teardown_pending_at`)
AGENT_TEARDOWN = "agent_teardown"
CODING_TURN = "coding_turn"
# a deleted steward conversation whose Memory events are still being removed
GREENLIGHT_DELETION = "greenlight_deletion"
# the rollback or Cedar scaffold of an MCP server (`mcp_servers.operation`)
MCP_OPERATION = "mcp_operation"
# the files of a Skill being written (`skill_edits`): an agent cannot be saved with it
SKILL_EDIT = "skill_edit"
# `live` of an agent being moved by a sign-off or a rollback. Only the process that does it
# knows (`dlc.releases.running_moves`), so the script does not list it, the console does
RELEASE_MOVE = "release_move"

# Every call in the `if resume_jobs:` block of `create_app`, by the name main.py
# calls it, with the inventory kinds it settles. Hooks that touch no ledger row map
# to a reason instead. Drift-guarded: tests/test_inflight.py parses main.py.
STARTUP_HOOKS: dict[str, tuple[str, ...] | str] = {
    "clear_stale_turn_claims": (ASSISTANT_TURN, ASSISTANT_PREPARATION),
    "skill_edits.forget_unfinished": (SKILL_EDIT,),
    "resume_pending_jobs": (JOB,),
    "migrate_preset_timeouts": (
        "queues a preset repair job (a Job row, resumed like any other) for a preset still "
        "on the legacy turn budget; idempotent, no row of its own"
    ),
    "resume_evaluation_assets": (EVAL_ASSET_OPERATION,),
    "resume_interrupted_runs": (EVAL_RUN,),
    "clear_stale_running_actions": (EXPERIMENT_ACTION,),
    "sweep_skill_lab_jobs": (SKILL_LAB_JOB,),
    "sweep_coding_runtime_jobs": (JOB,),
    "clear_stale_canary_actions": (CANARY_ACTION,),
    "clear_interrupted_operations": (MCP_OPERATION,),
    "reconcile_policy_changes": (POLICY_CHANGE,),
    "start_auto_refresh": "starts the model-price refresh thread; restart-safe, no ledger row",
    "start_dlc_scheduler": (
        "starts the Agent-DLC tick thread (due watch runs, alert rules, expiry sweeps); "
        "restart-safe — a task claimed by the stopped process is reclaimable after "
        "ten minutes, and the eval runs it started are EVAL_RUN rows"
    ),
    # online update (OU-1): resumes a `preparing` system_updates row's build from its
    # checkpoints and reads the updater's apply.result
    "resume_system_updates": (SYSTEM_UPDATE_PREPARE,),
    "coding_watcher.start": (CODING_TURN,),
    "resume_greenlight_deletions": (GREENLIGHT_DELETION,),
}

# Subsystems that fail an interrupted row only when it is next read — a startup
# journal never mentions them, which is why the inventory must.
READ_TIME_REAPERS = {
    EVAL_PIPELINE: "evaluation.pipeline_routers._reap",
    EVAL_RECOMMENDATION: "evaluation.recommendations.refresh",
}

_JOB_ACTIVE = ("queued", "running")
_ASSET_OP_ACTIVE = ("queued", "running")  # resume_operations
_SKILL_LAB_ACTIVE = ("queued", "running")  # sweep_interrupted_jobs
_POLICY_ACTIVE = ("pending", "running")  # reconcile_policy_changes


def failed_at_startup_job_types() -> dict[str, str]:
    """`Job.type` values a startup hook fails as interrupted (not resumed), with
    the hook that does it."""
    from app.coding import install as coding_install

    return {t: "sweep_coding_runtime_jobs" for t in coding_install.JOB_TYPES}


def resumable_job_types() -> frozenset[str]:
    """The `Job.type` keys of `resume_pending_jobs`'s `starters` dict."""
    # Lazy, as in resume_pending_jobs: the uninstall worker's import chain reaches
    # the deployer pipeline.
    from app.assistant import purge as assistant_purge
    from app.services import (
        cost_tags,
        project_isolation,
        project_migration,
        project_purge,
        promotion_exec,
        registry_sync,
        storage_provision,
        workspace_bootstrap,
    )
    from app.system_agents import uninstall as system_uninstall

    return frozenset({
        "deploy_agent",
        workspace_bootstrap.JOB_TYPE,
        project_isolation.JOB_TYPE,
        project_migration.JOB_TYPE,
        project_purge.JOB_TYPE,
        "agent_eni_release",  # pipeline.ENI_JOB_TYPE (a VPC agent's ENI wait, §12.9)
        system_uninstall.JOB_TYPE,
        promotion_exec.JOB_TYPE,
        assistant_purge.JOB_TYPE,
        cost_tags.JOB_TYPE,
        registry_sync.JOB_TYPE,
        storage_provision.JOB_TYPE,
    })


def retry_job_types() -> dict[str, str]:
    """Job types an administrator's retry takes over (from the job's checkpoints)
    instead of `resume_pending_jobs` — a restart leaves them for that retry."""
    return {}


@dataclass(frozen=True)
class InflightItem:
    kind: str
    id: str
    workspace_id: str | None
    status: str  # the row's status, or the action/turn that holds the flag
    label: str  # what the row is, for a human
    since: datetime | None  # started/updated/heartbeat — the freshest progress stamp
    age_seconds: float | None
    restart_outcome: str
    handled_by: str | None  # the hook (or read-time reaper) that settles it

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["since"] = self.since.isoformat() if self.since else None
        return out


def exit_code(items: Iterable[InflightItem]) -> int:
    outcomes = {i.restart_outcome for i in items}
    if not outcomes - {RESTART_SAFE}:
        return EXIT_NOTHING
    if outcomes <= BENIGN_OUTCOMES:
        return EXIT_RESUMES
    return EXIT_DISRUPTS


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    # SQLite hands timezone-aware columns back naive; they were written as UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _first(*stamps: datetime | None) -> datetime | None:
    return next((_utc(s) for s in stamps if s is not None), None)


class _Reader:
    """Selects only the columns a kind needs, from tables the ledger actually has."""

    def __init__(self, db: Session) -> None:
        self.db = db
        inspector = inspect(db.get_bind())
        self._columns = {
            name: {c["name"] for c in inspector.get_columns(name)}
            for name in inspector.get_table_names()
        }
        self.skipped: list[str] = []

    def rows(self, model: Any, columns: list[str], *where: Callable[[Any], Any]) -> list[Any]:
        table = model.__tablename__
        live = self._columns.get(table)
        if live is None:
            self.skipped.append(f"{table}: table not in this ledger yet")
            return []
        missing = [c for c in columns if c not in live]
        if missing:
            self.skipped.append(f"{table}: column(s) not in this ledger yet: "
                                f"{', '.join(missing)}")
            return []
        stmt = select(*(getattr(model, c) for c in columns))
        for clause in where:
            stmt = stmt.where(clause(model))
        return list(self.db.execute(stmt).all())


def collect_inflight(
    db: Session, *, now: datetime | None = None, skipped: list[str] | None = None
) -> list[InflightItem]:
    """Every in-flight ledger row and the fate a backend restart gives it.

    Read-only: a SELECT per kind, nothing else. ``skipped`` (when given) collects
    the tables/columns this ledger does not have yet.
    """
    now = _utc(now) or datetime.now(UTC)
    reader = _Reader(db)
    items: list[InflightItem] = []

    def add(kind: str, row_id: str, ws: str | None, status: str, label: str,
            since: datetime | None, outcome: str, handled_by: str | None) -> None:
        since = _utc(since)
        age = (now - since).total_seconds() if since else None
        items.append(InflightItem(kind, row_id, ws, status, label, since, age, outcome,
                                  handled_by))

    resumable = resumable_job_types()
    retried = retry_job_types()
    failed_at_startup = failed_at_startup_job_types()
    for r in reader.rows(Job, ["id", "workspace_id", "type", "status", "updated_at"],
                         lambda m: m.status.in_(_JOB_ACTIVE)):
        if r.type in resumable:
            add(JOB, r.id, r.workspace_id, r.status, r.type, r.updated_at, RESUMES,
                "resume_pending_jobs")
        elif r.type in retried:
            add(JOB, r.id, r.workspace_id, r.status,
                f"{r.type} — stops; retrying it continues from its checkpoints",
                r.updated_at, CLEARED_RETRY, retried[r.type])
        elif r.type in failed_at_startup:
            add(JOB, r.id, r.workspace_id, r.status,
                f"{r.type} — its thread dies; failed, the admin runs it again",
                r.updated_at, FAILS_INTERRUPTED, failed_at_startup[r.type])
        else:
            add(JOB, r.id, r.workspace_id, r.status,
                f"{r.type} — no resume starter: the row stays {r.status} forever",
                r.updated_at, UNHANDLED, None)

    for r in reader.rows(EvaluationAssetOperation,
                         ["id", "workspace_id", "status", "heartbeat_at", "updated_at"],
                         lambda m: m.status.in_(_ASSET_OP_ACTIVE)):
        add(EVAL_ASSET_OPERATION, r.id, r.workspace_id, r.status,
            "evaluation-asset materialization", _first(r.heartbeat_at, r.updated_at),
            RESUMES, "resume_evaluation_assets")

    for r in reader.rows(EvalRun, ["id", "workspace_id", "status", "mode", "name",
                                   "agent_name", "batch_eval_id", "updated_at"],
                         lambda m: m.status.in_(INTERRUPTED_STATUSES)):
        what = f"{r.mode} run {r.name or r.agent_name}"
        # the exact split resume_interrupted_runs makes
        if r.status == "evaluating" and r.batch_eval_id:
            add(EVAL_RUN, r.id, r.workspace_id, r.status,
                f"{what} — batch {r.batch_eval_id} is re-polled", r.updated_at, RECONCILES,
                "resume_interrupted_runs")
        else:
            add(EVAL_RUN, r.id, r.workspace_id, r.status,
                f"{what} — no batch started yet: failed, submit it again", r.updated_at,
                FAILS_INTERRUPTED, "resume_interrupted_runs")

    for model, kind, hook in ((Experiment, EXPERIMENT_ACTION, "clear_stale_running_actions"),
                              (RuntimeCanary, CANARY_ACTION, "clear_stale_canary_actions")):
        for r in reader.rows(model, ["id", "workspace_id", "name", "running_action",
                                     "updated_at"],
                             lambda m: m.running_action.isnot(None)):
            add(kind, r.id, r.workspace_id, r.running_action,
                f"{r.name} — action cleared, the user must retry it", r.updated_at,
                CLEARED_RETRY, hook)

    for r in reader.rows(SkillLabJob, ["id", "workspace_id", "type", "status", "taskset_name",
                                       "started_at", "created_at"],
                         lambda m: m.status.in_(_SKILL_LAB_ACTIVE)):
        then = ("resumable on request from the last completed step" if r.type == "train"
                else "submit it again")
        add(SKILL_LAB_JOB, r.id, r.workspace_id, r.status,
            f"{r.type} {r.taskset_name} — subprocess dies; {then}",
            _first(r.started_at, r.created_at), FAILS_INTERRUPTED, "sweep_skill_lab_jobs")

    for r in reader.rows(PolicyChange, ["id", "workspace_id", "status", "gateway_name",
                                        "policy_name", "started_at", "created_at"],
                         lambda m: m.status.in_(_POLICY_ACTIVE)):
        target = f"{r.gateway_name}/{r.policy_name}" if r.policy_name else r.gateway_name
        add(POLICY_CHANGE, r.id, r.workspace_id, r.status,
            f"policy change on {target} — settled from AWS, never replayed",
            _first(r.started_at, r.created_at), RECONCILES, "reconcile_policy_changes")

    for r in reader.rows(EvalPipeline, ["id", "workspace_id", "status", "name", "updated_at"],
                         lambda m: m.status == "running"):
        add(EVAL_PIPELINE, r.id, r.workspace_id, r.status,
            f"data pipeline {r.name} — failed when next read", r.updated_at, FAILS_ON_READ,
            READ_TIME_REAPERS[EVAL_PIPELINE])

    for r in reader.rows(EvalRecommendation, ["id", "workspace_id", "status", "kind",
                                              "recommendation_id", "updated_at"],
                         lambda m: m.status.notin_(REC_TERMINAL)):
        if r.recommendation_id.startswith(PROVIDER_JOB_PREFIX):
            add(EVAL_RECOMMENDATION, r.id, r.workspace_id, r.status,
                f"{r.kind} provider job — its thread dies; failed when next read",
                r.updated_at, FAILS_ON_READ, READ_TIME_REAPERS[EVAL_RECOMMENDATION])
        else:
            add(EVAL_RECOMMENDATION, r.id, r.workspace_id, r.status,
                f"{r.kind} AgentCore job — refreshed from GetRecommendation on read",
                r.updated_at, RESTART_SAFE, READ_TIME_REAPERS[EVAL_RECOMMENDATION])

    for r in reader.rows(AssistantConversation,
                         ["id", "workspace_id", "title", "active_turn", "active_turn_started_at"],
                         lambda m: m.active_turn.isnot(None)):
        add(ASSISTANT_TURN, r.id, r.workspace_id, f"turn {r.active_turn}",
            f"architect conversation {r.title} — the open stream dies, the claim is freed",
            r.active_turn_started_at, FAILS_INTERRUPTED, "clear_stale_turn_claims")

    for r in reader.rows(AssistantConversation,
                         ["id", "workspace_id", "title", "preparation_token", "updated_at"],
                         lambda m: m.preparation_token.isnot(None)):
        add(ASSISTANT_PREPARATION, r.id, r.workspace_id, "preparing",
            f"architect conversation {r.title} — preparation claim cleared, retry it",
            r.updated_at, CLEARED_RETRY, "clear_stale_turn_claims")

    for r in reader.rows(SkillEdit, ["id", "workspace_id", "prefix", "created_at"]):
        add(SKILL_EDIT, r.id, r.workspace_id, "writing",
            f"files of {r.prefix} — some may be missing after a restart, save the Skill again",
            r.created_at, FAILS_INTERRUPTED, "skill_edits.forget_unfinished")

    for r in reader.rows(SystemUpdate, ["id", "kind", "target_sha", "status", "updated_at"],
                         lambda m: m.status == SYSTEM_UPDATE_PREPARING):
        add(SYSTEM_UPDATE_PREPARE, r.id, None, r.status,
            f"console {r.kind} to {r.target_sha[:12]} — the build resumes from its last step",
            r.updated_at, RESUMES, "resume_system_updates")

    for r in reader.rows(Agent, ["id", "workspace_id", "name", "teardown_pending_at"],
                         lambda m: m.status == "deleted",
                         lambda m: m.teardown_pending_at.isnot(None)):
        add(AGENT_TEARDOWN, r.id, r.workspace_id, "teardown_pending",
            f"deleted agent {r.name} — AWS still holds its resource; the Agent-DLC "
            "tick's teardown sweep keeps retrying the delete", r.teardown_pending_at,
            RESTART_SAFE, "dlc.scheduler.sweep_deleted_resources")
    for r in reader.rows(CodingRepo, ["id", "workspace_id", "name", "active_turn_id",
                                      "updated_at"],
                         lambda m: m.status == "running"):
        add(CODING_TURN, r.id, r.workspace_id, f"turn {r.active_turn_id or '(starting)'}",
            f"coding repo {r.name} — the turn runs on in its microVM; the watcher "
            "settles it after the restart", r.updated_at, RESTART_SAFE,
            "coding_watcher.start")

    for r in reader.rows(GreenlightConversation, ["id", "workspace_id", "deleting_at"],
                         lambda m: m.deleting_at.isnot(None)):
        add(GREENLIGHT_DELETION, r.id, r.workspace_id, "deleting",
            "deleted steward conversation — the rest of its Memory events are removed",
            r.deleting_at, RESUMES, "resume_greenlight_deletions")

    for r in reader.rows(McpServerState, ["agent_id", "workspace_id", "operation"]):
        operation = r.operation or {}
        if operation.get("status") == "running":
            add(MCP_OPERATION, r.agent_id, r.workspace_id, "running",
                f"MCP server {operation.get('kind')} — its thread dies; failed, start it again",
                _stamp(operation.get("started_at")), FAILS_INTERRUPTED,
                "clear_interrupted_operations")

    if skipped is not None:
        skipped.extend(reader.skipped)
    return items


def release_moves(*, now: datetime | None = None) -> list[InflightItem]:
    """The moves of `live` this process waits for."""
    from app.dlc.releases import running_moves

    now = _utc(now) or datetime.now(UTC)
    return [InflightItem(
        RELEASE_MOVE, move["agent_id"], None, "running",
        f"{move['action']} to version {move['version']} — AWS goes on; repeat it afterwards so "
        "that the ledger has it", move["started_at"], (now - move["started_at"]).total_seconds(),
        CLEARED_RETRY, None) for move in running_moves()]


def _stamp(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None
