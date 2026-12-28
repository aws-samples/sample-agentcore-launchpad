#!/usr/bin/env python
"""List the agents that run, or are set to run, a container image that is not their project's.

    cd backend && uv run python scripts/check_agent_images.py
    uv run python scripts/check_agent_images.py --workspace <id>      # one workspace

Read-only: the ledger is opened so that a write fails, and AWS is only asked about images
(`ecr:DescribeImages`, `ecr:ListTagsForResource`) and about what the runtimes of BYOC agents
serve (`ListAgentRuntimeEndpoints`, `GetAgentRuntime`). Run it with the backend's environment
and configuration, once the new version has started (its first start records the images that
were pushed by hand and are in use). The service may stay up.

One line per agent: workspace id, agent id, reasons. No names, no image addresses.

    image_invalid       the address is not one ECR image of this workspace
    other_project       an image of a platform repository that another project built, or one of
                        the platform's own runtimes
    unknown_image       an image of a platform repository that nothing is known about
    other_repository    its repository is tagged `launchpad:project` for another project
    serves_other        the settings are fine, but an endpoint of its runtime still serves such
                        an image
    foreign_repository  an endpoint serves the project's own image, but from the repository of
                        another project, which its role can read as a whole
    in_use_earlier      pushed by hand to a platform repository and in use before the upgrade:
                        it goes on, because nothing says that it is another project's. Look at
                        who pushed it
    image_gone          only a note: ECR no longer has the image; a deploy would fail
    tags_unreadable     only a note: the workspace's role may not read the tags of the
                        repository, so a project named there is not checked
    image_unreadable / runtime_unreadable    could not be checked: run it again

The first four are refused at the next deploy; `foreign_repository` is put right by it. Until
then the running version stays as it is: give the agent an image of its own project, or one in
a repository of your own, and deploy it again, or delete it. What a Dockerfile was built FROM
cannot be seen from here.

Exit code: 0 nothing to look at, 1 at least one agent listed (notes alone do not count),
2 something could not be checked.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from typing import Any

from sqlalchemy import event, inspect, select

from app.core.db import SessionLocal, engine
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.models.ledger import Agent
from app.services import agent_images
from app.services.agentcore.client import control_client
from app.services.workspace import WorkspaceContext, context_for_workspace

NOTES = {"image_gone", "tags_unreadable"}
UNCHECKED = {"image_unreadable", "runtime_unreadable"}
ORDER = ("image_invalid", "other_project", "unknown_image", "other_repository", "serves_other",
         "foreign_repository", "in_use_earlier", "image_unreadable", "runtime_unreadable",
         "image_gone", "tags_unreadable")
_OWNER = {agent_images.OTHER_PROJECT: "other_project", agent_images.UNKNOWN: "unknown_image",
          agent_images.IN_USE_EARLIER: "in_use_earlier"}
_ERRORS = {"byoc.image_invalid": "image_invalid", "byoc.image_not_available": "image_gone"}
_REFUSED = {"other_project", "unknown_image", "other_repository"}


def read_only() -> None:
    @event.listens_for(engine, "connect")
    def _query_only(connection: Any, _record: Any) -> None:
        connection.execute("PRAGMA query_only = ON")


def image_reason(
    db: Any, workspace: WorkspaceContext, agent: Agent, address: Any,
) -> str | None:
    try:
        image = agent_images.resolve(workspace, address)
        if agent_images.in_platform_repository(workspace, image.ref):
            return _OWNER.get(agent_images.owner(db, workspace, image, agent.project_id))
        try:
            checked = agent_images.check(db, workspace, image.ref, project_id=agent.project_id)
        except AppError as exc:
            if exc.code == "byoc.image_not_available":
                return "other_repository"
            raise
        return "tags_unreadable" if checked.tag_unread else None
    except AppError as exc:
        return _ERRORS.get(exc.code, "image_unreadable")


def agent_reasons(db: Any, workspace: WorkspaceContext, agent: Agent) -> set[str]:
    found = set()
    address = agent_images.brought(agent.spec or {})
    if address is not None:
        found.add(image_reason(db, workspace, agent, address))
    if agent.resource_id and not found & _REFUSED:
        try:
            serving = agent_images.in_use(control_client(workspace), agent.resource_id)
        except Exception:  # noqa: BLE001 — reported, never raised
            found.add("runtime_unreadable")
        else:
            reasons = {image_reason(db, workspace, agent, ref) for ref in serving}
            if reasons & _REFUSED:
                found.add("serves_other")
            found |= reasons & UNCHECKED
            if any(agent_images.pulled_from(workspace, ref, agent.project_id) != ref.repository
                   for ref in serving) and "serves_other" not in found:
                found.add("foreign_repository")
    return {reason for reason in found if reason}


def check(*, workspace_id: str | None = None, out: Callable[[str], None] = print) -> int:
    db = SessionLocal()
    try:
        with project_context(None):
            if "project_images" not in inspect(db.connection()).get_table_names():
                out("this ledger has no project_images table: start the new version first")
                return 2
            query = select(Agent).where(
                Agent.status != "deleted", Agent.system_key.is_(None), Agent.method == "byoc")
            if workspace_id:
                query = query.where(Agent.workspace_id == workspace_id)
            agents = list(db.scalars(query.order_by(Agent.workspace_id, Agent.id)))
            listed = unchecked = notes = 0
            for agent in agents:
                try:
                    reasons = agent_reasons(db, context_for_workspace(agent.workspace_id), agent)
                except Exception:  # noqa: BLE001 — e.g. the workspace role is refused
                    reasons = {"image_unreadable"}
                if not reasons:
                    continue
                out(f"{agent.workspace_id}  {agent.id}  "
                    + ", ".join(r for r in ORDER if r in reasons))
                listed += bool(reasons - NOTES - UNCHECKED)
                unchecked += bool(reasons & UNCHECKED)
                notes += reasons <= NOTES
    finally:
        db.close()
    out(f"checked {len(agents)} BYOC agent(s): {listed} to look at, {unchecked} not fully "
        f"checked, {notes} with a note only")
    return 2 if unchecked else 1 if listed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workspace", metavar="ID", help="only this workspace")
    args = parser.parse_args(argv)
    read_only()
    return check(workspace_id=args.workspace)


if __name__ == "__main__":
    sys.exit(main())
