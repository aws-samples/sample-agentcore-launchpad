"""Narrow an existing Skill Lab worker role to one session's own files, and back.

A role from before `workspace_iam.skill_lab_worker_role_policy` lets every sandbox read
and change the files of every job in the workspace. Bootstrap leaves such a role as it
is, because the narrow policy only works together with

* a backend that puts a task's files under its session id (this version), and
* a worker runtime on platform version V2 — V1 puts no session id in the credentials.

`apply` checks both as far as it can be seen from here, switches the role, then lets a
real worker session try its own files and somebody else's, until both answers are right
several times in a row, and puts the previous policy back otherwise. It can be run again
after an interruption: `state` tells from the role itself how far it got. Run by an
operator through `backend/scripts/scope_skill_lab_worker.py`; nothing in the platform
calls it.
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.core.config import DATA_DIR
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
# IAM is eventually consistent. While a policy arrives, one answer can come from the old
# policy and the next from the new one, so a single right pair proves nothing: it has to
# be right in this many rounds in a row, before the time is over.
CHECK_ROUNDS = 3
CHECK_INTERVAL_S = 10
CHECK_TIMEOUT_S = 300
SAVED_DIR = DATA_DIR / "skill-lab" / "worker-role"

# What `state` finds.
OPEN = "open"
NARROWED = "narrowed"
UNCHECKED = "unchecked"
STALE_TAG = "stale-tag"
MISSING = "missing"
STATES = {
    OPEN: "every sandbox reaches the files of every job of this workspace",
    NARROWED: "narrowed and checked",
    UNCHECKED: "the narrow policy is in place but was not checked: an earlier --apply was "
               "interrupted. Run --apply again to check it, or --restore",
    STALE_TAG: "the role is marked as narrowed but is not: an older version's bootstrap "
               "wrote its policy. Run --apply again, or --restore to correct the mark",
    MISSING: "the role has no policy of this name. Run the bootstrap first",
}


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
    image, _, digest = _image_uri(detail).rpartition("@")
    images = workspace.client("ecr").describe_images(
        repositoryName=image.partition("/")[2] or str(workspace.resources.get("ecr_repo") or ""),
        imageIds=[{"imageDigest": digest}],
    )["imageDetails"]
    if images[0]["imagePushedAt"] < CODEX_ON_BEDROCK_RUNTIME:
        found.append(
            "the worker image is from before codex moved to the Bedrock runtime API — "
            "run the bootstrap to build the current one"
        )
    return found


def _put(workspace: WorkspaceContext, document: dict[str, Any]) -> None:
    workspace.client("iam").put_role_policy(
        RoleName=infra.role_name(workspace),
        PolicyName=infra.POLICY_NAME,
        PolicyDocument=json.dumps(document),
    )


def _tag(workspace: WorkspaceContext, scope: str) -> None:
    workspace.client("iam").tag_role(
        RoleName=infra.role_name(workspace), Tags=[{"Key": infra.SCOPE_TAG, "Value": scope}]
    )


def state(workspace: WorkspaceContext, document: dict[str, Any] | None) -> str:
    """Where the role is, from its policy `document` and its tag."""
    if document is None:
        return MISSING
    tags = workspace_iam.role_tags(workspace.client("iam"), infra.role_name(workspace))
    tagged = tags.get(infra.SCOPE_TAG) == infra.SCOPE_SESSION
    if infra.reaches_every_job(document):
        return STALE_TAG if tagged else OPEN
    return NARROWED if tagged else UNCHECKED


def _saved(workspace: WorkspaceContext) -> Path:
    return SAVED_DIR / f"{workspace.account_id}-{infra.role_name(workspace)}.json"


def _policy_from_before(workspace: WorkspaceContext) -> dict[str, Any]:
    """What `apply` found on the role, which may have been edited by hand; what the
    platform writes if that was not saved here. The worker's image can have moved since
    (`services/image_repositories.py`): the repositories are those it is in now."""
    path = _saved(workspace)
    platform = infra.worker_policy(workspace, infra.SCOPE_PREFIX)
    if not path.is_file():
        return platform
    document = json.loads(path.read_text(encoding="utf-8"))
    (now,) = [s for s in platform["Statement"] if s["Sid"] == "EcrPull"]
    for statement in document["Statement"]:
        if statement.get("Sid") == "EcrPull":
            statement["Resource"] = now["Resource"]
    return document


def _put_back(workspace: WorkspaceContext) -> None:
    """The tag first: a role that is marked as open is never taken for a checked one."""
    try:
        _tag(workspace, infra.SCOPE_PREFIX)
        _put(workspace, _policy_from_before(workspace))
    except BaseException as exc:
        raise ScopeError(
            f"the previous policy could NOT be put back ({type(exc).__name__}: {exc}). The role "
            f"{infra.role_name(workspace)} may still have the narrow policy, unchecked. Run "
            "this script with --restore as soon as the cause is fixed; the previous policy is in "
            f"{_saved(workspace)}"
        ) from exc


def _objects(owner: str) -> dict[str, str]:
    return {name: f"{infra.EXEC_JOBS_PREFIX}/{owner}/{name}"
            for name in ("in.tar.gz", "started.json", "result.json")}


def _try_files(workspace: WorkspaceContext, session_id: str, owner: str) -> str:
    """Let the worker session `session_id` use a task's files under `owner`'s id:
    "allowed", "refused", or what else happened.

    An `exec` whose input is not an archive: the worker writes `started.json`, reads the
    input, cannot unpack it and writes `result.json`. No model is called. A read and a
    write are allowed by the same statement of the policy; under another id the worker is
    stopped at its first write, so the read is tried under its own id only.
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
            read_timeout=60,
        )
        if answer.get("ok"):
            body = workspace.client("s3").get_object(
                Bucket=str(workspace.resources["artifacts_bucket"]),
                Key=_objects(owner)["result.json"],
            )["Body"].read(100_000)
            error = str(json.loads(body).get("error") or "")
            return "refused to read" if "AccessDenied" in error else "allowed"
    except Exception as exc:  # noqa: BLE001 — retried; the last one is reported
        return f"{type(exc).__name__}: {exc}"
    error = str(answer.get("error") or "")
    return "refused" if "AccessDenied" in error else error[-300:]


