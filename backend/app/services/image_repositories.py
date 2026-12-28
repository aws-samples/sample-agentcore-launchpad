"""Move a workspace from one shared image repository to one per project.

AgentCore pulls an agent's image with the agent's own execution role, which the agent's code
has as well; ECR authorizes a pull on the repository and on nothing below it. In the shared
repository a role that may pull its own image may therefore pull every project's. The only
boundary there is is the repository, so each project gets its own, and so do the platform's
runtimes that run other people's code (the Skill Lab worker, the coding runtime).

The steps, each of which can be run again and leaves every agent running:

1. `enable` makes a repository per project and turns the workspace over. From then on a
   build, a release and a brought image land in the project's repository
   (`project_storage.ensure_build_repo`, `agent_images.adopt`).
2. Each agent is deployed again, by its owner. Its role then pulls from the new repository,
   and from the shared one only while an endpoint still serves a version from there
   (`agent_iam._with_image_repositories`).
3. `narrow` takes the shared repository from the roles that no longer need it, without a
   deploy, and from the boundary of an isolated project none of whose agents does.
4. `move_platform` moves one of the platform's own runtimes.

`restore` turns new builds back to the shared repository. Nothing here deletes an image or a
repository. Run by an operator through `backend/scripts/scope_agent_images.py`; nothing in
the platform calls it.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent, Job
from app.models.project_isolation import KIND_ECR_REPO, ProjectResource
from app.schemas.agent import AgentSpec
from app.services import agent_iam, agent_images, project_storage
from app.services.agentcore.client import control_client
from app.services.project_storage import (
    CODING_REPO,
    KEY_MODE,
    PER_PROJECT,
    PLATFORM_REPOS,
    SKILL_LAB_REPO,
)
from app.services.runtime_discovery import DISCOVERED_METHOD
from app.services.workspace import WorkspaceContext, merge_workspace_resources

Log = Callable[[str], None]

# what `agents` finds
OWN = "own"  # pulls from its project's repositories only
NARROW = "narrow"  # no version in use is in the shared repository, but the role reaches it
DEPLOY = "deploy"  # an endpoint serves a version from the shared repository
SHARED_ROLE = "shared_role"  # runs with the workspace's shared execution role
UNREADABLE = "unreadable"
STATES = {
    OWN: "done",
    NARROW: "its role can be narrowed: --narrow",
    DEPLOY: "deploy it again; with a release gate, sign the release as well",
    SHARED_ROLE: "it has no role of its own: see scripts/migrate_agent_roles.py first",
    UNREADABLE: "its runtime or role could not be read: run this again, or deploy it twice",
}


class RepositoryError(RuntimeError):
    """The step was not taken; the message says why and what the state is now."""


@dataclass(frozen=True)
class AgentState:
    agent_id: str
    project_id: str | None
    state: str


def _projects(workspace: WorkspaceContext) -> list[str]:
    from app.services import access

    db = SessionLocal()
    try:
        return [b.project_id for b in access.workspace_bindings(db, workspace.id)]
    finally:
        db.close()


def _image_agents(workspace: WorkspaceContext) -> list[Agent]:
    """The live agents whose runtime is started from an image."""
    db = SessionLocal()
    try:
        with project_context(None):
            rows = list(db.scalars(select(Agent).where(
                Agent.workspace_id == workspace.id, Agent.status != "deleted",
                Agent.method != DISCOVERED_METHOD, Agent.resource_id.is_not(None),
                Agent.method.in_(("container", "byoc"))).order_by(Agent.id)))
            db.expunge_all()
    finally:
        db.close()
    return [row for row in rows if _pulls_image(row)]


def _pulls_image(agent: Agent) -> bool:
    try:
        return agent_iam.pulls_image(AgentSpec(**(agent.spec or {})))
    except ValueError:  # settings an older version accepted: its runtime tells
        return True


def _pull_statements(iam: Any, role: str) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """(policy name, document, statement) of every ECR pull of the platform's a role has."""
    found = []
    for name in iam.list_role_policies(RoleName=role)["PolicyNames"]:
        document = iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
        found += [(name, document, s) for s in document["Statement"] if s.get("Sid") == "EcrPull"]
    return found


