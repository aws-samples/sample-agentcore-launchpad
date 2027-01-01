"""Which failures still need someone: the administrator inbox's failed work.

A failed ``Job`` row is history — it stays ``failed`` after the agent was deployed again, or
deleted. What the inbox counts is the present, and each job type answers it from the row that
owns the state:

* ``deploy_agent`` — the agents that are ``failed`` now, one entry per agent however many
  attempts failed. A later deploy or a delete settles it.
* ``promotion_execute`` — the promotions that are ``failed`` now and have no newer release of
  the same agent to the same workspace. Listed in the source workspace, the only one where
  the promotion opens.
* ``uninstall_system_agent`` — while the preset is still ``uninstalling``.
* ``purge_assistant_conversation`` — while the conversation exists and this is its clear.
* ``bootstrap_workspace`` — never here: the workspace itself is an inbox entry until ready.
* ``agent_eni_release`` — not a failure to fix but a note: nothing records that the network
  interfaces went away later, and they only matter to whoever deletes the subnets.
* everything else, an unknown type included — while the newest run about the same thing
  (:func:`_subject`) is the failed one. A newer queued or running run is a retry.
"""

import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.failure_reason import short_reason
from app.core.url_credentials import spec_addresses
from app.models.assistant import AssistantConversation
from app.models.ledger import Agent, Job, Promotion, ReleaseBundle, Workspace
from app.models.projects import Project
from app.schemas.agent import display_name_of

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
_ENI_TYPE = "agent_eni_release"
_COST_TAGS_TYPE = "cost_tags_backfill"
# answered by a row of their own, above
_OWNED_TYPES = ("deploy_agent", "promotion_execute", "bootstrap_workspace", _ENI_TYPE)


def _agent_page(agent: Agent) -> str:
    return f"/v2/agents?view=detail&id={quote(agent.id)}"


def _agent_name(agent: Agent) -> str:
    return display_name_of(agent.spec) or agent.name


def _projects(db: Session, ids: Iterable[str | None]) -> dict[str, dict[str, str]]:
    wanted = {i for i in ids if i}
    names = {p.id: p.name for p in db.scalars(
        select(Project).where(Project.id.in_(wanted or [""])))}
    return {i: {"id": i, "name": names.get(i, i)} for i in wanted}


def _entry(row_id: str, *, to: str, at: Any, reason: str | None, project_id: str | None,
           **extra: Any) -> dict[str, Any]:
    """One thing that is broken: what it is, why in a sentence, and the page to fix it on.
    The inbox is cross-project while ``to`` opens a project's page, so the console switches
    to ``project`` first; None for a workspace-level row."""
    return {"id": row_id, "to": to, "at": at.isoformat() if at else None, "reason": reason,
            "project": project_id, **extra}


def _named(db: Session, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    projects = _projects(db, (e["project"] for e in entries))
    for entry in entries:
        entry["project"] = projects.get(entry["project"])
    return sorted(entries, key=lambda e: e["at"] or "", reverse=True)


def failed_deploys(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """The workspace's agents whose last deploy failed, newest first."""
    agents = db.scalars(select(Agent).where(
        Agent.workspace_id == workspace_id, Agent.status == "failed")).all()
    return _named(db, [
        _entry(a.id, type="deploy_agent", name=_agent_name(a), to=_agent_page(a), at=a.updated_at,
               reason=short_reason(a.error, spec_addresses(a.spec)), project_id=a.project_id)
        for a in agents
    ])


def _failed_promotions(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    rows = db.execute(
        select(Promotion, ReleaseBundle)
        .join(ReleaseBundle, ReleaseBundle.id == Promotion.bundle_id)
        .where(Promotion.workspace_id == workspace_id)
        .order_by(Promotion.created_at.desc())
    ).all()
    newest: dict[tuple[str, str], tuple[Promotion, ReleaseBundle]] = {}
    for promotion, bundle in rows:
        newest.setdefault((bundle.agent_id, promotion.target_workspace_id), (promotion, bundle))
    out = []
    for (agent_id, target_id), (promotion, bundle) in newest.items():
        agent = db.get(Agent, agent_id)
        gone = (agent is None or agent.status == "deleted"
                or db.get(Workspace, target_id) is None)
        if promotion.status != "failed" or gone:
            continue
        out.append(_entry(
            promotion.id, type="promotion_execute", name=_agent_name(agent),
            to=f"/v2/promotions?view=detail&id={quote(promotion.id)}", at=promotion.updated_at,
            reason=short_reason(promotion.error, spec_addresses(bundle.spec)),
            project_id=promotion.project_id))
    return out


def _subject(job: Job) -> tuple[Any, ...]:
    """What a run is about: two runs with the same subject settle each other."""
    payload = job.payload or {}
    if job.type in _CODING_TYPES:
        return ("coding_runtime",)
    if job.type == "storage_provision":
        return (job.type, payload.get("storage_id"))
    if job.type in _PROJECT_TYPES:
        return (job.type, payload.get("project_id"))
    if job.type == _COST_TAGS_TYPE:
        scope = payload.get("scope") or {}
        return (job.type, scope.get("project_id"), tuple(sorted(scope.get("agent_ids") or ())))
    return (job.type, job.project_id, payload.get("agent_id") or payload.get("conversation_id"))


def _still_failed(db: Session, job: Job) -> bool:
    """Whether what the run was about is still there and unsettled."""
    payload = job.payload or {}
    if job.type in _PROJECT_TYPES:
        project = db.get(Project, payload.get("project_id") or "")
        return project is not None and project.status == "active"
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
    if job.type in _PROJECT_TYPES:
        to = f"/v3/projects?id={quote(str(payload.get('project_id')))}"
    elif job.type == "uninstall_system_agent":
        agent = db.get(Agent, payload.get("agent_id") or "")
        to, name = _agent_page(agent), _agent_name(agent)
    return _entry(job.id, type=job.type, name=name, to=to, at=job.updated_at,
                  reason=short_reason(job.error), project_id=job.project_id)


def failed_jobs(db: Session, workspace_id: str) -> list[dict[str, Any]]:
    """Every other failed piece of work that is still open, newest first."""
    jobs = db.scalars(
        select(Job).where(Job.workspace_id == workspace_id, Job.type.not_in(_OWNED_TYPES))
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
    return _named(db, out)