def _check(
    workspace: WorkspaceContext, log: Callable[[str], None], sleeper: Callable[[float], None]
) -> str:
    """Returns the id of the session that was used."""
    session_id = f"skillopt-exec-scope-check-{uuid.uuid4().hex}"
    other = f"skillopt-exec-scope-check-{uuid.uuid4().hex}"
    bucket, s3 = str(workspace.resources["artifacts_bucket"]), workspace.client("s3")
    deadline = time.monotonic() + CHECK_TIMEOUT_S
    right = 0
    try:
        for owner in (session_id, other):
            s3.put_object(Bucket=bucket, Key=_objects(owner)["in.tar.gz"], Body=b"scope check")
        while True:
            own = _try_files(workspace, session_id, session_id)
            foreign = _try_files(workspace, session_id, other)
            right = right + 1 if (own, foreign) == ("allowed", "refused") else 0
            log(f"its own files: {own}; another session's: {foreign} "
                f"({right} of {CHECK_ROUNDS} in a row)")
            if right == CHECK_ROUNDS:
                return session_id
            if time.monotonic() + CHECK_INTERVAL_S > deadline:
                raise ScopeError(
                    f"not right {CHECK_ROUNDS} times in a row within {CHECK_TIMEOUT_S} s; at the "
                    f"end, a worker session's own files: {own}; another session's: {foreign}"
                )
            sleeper(CHECK_INTERVAL_S)
    finally:
        with contextlib.suppress(Exception):  # it ends by itself when idle
            rt.stop_runtime_session(
                data_client(workspace, read_timeout=30),
                runtime_arn=str(workspace.resources["skill_lab_worker_runtime_arn"]),
                session_id=session_id,
                qualifier="DEFAULT",
            )
        for key in [*_objects(session_id).values(), *_objects(other).values()]:
            with contextlib.suppress(Exception):  # they expire after seven days
                s3.delete_object(Bucket=bucket, Key=key)


def _logged(workspace: WorkspaceContext, session_id: str) -> bool:
    """Whether the worker's log has a stream of this session. The narrow role may not list
    streams, which the AWS sample policy allows; the worker is not known to need it."""
    runtime_id = str(workspace.resources["skill_lab_worker_runtime_id"])
    with contextlib.suppress(Exception):
        streams = workspace.client("logs").describe_log_streams(
            logGroupName=f"/aws/bedrock-agentcore/runtimes/{runtime_id}-DEFAULT",
            orderBy="LastEventTime", descending=True, limit=50,
        )["logStreams"]
        return any(session_id in stream["logStreamName"] for stream in streams)
    return False


def plan(workspace: WorkspaceContext) -> dict[str, Any]:
    """What `apply` would find and change. Reads only."""
    detail = _runtime(workspace)
    document = infra.role_document(workspace)
    found = state(workspace, document)
    return {
        "state": found,
        "role": infra.role_name(workspace),
        "v2": infra.is_v2(detail),
        "blockers": blockers(workspace, detail) + ([STATES[MISSING]] if found == MISSING else []),
        # edited by hand, or from an older version: --apply saves it and puts it back
        "own_policy": document not in (
            None, *(infra.worker_policy(workspace, s)
                    for s in (infra.SCOPE_PREFIX, infra.SCOPE_SESSION))),
        "saved_at": str(_saved(workspace)),
        "before": document or {},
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
    document = infra.role_document(workspace)
    before = state(workspace, document)
    log(f"now: {STATES[before]}")
    if document is None:
        raise ScopeError(STATES[MISSING])
    if not infra.is_v2(detail):
        log("moving the worker runtime to platform version V2 (takes several minutes; it stays "
            "on V2 also when the role is not narrowed)")
        infra.ensure_worker_runtime(
            workspace,
            image_uri=_image_uri(detail),
            role_arn=str(detail["roleArn"]),
            move_to_v2=True,
            log=log,
        )
        if found := blockers(workspace, _runtime(workspace)):  # jobs submitted meanwhile
            raise ScopeError("; ".join(found))
    if infra.reaches_every_job(document):
        _saved(workspace).parent.mkdir(parents=True, exist_ok=True)
        _saved(workspace).write_text(json.dumps(document, indent=2), encoding="utf-8")
        log(f"the policy it has now is saved in {_saved(workspace)}")
    try:
        _put(workspace, infra.worker_policy(workspace, infra.SCOPE_SESSION))
        log("policy written; checking it with a worker session")
        session_id = _check(workspace, log, sleeper)
        _tag(workspace, infra.SCOPE_SESSION)
    except BaseException:
        _put_back(workspace)
        log("the previous policy was put back; jobs run as before")
        raise
    log("done: a sandbox reaches its own files and no other's")
    if not _logged(workspace, session_id):
        log("NOT SEEN YET: log lines of the check in the worker's log group. Look again in a few "
            "minutes; if new jobs leave none, run --restore and report it")


def restore(workspace: WorkspaceContext, log: Callable[[str], None]) -> None:
    """The policy from before. First step when going back to an older version, whose
    backend does not put a task's files under its session id."""
    workspace_iam.role_tags(workspace.client("iam"), infra.role_name(workspace))  # exists?
    _put_back(workspace)
    log("done: a sandbox reaches the files of every job of this workspace again")
