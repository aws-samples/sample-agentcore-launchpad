"""Which Skill files an agent may name.

`AgentSpec.skills` holds S3 prefixes. The backend packages what is under them with its own
credentials, and the agent's role is allowed to read them, so a prefix from a request is
only a name to look up, never a place to read:

* it has to be one Skill of this workspace, in the exact form the platform writes
  (`parse`). A parent, a wildcard, another bucket and another feature's files are not;
* the project has to be able to use that Skill (`check`). For `skills/` and
  `system-skills/` the Registry decides, by the rules its own list follows. An upload and an
  approved plan's copy belong to the projects `skill_paths` names.

`check` runs wherever a spec is saved. `require_known` runs at the start of every deploy
job, whatever started it. Packaging and the role policy call `parse` once more.
"""

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.core.iam_literals import is_iam_literal
from app.core.project_scope import current_project, project_context
from app.models.ledger import SpecSnapshot
from app.models.skill_path import EARLIER, MOVED, REGISTRY, SkillPath
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

BACKFILL_MARKER = "migration.skill_paths_v1:"  # + the workspace id
MAX_PATH_CHARS = 1024

_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_FORMS = (
    ("registry", re.compile(rf"skills/(?P<name>{_SEGMENT})")),
    ("upload", re.compile(rf"agent-skills/{_SEGMENT}/(?P<name>{_SEGMENT})")),
    ("system", re.compile(rf"system-skills/(?P<name>{_SEGMENT})/{_SEGMENT}")),
    ("copy", re.compile(r"assistant-skills/(?P<name>[0-9a-f]{16})")),
)
_IN_REGISTRY = ("registry", "system")
# a record in one of these is on its way out: no agent takes the Skill up from it
_ENDED = ("DEPRECATED", "DELETING")


@dataclass(frozen=True)
class SkillFiles:
    kind: str  # registry | upload | system | copy
    name: str
    prefix: str  # no bucket, one trailing slash


def _invalid(path: Any) -> AppError:
    return AppError(
        "agent.skill_path_invalid",
        f"{str(path)[:200]!r} is not a Skill of this workspace — pick one from the list, or "
        "upload it",
        {"path": str(path)[:200]}, status_code=422,
    )


def _not_found(files: SkillFiles) -> NotFoundError:
    # the same for a Skill of another project and one that does not exist
    return NotFoundError(
        "agent.skill_not_found",
        f"Skill '{files.name}' is not available in this project — pick one from the list, or "
        "upload it again",
        {"skill": files.name},
    )


def _other_project(files: SkillFiles) -> AppError:
    # only for a Skill the project's agents already have: nothing new is told
    return AppError(
        "agent.skill_other_project",
        f"Skill '{files.name}' is registered by another project, so this agent cannot be "
        "deployed with it. Remove it from the agent, or ask that project for its files and "
        "upload your own copy. The running version is not affected.",
        {"skill": files.name}, status_code=409,
    )


def parse(path: str, bucket: str | None) -> SkillFiles | None:
    """The Skill an entry of `spec.skills` names, in the workspace whose artifacts bucket is
    ``bucket``; 422 `agent.skill_path_invalid` for anything else. None for a directory of
    the agent's own file system: it names nothing in S3, so nothing is packaged and no
    permission is given for it. An older spec may name the `SKILL.md`, or leave out the
    bucket (which `named` does not take from a Harness)."""
    if not isinstance(path, str) or len(path) > MAX_PATH_CHARS:
        raise _invalid(path)
    if not path.strip():
        return None
    if not is_iam_literal(path):
        raise _invalid(path)
    if "://" not in path:
        if ".." in path.split("/"):
            raise _invalid(path)
        return from_key(path)
    root = f"s3://{bucket}/"
    if not bucket or not path.startswith(root) or (files := from_key(path[len(root):])) is None:
        raise _invalid(path)
    return files


def from_key(key: str) -> SkillFiles | None:
    key = key.removesuffix("/SKILL.md").removesuffix("/")
    for kind, form in _FORMS:
        if match := form.fullmatch(key):
            return SkillFiles(kind, match["name"], f"{key}/")
    return None


def named(spec: Any, bucket: str | None) -> list[SkillFiles]:
    """The Skills in S3 that a spec (`AgentSpec` or its stored dict) names, each once. A
    Harness reads an entry without a bucket from its own file system."""
    get = spec.get if isinstance(spec, dict) else lambda key: getattr(spec, key, None)
    harness = get("method") == "harness"
    found: dict[SkillFiles, None] = {}
    for path in get("skills") or []:
        files = parse(path, bucket)
        if files is not None and not (harness and "://" not in path):
            found[files] = None
    return list(found)