def _repository(arn: str) -> str:
    return arn.partition(":repository/")[2]


def _resources(statement: dict[str, Any]) -> list[str]:
    value = statement["Resource"]
    return [value] if isinstance(value, str) else list(value)


def agent_state(workspace: WorkspaceContext, agent: Agent) -> str:
    shared = project_storage.shared_repo(workspace)
    role = agent_iam.role_name_for(agent.name, agent.id)
    try:
        runtime_role = str(control_client(workspace).get_agent_runtime(
            agentRuntimeId=agent.resource_id).get("roleArn") or "")
        if runtime_role.rsplit("/", 1)[-1] != role:
            return SHARED_ROLE
        if any(ref.repository == shared for ref in agent_images.in_use(
                control_client(workspace), agent.resource_id)):
            return DEPLOY
        granted = [_repository(arn) for *_, statement in _pull_statements(
            workspace.client("iam"), role) for arn in _resources(statement)]
    except Exception:  # noqa: BLE001 — a state of its own, listed for the operator
        return UNREADABLE
    return NARROW if shared in granted else OWN


def agents(workspace: WorkspaceContext) -> list[AgentState]:
    """Where every agent that runs an image is. Reads only."""
    return [AgentState(a.id, a.project_id, agent_state(workspace, a))
            for a in _image_agents(workspace)]


def blockers(workspace: WorkspaceContext) -> list[str]:
    """Why nothing should be changed now."""
    from app.core.config import get_settings

    found = []
    db = SessionLocal()
    try:
        with project_context(None):
            busy = db.scalars(select(Job.id).where(
                Job.workspace_id == workspace.id, Job.status.in_(("queued", "running")))).all()
    finally:
        db.close()
    if busy:
        found.append(f"jobs are queued or running: {', '.join(sorted(busy))}")
    if not get_settings().per_agent_execution_roles:
        found.append("per_agent_execution_roles is off: every agent runs with one shared role, "
                     "which no repository can narrow")
    return found


def _require_no_blockers(workspace: WorkspaceContext) -> None:
    if found := blockers(workspace):
        raise RepositoryError("; ".join(found))


def _may_push(workspace: WorkspaceContext, repository: str) -> None:
    """A release copies images with the backend's credentials. Asking for an upload changes
    nothing: one that is not completed expires."""
    try:
        workspace.client("ecr").initiate_layer_upload(repositoryName=repository)
    except Exception as exc:  # noqa: BLE001 — sorted by its code
        code = agent_images.error_code(exc)
        raise RepositoryError(
            f"the backend may not push to {repository} ({code}): update the workspace role "
            "stack (infra/spoke/) first. Nothing was switched over") from exc


def enable(workspace: WorkspaceContext, log: Log) -> None:
    """Step 1. The switch is the last thing written: until then builds go on as before."""
    from app.services import workspace_bootstrap
    from app.services.project_telemetry import project_tags

    _require_no_blockers(workspace)
    if not workspace_bootstrap.ensure_codebuild_project_repos(workspace, log):
        log("the build role could not be updated. A stack deployed by the CDK of this version "
            "has the permission already; otherwise the next build says so")
    names = []
    for project_id in _projects(workspace):
        name = project_storage.project_repo_name(workspace, project_id)
        project_storage.make_repository(
            workspace, name, project_tags(project_id, workspace_id=workspace.id), log)
        names.append(name)
    if names:
        _may_push(workspace, names[0])
    merge_workspace_resources(workspace, {KEY_MODE: PER_PROJECT})
    for project_id in _projects(workspace):  # adopts what was just made
        project_storage.ensure_build_repo(workspace, project_id, lambda _m: None)
    log("done: new builds, releases and brought images go to the project's repository. "
        "Deploy each listed agent again")


