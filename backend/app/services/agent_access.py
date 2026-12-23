"""Agent visibility — the one choke point every agent surface loads through.

Agents follow the workspace `resource_visibility` rule of `services/visibility.py`
on `Agent.created_by` (stamped by `services/creators.py` on console creation,
conversion and architect approval; NULL for discovered runtimes, system presets
and legacy rows, which therefore stay visible to every member).

- `agent_in` is the by-id load: workspace + visibility. Each caller keeps its own
  miss answer (`agent.not_found` 404, `agent.not_active` 400, …), so a hidden agent
  is indistinguishable from a missing one on that route.
- `agent_clause` is the same rule as SQL, for lists (filter before any limit).
- `hidden_agent_ids` / `HiddenAgents` serve the derived surfaces that only *name*
  an agent (KB used-by, observability rows, memory actors, registry records, …).
- `ProjectAgents` is the project boundary for those same surfaces (design §5.9): an
  *allow*-set — this project's agents plus the platform presets — because a deny-set
  built under the project filter never contains another project's agents.
- `check_pins` refuses a spec that pins a KB / memory the caller cannot see, or a KB
  of another project — unless that project shared it with this one at `use` level
  (projects §11.2); a kept pin whose share has since ended is refused too.
  `shared_for_use` is the same rule for the other `use`-level kinds (evaluators,
  golden sets / datasets) where an evaluation names them.

The `viewer` default is `Viewer.ALL`: deploy pipeline, resume, workers, purge, the
observability resolver and name claims stay unfiltered. Only routers pass
`require_viewer`. A non-filtering viewer (shared workspace, any admin) costs no
extra query anywhere in this module.
"""

from __future__ import annotations

from functools import cached_property
from typing import Any

from fastapi import Depends, Request
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent, ChatSession, ResourceCreator
from app.services import creators, visibility
from app.services.memory import SCOPE_SEP, spec_memory_id
from app.services.visibility import Viewer
from app.services.workspace import WorkspaceContext


def agent_clause(viewer: Viewer) -> Any:
    """`sees` on `Agent.created_by` as a SQL predicate (`true()` when unfiltered), less
    the system presets withheld from the viewer."""
    clause = visibility.clause(viewer, Agent.created_by)
    if viewer.withheld:
        clause = and_(clause, or_(Agent.system_key.is_(None),
                                  Agent.system_key.not_in(sorted(viewer.withheld))))
    return clause


def _sees(viewer: Viewer, db: Session, agent: Agent) -> bool:
    if agent.system_key and agent.system_key in viewer.withheld:
        return False
    return visibility.sees(viewer, db, agent.created_by)


def agent_in(
    db: Session,
    workspace_id: str | None,
    agent_id: str | None,
    *,
    viewer: Viewer = Viewer.ALL,
    include_deleted: bool = False,
) -> Agent | None:
    """The agent when it lives in this workspace and `viewer` may see it, else None.

    A foreign, missing, hidden (and, unless `include_deleted`, deleted) id all read
    the same, so the caller's miss error discloses nothing.
    """
    if not agent_id:
        return None
    agent = db.get(Agent, agent_id)
    if agent is None or agent.workspace_id != workspace_id:
        return None
    if not include_deleted and agent.status == "deleted":
        return None
    if not _sees(viewer, db, agent):
        return None
    return agent


def require_path_ids_visible(request: Request, db: Session = Depends(get_db)) -> None:
    """Router-level dependency for console routers whose routes name an agent
    (`{agent_id}`) or an eval run (`{run_id}`) in the path but load it with their own
    workspace-only helper: under workspace isolation a hidden one answers the same 404
    as a missing one (`agent.not_found` / `run.not_found`) before the handler runs. A
    route without those ids (and any non-filtering viewer) is untouched, so it costs
    nothing in a shared workspace.

    Records made from a preset withheld from the viewer (`services/withheld`) — a run,
    a golden set, a labelling task or a golden-set candidate named in the path — read
    as missing too."""
    agent_id = request.path_params.get("agent_id")
    run_id = request.path_params.get("run_id")
    if request.path_params.keys() & {"run_id", "dataset_id", "task_id", "candidate_id"}:
        _require_not_withheld(request, db)
    if not agent_id and not run_id:
        return
    viewer = Viewer.of_request(request)
    if not viewer.restricts:
        return
    if agent_id:
        agent = db.get(Agent, agent_id)
        if agent is not None and not _sees(viewer, db, agent):
            raise NotFoundError("agent.not_found", "agent not found")
    if run_id:
        from app.evaluation.models import EvalRun

        run = db.get(EvalRun, run_id)
        if run is not None and not visibility.sees(viewer, db, run.created_by):
            raise NotFoundError("run.not_found", "run not found")


