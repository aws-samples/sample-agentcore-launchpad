#!/usr/bin/env python
"""List the agents whose Skills are not their project's, or whose role reads too much.

    cd backend && uv run python scripts/check_agent_skill_paths.py                 # everything
    uv run python scripts/check_agent_skill_paths.py --ledger-only                 # no AWS call

Read-only: the ledger is opened so that a write fails, and AWS is only asked for Registry
records (`ListRegistryRecords`, `GetRegistryRecord`) and for the inline policies of the
agents' own roles (`ListRolePolicies`, `GetRolePolicy`). Run it with the backend's
environment and configuration, once the new version has started (its first start records
which Skills each project already uses). The service may stay up.

One line per agent: workspace id, agent id, reasons. No names, no paths.

    path_invalid        an entry is not one Skill of this workspace (a parent folder, a
                        wildcard, another bucket, another feature's files)
    other_project       a Skill the Registry gives to another project only (not listed for an
                        agent an administrator moved with it)
    not_recorded        an uploaded or copied Skill that no record gives to its project
    shared_upload       an upload that agents of several projects use: fine if somebody copied
                        the agent, otherwise look at who uploaded it
    role_wildcard       its role's policy holds a resource wider than one Skill, or another
                        value with a wildcard or variable that the platform did not write
    record_gone         only a note: the Registry has no live record of the Skill any more;
                        its files stay while an agent uses them
    registry_unreadable / role_unreadable    could not be checked: run it again

`path_invalid`, `other_project` and `not_recorded` are refused at the next deploy. Until then
the package and the role stay as they were deployed: remove the entry (or, for `other_project`,
upload a copy of the Skill instead) and deploy the agent again, or delete the agent.

Exit code: 0 nothing to look at, 1 at least one agent listed (notes alone do not count),
2 something could not be checked.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import event, inspect, select

from app.core.db import SessionLocal, engine
from app.core.errors import AppError, is_not_found
from app.core.iam_literals import is_iam_literal
from app.core.project_scope import project_context
from app.models.ledger import Agent
from app.models.skill_path import MOVED, SkillPath
from app.services import agent_iam, skill_paths
from app.services.agentcore.filesystem_kinds import SOURCE_SID_VAR
from app.services.runtime_discovery import DISCOVERED_METHOD
from app.services.workspace import WorkspaceContext, context_for_workspace

NOTES = {"record_gone"}
UNCHECKED = {"registry_unreadable", "role_unreadable"}
ORDER = ("path_invalid", "other_project", "not_recorded", "shared_upload", "role_wildcard",
         "registry_unreadable", "role_unreadable", "record_gone")

# resources that name one thing a spec chose: nothing after the marker may be a pattern
_CHOSEN = re.compile(
    r":(?:memory|knowledge-base|inference-profile|gateway|repository|agent-context)/(?P<id>.+)$"
    r"|/(?:oauth2|apikey)credentialprovider/(?P<name>.+)$")
_PLATFORM_CHOSEN = ("harness-*",)  # the AWS-owned image of a Harness in a VPC


def read_only() -> None:
    @event.listens_for(engine, "connect")
    def _query_only(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA query_only = ON")


def skill_reasons(
    db: Any, workspace: WorkspaceContext, agent: Agent, *, ask_registry: bool,
    upload_projects: dict[tuple[str, str], set[str]],
) -> set[str]:
    bucket = (workspace.resources or {}).get("artifacts_bucket")
    known = skill_paths.known_prefixes(db, workspace.id, agent.project_id)
    moved = skill_paths.known_prefixes(db, workspace.id, agent.project_id, source=MOVED)
    foreign = skill_paths.foreign_record_ids(db, workspace.id, agent.project_id)
    reasons: set[str] = set()
    spec = agent.spec or {}
    for path in spec.get("skills") or []:
        try:
            found = skill_paths.named({**spec, "skills": [path]}, bucket)
        except AppError:
            reasons.add("path_invalid")
            continue
        for files in found:
            if files.kind in ("registry", "system"):
                if not ask_registry or files.prefix in moved:
                    continue
                try:
                    verdict = skill_paths.registry_verdict(workspace, files, foreign)
                except Exception:  # noqa: BLE001 — reported, never raised
                    reasons.add("registry_unreadable")
                    continue
                if verdict is not True:
                    reasons.add("record_gone" if verdict is None else "other_project")
                if verdict is None and files.prefix not in known:
                    reasons.add("not_recorded")
                continue
            if files.prefix not in known:
                reasons.add("not_recorded")
            if files.kind == "upload" and \
                    len(upload_projects.get((workspace.id, files.prefix), ())) > 1:
                reasons.add("shared_upload")
    return reasons


def _one_skill(pattern: str) -> bool:
    return pattern.endswith("/*") and skill_paths.from_key(pattern[:-1]) is not None


def _too_wide(resource: str, statement: dict[str, Any], bucket: str | None) -> bool:
    arn, _, rest = resource.partition(":s3:::")
    if rest and arn.startswith("arn:"):
        target, slash, key = rest.partition("/")
        if bucket and target == bucket:
            if slash:
                return not _one_skill(key)
            prefixes = (statement.get("Condition") or {}).get("StringLike", {}).get(
                "s3:prefix") or []
            prefixes = [prefixes] if isinstance(prefixes, str) else prefixes
            return not prefixes or not all(_one_skill(p) for p in prefixes)
        # a storage mount: the platform ends the prefix with `*` and adds the session id
        return not is_iam_literal(rest.removesuffix("*").replace(SOURCE_SID_VAR, ""))
    chosen = _CHOSEN.search(resource)
    value = chosen and (chosen["id"] or chosen["name"])
    return bool(value) and value not in _PLATFORM_CHOSEN and not is_iam_literal(value)


def policy_is_too_wide(document: dict[str, Any], bucket: str | None) -> bool:
    for statement in document.get("Statement") or []:
        if statement.get("Effect") != "Allow":
            continue
        resources = statement.get("Resource") or []
        for resource in [resources] if isinstance(resources, str) else resources:
            if _too_wide(resource, statement, bucket):
                return True
    return False


def role_reasons(iam: Any, workspace: WorkspaceContext, agent: Agent) -> set[str]:
    name = agent_iam.role_name_for(agent.name, agent.id)
    bucket = (workspace.resources or {}).get("artifacts_bucket")
    try:
        for policy in iam.list_role_policies(RoleName=name).get("PolicyNames") or []:
            document = iam.get_role_policy(RoleName=name, PolicyName=policy)["PolicyDocument"]
            if policy_is_too_wide(document, bucket):
                return {"role_wildcard"}
    except Exception as exc:  # noqa: BLE001 — reported, never raised
        # an agent on the shared role, or never deployed, has none of its own
        return set() if is_not_found(exc) else {"role_unreadable"}
    return set()


def check(*, aws: bool, out: Callable[[str], None] = print) -> int:
    db = SessionLocal()
    try:
        with project_context(None):
            if "skill_paths" not in inspect(db.connection()).get_table_names():
                out("this ledger has no skill_paths table: start the new version first")
                return 2
            agents = list(db.scalars(select(Agent).where(
                Agent.status != "deleted", Agent.system_key.is_(None),
                Agent.method != DISCOVERED_METHOD).order_by(Agent.workspace_id, Agent.id)))
            users: dict[tuple[str, str], set[str]] = {}
            for workspace_id, prefix, project in db.execute(select(
                    SkillPath.workspace_id, SkillPath.prefix, SkillPath.project_id)):
                users.setdefault((workspace_id, prefix), set()).add(project)
            listed = unchecked = notes = 0
            for agent in agents:
                workspace = context_for_workspace(agent.workspace_id)
                reasons = skill_reasons(db, workspace, agent, ask_registry=aws,
                                        upload_projects=users)
                if aws:
                    try:
                        iam = workspace.client("iam")
                    except Exception:  # noqa: BLE001 — e.g. the workspace role is refused
                        reasons.add("role_unreadable")
                    else:
                        reasons |= role_reasons(iam, workspace, agent)
                if not reasons:
                    continue
                out(f"{agent.workspace_id}  {agent.id}  "
                    + ", ".join(r for r in ORDER if r in reasons))
                listed += bool(reasons - NOTES - UNCHECKED)
                unchecked += bool(reasons & UNCHECKED)
                notes += reasons <= NOTES
    finally:
        db.close()
    out(f"checked {len(agents)} agent(s): {listed} to look at, {unchecked} not fully checked, "
        f"{notes} with a note only" + ("" if aws else " (ledger only)"))
    return 2 if unchecked else 1 if listed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ledger-only", action="store_true",
                        help="skip the Registry and the role policies (no AWS call)")
    args = parser.parse_args(argv)
    read_only()
    return check(aws=not args.ledger_only)


if __name__ == "__main__":
    sys.exit(main())