def _bucket(workspace: WorkspaceContext) -> str | None:
    return (workspace.resources or {}).get("artifacts_bucket")


def check(
    db: Session, workspace: WorkspaceContext, spec: Any, *, project_id: str | None = None,
) -> list[str]:
    """Every Skill named is one the project may use, else 422 / 404 / 409. Returns their prefixes
    for `remember`, which the caller calls together with its own write: nothing is written
    here, because the Registry is read when a Skill of it is named. A failed read refuses."""
    files = named(spec, _bucket(workspace))
    if not files:
        return []
    pid = project_id or current_project()
    known = known_prefixes(db, workspace.id, pid)
    moved = known_prefixes(db, workspace.id, pid, source=MOVED)
    foreign = foreign_record_ids(db, workspace.id, pid)
    for item in files:
        used = item.prefix in known
        verdict = (registry_verdict(workspace, item, foreign)
                   if item.kind in _IN_REGISTRY and item.prefix not in moved else None)
        if verdict is False and used:
            raise _other_project(item)
        if not (used if verdict is None else verdict):
            raise _not_found(item)
    return [item.prefix for item in files]


def require_known(db: Session, workspace: WorkspaceContext, agent: Any) -> None:
    """The check of a deploy job: every Skill of the agent's spec is one its project was
    given. Ledger only — the Registry was asked when the spec was saved. A preset's Skill is
    proven by its release pin (`system_agents.service.assert_job_release_pinned`)."""
    if agent.system_key:
        return
    files = named(agent.spec or {}, _bucket(workspace))
    if not files:
        return
    known = known_prefixes(db, workspace.id, agent.project_id)
    for item in files:
        if item.prefix not in known:
            raise _not_found(item)


def known_prefixes(
    db: Session, workspace_id: str, project_id: str | None, *, source: str | None = None,
) -> set[str]:
    query = select(SkillPath.prefix).where(SkillPath.workspace_id == workspace_id)
    if source is not None:
        query = query.where(SkillPath.source == source)
    if project_id is not None:
        query = query.where(SkillPath.project_id == project_id)
    with project_context(None):
        return set(db.scalars(query))


def remember(
    db: Session, workspace_id: str, project_id: str | None, prefixes: Iterable[str],
    source: str = REGISTRY,
) -> None:
    """Record that a project may use these prefixes; the caller commits."""
    prefixes = list(prefixes)
    if project_id is None or not prefixes:
        return
    known = known_prefixes(db, workspace_id, project_id)
    for prefix in dict.fromkeys(prefixes):
        if prefix not in known:
            db.add(SkillPath(workspace_id=workspace_id, project_id=project_id,
                             prefix=prefix, source=source))


def move(db: Session, workspace: WorkspaceContext, agent: Any, to_project_id: str) -> None:
    """An administrator moves an agent to another project: the Skills of its settings, also
    the ones it can be rolled back to, stay usable there. The caller commits."""
    snapshots = db.scalars(select(SpecSnapshot.spec).where(SpecSnapshot.agent_id == agent.id))
    prefixes: dict[str, None] = {}
    for spec in (agent.spec, *snapshots):
        try:
            prefixes.update(dict.fromkeys(f.prefix for f in named(spec or {}, _bucket(workspace))))
        except AppError:
            continue  # refused at the next deploy, there as here
    moved = known_prefixes(db, workspace.id, to_project_id, source=MOVED)
    db.add_all(SkillPath(workspace_id=workspace.id, project_id=to_project_id, prefix=prefix,
                         source=MOVED) for prefix in prefixes if prefix not in moved)


# ── the Registry ─────────────────────────────────────────────────────────────


def foreign_record_ids(db: Session, workspace_id: str, project_id: str | None) -> set[str]:
    """Skill records of another project, not shared with this one."""
    if project_id is None:
        return set()
    from app.routers.registry import _foreign_skill_ids  # import cycle

    return _foreign_skill_ids(db, workspace_id, project_id)


def registry_verdict(
    workspace: WorkspaceContext, files: SkillFiles, foreign: set[str],
) -> bool | None:
    """True: a record of these files that the project sees. False: only another project's.
    None: the Registry says nothing about them — the record was deleted or deprecated (its
    files stay while an agent uses them), or this workspace has no Registry."""
    from app.services import registry_console

    try:
        records = registry_console.skill_records(workspace, files.name)
    except registry_console.RegistryUnavailableError:
        return None
    theirs = False
    for record_id, status, path in records:
        try:
            recorded = parse(path, _bucket(workspace))
        except AppError:
            continue
        if recorded is None or recorded.prefix != files.prefix:
            continue
        if record_id in foreign:
            theirs = True
        elif status not in _ENDED:
            return True
    return False if theirs else None