def _narrow_agent(workspace: WorkspaceContext, agent: Agent, log: Log) -> None:
    iam, role = workspace.client("iam"), agent_iam.role_name_for(agent.name, agent.id)
    shared = project_storage.shared_repo(workspace)
    for name, document, statement in _pull_statements(iam, role):
        kept = [arn for arn in _resources(statement) if _repository(arn) != shared]
        if not kept:
            log(f"agent {agent.id}: its role pulls from the shared repository only, so it is "
                "left as it is — deploy it again")
            return
        if kept != _resources(statement):
            statement["Resource"] = kept
            iam.put_role_policy(RoleName=role, PolicyName=name,
                                PolicyDocument=json.dumps(document))
            log(f"agent {agent.id}: its role no longer reaches the shared repository")


def narrow(workspace: WorkspaceContext, log: Log) -> list[AgentState]:
    """Step 3. The states afterwards."""
    if not project_storage.per_project(workspace):
        raise RepositoryError("run --apply first: new builds still go to the shared repository")
    _require_no_blockers(workspace)
    for agent in _image_agents(workspace):
        if agent_state(workspace, agent) == NARROW:
            _narrow_agent(workspace, agent, log)
    states = agents(workspace)
    waiting = {s.project_id for s in states if s.state != OWN}
    for project_id in _projects(workspace):
        if project_id not in waiting:
            _leave_shared(workspace, project_id, log)
    return states


def _leave_shared(workspace: WorkspaceContext, project_id: str, log: Log) -> None:
    from app.services import project_iam

    db = SessionLocal()
    try:
        row = db.get(ProjectResource, (project_id, workspace.id, KIND_ECR_REPO))
        if row is None or (row.detail or {}).get("shared_left"):
            return
        row.detail = {**(row.detail or {}), "shared_left": True}
        db.commit()
    finally:
        db.close()
    if project_iam.isolated_project(project_id):
        project_iam.ensure_boundary_policy(
            workspace.client("iam"), project_iam.inputs_for(project_id, workspace),
            workspace.id, log)
    log(f"project {project_id}: none of its agents uses the shared repository any more")


# ── the platform's own runtimes ──────────────────────────────────────────────

_IMAGE_KEYS = {
    SKILL_LAB_REPO: ("skill_lab_worker_image_tag", "skill_lab_worker_image_digest"),
    CODING_REPO: ("coding_runtime_image_tag", "coding_runtime_image_digest"),
}


def installed(workspace: WorkspaceContext) -> list[str]:
    """The platform runtimes this workspace has."""
    return [key for key, (_, digest) in _IMAGE_KEYS.items() if workspace.resources.get(digest)]


def moved(workspace: WorkspaceContext, key: str) -> bool:
    return bool(workspace.resources.get(key)) and not workspace.resources.get(f"{key}_from")


def _reconcile(workspace: WorkspaceContext, key: str, log: Log) -> None:
    """Role, image and runtime as the bootstrap writes them, from the resource map."""
    if key == SKILL_LAB_REPO:
        from app.skill_lab import infra as skill_lab

        values = skill_lab.ensure_skill_lab_worker(workspace, workspace.id, log)
    else:
        from app.coding import infra as coding

        values = coding.ensure_coding_runtime(
            workspace, workspace.id, lambda stage, message: log(f"{stage}: {message}"))
    merge_workspace_resources(workspace, values)


def _current_tag(key: str) -> str:
    if key == SKILL_LAB_REPO:
        from app.skill_lab import worker_build

        return worker_build.image_tag()
    from app.coding import image_build

    return image_build.image_tag()


def _require_idle(workspace: WorkspaceContext, key: str) -> None:
    """An update ends the sessions of the runtime sooner or later; none should be working."""
    from app.coding.models import REPO_RUNNING, CodingRepo
    from app.skill_lab.models import SkillLabJob

    model, busy = ((SkillLabJob, ("queued", "running")) if key == SKILL_LAB_REPO
                   else (CodingRepo, (REPO_RUNNING,)))
    db = SessionLocal()
    try:
        with project_context(None):
            if found := db.scalars(select(model.id).where(
                    model.workspace_id == workspace.id, model.status.in_(busy))).all():
                raise RepositoryError(f"the runtime is in use: {', '.join(sorted(found))}")
    finally:
        db.close()


