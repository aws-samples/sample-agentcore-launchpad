"""Which AgentCore Memory resources a workspace *manages* (issue #55).

A workspace is one AWS account × region, but the account boundary is not the
workspace boundary: the account can hold memories the platform never created —
another team's, another tool's — and the spoke role reaches all of them
(``bedrock-agentcore:*`` on ``*``). So an id is never trusted because AWS
answers for it. A memory is **managed** exactly when it is

* the workspace's bootstrap memory (``resources.memory_id``), or
* named by a ``ManagedMemory`` row — written only when the console creates a
  memory or an administrator explicitly adopts an existing one.

Only a managed memory may be pinned by an agent spec (and so reach the agent's
execution-role grant and runtime binding), read back for an agent, or edited /
deleted through ``/api/memory/resources``. Everything else in the account is
listed as *detected, not managed* and is otherwise untouchable from the console.
"""

from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project, project_context
from app.models.ledger import ManagedMemory
from app.services import creators, visibility
from app.services.agentcore.client import control_client
from app.services.creators import Creator
from app.services.memory import memory_id_or_none, spec_memory_id
from app.services.visibility import Viewer
from app.services.workspace import WorkspaceContext


def managed_ids(db: Session, workspace: WorkspaceContext) -> set[str]:
    """Every memory id this workspace manages (bootstrap memory included)."""
    ids = {
        row.memory_id
        for row in db.query(ManagedMemory).filter(ManagedMemory.workspace_id == workspace.id)
    }
    default_id = memory_id_or_none(workspace)
    if default_id:
        ids.add(default_id)
    return ids


def managed_rows(db: Session, workspace: WorkspaceContext) -> dict[str, ManagedMemory]:
    """The workspace's ``ManagedMemory`` rows by memory id (bootstrap memory excluded:
    it has no row, so it carries no creator)."""
    return {
        row.memory_id: row
        for row in db.query(ManagedMemory).filter(ManagedMemory.workspace_id == workspace.id)
    }


def is_managed(db: Session, workspace: WorkspaceContext, memory_id: str | None) -> bool:
    """Managed by this workspace *and visible in the current project*: on a request
    path the ``ManagedMemory`` read is project-filtered, so another project's memory
    reads as unmanaged — an agent may pin only a current-project or workspace-level
    (NULL) memory (design §5.4). The bootstrap memory has no row: platform level."""
    if not memory_id:
        return False
    if memory_id == memory_id_or_none(workspace):
        return True
    return (
        db.query(ManagedMemory.id)
        .filter(
            ManagedMemory.workspace_id == workspace.id,
            ManagedMemory.memory_id == memory_id,
        )
        .first()
        is not None
    )


def require_managed(
    db: Session, workspace: WorkspaceContext, memory_id: str, *, viewer: Viewer = Viewer.ALL
) -> None:
    """404 for an id this workspace does not manage — the same answer an id from
    another workspace gets, so the lifecycle API discloses nothing about it. A
    managed memory hidden from ``viewer`` by workspace isolation, or of another
    project (``is_managed`` is project-filtered), answers the same."""
    if not is_managed(db, workspace, memory_id) or memory_id in hidden_ids(
        db, workspace, viewer
    ):
        raise NotFoundError(
            "memory.not_managed",
            "this memory is not managed by the workspace",
            {"memory_id": memory_id},
        )


def hidden_ids(db: Session, workspace: WorkspaceContext, viewer: Viewer) -> set[str]:
    """Managed memory ids workspace isolation hides from ``viewer`` (the bootstrap
    memory has no row and is always visible)."""
    if not viewer.filters:
        return set()
    return {
        memory_id
        for (memory_id,) in db.query(ManagedMemory.memory_id).filter(
            ManagedMemory.workspace_id == workspace.id,
            ManagedMemory.created_by.is_not(None),
            ~visibility.clause(viewer, ManagedMemory.created_by),
        )
    }


def foreign_ids(
    db: Session, workspace: WorkspaceContext, memory_ids: list[str] | None = None
) -> set[str]:
    """Managed memory ids that belong to another project than the current one.

    AWS lists every project's memories, and the project-filtered ``managed_ids``
    misses those rows, so they would read as *detected, not managed* — listed, and
    adoptable. Read across projects; empty with no current project (workers)."""
    pid = current_project()
    if pid is None:
        return set()
    query = db.query(ManagedMemory.memory_id).filter(
        ManagedMemory.workspace_id == workspace.id,
        ManagedMemory.project_id.is_not(None),
        ManagedMemory.project_id != pid,
    )
    if memory_ids is not None:
        query = query.filter(ManagedMemory.memory_id.in_(memory_ids))
    with project_context(None):
        return {memory_id for (memory_id,) in query}


