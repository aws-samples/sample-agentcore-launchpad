"""Who may change the files of a Skill.

What an agent does is also what its Skills tell it to. The files of a registered Skill are
one folder, ``skills/<name>/``: every deploy packages what is there at that moment, and a
Managed Harness reads it when a session starts. So changing the files of a Skill an agent
uses is changing that agent, and takes what a redeploy of it takes: `may_redeploy`, for
**every** agent that uses the Skill, in whichever project. A Skill no agent uses is changed
by whoever may write in the project.

An agent uses a Skill when its settings name it, those of an older version it can be rolled
back to, those of a canary that runs, or those of a release on its way into this workspace
(`_Uses`). Uploads for one agent, presets and an approved plan's copies are in folders that
are never written twice, so nothing here is about them.

`editing` is the one way to write in the folder. It asks, and takes the Skill, in one
transaction of the ledger; saving an agent (`require_settled`) is refused until the files are
written. So either the change sees the agent, or the agent is saved after it. The ledger has
one writer at a time, which makes this hold without a lock of its own.

Another console on the same AWS account shares the bucket. Its agents are not in this ledger,
and nobody here could say who may deploy them.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

from fastapi import Request
from sqlalchemy import Text, cast, delete, select
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent, Promotion, ReleaseBundle, SpecSnapshot, User, Workspace
from app.models.skill_path import SkillEdit
from app.services import access, skill_paths
from app.services.spec_view import REDEPLOY
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

ASK_DEPLOYER, ASK_ADMIN = "deployer", "admin"
UNOWNED = ""  # the record of a Skill that belongs to no project
# far longer than writing the largest Skill takes: one that is older was cut off
_TAKEN_FOR = timedelta(minutes=15)
_STUDIO = "studio"


@dataclass(frozen=True)
class _Agent:
    """An agent that uses a Skill, or the one a release will make."""

    id: str
    name: str
    project_id: str | None
    system_key: str | None = None
    created_by: str | None = None


@dataclass(frozen=True)
class Lock:
    """Why somebody may not change a Skill. ``agents``: those they see, by name; ``others``:
    there are some they do not see; ``ask``: who may."""

    agents: list[str]
    others: bool
    ask: str


class SkillInUseError(AppError):
    def __init__(self, name: str, lock: Lock):
        seen = ", ".join(lock.agents)
        users = (f"{seen} and agents you cannot see" if seen and lock.others
                 else seen or "agents you cannot see")
        whom = ("an administrator" if lock.ask == ASK_ADMIN else
                "somebody who may deploy all of them (a developer or the owner of their "
                "project), or an administrator")
        super().__init__(
            "registry.skill_in_use",
            f"Skill '{name}' is used by {users}. Changing its files changes what those agents "
            f"do, so it takes the permission to deploy them: ask {whom}. A Skill of your own "
            "under another name is not affected.",
            {"skill": name, **asdict(lock)}, status_code=403,
        )


# ── for whom ─────────────────────────────────────────────────────────────────


class Editor:
    """The person a change is made for. ``NOBODY`` (what a caller gets that names none) is
    work of the platform's own: it changes only what no agent uses."""

    NOBODY: ClassVar[Editor]

    def __init__(self, identity: Any = None, scope: Any = None):
        self._identity, self._scope = identity, scope  # of the workspace
        self._projects: dict[tuple[str, str], Any] = {}
        self._viewers: dict[str | None, Any] = {}

    @classmethod
    def of_request(cls, request: Request) -> Editor:
        from app.routers.auth import require_identity  # import cycle
        from app.routers.workspaces import require_workspace

        return cls(require_identity(request), require_workspace(request))

    @classmethod
    def of_principal(cls, db: Session, principal: str | None, workspace_id: str | None) -> Editor:
        """Who queued a job, as they are now; nobody once the account is gone."""
        from app.assistant.principal import CONFIG_ADMIN, LOCAL_OPERATOR
        from app.core.config import get_settings
        from app.routers import auth, workspaces
        from app.services.workspace import workspace_context

        row = db.get(Workspace, workspace_id or "")
        if row is None or not principal:
            return cls.NOBODY
        if principal == (CONFIG_ADMIN if auth.enabled() else LOCAL_OPERATOR):
            identity = auth.Identity(get_settings().auth_username, auth.ROLE_ADMIN)
        else:
            user = db.get(User, principal.removeprefix("user:"))
            if user is None or not auth.may_sign_in(user):
                return cls.NOBODY
            identity = auth.identity_of(user)
        try:
            workspaces.authorized_workspace(db, identity, row.id)
        except AppError:
            return cls.NOBODY
        return cls(identity, workspaces.WorkspaceScope(row.id, row, workspace_context(row)))

    @property
    def is_admin(self) -> bool:
        return self._identity is not None and self._identity.is_admin

    def _project(self, db: Session, project_id: str, method: str) -> Any:
        """The project as `X-Project` would give it to them, or None."""
        key = (project_id, method)
        if key not in self._projects:
            try:
                self._projects[key] = access.resolve_project(
                    db, self._identity, self._scope.id, project_id, method)
            except AppError:  # not a member, archived, no longer in the workspace
                self._projects[key] = None
        return self._projects[key]

    def sees(self, db: Session, agent: Any) -> bool:
        """The agent is in a list of theirs."""
        from app.services.agent_access import agent_visible
        from app.services.visibility import Viewer

        if self._identity is None:
            return False
        project = None
        if agent.project_id is not None:
            project = self._project(db, agent.project_id, "GET")
            if project is None:
                return False
        elif not agent.system_key:
            return self.is_admin
        if agent.project_id not in self._viewers:
            self._viewers[agent.project_id] = Viewer.of(self._identity, self._scope.row, project)
        return agent_visible(db, self._viewers[agent.project_id], agent)

    def may_redeploy(self, db: Session, agent: Any) -> bool:
        """``POST /api/agents/{id}/redeploy`` would take their request: the permission and the
        production rule of that route (`route_policy`), in the agent's own project, for an
        agent they see. A preset is re-published by administrators."""
        from app.core.route_policy import passes  # import cycle

        if self.is_admin:
            return True
        if self._identity is None or agent.system_key or agent.project_id is None:
            return False
        project = self._project(db, agent.project_id, REDEPLOY[0])
        return (project is not None and passes(self._identity, self._scope, project, *REDEPLOY)
                and self.sees(db, agent))

    def whom_to_ask(self, blocking: Iterable[_Agent]) -> str:
        from app.core.route_policy import is_production

        if any(a.system_key for a in blocking) or (
                self._scope is not None and is_production(self._scope)):
            return ASK_ADMIN
        return ASK_DEPLOYER