def _require_not_withheld(request: Request, db: Session) -> None:
    viewer = Viewer.of_request(request)
    if not viewer.withheld:
        return
    from app.evaluation.models import EvalDataset, EvalRun  # import cycles
    from app.models.dlc import AdmissionCandidate, AnnotationTask
    from app.routers.workspaces import require_workspace
    from app.services.withheld import Withheld

    held = Withheld(db, viewer, require_workspace(request).id)
    for param, model, holds, code, message in (
        ("run_id", EvalRun, held.run, "run.not_found", "run not found"),
        ("dataset_id", EvalDataset, held.dataset, "dataset.not_found", "dataset not found"),
        ("task_id", AnnotationTask, held.task, "annotation.not_found",
         "annotation task not found"),
        ("candidate_id", AdmissionCandidate, held.candidate, "admission.not_found",
         "candidate not found"),
    ):
        ident = request.path_params.get(param)
        if ident and holds(db.get(model, ident)):
            raise NotFoundError(code, message)


def agent_visible(db: Session, viewer: Viewer, agent: Agent | None) -> bool:
    return agent is not None and _sees(viewer, db, agent)


def require_agent_visible(db: Session, viewer: Viewer, agent: Agent | None,
                          error: AppError) -> None:
    """Raise `error` when `agent` is hidden from `viewer` (cross-module mutations:
    the run / experiment / canary row was visible, its agent must be too)."""
    if agent is not None and not _sees(viewer, db, agent):
        raise error


def hidden_agent_ids(db: Session, viewer: Viewer, workspace_id: str | None) -> set[str]:
    """Every agent id of the workspace hidden from `viewer` — deleted rows included,
    since a deleted agent's history (sessions, memory actors) is still its creator's.
    One query; empty without one when the viewer does not filter."""
    if not viewer.restricts:
        return set()
    rows = db.execute(
        select(Agent.id).where(
            Agent.workspace_id == workspace_id,
            or_(Agent.created_by.is_not(None), Agent.system_key.is_not(None)),
            ~agent_clause(viewer),
        )
    )
    return {agent_id for (agent_id,) in rows}


def hidden_agent_names(db: Session, viewer: Viewer, workspace_id: str | None) -> set[str]:
    """Names of the **live** agents hidden from `viewer` — for derived lists that only
    carry names (KB / memory used-by, Connections refs). Live names are unique per
    workspace, so a name identifies one agent. Empty without a query when unfiltered."""
    if not viewer.restricts:
        return set()
    rows = db.execute(
        select(Agent.name).where(
            Agent.workspace_id == workspace_id,
            Agent.status != "deleted",
            or_(Agent.created_by.is_not(None), Agent.system_key.is_not(None)),
            ~agent_clause(viewer),
        )
    )
    return {name for (name,) in rows}