def register(
    db: Session,
    workspace: WorkspaceContext,
    memory_id: str,
    *,
    origin: str,
    creator: Creator | None = None,
) -> None:
    """Record ``memory_id`` as managed; idempotent (a repeat or a racing writer of
    the same id leaves one row, guarded by the unique index).

    A created memory records its full creator. An adopted one pre-existed in AWS,
    so it records no owner id — only the adopting administrator's name, for display.
    An id another project already manages answers 404 ``memory.not_managed`` (the
    unique index is workspace-wide), naming no project.
    """
    if not memory_id or is_managed(db, workspace, memory_id):
        return
    if foreign_ids(db, workspace, [memory_id]):
        raise NotFoundError(
            "memory.not_managed",
            "this memory is not managed by the workspace",
            {"memory_id": memory_id},
        )
    row = ManagedMemory(workspace_id=workspace.id, memory_id=memory_id, origin=origin)
    if creator is not None and origin == "adopted":
        creator = Creator(user_id=None, name=creator.name)
    creators.stamp(row, creator)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def forget(db: Session, workspace: WorkspaceContext, memory_id: str) -> None:
    db.query(ManagedMemory).filter(
        ManagedMemory.workspace_id == workspace.id,
        ManagedMemory.memory_id == memory_id,
    ).delete()
    db.commit()


def require_pinnable(
    db: Session, workspace: WorkspaceContext, memory_id: str, control: Any = None
) -> dict[str, Any]:
    """An agent spec may pin ``memory_id`` only when it is managed AND ``ACTIVE``;
    returns the memory (GetMemory).

    Ownership is checked against the ledger first, so a foreign id never reaches
    an AWS call; ``ACTIVE`` is read live (AWS is the source of truth for status).
    """
    if not is_managed(db, workspace, memory_id):
        raise AppError(
            "agent.memory_not_managed",
            f"memory '{memory_id}' is not managed by this workspace — pick one from "
            "the Memory resources list (an administrator can adopt an existing one)",
            {"memory_id": memory_id},
            status_code=422,
        )
    control = control or control_client(workspace)
    memory = control.get_memory(memoryId=memory_id).get("memory") or {}
    status = memory.get("status")
    if status != "ACTIVE":
        raise AppError(
            "agent.memory_not_active",
            f"memory '{memory_id}' is {status or 'unavailable'}, not ACTIVE",
            {"memory_id": memory_id, "status": status},
            status_code=409,
        )
    return memory


def cannot_skip_extraction(spec: dict[str, Any]) -> bool:
    """The spec turns long-term memory off, but its turns are not written by the
    platform's own templates (which send ``extractionMode=SKIP``): a Harness's are
    written by AgentCore, a converted agent's by the exported Harness code."""
    memory = spec.get("memory") or {}
    return (
        (spec.get("method") == "harness" or bool(spec.get("code_bundle")))
        and bool(memory.get("short_term", True))
        and not memory.get("long_term")
    )


def with_stored_long_term(spec: dict[str, Any]) -> dict[str, Any]:
    """A stored spec from before ``memory.long_term`` was recorded, with the flag it means:
    on, as the console's edit form reads it. (A request always stores the flag, so an API
    caller that omits it means the schema default, off.)"""
    memory = spec.get("memory") or {}
    if "long_term" in memory or memory.get("short_term") is False:
        return spec
    return {**spec, "memory": {**memory, "short_term": True, "long_term": True}}


def without_default_memory(spec: dict[str, Any]) -> dict[str, Any]:
    """The spec a deploy stores for a Harness, or an agent converted from one, that has
    long-term memory off and no memory of its own.

    The default memory extracts long-term records from every turn written to it, and
    AgentCore offers no way to write a Harness's turns without that. So such an agent
    runs with AgentCore Memory disabled, stored as both flags off: the request, the role
    policy and every reader already treat that as "no memory". It then knows a
    conversation only while its Runtime session lives. Any other spec is returned as is."""
    if spec_memory_id(spec) or not cannot_skip_extraction(spec):
        return spec
    return {**spec, "memory": {**(spec.get("memory") or {}), "short_term": False}}


def require_spec_memory(
    db: Session,
    workspace: WorkspaceContext,
    spec: dict[str, Any] | None,
    *,
    allow_extraction: bool = False,
) -> bool:
    """Validate the memory a spec (raw ledger JSON or ``model_dump()``) pins, if any.
    A spec that pins none needs no check (``without_default_memory``).

    A pinned memory with long-term strategies extracts records from every turn. When
    the spec turns long-term memory off and its turns cannot be written with
    ``extractionMode=SKIP`` (``cannot_skip_extraction``), the pin is refused, or with
    ``allow_extraction`` (a rollback, a deploy job that already started) reported:
    ``True`` means long-term records are still extracted."""
    memory_id = spec_memory_id(spec)
    if not memory_id:
        return False
    memory = require_pinnable(db, workspace, memory_id)
    if not (memory.get("strategies") and cannot_skip_extraction(spec or {})):
        return False
    if not allow_extraction:
        raise AppError(
            "agent.memory_extracts_long_term",
            f"memory '{memory_id}' has long-term strategies, so this agent's turns would "
            "still be extracted while its long-term memory is off. Set "
            '"memory": {"long_term": true}, or set "memory.memory_id" to a memory '
            "without strategies",
            {"memory_id": memory_id},
            status_code=422,
        )
    return True


def readable_spec_memory_id(
    db: Session, workspace: WorkspaceContext, spec: dict[str, Any] | None
) -> str | None:
    """The pinned memory to read an agent's turns back from, or None for the
    default. A legacy spec that pins an unmanaged id raises instead of reading a
    memory the workspace does not own."""
    memory_id = spec_memory_id(spec)
    if memory_id and not is_managed(db, workspace, memory_id):
        raise AppError(
            "agent.memory_not_managed",
            f"the agent pins memory '{memory_id}', which this workspace does not manage",
            {"memory_id": memory_id},
            status_code=409,
        )
    return memory_id