Editor.NOBODY = Editor()


def require_editor(request: Request) -> Editor:
    """FastAPI dependency: the caller, as somebody who may change Skills."""
    return Editor.of_request(request)


# ── which agents ─────────────────────────────────────────────────────────────


class _Uses:
    """The agents of a workspace that use a Skill and that ``editor`` may not redeploy. They
    are told apart first: reading every version of every agent is for whom it may matter.
    ``project_id``: where a Skill would be registered. ``name``: only what mentions this Skill
    is read."""

    def __init__(self, db: Session, workspace: WorkspaceContext, editor: Editor, *,
                 project_id: str | None = None, name: str | None = None):
        self._db, self._workspace, self._editor = db, workspace, editor
        self._project_id = project_id
        self._bucket = skill_paths.bucket_of(workspace)
        self._named: dict[str, dict[str, _Agent]] = defaultdict(dict)  # by folder
        self._in_code: dict[str, dict[str, _Agent]] = defaultdict(dict)  # by name
        self._foreign: dict[str | None, set[str]] = {}
        if editor.is_admin:
            return
        self._agents(name)
        self._releases()

    def _agents(self, name: str | None) -> None:
        from app.optimization.models import RuntimeCanary

        live = [_Agent(*row) for row in self._db.execute(select(
            Agent.id, Agent.name, Agent.project_id, Agent.system_key, Agent.created_by,
        ).where(Agent.workspace_id == self._workspace.id, Agent.status != "deleted"))]
        blocking = {a.id: a for a in live if not self._editor.may_redeploy(self._db, a)}
        if not blocking:
            return
        for owner, stored, spec, *also in (
            (Agent.id, Agent.spec, Agent.spec),
            (SpecSnapshot.agent_id, SpecSnapshot.spec, SpecSnapshot.spec),
            (RuntimeCanary.champion_agent_id, RuntimeCanary.artifacts,
             RuntimeCanary.artifacts["edited_spec"], RuntimeCanary.status == "running"),
        ):
            where = [owner.in_(blocking), *also]
            if name is not None:  # the text of a spec holds the name however it names the Skill
                where.append(cast(stored, Text).contains(name, autoescape=True))
            for agent_id, method, skills in self._db.execute(
                    select(owner, spec["method"], spec["skills"]).where(*where).distinct()):
                self._add(blocking[agent_id], {"method": method, "skills": skills})
            for agent_id, code in self._db.execute(select(owner, spec["code"]).where(
                    *where, spec["method"].as_string() == _STUDIO).distinct()):
                self._add(blocking[agent_id], {"method": _STUDIO, "code": code})

    def _releases(self) -> None:
        """A release reads the Skill when it runs: the one the target's mapping names then."""
        from app.services import resource_mapping
        from app.services.promotion import STATUS_APPROVED, STATUS_PENDING
        from app.services.promotion_exec import STATUS_EXECUTING

        for promotion, bundle in self._db.execute(
            select(Promotion, ReleaseBundle)
            .join(ReleaseBundle, ReleaseBundle.id == Promotion.bundle_id)
            .where(Promotion.target_workspace_id == self._workspace.id, Promotion.status.in_(
                (STATUS_PENDING, STATUS_APPROVED, STATUS_EXECUTING)))
        ).all():
            target = self._db.execute(select(
                Agent.id, Agent.name, Agent.project_id, Agent.system_key, Agent.created_by,
            ).where(Agent.workspace_id == self._workspace.id, Agent.name == bundle.agent_name,
                    Agent.status != "deleted")).first()
            agent = _Agent(*target) if target else _Agent(
                f"promotion:{promotion.id}", bundle.agent_name, promotion.project_id)
            if self._editor.may_redeploy(self._db, agent):
                continue
            named = {key: (bundle.spec or {}).get(key) for key in ("method", "skills", "code")}
            with project_context(promotion.project_id):
                self._add(agent, resource_mapping.resolve_spec(
                    self._db, named, source_workspace_id=bundle.workspace_id,
                    target_workspace_id=self._workspace.id).spec)

    def _add(self, agent: _Agent, spec: dict[str, Any]) -> None:
        # an entry that names no Skill is packaged by no deploy
        for files in skill_paths.named(spec, self._bucket, on_invalid=lambda exc: None):
            self._named[files.prefix][agent.id] = agent
        if spec.get("method") == "harness":
            # but one published before entries were checked may read a part of a folder
            for entry in spec.get("skills") or []:
                key = str(entry).removeprefix(f"s3://{self._bucket}/")
                if key != entry and key.startswith("skills/"):
                    self._named[_folder(key.split("/")[1])][agent.id] = agent
        for name in _names_in_code(spec):
            self._in_code[name][agent.id] = agent

    def _given(self, agent: _Agent, record_id: str | None) -> bool:
        """A name in code is looked up in the Registry by each deploy, which takes no record
        of another project. None: a record that is about to be registered."""
        pid = agent.project_id
        if record_id is None:
            return None in (pid, self._project_id) or pid == self._project_id
        if pid not in self._foreign:
            self._foreign[pid] = skill_paths.foreign_record_ids(
                self._db, self._workspace.id, pid)
        return record_id not in self._foreign[pid]

    def lock(self, name: str, record_id: str | None) -> Lock | None:
        found = {**self._named.get(_folder(name), {}), **{
            agent_id: agent for agent_id, agent in self._in_code.get(name, {}).items()
            if self._given(agent, record_id)}}
        if not found:
            return None
        seen = [a.name for a in found.values() if self._editor.sees(self._db, a)]
        return Lock(sorted(set(seen)), len(seen) < len(found),
                    self._editor.whom_to_ask(found.values()))


