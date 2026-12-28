"""Which Skill files an agent may name.

`AgentSpec.skills` holds S3 prefixes. The backend packages what is under them with its own
credentials, and the agent's role is allowed to read them, so a prefix from a request is
only a name to look up, never a place to read:

* it has to be one Skill of this workspace, in the exact form the platform writes
  (`parse`). A parent, a wildcard, another bucket and another feature's files are not;
* the project has to be able to use that Skill (`check`). For `skills/` and
  `system-skills/` the Registry decides, by the rules its own list follows. An upload and an
  approved plan's copy belong to the projects `skill_paths` names.

**An entry is read once.** `parse` turns the string into a `SkillFiles`; whatever is looked
up, downloaded or granted afterwards comes from that object. A save stores `Checked.skills`,
the entries as `parse` understood them, and a deploy job does the same for settings from
before (`require_known`), so no later step sees the original text. Nothing trims, decodes or
completes an entry before it is parsed.

`check` runs wherever a spec is saved. `require_known` runs at the start of every deploy
job, whatever started it.
"""

import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project, project_context
from app.models.ledger import SpecSnapshot
from app.models.skill_path import EARLIER, MOVED, REGISTRY, SkillPath
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

BACKFILL_MARKER = "migration.skill_paths_v1:"  # + the workspace id
MAX_PATH_CHARS = 1024

# Only these characters: no space of any kind, nothing invisible, nothing encoded, no
# wildcard. ASCII, so two entries that look the same are the same.
_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
_FORMS = (
    ("registry", re.compile(rf"skills/(?P<name>{_SEGMENT})")),
    ("upload", re.compile(rf"agent-skills/{_SEGMENT}/(?P<name>{_SEGMENT})")),
    ("system", re.compile(rf"system-skills/(?P<name>{_SEGMENT})/{_SEGMENT}")),
    ("copy", re.compile(r"assistant-skills/(?P<name>[0-9a-f]{16})")),
)
_DIRECTORY = re.compile(r"[A-Za-z0-9._~@+=,/-]+")
_IN_REGISTRY = ("registry", "system")
# a record in one of these is on its way out: no agent takes the Skill up from it
_ENDED = ("DEPRECATED", "DELETING")


@dataclass(frozen=True)
class SkillFiles:
    kind: str  # registry | upload | system | copy
    name: str
    prefix: str  # no bucket, one trailing slash

    def uri(self, bucket: str) -> str:
        return f"s3://{bucket}/{self.prefix}"


@dataclass(frozen=True)
class Checked:
    skills: list[str]  # what to store in `spec.skills`
    prefixes: list[str]  # what to `remember`