# ── once: what agents used before `skill_paths` existed ──────────────────────


def backfill(bind: Any) -> int:
    """Give each project the Skills its agents already use, so that they can be deployed and
    rolled back as before. Runs once per workspace (`BACKFILL_MARKER`): later rows are only
    written by a check that passed. A workspace whose bucket is not known yet waits for the
    start at which it is. Entries that name no Skill are left out."""
    from sqlalchemy import insert, text

    from app.core.db import Base, _now_sql

    tables = Base.metadata.tables
    workspaces, agents, snapshots = (tables[t] for t in (
        "workspaces", "agents", "spec_snapshots"))
    conversations, mappings = tables["assistant_conversations"], tables["resource_mappings"]
    bindings, settings = tables["project_workspaces"], tables["platform_settings"]
    audit = tables["audit_events"]
    with bind.begin() as conn:
        done = set(conn.scalars(select(settings.c.key).where(
            settings.c.key.startswith(BACKFILL_MARKER, autoescape=True))))
        buckets = {wid: resources["artifacts_bucket"]
                   for wid, resources in conn.execute(
                       select(workspaces.c.id, workspaces.c.resources))
                   if (resources or {}).get("artifacts_bucket")
                   and BACKFILL_MARKER + wid not in done}
        if not buckets:
            return 0
        rows = SkillPath.__table__.c
        known = {tuple(row) for row in conn.execute(
            select(rows.workspace_id, rows.project_id, rows.prefix))}
        # `agent:<id> project:<from>->project:<to>`, written by every move; what the agent
        # used until then was moved with it, what it was given afterwards was not
        moved: dict[str, Any] = {}
        for target, at in conn.execute(select(audit.c.target, audit.c.created_at).where(
                audit.c.action == "project.transfer").order_by(audit.c.created_at)):
            moved[str(target).split(" ", 1)[0].removeprefix("agent:")] = at
        used: dict[tuple[str, str, str], str] = {}

        def add(workspace_id: str | None, project_id: str | None, spec: Any,
                came_along: bool = False) -> None:
            if workspace_id not in buckets or not project_id or not isinstance(spec, dict):
                return
            for path in spec.get("skills") or []:
                try:
                    files = named({**spec, "skills": [path]}, buckets[workspace_id])
                except AppError:
                    continue
                for item in files:
                    key = (workspace_id, project_id, item.prefix)
                    if came_along:
                        used[key] = MOVED
                    used.setdefault(key, EARLIER)

        owner = (agents.c.workspace_id, agents.c.project_id)
        for *place, spec in conn.execute(select(*owner, agents.c.spec)):
            add(*place, spec)
        for *place, spec, at, agent_id in conn.execute(
                select(*owner, snapshots.c.spec, snapshots.c.created_at, agents.c.id)
                .join(agents, agents.c.id == snapshots.c.agent_id)):
            add(*place, spec, came_along=agent_id in moved and at <= moved[agent_id])
        # uploads kept by a plan that is not approved yet
        for workspace_id, project_id, sources in conn.execute(select(
                conversations.c.workspace_id, conversations.c.project_id,
                conversations.c.preparation_sources)):
            add(workspace_id, project_id, {"skills": [
                s.get("path") for s in sources or [] if isinstance(s, dict)]})
        # what a release into this workspace will use; a default serves every project
        for workspace_id, project_id, path in conn.execute(select(
                mappings.c.workspace_id, mappings.c.project_id, mappings.c.resource_id)
                .where(mappings.c.kind == "skill")):
            targets = [project_id] if project_id else conn.scalars(select(
                bindings.c.project_id).where(bindings.c.workspace_id == workspace_id)).all()
            for target in targets:
                add(workspace_id, target, {"skills": [path]})
        new = {key: source for key, source in used.items() if key not in known}
        for (workspace_id, project_id, prefix), source in new.items():
            conn.execute(insert(SkillPath).values(
                workspace_id=workspace_id, project_id=project_id, prefix=prefix,
                source=source))
        for workspace_id in buckets:
            conn.execute(text(
                "INSERT INTO platform_settings (key, value, updated_by, updated_at)"
                " VALUES (:k, 'done', 'migration', :now)"),
                {"k": BACKFILL_MARKER + workspace_id, "now": _now_sql()})
    if new:
        logger.info("skill paths: recorded %d Skill(s) that agents already use", len(new))
    return len(new)