def _folder(name: str) -> str:
    return f"skills/{name}/"


def _names_in_code(spec: dict[str, Any]) -> list[str]:
    """The Skills the code of a Studio agent opens, by name."""
    from app.deployer.zip_runtime import extract_skill_names  # import cycle

    code = spec.get("code") if spec.get("method") == _STUDIO else None
    return extract_skill_names(code) if isinstance(code, str) else []


# ── asking ───────────────────────────────────────────────────────────────────


def locks(
    workspace: WorkspaceContext, editor: Editor, skills: Iterable[tuple[str, str]],
) -> dict[str, Lock]:
    """For ``(name, record id)`` of Skills: why the caller may not change them, by record id;
    those they may are left out."""
    skills = list(skills)
    if not skills or editor.is_admin:
        return {}
    with SessionLocal() as db, project_context(None):
        uses = _Uses(db, workspace, editor)
        found = {record_id: uses.lock(name, record_id) for name, record_id in skills}
    return {record_id: lock for record_id, lock in found.items() if lock is not None}


def _refuse(db: Session, workspace: WorkspaceContext, name: str, editor: Editor,
            record_id: str | None, project_id: str | None) -> None:
    lock = _Uses(db, workspace, editor, project_id=project_id, name=name).lock(name, record_id)
    if lock is not None:
        raise SkillInUseError(name, lock)