class HiddenAgents:
    """A request-scoped snapshot of the agents hidden from one viewer, for the
    surfaces that hold an agent only by derived key — an actor id, a span
    `service.name`, a registry record id, a session id. Applied after any
    per-workspace cache (same pattern as `assistant.sessions.PrivateSessions`).

    Falsy when nothing is hidden, so callers skip all filtering work."""

    def __init__(self, db: Session, viewer: Viewer, workspace_id: str | None):
        self._db = db
        self.workspace_id = workspace_id
        self.ids: frozenset[str] = frozenset(hidden_agent_ids(db, viewer, workspace_id))
        self._withheld = viewer.withheld

    def __bool__(self) -> bool:
        return bool(self.ids)

    # ── keys ────────────────────────────────────────────────────────────────

    def hides(self, agent_id: str | None) -> bool:
        return bool(agent_id) and agent_id in self.ids

    def hides_actor(self, actor_id: str | None) -> bool:
        """A memory actor `<agent>__<human>` (`memory.scoped_actor`) of a hidden agent."""
        if not self.ids or not actor_id:
            return False
        agent_part, sep, _ = actor_id.partition(SCOPE_SEP)
        return bool(sep) and agent_part in self.ids

    def hides_namespace(self, namespace: str | None) -> bool:
        """A long-term namespace (`/facts/<actor>`, …) carrying a hidden agent's actor."""
        if not self.ids or not namespace:
            return False
        return any(self.hides_actor(part) for part in namespace.split("/"))

    @cached_property
    def _resolver(self):
        from app.services.observability import build_agent_resolver

        return build_agent_resolver(self._db, self.workspace_id)

    def hides_service(self, service: str | None) -> bool:
        """A span `service.name` resolved (observability resolver) to a hidden agent."""
        if not self.ids or not service:
            return False
        agent = self._resolver(service)
        return agent is not None and agent.id in self.ids

    @cached_property
    def session_ids(self) -> frozenset[str]:
        """Chat + eval-run session ids that belong to hidden agents (ledger-attributed)."""
        if not self.ids:
            return frozenset()
        from app.evaluation.models import EvalRun

        out = {
            sid
            for (sid,) in self._db.query(ChatSession.session_id).filter(
                ChatSession.workspace_id == self.workspace_id,
                ChatSession.agent_id.in_(self.ids),
            )
            if sid
        }
        for (sids,) in self._db.query(EvalRun.session_ids).filter(
            EvalRun.workspace_id == self.workspace_id, EvalRun.agent_id.in_(self.ids)
        ):
            out.update(s for s in (sids or []) if isinstance(s, str) and s)
        if self._withheld:  # steward conversations have no chat or eval row
            from app.greenlight_steward.access import conversation_session_ids

            out |= conversation_session_ids(self._db, self.workspace_id)
        return frozenset(out)

    def hides_session(self, session_id: str | None) -> bool:
        return bool(self.ids) and bool(session_id) and session_id in self.session_ids

    @cached_property
    def record_ids(self) -> frozenset[str]:
        """Registry record ids the hidden agents' `register` stage created."""
        if not self.ids:
            return frozenset()
        return frozenset(
            rid
            for (rid,) in self._db.query(Agent.registry_record_id).filter(
                Agent.id.in_(self.ids), Agent.registry_record_id.is_not(None)
            )
            if rid
        )

    def hides_record(self, record_id: str | None) -> bool:
        return bool(self.ids) and bool(record_id) and record_id in self.record_ids

    # ── payloads ────────────────────────────────────────────────────────────

    def mentions(self, payload: Any, depth: int = 0) -> bool:
        """True when an observability payload is attributable to a hidden agent:
        an `agent_id` of one, a `service` resolving to one, or a hidden session id."""
        if not self.ids or depth > 12:
            return False
        if isinstance(payload, str):
            return self.hides_session(payload)
        if isinstance(payload, dict):
            for key, value in payload.items():
                if key == "agent_id" and isinstance(value, str) and self.hides(value):
                    return True
                if key == "service" and isinstance(value, str) and self.hides_service(value):
                    return True
                if self.mentions(value, depth + 1):
                    return True
            return False
        if isinstance(payload, list | tuple):
            return any(self.mentions(v, depth + 1) for v in payload)
        return False


class ProjectAgents:
    """The agents a derived surface may attribute to while a project is current: this
    project's (deleted ones too — their history is still the project's) plus the
    platform presets (NULL). Loaded across projects in one query, so an id of another
    project is recognised as such rather than read as unknown.

    Fails closed: an id that names no agent of the workspace (an unattributed span,
    session or record) is refused in a workspace bound to several projects, and
    allowed in a single-project one, which keeps today's behaviour there. With no
    current project (workers, admin-wide views) everything is allowed and no query
    runs. Falsy when it allows everything, so callers skip the filtering work."""

    def __init__(self, db: Session, workspace_id: str | None,
                 project_id: str | None = None):
        self.workspace_id = workspace_id
        self.project_id = project_id or current_project()
        self.ids: frozenset[str] = frozenset()
        self._others: frozenset[str] = frozenset()
        self._single = True
        if self.project_id is None:
            return
        from app.services import access

        with project_context(None):
            rows = db.execute(
                select(Agent.id, Agent.project_id).where(Agent.workspace_id == workspace_id)
            ).all()
        self.ids = frozenset(
            aid for aid, pid in rows if pid is None or pid == self.project_id
        )
        self._others = frozenset(aid for aid, _ in rows) - self.ids
        self._single = len(access.workspace_bindings(db, workspace_id or "")) <= 1

    def __bool__(self) -> bool:
        return self.project_id is not None and not (self._single and not self._others)

    def allows(self, agent_id: str | None) -> bool:
        if self.project_id is None or (agent_id and agent_id in self.ids):
            return True
        if agent_id and agent_id in self._others:
            return False
        return self._single  # unattributed

    def allows_actor(self, actor_id: str | None) -> bool:
        """A memory actor: `<agent>__<human>` by its agent part; an unscoped actor
        (`default`, `a2a-demo`) is unattributed."""
        agent_part, sep, _ = (actor_id or "").partition(SCOPE_SEP)
        return self.allows(agent_part if sep else None)


# ── spec pins ────────────────────────────────────────────────────────────────


def _kb_ids(spec: dict[str, Any] | None) -> set[str]:
    out: set[str] = set()
    for ref in (spec or {}).get("knowledge_bases") or []:
        kb_id = ref.get("kb_id") if isinstance(ref, dict) else getattr(ref, "kb_id", None)
        if kb_id:
            out.add(kb_id)
    return out


