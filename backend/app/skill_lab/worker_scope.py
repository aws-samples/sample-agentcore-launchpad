"""Narrow an existing Skill Lab worker role to one session's own files, and back.

A role from before `workspace_iam.skill_lab_worker_role_policy` lets every sandbox read
and change the files of every job in the workspace. Bootstrap leaves such a role as it
is, because the narrow policy only works together with

* a backend that puts a task's files under its session id (this version), and
* a worker runtime on platform version V2 — V1 puts no session id in the credentials.

`apply` checks both as far as it can be seen from here, switches the role, then lets a
real worker session try its own files and somebody else's, and switches back if the first
is refused or the second is not. Run by an operator through
`backend/scripts/scope_skill_lab_worker.py`; nothing in the platform calls it.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.db import SessionLocal
from app.services import workspace_iam
from app.services.agentcore import runtime as rt
from app.services.agentcore.client import control_client, data_client
from app.services.workspace import WorkspaceContext
from app.skill_lab import infra
from app.skill_lab.models import SkillLabJob

# codex in the worker image used Bedrock Mantle until this day (9c443d85); the narrow
# policy does not allow Mantle.
CODEX_ON_BEDROCK_RUNTIME = datetime(2026, 9, 26, tzinfo=UTC)
# IAM is eventually consistent: how long the two checks may take to come true.
CHECK_TIMEOUT_S = 180
CHECK_INTERVAL_S = 10


class ScopeError(RuntimeError):
    """The role was not narrowed; the message says why and what it has now."""


def _runtime(workspace: WorkspaceContext) -> dict[str, Any]:
    runtime_id = str(workspace.resources.get("skill_lab_worker_runtime_id") or "")
    if not runtime_id:
        raise ScopeError("this workspace has no Skill Lab worker")
    return rt.get_runtime(control_client(workspace), runtime_id)


def _image_uri(detail: dict[str, Any]) -> str:
    artifact = detail.get("agentRuntimeArtifact") or {}
    return str(artifact.get("containerConfiguration", {}).get("containerUri") or "")


def blockers(workspace: WorkspaceContext, detail: dict[str, Any]) -> list[str]:
    """Why the role must not be narrowed now."""
    found = []
    db = SessionLocal()
    try:
        busy = db.scalars(
            select(SkillLabJob.id).where(
                SkillLabJob.workspace_id == workspace.id,
                SkillLabJob.status.in_(("queued", "running")),
            )
        ).all()
    finally:
        db.close()
    if busy:
        found.append(f"jobs are queued or running: {', '.join(busy)}")
    if detail.get("status") != "READY":
        found.append(f"the worker runtime is {detail.get('status')}, not READY")
    digest = _image_uri(detail).rpartition("@")[2]
    images = workspace.client("ecr").describe_images(
        repositoryName=str(workspace.resources.get("ecr_repo") or ""),
        imageIds=[{"imageDigest": digest}],
    )["imageDetails"]
    if images[0]["imagePushedAt"] < CODEX_ON_BEDROCK_RUNTIME:
        found.append(
            "the worker image is from before codex moved to the Bedrock runtime API — "
            "run the bootstrap to build the current one"
        )
    return found


def _put(workspace: WorkspaceContext, scope: str) -> None:
    workspace.client("iam").put_role_policy(
        RoleName=infra.role_name(workspace),
        PolicyName=infra.POLICY_NAME,
        PolicyDocument=json.dumps(infra.worker_policy(workspace, scope)),
    )


def _tag(workspace: WorkspaceContext, scope: str) -> None:
    workspace.client("iam").tag_role(
        RoleName=infra.role_name(workspace), Tags=[{"Key": infra.SCOPE_TAG, "Value": scope}]
    )


def _try_files(workspace: WorkspaceContext, session_id: str, owner: str) -> str:
    """Let the worker session `session_id` write a task's files under `owner`'s id:
    "allowed", "refused", or what else happened.

    An `exec` without an input archive: the worker writes `started.json`, fails to read
    the input and writes `result.json`. No model is called.
    """
    try:
        answer = rt.invoke_runtime_json(
            workspace,
            str(workspace.resources["skill_lab_worker_runtime_arn"]),
            session_id,
            {
                "action": "exec",
                "wait": True,
                "backend": "claude_code_exec",
                "bucket": str(workspace.resources["artifacts_bucket"]),
                "job_prefix": f"{infra.EXEC_JOBS_PREFIX}/{owner}",
            },
            read_timeout=120,
        )
    except Exception as exc:  # noqa: BLE001 — retried; the last one is reported
        return f"{type(exc).__name__}: {exc}"
    if answer.get("ok"):
        return "allowed"
    error = str(answer.get("error") or "")
    return "refused" if "AccessDenied" in error else error[-300:]


def _check(workspace: WorkspaceContext, sleeper: Callable[[float], None]) -> None:
    session_id = f"skillopt-exec-scope-check-{uuid.uuid4().hex}"
    other = f"skillopt-exec-scope-check-{uuid.uuid4().hex}"
    deadline = time.monotonic() + CHECK_TIMEOUT_S
    try:
        while True:
            own = _try_files(workspace, session_id, session_id)
            foreign = _try_files(workspace, session_id, other)
            if (own, foreign) == ("allowed", "refused"):
                return
            if time.monotonic() > deadline:
                raise ScopeError(f"a worker session's own files: {own}; another's: {foreign}")
            sleeper(CHECK_INTERVAL_S)
    finally:
        try:
            rt.stop_runtime_session(
                data_client(workspace, read_timeout=30),
                runtime_arn=str(workspace.resources["skill_lab_worker_runtime_arn"]),
                session_id=session_id,
                qualifier="DEFAULT",
            )
        except Exception:  # noqa: BLE001 — it ends by itself when idle
            pass


def plan(workspace: WorkspaceContext) -> dict[str, Any]:
    """What `apply` would find and change. Reads only."""
    detail = _runtime(workspace)
    return {
        "scope": infra.role_scope(workspace),
        "role": infra.role_name(workspace),
        "v2": infra.is_v2(detail),
        "blockers": blockers(workspace, detail),
        "before": infra.worker_policy(workspace, infra.SCOPE_PREFIX),
        "after": infra.worker_policy(workspace, infra.SCOPE_SESSION),
    }


def apply(
    workspace: WorkspaceContext,
    log: Callable[[str], None],
    sleeper: Callable[[float], None] = time.sleep,
) -> None:
    detail = _runtime(workspace)
    if found := blockers(workspace, detail):
        raise ScopeError("; ".join(found))
    if not infra.is_v2(detail):
        log("moving the worker runtime to platform version V2 (takes several minutes)")
        infra.ensure_worker_runtime(
            workspace,
            image_uri=_image_uri(detail),
            role_arn=str(detail["roleArn"]),
            move_to_v2=True,
            log=log,
        )
    before = infra.role_scope(workspace)
    _put(workspace, infra.SCOPE_SESSION)
    log("policy written; checking it with a worker session")
    try:
        _check(workspace, sleeper)
        _tag(workspace, infra.SCOPE_SESSION)
    except BaseException:
        _put(workspace, before)
        log(f"the policy was put back (scope: {before})")
        raise
    log("done: a sandbox reaches its own files and no other's")


def restore(workspace: WorkspaceContext, log: Callable[[str], None]) -> None:
    """The policy from before. First step when going back to an older version, whose
    backend does not put a task's files under its session id."""
    workspace_iam.role_tags(workspace.client("iam"), infra.role_name(workspace))  # exists?
    _tag(workspace, infra.SCOPE_PREFIX)
    _put(workspace, infra.SCOPE_PREFIX)
    log("done: a sandbox reaches the files of every job of this workspace again")
