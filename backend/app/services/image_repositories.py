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
   deploy, and from the boundary of an isolated project none of whose agents does. A version
   the release gate can still roll back to needs it as much as one that serves.
4. `move_platform` moves one of the platform's own runtimes. In its role it changes the
   statement for pulling images and nothing else: what a Skill Lab worker reaches is up to
   `skill_lab.worker_scope`, which in turn leaves the repositories to the resource map.

`restore` turns new builds back to the shared repository. It does every step again each time,
and fails when one did. Nothing here deletes an image or a repository. Run by an operator
through `backend/scripts/scope_agent_images.py`; the platform itself only calls `set_boundary`,
to open a boundary for a version that is needed again.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import and_, or_, select

from app.core import ecr_images
from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent, Job
from app.models.projects import ProjectWorkspace
from app.services import agent_iam, agent_images, project_purge, project_storage
from app.services.agentcore.client import control_client
from app.services.project_storage import (
    CODING_REPO,
    KEY_MODE,
    PER_PROJECT,
    PLATFORM_REPOS,
    SKILL_LAB_REPO,
)
from app.services.workspace import WorkspaceContext, merge_workspace_resources

Log = Callable[[str], None]

# what `agents` finds
# "another repository": of the platform and not the project's own, so the shared one, or,
# from before that was refused, another project's
OWN = "own"  # pulls from its project's repository only
NARROW = "narrow"  # no version in use is in another repository, but the role reaches one
DEPLOY = "deploy"  # an endpoint serves a version from another repository
ROLLBACK = "rollback"  # only a version a rollback goes to is in the shared repository
ROLLBACK_MOVED = "rollback_moved"  # … in that of the project the agent was moved out of
SHARED_ROLE = "shared_role"  # runs with the workspace's shared execution role
UNREADABLE = "unreadable"
STATES = {
    OWN: "done",
    NARROW: "its role can be narrowed: --narrow",
    DEPLOY: "deploy it again; with a release gate, sign the release as well",
    ROLLBACK: "the version a rollback goes to is still in the shared repository: done with the "
              "release after this one",
    ROLLBACK_MOVED: "the version a rollback goes to is in the repository of the project the agent "
                    "came from, and runs with the role it had there: done with the release after "
                    "this one",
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
    """The live agents whose runtime can have a version that was started from an image."""
    db = SessionLocal()
    try:
        with project_context(None):
            rows = list(db.scalars(select(Agent).where(
                Agent.workspace_id == workspace.id, Agent.status != "deleted",
                Agent.resource_id.is_not(None),
                Agent.method.in_(("container", "byoc"))).order_by(Agent.id)))
            db.expunge_all()
            return rows
    finally:
        db.close()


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


def _another_repository(workspace: WorkspaceContext, project_id: str | None, name: str) -> bool:
    ref = ecr_images.ImageRef(workspace.account_id, workspace.region, name)
    return agent_images.in_platform_repository(workspace, ref) and (
        name != project_storage.project_repo_name(workspace, str(project_id)))


def agent_state(workspace: WorkspaceContext, agent: Agent) -> str:
    role = agent_iam.role_name_of(agent)

    def another(repositories: Any) -> bool:
        return any(_another_repository(workspace, agent.project_id, r) for r in repositories)

    try:
        control = control_client(workspace)
        runtime_role = str(control.get_agent_runtime(
            agentRuntimeId=agent.resource_id).get("roleArn") or "")
        if runtime_role.rsplit("/", 1)[-1] != role:
            return SHARED_ROLE
        if another(ref.repository for ref in agent_images.in_use(control, agent.resource_id)):
            return DEPLOY
        kept = [ref.repository for ref in agent_images.in_use(
            control, agent.resource_id, *agent_images.rollback_versions(agent))]
        if another(kept):
            return (ROLLBACK if project_storage.shared_repo(workspace) in kept
                    else ROLLBACK_MOVED)
        granted = [_repository(arn) for *_, statement in _pull_statements(
            workspace.client("iam"), role) for arn in _resources(statement)]
    except Exception:  # noqa: BLE001 — a state of its own, listed for the operator
        return UNREADABLE
    return NARROW if another(granted) else OWN


def agents(workspace: WorkspaceContext) -> list[AgentState]:
    """Where every agent that runs an image is. Reads only."""
    return [AgentState(a.id, a.project_id, agent_state(workspace, a))
            for a in _image_agents(workspace)]


def blockers(workspace: WorkspaceContext) -> list[str]:
    """Why nothing should be changed now."""
    from app.core.config import get_settings

    found = []
    # a project purge works in the workspaces of its project, not in the one its job is filed
    # under; it unbinds the project once its agents are gone
    purge = Job.type == project_purge.JOB_TYPE
    here = or_(
        and_(~purge, Job.workspace_id == workspace.id),
        and_(purge, Job.project_id.in_(select(ProjectWorkspace.project_id).where(
            ProjectWorkspace.workspace_id == workspace.id))))
    db = SessionLocal()
    try:
        with project_context(None):
            busy = db.scalars(select(Job.id).where(
                here, Job.status.in_(("queued", "running")))).all()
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


def enable(
    workspace: WorkspaceContext, log: Log, *, build_role_checked: bool = False,
) -> None:
    """Step 1. The switch is the last thing written: until then builds go on as before.
    ``build_role_checked``: the operator says that CodeBuild may push to the repositories of
    the projects, although its role could not be updated from here."""
    from app.services import workspace_bootstrap
    from app.services.project_telemetry import project_tags

    _require_no_blockers(workspace)
    if not workspace_bootstrap.ensure_codebuild_project_repos(workspace, log):
        if not build_role_checked:
            raise RepositoryError(
                "the build role could not be updated, so image builds might fail afterwards. "
                "Nothing was switched over. If the role allows pushing to "
                f"{project_storage.shared_repo(workspace)}/* already, as one deployed by the CDK "
                "stack of this version does, add --build-role-checked")
        log("the build role was not updated; going on, because it was checked")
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
    iam, role = workspace.client("iam"), agent_iam.role_name_of(agent)
    for name, document, statement in _pull_statements(iam, role):
        kept = [arn for arn in _resources(statement) if not _another_repository(
            workspace, agent.project_id, _repository(arn))]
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


def set_boundary(
    workspace: WorkspaceContext, project_id: str, *, shared: bool, log: Log,
) -> bool:
    """Whether the project's images may still be in the shared repository: in the boundary of
    an isolated project first, then in the ledger, so that a failed write is tried again.
    Opening is never skipped: the ledger may not know that the boundary was closed. False
    when it was so already."""
    from app.services import project_iam

    left = project_iam.has_left_shared_images(project_id, workspace.id)
    if not shared and left:
        return False
    written = None
    if project_iam.isolated_project(project_id):
        written = project_iam.ensure_boundary_policy(
            workspace.client("iam"),
            replace(project_iam.inputs_for(project_id, workspace), shared_images=shared),
            workspace.id, log)
    project_storage.mark_shared_left(project_id, workspace.id, not shared)
    return not shared or left or bool(getattr(written, "changed", False))


def _leave_shared(workspace: WorkspaceContext, project_id: str, log: Log) -> None:
    if set_boundary(workspace, project_id, shared=False, log=log):
        log(f"project {project_id}: none of its agents uses the shared repository any more")


# ── the platform's own runtimes ──────────────────────────────────────────────

_IMAGE_KEYS = {
    SKILL_LAB_REPO: ("skill_lab_worker_image_tag", "skill_lab_worker_image_digest"),
    CODING_REPO: ("coding_runtime_image_tag", "coding_runtime_image_digest"),
}
_RUNTIME_KEYS = {SKILL_LAB_REPO: "skill_lab_worker_runtime_id",
                 CODING_REPO: "coding_runtime_id"}


def installed(workspace: WorkspaceContext) -> list[str]:
    """The platform runtimes this workspace has."""
    return [key for key, runtime in _RUNTIME_KEYS.items() if workspace.resources.get(runtime)]


def moved(workspace: WorkspaceContext, key: str) -> bool:
    return bool(workspace.resources.get(key)) and not workspace.resources.get(f"{key}_from")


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


def _set_pull(
    workspace: WorkspaceContext, role: str, repositories: list[str], log: Log,
) -> bool:
    """The repositories a platform runtime's role pulls from. Only that statement: the role
    may be narrowed or not, and stays so. True when it was changed."""
    iam = workspace.client("iam")
    found = _pull_statements(iam, role)
    if len(found) != 1:
        raise RepositoryError(f"role {role} has {len(found)} statements for pulling images, not "
                              "one: it was edited by hand. Nothing was changed")
    ((name, document, statement),) = found
    before = _resources(statement)
    prefix = before[0].partition(":repository/")[0]
    after = [f"{prefix}:repository/{repository}" for repository in repositories]
    if before != after:
        statement["Resource"] = after if len(after) > 1 else after[0]
        iam.put_role_policy(RoleName=role, PolicyName=name, PolicyDocument=json.dumps(document))
        log(f"role {role} pulls from {', '.join(repositories)}")
    return before != after


def _update_image(
    workspace: WorkspaceContext, key: str, detail: dict[str, Any], uri: str, log: Log,
) -> None:
    """The runtime as it is, with this image."""
    role = str(detail["roleArn"])
    if key == SKILL_LAB_REPO:
        from app.skill_lab import infra as skill_lab

        skill_lab.ensure_worker_runtime(workspace, image_uri=uri, role_arn=role, log=log)
    else:
        from app.coding import infra as coding

        coding.ensure_runtime(workspace, image_uri=uri, role_arn=role, log=log,
                              environment=dict(detail.get("environmentVariables") or {}))


def _move(workspace: WorkspaceContext, key: str, target: str | None, log: Log) -> None:
    from app.services import artifact_copy
    from app.services.agentcore import runtime as rt

    _require_idle(workspace, key)
    into = target or project_storage.shared_repo(workspace)
    detail = rt.get_runtime(control_client(workspace),
                            str(workspace.resources[_RUNTIME_KEYS[key]]))
    image = ecr_images.parse(((detail.get("agentRuntimeArtifact") or {}).get(
        "containerConfiguration") or {}).get("containerUri"))
    if image is None or image.digest is None:
        raise RepositoryError("the runtime does not run an image by digest: run the bootstrap "
                              "(Skill Lab) or Repair (coding runtime) first")
    role = str(detail.get("roleArn") or "").rsplit("/", 1)[-1]
    # where the running version and, after an interruption, the resource map have it
    others = [r for r in dict.fromkeys(
        [image.repository, *project_storage.platform_repos(workspace, key)]) if r != into]
    if image.repository != into:
        ecr, (tag, digest) = workspace.client("ecr"), (
            str(workspace.resources.get(k) or "") for k in _IMAGE_KEYS[key])
        status = artifact_copy.copy_image(
            ecr, ecr, src_repo=image.repository, dst_repo=into, digest=image.digest,
            tag=tag if digest == image.digest else f"moved-{image.digest[7:19]}")
        log(f"image {image.digest[:19]}… {status} in {into}")
    # from here the role pulls from both, so the running version keeps starting
    changed = _set_pull(workspace, role, [into, *others], log)
    merge_workspace_resources(workspace, {key: target,
                                          f"{key}_from": others[0] if others else None})
    # AWS checks the permission when the runtime is updated, and refuses while it has not
    # seen the new one everywhere (`agent_images.ROLE_CHANGE_S`)
    if changed:
        log(f"waiting {agent_images.ROLE_CHANGE_S}s for the change of the role to be seen")
        agent_images._sleep(agent_images.ROLE_CHANGE_S)
    agent_iam.retry_iam_propagation(
        lambda: _update_image(workspace, key, detail, replace(image, repository=into).uri, log),
        log, attempts=1 + agent_images.MOVE_RETRIES, delay_s=agent_images.ROLE_CHANGE_S,
        sleeper=agent_images._sleep)
    _set_pull(workspace, role, [into], log)
    merge_workspace_resources(workspace, {f"{key}_from": None})


def move_platform(workspace: WorkspaceContext, key: str, log: Log) -> None:
    """Step 4: copy the image, let the role pull from both repositories, update the runtime
    to the copy, then take the old repository away. An interrupted move goes on from there."""
    from app.services.project_iam import PLATFORM_PROJECT
    from app.services.project_telemetry import project_tags

    _require_no_blockers(workspace)
    _require_idle(workspace, key)
    name = f"{project_storage.shared_repo(workspace)}/{PLATFORM_REPOS[key]}"
    project_storage.make_repository(
        workspace, name, project_tags(PLATFORM_PROJECT, workspace_id=workspace.id), log)
    _move(workspace, key, name, log)
    log(f"done: this runtime pulls from {name} only")


# ── the way back ─────────────────────────────────────────────────────────────


def _reopen_role(workspace: WorkspaceContext, agent: Agent, log: Log) -> None:
    """Only a role that pulls from its project's repository: its next build is in the shared
    one again. One that never had to do with either gets nothing, and the builds of an isolated
    project stay in the project's."""
    if project_storage.isolated(agent.project_id) or agent_state(workspace, agent) == SHARED_ROLE:
        return
    iam, shared = workspace.client("iam"), project_storage.shared_repo(workspace)
    own = project_storage.project_repo_name(workspace, str(agent.project_id))
    role = agent_iam.role_name_of(agent)
    for name, document, statement in _pull_statements(iam, role):
        arns = _resources(statement)
        if {_repository(arn) for arn in arns} & {own, shared} != {own}:
            continue
        prefix = arns[0].partition(":repository/")[0]
        statement["Resource"] = [*arns, f"{prefix}:repository/{shared}"]
        iam.put_role_policy(RoleName=role, PolicyName=name, PolicyDocument=json.dumps(document))
        log(f"agent {agent.id}: its role pulls from the shared repository again")


def restore(workspace: WorkspaceContext, log: Log) -> list[str]:
    """Back to the shared repository, before going back to an older version: new builds go
    there, the platform's runtimes too, and the roles that need it and every boundary may
    pull from it again. What CodeBuild may push to is not taken back.
    Every step is done each time, so running it again completes what failed. Returns the
    agents that still run a version from their project's repository: an older version writes
    roles without it, so they are deployed again with this version first."""
    _require_no_blockers(workspace)
    merge_workspace_resources(workspace, {KEY_MODE: None})
    failed: list[str] = []

    def attempt(what: str, step: Callable[[], Any]) -> None:
        try:
            step()
        except Exception as exc:  # noqa: BLE001 — the others still get theirs
            message = str(exc) if isinstance(exc, RepositoryError) else agent_images.error_code(exc)
            log(f"FAILED {what}: {message}")
            failed.append(what)

    for key in installed(workspace):
        if workspace.resources.get(key) or workspace.resources.get(f"{key}_from"):
            attempt(PLATFORM_REPOS[key], lambda key=key: _move(workspace, key, None, log))
    for project_id in _projects(workspace):
        attempt(f"the boundary of project {project_id}", lambda project_id=project_id:
                set_boundary(workspace, project_id, shared=True, log=log))
    found = _image_agents(workspace)
    for agent in found:
        attempt(f"the role of agent {agent.id}",
                lambda agent=agent: _reopen_role(workspace, agent, log))
    if failed:
        raise RepositoryError(
            f"new builds go to the shared repository again, but {len(failed)} step(s) failed: "
            + "; ".join(failed) + ". Do not go back to an older version yet: run --restore again")
    log("done: new builds, roles and the platform's runtimes use the shared repository again")
    return [agent.id for agent in found if _runs_from_its_projects(workspace, agent)]


def _runs_from_its_projects(workspace: WorkspaceContext, agent: Agent) -> bool:
    if project_storage.isolated(agent.project_id):
        return False  # an older version knows the repository of an isolated project
    own = project_storage.project_repo_name(workspace, str(agent.project_id))
    try:
        return any(ref.repository == own for ref in agent_images.in_use(
            control_client(workspace), agent.resource_id,
            *agent_images.rollback_versions(agent)))
    except Exception:  # noqa: BLE001 — listed, so that somebody looks
        return True