def check_pins(
    db: Session,
    viewer: Viewer,
    workspace: WorkspaceContext,
    spec: dict[str, Any] | None,
    *,
    previous_spec: dict[str, Any] | None = None,
) -> None:
    """Refuse a spec that pins a KB or memory hidden from `viewer`.

    With `previous_spec` (redeploy / inbound-auth) only the ids **added** relative to
    the stored spec are checked, so an agent pinned while the workspace was shared
    keeps re-publishing after a switch to isolated. Runs before any row change and
    any AWS call; the miss answers are the ones a missing id gets (`kb.not_found`,
    `agent.memory_not_managed`).

    The project rule runs whatever the viewer (design §5.4): an added KB must be this
    project's, or unowned while this project is the workspace default (§5.5: a KB
    with no creator row belongs to the default project), or shared with this project
    at `use` level (§11.2). A KB kept from `previous_spec` whose share was revoked or
    expired is refused (`kb.share_revoked`): the dependency is gone, so the next
    publish fails until the pin is removed. A memory pin needs no extra check —
    `managed_memories` is project-filtered (and memory is never shared), so another
    project's memory is already `agent.memory_not_managed`.
    """
    added_kbs = _kb_ids(spec) - _kb_ids(previous_spec)
    foreign = foreign_kb_ids(db, workspace.id, added_kbs)
    if foreign:
        raise NotFoundError(
            "kb.not_found", "knowledge base not found", {"kb_id": sorted(foreign)[0]}
        )
    ended = _ended_kb_shares(db, workspace.id, _kb_ids(spec) - added_kbs)
    if ended:
        raise NotFoundError(
            "kb.share_revoked",
            "the share of this knowledge base with this project has ended — remove the pin",
            {"kb_id": sorted(ended)[0]},
        )
    if not viewer.filters:
        return
    # a shared KB is the owner project's creation: the member visibility rule (who
    # created it) is not this project's to apply
    added_kbs -= shared_for_use(db, creators.KB, added_kbs)
    if added_kbs:
        hidden = visibility.hidden_aws_ids(viewer, db, workspace.id, creators.KB, added_kbs)
        if hidden:
            raise NotFoundError(
                "kb.not_found", "knowledge base not found", {"kb_id": sorted(hidden)[0]}
            )
    memory_id = spec_memory_id(spec)
    if memory_id and (previous_spec is None or memory_id != spec_memory_id(previous_spec)):
        from app.services import memory_ownership

        if memory_id in memory_ownership.hidden_ids(db, workspace, viewer):
            raise AppError(
                "agent.memory_not_managed",
                f"memory '{memory_id}' is not managed by this workspace — pick one from "
                "the Memory resources list (an administrator can adopt an existing one)",
                {"memory_id": memory_id},
                status_code=422,
            )


def shared_for_use(db: Session, kind: str, ids: set[str],
                   project_id: str | None = None) -> set[str]:
    """Of `ids`, those another project shared with the (current) project at `use`
    level (§11.2) — what its agents may pin and its evaluations run on. `kind` is a
    `resource_shares.kind` (`knowledge_base`, `evaluator`, `eval_dataset`, …). Empty
    without a current project."""
    wanted = {i for i in ids if i}
    if not wanted:
        return set()
    from app.services import resource_shares

    return set(resource_shares.received_ids(db, kind, use=True, project_id=project_id)
               & wanted)


def _ended_kb_shares(db: Session, workspace_id: str, kept: set[str]) -> set[str]:
    """Kept KB pins of another project whose share with this one has ended."""
    pid = current_project()
    if pid is None or not kept:
        return set()
    from app.services import resource_shares

    lent = resource_shares.revoked_ids(db, creators.KB, kept, pid)
    return lent & foreign_kb_ids(db, workspace_id, lent) if lent else set()


def foreign_kb_ids(db: Session, workspace_id: str, kb_ids: set[str],
                   project_id: str | None = None) -> set[str]:
    """The KB ids the current project may not pin: owned (`resource_creators`) by
    another project — unless shared with it at `use` level (§11.2) — or unowned while
    this project is not the workspace default. Empty without a query when no project
    is current."""
    pid = project_id or current_project()
    wanted = {kb for kb in kb_ids if kb}
    if pid is None or not wanted:
        return set()
    from app.services import access

    with project_context(None):
        owners = dict(
            db.execute(
                select(ResourceCreator.resource_id, ResourceCreator.project_id).where(
                    ResourceCreator.workspace_id == workspace_id,
                    ResourceCreator.kind == creators.KB,
                    ResourceCreator.resource_id.in_(wanted),
                )
            ).all()
        )
    unowned = {kb for kb in wanted if owners.get(kb) is None}
    out = {kb for kb, owner in owners.items() if owner is not None and owner != pid}
    if unowned:
        bindings = access.workspace_bindings(db, workspace_id)
        is_default = any(b.project_id == pid and b.is_workspace_default for b in bindings)
        if not is_default and len(bindings) > 1:
            out |= unowned
    if out:
        out -= shared_for_use(db, creators.KB, out, project_id=pid)
    return out