def _move(workspace: WorkspaceContext, key: str, target: str | None, log: Log) -> None:
    from app.services import artifact_copy

    _require_idle(workspace, key)
    source = project_storage.platform_repo(workspace, key)
    into = target or project_storage.shared_repo(workspace)
    tag, digest = (str(workspace.resources.get(k) or "") for k in _IMAGE_KEYS[key])
    if source != into:
        ecr = workspace.client("ecr")
        status = artifact_copy.copy_image(
            ecr, ecr, src_repo=source, dst_repo=into, digest=digest, tag=tag)
        log(f"image {digest[:19]}… {status} in {into}")
        # from here the role pulls from both, so the running version keeps starting
        merge_workspace_resources(workspace, {key: target, f"{key}_from": source})
    _reconcile(workspace, key, log)
    merge_workspace_resources(workspace, {f"{key}_from": None})
    _reconcile(workspace, key, log)  # and now from its own only


def move_platform(workspace: WorkspaceContext, key: str, log: Log) -> None:
    """Step 4: copy the image, let the role pull from both repositories, update the runtime
    to the copy, then take the old repository away. An interrupted move goes on from there."""
    from app.services.project_iam import PLATFORM_PROJECT
    from app.services.project_telemetry import project_tags

    _require_no_blockers(workspace)
    if workspace.resources.get(_IMAGE_KEYS[key][0]) != _current_tag(key):
        raise RepositoryError(
            "the runtime does not run the image of this version: run the bootstrap (Skill Lab) "
            "or Repair (coding runtime) first, so that the move changes nothing else")
    name = f"{project_storage.shared_repo(workspace)}/{PLATFORM_REPOS[key]}"
    project_storage.make_repository(
        workspace, name, project_tags(PLATFORM_PROJECT, workspace_id=workspace.id), log)
    _move(workspace, key, name, log)
    log(f"done: this runtime pulls from {name} only")


def restore(workspace: WorkspaceContext, log: Log) -> None:
    """Back to the shared repository, before going back to an older version: new builds go
    there, the platform's runtimes too, and every role may pull from it again."""
    _require_no_blockers(workspace)
    for key in installed(workspace):
        if workspace.resources.get(key) or workspace.resources.get(f"{key}_from"):
            _move(workspace, key, None, log)
    merge_workspace_resources(workspace, {KEY_MODE: None})
    iam, shared = workspace.client("iam"), project_storage.shared_repo(workspace)
    for agent in _image_agents(workspace):
        role = agent_iam.role_name_for(agent.name, agent.id)
        try:
            for name, document, statement in _pull_statements(iam, role):
                arns = _resources(statement)
                if any(_repository(arn).startswith(f"{shared}/") for arn in arns) and not any(
                        _repository(arn) == shared for arn in arns):
                    prefix = arns[0].partition(":repository/")[0]
                    statement["Resource"] = [*arns, f"{prefix}:repository/{shared}"]
                    iam.put_role_policy(RoleName=role, PolicyName=name,
                                        PolicyDocument=json.dumps(document))
        except Exception as exc:  # noqa: BLE001 — the others still get theirs
            log(f"agent {agent.id}: its role was left as it is ({agent_images.error_code(exc)})")
    from app.services import project_iam

    reopened = []
    db = SessionLocal()
    try:
        with project_context(None):
            for row in db.scalars(select(ProjectResource).where(
                    ProjectResource.workspace_id == workspace.id,
                    ProjectResource.kind == KIND_ECR_REPO)):
                if (row.detail or {}).get("shared_left"):
                    row.detail = {k: v for k, v in row.detail.items() if k != "shared_left"}
                    reopened.append(row.project_id)
            db.commit()
    finally:
        db.close()
    for project_id in reopened:
        if project_iam.isolated_project(project_id):
            project_iam.ensure_boundary_policy(
                iam, project_iam.inputs_for(project_id, workspace), workspace.id, log)
    log("done: new builds go to the shared repository. Agents that run a version from their "
        "project's repository keep it; deploy them again with the older version")
