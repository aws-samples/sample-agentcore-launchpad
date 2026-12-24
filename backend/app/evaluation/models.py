"""Evaluation ledger models (adapted from agentcore_eva_opt db.py row shapes)."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.project_scope import ProjectOwned


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> datetime:
    return datetime.now(UTC)


class EvalDataset(ProjectOwned, Base):
    __tablename__ = "eval_datasets"

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    # the `cloud` sync below targets one region, so the row belongs to one workspace
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16), default="legacy")  # legacy|predefined
    locale: Mapped[str] = mapped_column(String(8), default="en")
    description: Mapped[str] = mapped_column(Text, default="")
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    # legacy items: [{"prompt": str, "expected": str|None}]
    # predefined items (devguide scenario schema): [{"scenario_id", "turns":
    #   [{"input", "expected_response"?}], "expected_trajectory"?: [str],
    #   "assertions"?: [str], "metadata"?: {}}]
    cloud: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # cloud: {dataset_id, arn, status, synced_at, failure_reason, draft_status
    #   (MODIFIED|UNMODIFIED), example_count, versions: [{version, example_count,
    #   created_at}]} — the row's one AWS Dataset (draft edited in place on re-sync)
    # Agent-DLC golden sets (docs/agent-dlc-design.md §4.2): a golden parent groups
    # three split datasets (dev | regression | holdout), each its own AWS Dataset.
    role: Mapped[str] = mapped_column(  # scratch | golden
        String(16), default="scratch", server_default="scratch"
    )
    criteria_set_id: Mapped[str | None] = mapped_column(String(32), default=None)
    split_of: Mapped[str | None] = mapped_column(String(16), default=None)
    split: Mapped[str | None] = mapped_column(String(16), default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for
    # the config admin / auth-disabled operator, system paths and legacy rows) and
    # the username at creation, display only. Server-set, never from a payload.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class EvalRun(ProjectOwned, Base):
    __tablename__ = "eval_runs"
    __project_parent__ = ("agent_id", ("agents",))

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    # "" for a CloudWatch-sourced run (no platform agent): see ``log_source``
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    # the agent's name — or, without an agent, the telemetry service name
    agent_name: Mapped[str] = mapped_column(String(64))
    # {service_name, log_group_names}: the run reads an agent's telemetry straight
    # from CloudWatch Logs instead of a platform agent (NULL for agent runs)
    log_source: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # Operator-facing task name/description (console V2 evaluation tasks); NULL on
    # runs started before they existed or from a surface that does not name them.
    name: Mapped[str | None] = mapped_column(String(64), default=None)
    description: Mapped[str | None] = mapped_column(Text, default=None)
    dataset_id: Mapped[str | None] = mapped_column(String(16), default=None)
    dataset_name: Mapped[str | None] = mapped_column(String(64), default=None)
    # Published cloud-dataset version the run replayed ("2"); NULL = the DRAFT
    # (and every local / session / window run).
    dataset_version: Mapped[str | None] = mapped_column(String(16), default=None)
    mode: Mapped[str] = mapped_column(String(12), default="evaluators")  # evaluators|insights
    evaluators: Mapped[list[str]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="queued")
    # queued | invoking | waiting | evaluating | completed | failed | stopped
    queue_position: Mapped[int] = mapped_column(default=0)
    session_ids: Mapped[list[str]] = mapped_column(JSON, default=list)
    batch_eval_id: Mapped[str | None] = mapped_column(String(80), default=None)
    scores: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    insights: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    # Dataset scenarios the agent ran out of budget on ({scenario_id, session_id, code,
    # stop_reason}): scored as they are instead of failing the run; NULL on older rows.
    budget_stops: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=None)
    # simulated persona scenarios skipped after their retries (the run went on)
    scenario_failures: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=None)
    # Sessions a COMPLETED_WITH_ERRORS / FAILED batch did not score ({total, failed, kind, sessions:
    # [{session_id, index, kind, error_type, message}]}, see
    # ``agentcore_eval.summarize_session_failures``); NULL on clean or older rows.
    session_failures: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # The agent version the run evaluated (`evaluation/scorecard.py`): the newest
    # `SpecSnapshot.seq` with an `aws_version` when the run was submitted (a newer
    # snapshot still deploying is not what the run invokes). NULL for a log-source
    # run, an agent with no deployed snapshot, and older rows (inferred on read).
    agent_snapshot_seq: Mapped[int | None] = mapped_column(Integer, default=None)
    # What a replay run replayed: the first 16 hex of sha256 over its normalized
    # scenarios (`scenarios.items_fingerprint`) and their count. NULL for passive
    # scopes and older rows; a cloud run also keeps `dataset_version`.
    dataset_fingerprint: Mapped[str | None] = mapped_column(String(16), default=None)
    dataset_size: Mapped[int | None] = mapped_column(Integer, default=None)
    # {session_id: {scenario_id, input}} of a replay run, written as each session
    # lands (`input` = the scenario's first prompt, ≤ 200 chars). A skipped persona
    # has no entry. NULL for passive scopes and older rows.
    scenario_map: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    # ── Agent-DLC lineage and accounting (docs/agent-dlc-design.md §4.3) ──
    criteria_set_id: Mapped[str | None] = mapped_column(String(32), default=None)
    criteria_set_version: Mapped[int | None] = mapped_column(default=None)
    # what was actually invoked: the AWS version behind the endpoint, and the endpoint
    agent_version: Mapped[str | None] = mapped_column(String(32), default=None)
    endpoint_qualifier: Mapped[str | None] = mapped_column(String(64), default=None)
    evaluator_set_hash: Mapped[str | None] = mapped_column(String(64), default=None)
    split: Mapped[str | None] = mapped_column(String(16), default=None)
    repeats: Mapped[int] = mapped_column(default=1, server_default="1")
    repeat_mode: Mapped[str] = mapped_column(String(16), default="all", server_default="all")
    cost_estimate: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    cost_actual: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    denominator: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    criteria_summary: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # one entry per invoked session: {scenario_id, attempt, session_id}
    attempts: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for
    # the config admin / auth-disabled operator, system paths and legacy rows) and
    # the username at creation, display only. Server-set, never from a payload.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class EvalRecommendation(ProjectOwned, Base):
    """One AgentCore StartRecommendation job pinned to an evaluation run's batch.

    The job itself (status, recommended text) lives on AWS; the row keeps the job id,
    the inputs the operator confirmed (they cannot be read back once a Harness is
    edited) and the last result read from GetRecommendation.
    """

    __tablename__ = "eval_recommendations"
    __project_parent__ = ("run_id", ("eval_runs",))

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    run_id: Mapped[str] = mapped_column(String(16), index=True)
    kind: Mapped[str] = mapped_column(String(24))  # system_prompt | tool_descriptions
    recommendation_id: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    # where the inputs came from: harness (live GetHarness) | spec | manual
    input_source: Mapped[str] = mapped_column(String(16), default="manual")
    system_prompt: Mapped[str | None] = mapped_column(Text, default=None)
    evaluator: Mapped[str | None] = mapped_column(String(256), default=None)
    tools: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    # tools the job rejected as absent from the traces (dropped on the one retry)
    skipped_tools: Mapped[list[str]] = mapped_column(JSON, default=list)
    result: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, default=None)
    # set once a system-prompt recommendation was accepted into a new Harness version:
    # {by, at, agent_id, job_id, deployment_id, previous_version}
    accepted: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # an operator's saved revision of the recommended system prompt, kept apart from
    # ``result`` (which every GetRecommendation refresh rewrites): {prompt, by, at};
    # accepting publishes it unless the dialog sends its own text
    edit: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class OnlineEvalConfig(ProjectOwned, Base):
    """Ledger row linking an AWS online evaluation config to the agent it scores.

    Identifiers only — status, evaluators, rule and data source are read back from
    ``GetOnlineEvaluationConfig`` on every list/detail (AWS is the source of
    truth). Configs the console did not create (experiment arms, AWS console /
    CLI) have no row and are classified by name at read time.
    """

    __tablename__ = "online_eval_configs"
    __project_parent__ = ("agent_id", ("agents",))

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    agent_name: Mapped[str] = mapped_column(String(64))
    config_id: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    config_arn: Mapped[str] = mapped_column(String(256))
    name: Mapped[str] = mapped_column(String(48))
    service_name: Mapped[str] = mapped_column(String(128))
    log_group: Mapped[str] = mapped_column(String(256))
    # The creating console principal (`app.services.creators`): `users.id` (NULL for
    # the config admin / auth-disabled operator, system paths and legacy rows) and
    # the username at creation, display only. Server-set, never from a payload.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class EvalPipeline(ProjectOwned, Base):
    """A saved data-processing task (console V2 数据处理): which observed sessions
    to read, how to turn their transcripts into dataset items, and which local
    dataset receives them. Runs are on demand; the last outcome is kept on the row."""

    __tablename__ = "eval_pipelines"

    id: Mapped[str] = mapped_column(String(16), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    name: Mapped[str] = mapped_column(String(64))
    description: Mapped[str] = mapped_column(Text, default="")
    # {source: {agent, range, status, max_sessions},
    #  processing: {first_turn_only, dedupe, min_input_chars},
    #  output: {dataset_id} | {dataset_name}}
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="idle")  # idle|running|succeeded|failed
    # {at, scanned, matched, added, skipped: [{session_id, reason}], dataset_id, error}
    last_run: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # The creating console principal (`app.services.creators`): `users.id` (NULL for
    # the config admin / auth-disabled operator, system paths and legacy rows) and
    # the username at creation, display only. Server-set, never from a payload.
    created_by: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    created_by_name: Mapped[str | None] = mapped_column(String(64), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )
