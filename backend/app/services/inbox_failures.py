"""What the administrator inbox lists one by one: failures that still need someone, and
releases waiting for a review.

A failed ``Job`` row is history — it stays ``failed`` after the agent was deployed again, or
deleted. What the inbox counts is the present, and each job type answers it from the row that
owns the state:

* ``deploy_agent`` — the agents that are ``failed`` now, one entry per agent however many
  attempts failed. A later deploy or a delete settles it.
* ``promotion_execute`` — per agent and target, the promotion that ran last, when it failed. A
  request that never ran (pending, approved, rejected, cancelled) released nothing and settles
  nothing. Listed in the source workspace, where the promotion opens, and in the target, whose
  agent it was about; there ``workspace`` names the source to switch to.
* ``project_purge`` — while the project's deletion is still asked for. No workspace owns the
  job, so every workspace's inbox lists it, like a pending account.
* ``uninstall_system_agent`` — while the preset is still ``uninstalling``.
* ``purge_assistant_conversation`` — while the conversation exists and this is its clear.
* ``bootstrap_workspace`` — never here: the workspace itself is an inbox entry until ready.
* ``agent_eni_release`` — not a failure to fix but a note: nothing records that the network
  interfaces went away later, and they only matter to whoever deletes the subnets.
* everything else — while the newest run about the same thing (:func:`_subject`) is the failed
  one. A newer queued or running run is a retry. A type added later whose runs name neither
  an agent nor a conversation counts run by run until :func:`_subject` knows it.

An archived project is read-only, administrators included, so its own failed work and its
releases cannot be handled: none of it is listed until the project is active again. Its failed
purge is, and its leftover interfaces stay a note. Most job rows name a project because one was
current when they were queued; only the types in ``_PROJECT_JOBS`` are that project's work.

The caller answers administrators only (route policy ADMIN, a steward excluded): they reach
every workspace and project named here.
"""

import re
from typing import Any
from urllib.parse import quote

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.failure_reason import short_reason
from app.core.url_credentials import spec_addresses
from app.models.assistant import AssistantConversation
from app.models.ledger import Agent, Job, Promotion, ReleaseBundle, Workspace
from app.models.projects import Project
from app.schemas.agent import display_name_of
from app.services import external_entry
from app.services.project_purge import lifecycle
from app.services.projects import STATUS_ACTIVE_PROJECT
from app.services.promotion import STATUS_PENDING
from app.services.promotion_exec import (
    STATUS_EXECUTING,
    STATUS_FAILED,
    STATUS_ROLLED_BACK,
    STATUS_SUCCEEDED,
)

# Where each type is handled. A type without a page opens the fleet, which counts failed jobs.
_JOB_PAGES = {
    "registry_sync_defaults": "/v2/registry",
    "storage_provision": "/v3/storage",
    "coding_runtime_install": "/v2/coding",
    "coding_runtime_uninstall": "/v2/coding",
    "cost_tags_backfill": "/v3/cost-tags",
    "purge_assistant_conversation": "/v2/assistant",
}
_FALLBACK_PAGE = "/v2/fleet"
_PROJECT_TYPES = ("project_provision", "project_isolate")
_CODING_TYPES = ("coding_runtime_install", "coding_runtime_uninstall")
# one per workspace, and the sync reads the workspace's shared Gateway into its one Registry:
# whichever project starts the next run settles the last
_WORKSPACE_TYPES = {**dict.fromkeys(_CODING_TYPES, "coding_runtime"),
                    "registry_sync_defaults": "registry_sync_defaults"}
_PURGE_TYPE = "project_purge"
_ENI_TYPE = "agent_eni_release"
_COST_TAGS_TYPE = "cost_tags_backfill"
# The runs that are the work of the project their row names, and so wait with it while it is
# archived. Every other type is the workspace's or the platform's whatever project it was
# started from — one added later too, until it is named here: better listed than hidden.
_PROJECT_JOBS = (*_PROJECT_TYPES, _COST_TAGS_TYPE, "purge_assistant_conversation")
# a promotion that changed, or tried to change, its target
_RAN = (STATUS_EXECUTING, STATUS_SUCCEEDED, STATUS_ROLLED_BACK, STATUS_FAILED)
# answered by a row of their own, above
_OWNED_TYPES = ("deploy_agent", "promotion_execute", "bootstrap_workspace", _ENI_TYPE)


def _agent_page(agent: Agent) -> str:
    return f"/v2/agents?view=detail&id={quote(agent.id)}"


def _agent_name(agent: Agent) -> str:
    return display_name_of(agent.spec) or agent.name


def _entry(row_id: str, *, to: str, at: Any, reason: str | None, project_id: str | None,
           **extra: Any) -> dict[str, Any]:
    """One thing that is broken: what it is, why in a sentence, and the page to fix it on.
    The inbox is cross-project while ``to`` opens a project's page, so the console switches
    to ``project`` first; None for a workspace-level row."""
    return {"id": row_id, "to": to, "at": at.isoformat() if at else None, "reason": reason,
            "project": project_id, **extra}


def _named(
    db: Session, entries: list[dict[str, Any]], *, read_only: bool = False
) -> list[dict[str, Any]]:
    """Newest first, each with its project's name; ``read_only`` keeps those of a project
    that takes no change."""
    projects = {p.id: p for p in db.scalars(select(Project).where(
        Project.id.in_({e["project"] for e in entries if e["project"]})))}
    out = []
    for entry in entries:
        pid = entry["project"]
        project = projects.get(pid)
        if project is not None and project.status != STATUS_ACTIVE_PROJECT and not read_only:
            continue
        entry["project"] = {"id": pid, "name": project.name if project else pid} if pid else None
        out.append(entry)
    return sorted(out, key=lambda e: e["at"] or "", reverse=True)


def failed_deploys(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """The workspace's agents whose last deploy failed, newest first."""
    agents = db.scalars(select(Agent).where(
        Agent.workspace_id == workspace_id, Agent.status == "failed")).all()
    return _named(db, [
        _entry(a.id, type="deploy_agent", name=_agent_name(a), to=_agent_page(a), at=a.updated_at,
               reason=short_reason(a.error, spec_addresses(a.spec)), project_id=a.project_id)
        for a in agents
    ])


def paused_external_entries(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """The agents that have share links, channels or API keys and do not answer them until
    an administrator allows it (``services/external_entry``). ``reasons`` are codes."""
    return _named(db, [
        _entry(agent.id, type="external_entry_paused", name=_agent_name(agent),
               to=f"{_agent_page(agent)}&focus=external-entry", at=agent.updated_at, reason=None,
               project_id=agent.project_id, reasons=found.reasons, entries=entries)
        for agent, found, entries in external_entry.paused_agents(db, workspace_id)
    ])


def _workspace(db: Session, workspace_id: str) -> dict[str, str]:
    row = db.get(Workspace, workspace_id)
    return {"id": workspace_id, "name": row.name if row is not None else workspace_id}


def _promotion_entry(db: Session, promotion: Promotion, bundle: ReleaseBundle, *, type: str,
                     reason: str | None, at: Any) -> dict[str, Any]:
    agent = db.get(Agent, bundle.agent_id)
    return _entry(
        promotion.id, type=type, name=_agent_name(agent) if agent else bundle.agent_name,
        to=f"/v2/promotions?view=detail&id={quote(promotion.id)}", at=at, reason=reason,
        project_id=promotion.project_id, source=_workspace(db, promotion.workspace_id or ""),
        target=_workspace(db, promotion.target_workspace_id), workspace=None)


def pending_promotions(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """The workspace's release requests waiting for a review, newest first."""
    rows = db.execute(
        select(Promotion, ReleaseBundle)
        .join(ReleaseBundle, ReleaseBundle.id == Promotion.bundle_id)
        .where(Promotion.workspace_id == workspace_id, Promotion.status == STATUS_PENDING)
    ).all()
    return _named(db, [
        _promotion_entry(db, promotion, bundle, type="promotion_review",
                         reason=short_reason(promotion.change_note), at=promotion.created_at)
        for promotion, bundle in rows
    ])


def _failed_promotions(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    rows = db.execute(
        select(Promotion, ReleaseBundle)
        .join(ReleaseBundle, ReleaseBundle.id == Promotion.bundle_id)
        .where(Promotion.status.in_(_RAN), or_(Promotion.workspace_id == workspace_id,
                                               Promotion.target_workspace_id == workspace_id))
    ).all()
    # by when it last ran: an older request may have been retried after a newer one
    rows = sorted(rows, key=lambda row: (row[0].started_at or row[0].created_at).timestamp())
    last = {(bundle.agent_id, promotion.target_workspace_id): (promotion, bundle)
            for promotion, bundle in rows}
    out = []
    for promotion, bundle in last.values():
        agent = db.get(Agent, bundle.agent_id)
        gone = (agent is None or agent.status == "deleted"
                or db.get(Workspace, promotion.target_workspace_id) is None)
        if promotion.status != STATUS_FAILED or gone:
            continue
        entry = _promotion_entry(
            db, promotion, bundle, type="promotion_execute", at=promotion.updated_at,
            reason=short_reason(promotion.error, spec_addresses(bundle.spec)))
        if promotion.workspace_id != workspace_id:
            if db.get(Workspace, promotion.workspace_id or "") is not None:
                entry["workspace"] = entry["source"]
            else:  # the release opens nowhere any more: what it did to this workspace does
                touched = db.get(Agent, (promotion.execution or {}).get("target_agent_id") or "")
                entry["to"] = _agent_page(touched) if touched else "/v2/agents"
        out.append(entry)
    return out


def _subject(job: Job) -> tuple[Any, ...]:
    """What a run is about: two runs with the same subject settle each other."""
    payload = job.payload or {}
    if job.type in _WORKSPACE_TYPES:
        return (_WORKSPACE_TYPES[job.type],)
    if job.type == "storage_provision":
        return (job.type, payload.get("storage_id"))
    if job.type in (*_PROJECT_TYPES, _PURGE_TYPE):
        return (job.type, payload.get("project_id"))
    if job.type == _COST_TAGS_TYPE:
        scope = payload.get("scope") or {}
        return (job.type, scope.get("project_id"), tuple(sorted(scope.get("agent_ids") or ())))
    return (job.type, payload.get("agent_id") or payload.get("conversation_id") or job.id)


def _still_failed(db: Session, job: Job) -> bool:
    """Whether what the run was about is still there and unsettled."""
    payload = job.payload or {}
    if job.type in _PROJECT_TYPES:
        project = db.get(Project, payload.get("project_id") or "")
        return project is not None and project.status == "active"
    if job.type == _PURGE_TYPE:
        project = db.get(Project, payload.get("project_id") or "")
        return (project is not None and project.status != "deleted"
                and bool(lifecycle(project).get("deletion")))
    if job.type == "uninstall_system_agent":
        agent = db.get(Agent, payload.get("agent_id") or "")
        return agent is not None and agent.status == "uninstalling"
    if job.type == "purge_assistant_conversation":
        row = db.get(AssistantConversation, payload.get("conversation_id") or "")
        return row is not None and row.purge_job_id == job.id
    return True


def _job_entry(db: Session, job: Job) -> dict[str, Any]:
    payload = job.payload or {}
    to, name = _JOB_PAGES.get(job.type, _FALLBACK_PAGE), None
    # None: the link opens in whatever project the reader is in
    project_id = job.project_id if job.type in _PROJECT_JOBS else None
    if job.type in _PROJECT_TYPES:
        to = f"/v3/projects?id={quote(str(payload.get('project_id')))}"
    elif job.type == _PURGE_TYPE:
        # its settings hold the retry; an archived project cannot be switched to
        project = db.get(Project, payload.get("project_id") or "")
        to, name = f"/v3/projects?id={quote(project.id)}&tab=settings", project.name
    elif job.type == "uninstall_system_agent":
        agent = db.get(Agent, payload.get("agent_id") or "")
        to, name = _agent_page(agent), _agent_name(agent)
    return _entry(job.id, type=job.type, name=name, to=to, at=job.updated_at,
                  reason=short_reason(job.error), project_id=project_id)


def failed_jobs(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """Every other failed piece of work that is still open, newest first."""
    jobs = db.scalars(
        select(Job).where(
            # a purge is the hub's, whatever workspace its row names
            or_(Job.workspace_id == workspace_id, Job.type == _PURGE_TYPE),
            Job.type.not_in(_OWNED_TYPES))
        .order_by(Job.created_at.desc(), Job.updated_at.desc())
    ).all()
    newest: dict[tuple[Any, ...], Job] = {}
    for job in jobs:
        newest.setdefault(_subject(job), job)
    # a run over the whole workspace covers what a narrower one left untagged
    wide = newest.get((_COST_TAGS_TYPE, None, ()))
    out = []
    for job in newest.values():
        covered = (job.type == _COST_TAGS_TYPE and wide is not None and wide is not job
                   and wide.status != "failed" and wide.created_at >= job.created_at)
        if job.status == "failed" and not covered and _still_failed(db, job):
            out.append(_job_entry(db, job))
    return _named(db, out + _failed_promotions(db, workspace_id))


def network_leftovers(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """Deleted agents whose network interfaces AWS still held when the wait ended."""
    jobs = db.scalars(select(Job).where(
        Job.workspace_id == workspace_id, Job.type == _ENI_TYPE, Job.status == "failed")).all()
    out = []
    for job in jobs:
        agent_id = str((job.payload or {}).get("agent_id") or "")
        agent = db.get(Agent, agent_id)
        out.append(_entry(
            job.id, type=job.type, name=_agent_name(agent) if agent else agent_id,
            to="/v3/network", at=job.updated_at, reason=None, project_id=job.project_id,
            resources=re.findall(r"eni-[0-9a-f]+", job.error or "")))
    return _named(db, out, read_only=True)