def _invalid(path: Any) -> AppError:
    # ascii(): a space or an invisible character shows
    shown = ascii(str(path)[:200])
    return AppError(
        "agent.skill_path_invalid",
        f"{shown} is not a Skill of this workspace — pick one from the list, or upload it",
        {"path": shown}, status_code=422,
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
    bucket (which `entries` does not take from a Harness)."""
    if not isinstance(path, str) or len(path) > MAX_PATH_CHARS:
        raise _invalid(path)
    root = f"s3://{bucket}/"
    if bucket and path.startswith(root):
        files = from_key(path[len(root):])
        if files is None:
            raise _invalid(path)
        return files
    if _DIRECTORY.fullmatch(path) is None or ".." in path.split("/"):
        raise _invalid(path)
    return from_key(path)


def from_key(key: str) -> SkillFiles | None:
    key = key.removesuffix("/SKILL.md").removesuffix("/")
    for kind, form in _FORMS:
        if match := form.fullmatch(key):
            return SkillFiles(kind, match["name"], f"{key}/")
    return None


def entries(
    spec: Any, bucket: str | None, on_invalid: Callable[[AppError], None] | None = None,
) -> list[SkillFiles | str]:
    """What a spec (`AgentSpec` or its stored dict) names, each once and in order: Skills in
    S3, and directories of the agent's own file system as strings. A Harness reads an entry
    without a bucket from its own file system. ``on_invalid`` gets the entries that name
    neither and leaves them out; without it the first one is raised."""
    get = spec.get if isinstance(spec, dict) else lambda key: getattr(spec, key, None)
    harness = get("method") == "harness"
    found: dict[SkillFiles | str, None] = {}
    for path in get("skills") or []:
        if path == "":
            continue
        try:
            files = parse(path, bucket)
        except AppError as exc:
            if on_invalid is None:
                raise
            on_invalid(exc)
            continue
        found[path if files is None or (harness and not path.startswith("s3://"))
              else files] = None
    return list(found)


def named(
    spec: Any, bucket: str | None, on_invalid: Callable[[AppError], None] | None = None,
) -> list[SkillFiles]:
    """The Skills in S3 that a spec names (`entries`)."""
    return [e for e in entries(spec, bucket, on_invalid) if isinstance(e, SkillFiles)]


def _stored(found: list[SkillFiles | str], bucket: str | None) -> list[str]:
    return [e.uri(str(bucket)) if isinstance(e, SkillFiles) else e for e in found]


def bucket_of(workspace: WorkspaceContext) -> str | None:
    return (workspace.resources or {}).get("artifacts_bucket")


def check(
    db: Session, workspace: WorkspaceContext, spec: Any, *, project_id: str | None = None,
    creating: bool = False,
) -> Checked:
    """Every Skill named is one the project may use, else 422 / 404 / 409. The caller stores
    `Checked.skills` in place of what it was given, and calls `remember` with the prefixes
    together with its own write: nothing is written here, because the Registry is read when
    a Skill of it is named. A failed read refuses.

    ``creating``: only a Harness has a file system with Skills of its own, so for another
    method such an entry is a mistake. Agents that already have one keep it; it does
    nothing."""
    bucket = bucket_of(workspace)
    found = entries(spec, bucket)
    method = spec.get("method") if isinstance(spec, dict) else spec.method
    if creating and method != "harness":
        for entry in found:
            if isinstance(entry, str):
                raise _invalid(entry)
    files = [e for e in found if isinstance(e, SkillFiles)]
    if files:
        pid = project_id or current_project()
        known = known_prefixes(db, workspace.id, pid)
        for item in files:
            used = item.prefix in known
            verdict = registry_verdict(db, workspace, item, pid)
            if verdict is False and used:
                raise _other_project(item)
            if not (used if verdict is None else verdict):
                raise _not_found(item)
    return Checked(_stored(found, bucket), [item.prefix for item in files])


def require_known(db: Session, workspace: WorkspaceContext, agent: Any) -> None:
    """The check of a deploy job: every Skill of the agent's spec is one its project was
    given. Ledger only — the Registry was asked when the spec was saved. The spec then goes
    on with its entries as they were parsed. A preset's Skill is proven by its release pin
    (`system_agents.service.assert_job_release_pinned`)."""
    if agent.system_key:
        return
    bucket, spec = bucket_of(workspace), agent.spec or {}
    if not spec.get("skills"):
        return
    found = entries(spec, bucket)
    known = known_prefixes(db, workspace.id, agent.project_id)
    for item in found:
        if isinstance(item, SkillFiles) and item.prefix not in known:
            raise _not_found(item)
    if (stored := _stored(found, bucket)) != spec["skills"]:
        agent.spec = {**spec, "skills": stored}
        db.commit()


def known_prefixes(db: Session, workspace_id: str, project_id: str | None) -> set[str]:
    query = select(SkillPath.prefix).where(SkillPath.workspace_id == workspace_id)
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
    the ones it can be rolled back to, stay usable there, as they are now. The caller
    commits."""
    snapshots = db.scalars(select(SpecSnapshot.spec).where(SpecSnapshot.agent_id == agent.id))
    prefixes = {f.prefix for spec in (agent.spec, *snapshots)
                # what names no Skill is refused at the next deploy, there as here
                for f in named(spec or {}, bucket_of(workspace), on_invalid=lambda exc: None)}
    with project_context(None):
        db.execute(delete(SkillPath).where(
            SkillPath.workspace_id == workspace.id, SkillPath.project_id == to_project_id,
            SkillPath.source == MOVED, SkillPath.prefix.in_(prefixes)))
    db.add_all(SkillPath(workspace_id=workspace.id, project_id=to_project_id, prefix=prefix,
                         source=MOVED) for prefix in sorted(prefixes))


# ── the Registry ─────────────────────────────────────────────────────────────


def foreign_record_ids(db: Session, workspace_id: str, project_id: str | None) -> set[str]:
    """Skill records of another project, not shared with this one."""
    if project_id is None:
        return set()
    from app.routers.registry import _foreign_skill_ids  # import cycle

    return _foreign_skill_ids(db, workspace_id, project_id)


def _several_projects(db: Session, workspace_id: str) -> bool:
    from app.services import access

    return len(access.workspace_bindings(db, workspace_id)) > 1


def _unowned(db: Session, workspace_id: str, record_id: str) -> bool:
    from app.services import creators

    return creators.owner_project(
        db, workspace_id, creators.REGISTRY_SKILL, record_id) is None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _moved_at(
    db: Session, workspace_id: str, project_id: str | None, prefix: str,
) -> datetime | None:
    """When an administrator last moved an agent with these files into the project."""
    with project_context(None):
        at = db.scalars(select(SkillPath.created_at).where(
            SkillPath.workspace_id == workspace_id, SkillPath.project_id == project_id,
            SkillPath.source == MOVED, SkillPath.prefix == prefix,
        ).order_by(SkillPath.created_at.desc())).first()
    return _utc(at) if at is not None else None


def registry_verdict(
    db: Session, workspace: WorkspaceContext, files: SkillFiles, project_id: str | None,
) -> bool | None:
    """True: a record of these files that the project may use. False: only another
    project's. None: the Registry says nothing about them — not a Skill it keeps, or the
    record was deleted or deprecated (its files stay while an agent uses them), or this
    workspace has no Registry.

    A name can be registered again, so another project's record counts for a moved agent only
    if it is the one the agent was moved with. A record without an owner is everyone's once
    it is approved, like in the Registry's list: until then its owner may still be missing
    because it is being registered."""
    if files.kind not in _IN_REGISTRY:
        return None
    from app.services import registry_console

    try:
        records = registry_console.skill_records(workspace, files.name)
    except registry_console.RegistryUnavailableError:
        return None
    foreign = foreign_record_ids(db, workspace.id, project_id)
    theirs = False
    for record in records:
        try:
            recorded = parse(record.path, bucket_of(workspace))
        except AppError:
            continue
        if recorded is None or recorded.prefix != files.prefix:
            continue
        if record.record_id in foreign:
            moved = _moved_at(db, workspace.id, project_id, files.prefix)
            if moved is None or record.created_at is None or _utc(record.created_at) > moved:
                theirs = True
                continue
        elif (record.status != "APPROVED" and _several_projects(db, workspace.id)
                and _unowned(db, workspace.id, record.record_id)):
            continue
        if record.status not in _ENDED:
            return True
    return False if theirs else None


def claim(workspace: WorkspaceContext, s3: Any, prefix: str) -> None:
    """Before a Skill is registered: its folder is this project's to fill.

    The folder is named after the Skill, and files can be left in it from a deleted record of
    the same name because an agent still uses them. Another project's files must neither
    become part of the new Skill nor be written over, so the name is refused then (409
    `registry.skill_files_exist`). An empty folder is a new Skill: whoever could use the
    earlier one cannot use this one."""
    from app.core.db import SessionLocal

    pid = current_project()
    db = SessionLocal()
    try:
        if not _several_projects(db, workspace.id):
            return
        with project_context(None):
            users = set(db.scalars(select(SkillPath.project_id).where(
                SkillPath.workspace_id == workspace.id, SkillPath.prefix == prefix)))
            if s3.list_objects_v2(Bucket=bucket_of(workspace), Prefix=prefix,
                                  MaxKeys=1).get("Contents"):
                if users != {pid}:
                    raise AppError(
                        "registry.skill_files_exist",
                        "files of an earlier Skill with this name are still there — choose "
                        "another name",
                        {"name": prefix.split("/")[1]}, status_code=409,
                    )
                return
            db.execute(delete(SkillPath).where(
                SkillPath.workspace_id == workspace.id, SkillPath.prefix == prefix))
            db.commit()
    finally:
        db.close()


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
        used: set[tuple[str, str, str]] = set()
        came_along: dict[tuple[str, str, str], datetime] = {}  # → when

        def add(workspace_id: str | None, project_id: str | None, spec: Any,
                moved_at: datetime | None = None) -> None:
            if workspace_id not in buckets or not project_id or not isinstance(spec, dict):
                return
            for item in named(spec, buckets[workspace_id], on_invalid=lambda exc: None):
                key = (workspace_id, project_id, item.prefix)
                used.add(key)
                if moved_at is not None:
                    came_along[key] = max(moved_at, came_along.get(key, moved_at))

        owner = (agents.c.workspace_id, agents.c.project_id)
        for *place, spec in conn.execute(select(*owner, agents.c.spec)):
            add(*place, spec)
        for *place, spec, at, agent_id in conn.execute(
                select(*owner, snapshots.c.spec, snapshots.c.created_at, agents.c.id)
                .join(agents, agents.c.id == snapshots.c.agent_id)):
            back = moved.get(agent_id)
            add(*place, spec, moved_at=back if back is not None and at <= back else None)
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
        new = used - known
        for key in sorted(new):
            at = came_along.get(key)
            conn.execute(insert(SkillPath).values(
                workspace_id=key[0], project_id=key[1], prefix=key[2],
                source=MOVED if at else EARLIER, created_at=at or datetime.now(UTC)))
        for workspace_id in buckets:
            conn.execute(text(
                "INSERT INTO platform_settings (key, value, updated_by, updated_at)"
                " VALUES (:k, 'done', 'migration', :now)"),
                {"k": BACKFILL_MARKER + workspace_id, "now": _now_sql()})
    if new:
        logger.info("skill paths: recorded %d Skill(s) that agents already use", len(new))
    return len(new)