def require_editable(
    workspace: WorkspaceContext, name: str, editor: Editor, *, record_id: str | None,
) -> None:
    """403 `registry.skill_in_use`, before work that is only worth doing for a change that
    will be made. `editing` asks again."""
    pid = current_project()
    with SessionLocal() as db, project_context(None):
        _refuse(db, workspace, name, editor, record_id, pid)


@contextmanager
def editing(
    workspace: WorkspaceContext, name: str, editor: Editor, *, record_id: str | None,
) -> Iterator[None]:
    """Around every write in ``skills/<name>/``. 403 `registry.skill_in_use` unless
    ``editor`` may redeploy every agent that uses the Skill; no agent is saved with it until
    the block ends. ``record_id``: the record whose files they are; None to register one in
    the current project, `UNOWNED` for one of no project."""
    pid = current_project()
    with SessionLocal() as db, project_context(None):
        taken = SkillEdit(workspace_id=workspace.id, prefix=_folder(name))
        db.add(taken)
        # the first write of the transaction: from here on nobody else's is committed, and
        # what was before is read below
        db.flush()
        _refuse(db, workspace, name, editor, record_id, pid)
        db.commit()
        taken_id = taken.id
    try:
        yield
    finally:
        _free(SkillEdit.id == taken_id)


def _free(*where: Any) -> None:
    try:
        with SessionLocal() as db, project_context(None):
            db.execute(delete(SkillEdit).where(*where))
            db.commit()
    except Exception:  # noqa: BLE001 - the files are written; the row ends by its age
        logger.warning("a finished change of a Skill is still marked", exc_info=True)


def forget_unfinished() -> None:
    """At startup: only a request or job of this process can be changing a Skill."""
    _free()


def require_settled(db: Session, workspace_id: str | None, spec: dict[str, Any]) -> None:
    """In the transaction that saves an agent with ``spec``: 409 `agent.skill_changing` while
    the files of a Skill it names are being changed."""
    workspace = db.get(Workspace, workspace_id or "")
    bucket = (workspace.resources or {}).get("artifacts_bucket") if workspace else None
    folders = {f.prefix for f in skill_paths.named(spec, bucket, on_invalid=lambda exc: None)}
    folders |= {_folder(name) for name in _names_in_code(spec)}
    if not folders:
        return
    with project_context(None):
        # a write, whether or not it finds a row: a change that starts now waits for this
        # transaction, and then sees the agent
        db.execute(delete(SkillEdit).where(SkillEdit.created_at < datetime.now(UTC) - _TAKEN_FOR)
                   .execution_options(synchronize_session=False))
        changing = db.scalars(select(SkillEdit.prefix).where(
            SkillEdit.workspace_id == workspace_id, SkillEdit.prefix.in_(folders))).first()
    if changing is not None:
        name = changing.split("/")[1]
        raise AppError(
            "agent.skill_changing",
            f"the files of Skill '{name}' are being changed right now — try again in a moment",
            {"skill": name}, status_code=409,
        )
