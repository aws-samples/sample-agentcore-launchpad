"""Outside callers and agents that can run commands.

Share links, IM channels and the public ``/v1`` API let somebody without a console account
talk to an agent. An agent that can run commands (``services/command_access.py``), or that
can hand a question to one that can, does not answer them until an administrator allows it.

* **One judgement** (``assess``), from the versions that are really served, never from a
  configuration that was edited and not published. What the ledger cannot tell counts as
  "can".
* **Asked every time**: where a link, a channel or a key reaches the agent, on every turn,
  so an old link, an old key and a running conversation are stopped as well
  (``require_open`` / ``paused``).
* **Allowed by an administrator, for what was seen.** A grant names what it accepted. When
  the agent can do more, or the code it runs is other code, the grant ends and the entries
  are paused again. Prompts, models and knowledge bases end nothing, and neither does an
  agent that can do less.

Calls that do not go through Launchpad (AWS credentials or a JWT straight to AgentCore
Runtime) are not seen here.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.models.external_entry import ExternalEntryGrant
from app.models.ledger import Agent, ApiKey, Deployment, ShareLink, SpecSnapshot
from app.services import command_access
from app.services.audit import record_audit_event

OPEN, PAUSED, ALLOWED = "open", "paused", "allowed"
# reasons of its own, next to `command_access.CODES`
NOT_DEPLOYED = "not_deployed"
VERSION_UNKNOWN = "version_unknown"
SPECIALIST = "specialist"

PAUSED_V1 = "agent.external_entry_paused"
PAUSED_LINK = "share.paused"
# one text for every outside caller: not why, and not what the agent can do
OUTSIDE_MESSAGE = ("This agent does not answer requests from outside Launchpad right now. "
                   "Ask the person who gave you access.")

Reach = dict[str, set[str]]


# ── what is served ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Served:
    """One version a call can reach. ``spec`` None: nothing records what it was made from.
    ``settled`` False: it is being published or moved to, and may not be served in the end."""

    version: str | None
    spec: Mapping[str, Any] | None
    deployment_id: str | None = None
    artifact: str | None = None
    settled: bool = True


def _of_snapshot(db: Session, snap: SpecSnapshot, version: str | None, settled: bool) -> Served:
    deployment = db.get(Deployment, snap.deployment_id) if snap.deployment_id else None
    return Served(version, snap.spec or {}, snap.deployment_id,
                  deployment.image_digest if deployment else None, settled)


def _snapshots(db: Session, agent: Agent) -> list[SpecSnapshot]:
    return list(db.scalars(select(SpecSnapshot).where(
        SpecSnapshot.agent_id == agent.id).order_by(SpecSnapshot.seq.desc())))


def _canary_versions(db: Session, agent: Agent) -> dict[str, Mapping[str, Any] | None]:
    """The versions a running canary sends traffic to, with the spec it kept of them."""
    from app.optimization.models import RuntimeCanary

    row = db.scalars(select(RuntimeCanary).where(
        RuntimeCanary.champion_agent_id == agent.id, RuntimeCanary.status == "running",
    ).order_by(RuntimeCanary.created_at.desc())).first()
    if row is None:
        return {}
    artifacts = row.artifacts or {}
    setup = artifacts.get("setup") or {}
    found: dict[str, Mapping[str, Any] | None] = {}
    if setup.get("v_current"):
        found[str(setup["v_current"])] = None
    if setup.get("v_candidate"):
        edited = artifacts.get("edited_spec")
        found[str(setup["v_candidate"])] = edited if isinstance(edited, Mapping) else None
    return found


def served(db: Session, agent: Agent) -> list[Served]:
    """Every version a caller can reach now, each with the spec it was published from."""
    from app.dlc import releases

    if not agent.arn and not agent.version:
        return []
    snaps = _snapshots(db, agent)
    by_version: dict[str, SpecSnapshot] = {}
    for snap in snaps:
        if snap.aws_version:
            by_version.setdefault(str(snap.aws_version), snap)
    live = getattr(agent, "endpoint_mode", None) == releases.LIVE
    current = str((releases.live_version(db, agent) if live else agent.version) or "")
    out: list[Served] = []

    def add(version: str, *, settled: bool, kept: Mapping[str, Any] | None = None) -> None:
        if any(s.version == version for s in out):
            return
        if version in by_version:
            out.append(_of_snapshot(db, by_version[version], version, settled))
        elif kept is not None:
            out.append(Served(version, kept, settled=settled))
        elif not snaps:
            # published before specs were kept, and not since: the row is what it was
            out.append(Served(version, agent.spec or {}, settled=settled))
        else:
            # made outside the pipeline (a canary that was rolled back): no other spec than
            # the last one published and the one on the row
            last = next((s for s in snaps if s.aws_version), None)
            known = [s for s in (last.spec if last else None, agent.spec) if s is not None]
            out.extend(Served(version, spec, settled=settled) for spec in known)
            if last is None:
                out.append(Served(version, None, settled=settled))

    add(current, settled=True)
    for version, kept in _canary_versions(db, agent).items():
        add(version, settled=True, kept=kept)
    if live:
        move = releases.move_state(agent.id)
        if move and move.get("version") and move["status"] in ("running", "failed"):
            add(str(move["version"]), settled=False)  # AWS may serve it already
        return out
    # DEFAULT serves a new version from the deploy stage on, before the ledger says so
    newest = next((s.seq for s in snaps if s.aws_version), 0)
    for snap in snaps:
        if snap.aws_version or snap.seq < newest or not snap.deployment_id:
            continue
        deployment = db.get(Deployment, snap.deployment_id)
        stages = {s.get("name"): s.get("status") for s in (deployment.stages if deployment else [])}
        if stages.get("deploy") in ("running", "succeeded", "failed"):
            out.append(_of_snapshot(db, snap, None, settled=False))
    return out


def _reach_of(agent: Agent, entry: Served) -> Reach:
    if entry.spec is None:
        return {VERSION_UNKNOWN: {command_access.fingerprint(entry.version)}}
    return command_access.reach(
        agent.method, entry.spec, artifact=entry.artifact, version=entry.version,
        tool_contract=(agent.tool_contracts or {}).get(str(entry.version or "")),
    )


# ── who a question can be handed to ────────────────────────────────────────────


def _isolated(project_id: str | None) -> bool:
    from app.services import project_telemetry

    return project_telemetry.attributed(project_id)


def _reachable(db: Session, agent: Agent, spec: Mapping[str, Any]) -> list[Agent]:
    """The agents this one can call: its agent tools, its Delegation allow-list, or, with an
    empty list, every agent Delegation can find (ADR-0002)."""
    ids = [str(t.get("agent_id")) for t in spec.get("agent_tools") or []]
    delegation = spec.get("delegation")
    if delegation is not None:
        allow = [str(a.get("agent_id")) for a in delegation.get("allow") or []]
        ids += allow
        if not allow:
            found = select(Agent).where(
                Agent.workspace_id == agent.workspace_id, Agent.id != agent.id,
                Agent.status != "deleted", Agent.arn.is_not(None),
                Agent.registry_record_id.is_not(None), Agent.system_key.is_(None),
            )
            if _isolated(agent.project_id):
                return [*_rows(db, ids), *db.scalars(
                    found.where(Agent.project_id == agent.project_id))]
            return [*_rows(db, ids),
                    *(a for a in db.scalars(found) if not _isolated(a.project_id))]
    return _rows(db, ids)


def _rows(db: Session, ids: Iterable[str]) -> list[Agent]:
    wanted = list(dict.fromkeys(ids))
    if not wanted:
        return []
    return list(db.scalars(select(Agent).where(
        Agent.id.in_(wanted), Agent.status != "deleted", Agent.arn.is_not(None))))


# ── the judgement ──────────────────────────────────────────────────────────────


@dataclass
class Assessment:
    state: str
    reach: Reach = field(default_factory=dict)
    # agents that can run commands and that this one can hand a question to
    specialists: dict[str, set[str]] = field(default_factory=dict)
    grant: ExternalEntryGrant | None = None

    @property
    def reasons(self) -> list[str]:
        known = (NOT_DEPLOYED, VERSION_UNKNOWN, *command_access.CODES)
        return [c for c in known if c in self.reach] + ([SPECIALIST] if self.specialists else [])

    def digest(self) -> str:
        """What an administrator looked at: an allow for anything else is refused."""
        return command_access.fingerprint([
            {k: sorted(v) for k, v in self.reach.items()},
            {k: sorted(v) for k, v in self.specialists.items()},
        ])


def _merge(into: dict[str, set[str]], more: Mapping[str, Iterable[str]]) -> None:
    for key, values in more.items():
        into.setdefault(key, set()).update(values)


class _Judge:
    """One question's reads, so an agent that several others reach is looked at once."""

    def __init__(self, db: Session):
        self.db = db
        self.done: dict[str, Assessment] = {}
        self.busy: set[str] = set()

    def grant_of(self, agent: Agent) -> ExternalEntryGrant | None:
        return self.db.scalars(select(ExternalEntryGrant).where(
            ExternalEntryGrant.agent_id == agent.id, ExternalEntryGrant.ended_at.is_(None),
            # an agent that moved to another project needs that project's own decision
            ExternalEntryGrant.project_id.is_(None) if agent.project_id is None
            else ExternalEntryGrant.project_id == agent.project_id,
        ).order_by(ExternalEntryGrant.granted_at.desc())).first()

    def assess(self, agent: Agent) -> Assessment:
        if agent.id in self.done:
            return self.done[agent.id]
        self.busy.add(agent.id)
        try:
            result = self._assess(agent)
        finally:
            self.busy.discard(agent.id)
        self.done[agent.id] = result
        return result

    def _assess(self, agent: Agent) -> Assessment:
        entries = served(self.db, agent)
        if not entries:
            return Assessment(PAUSED, {NOT_DEPLOYED: {"1"}})
        grant = self.grant_of(agent)
        accepted = self._accepted(agent, grant)
        out = Assessment(OPEN, grant=grant)
        beyond = {True: False, False: False}  # settled -> more than was accepted
        for entry in entries:
            own = _reach_of(agent, entry)
            _merge(out.reach, own)
            if own and not (entry.deployment_id and entry.deployment_id in accepted["deployments"]):
                beyond[entry.settled] |= any(
                    not fps <= accepted["reach"].get(code, set()) for code, fps in own.items())
            specialists, settled = self._specialists(agent, entry)
            _merge(out.specialists, specialists)
            for agent_id, fps in specialists.items():
                if not fps <= accepted["specialists"].get(agent_id, set()):
                    beyond[entry.settled and settled[agent_id]] = True
        if not out.reach and not out.specialists:
            return out
        if grant is None:
            out.state = PAUSED
        elif beyond[True] or beyond[False]:
            out.state = PAUSED
            if beyond[True]:
                _end(grant.id, "changed", agent=agent)
                out.grant = None
        else:
            out.state = ALLOWED
        return out

    def _accepted(self, agent: Agent, grant: ExternalEntryGrant | None) -> dict[str, Any]:
        stored = (grant.accepted if grant else None) or {}
        reach: Reach = {k: set(v) for k, v in (stored.get("reach") or {}).items()}
        deployments = set(stored.get("deployments") or [])
        if deployments:  # a version confirmed while it was published: its code is known by now
            for snap in self.db.scalars(select(SpecSnapshot).where(
                    SpecSnapshot.deployment_id.in_(deployments))):
                _merge(reach, _reach_of(agent, _of_snapshot(
                    self.db, snap, snap.aws_version, settled=True)))
        return {"reach": reach, "deployments": deployments,
                "specialists": {k: set(v) for k, v in (stored.get("specialists") or {}).items()}}

    def _specialists(
        self, agent: Agent, entry: Served
    ) -> tuple[dict[str, set[str]], dict[str, bool]]:
        """The agents that can run commands among those a question can get to, over any
        number of hops. One an administrator allowed for outside callers ends the way."""
        found: dict[str, set[str]] = {}
        settled: dict[str, bool] = {}
        seen = {agent.id}
        waiting = _reachable(self.db, agent, entry.spec or {})
        while waiting:
            other = waiting.pop()
            if other.id in seen:
                continue
            seen.add(other.id)
            if (other.id not in self.busy and self.grant_of(other) is not None
                    and self.assess(other).state == ALLOWED):
                continue
            versions = served(self.db, other)
            own: Reach = {}
            firm: Reach = {}
            for version in versions:
                reach = _reach_of(other, version)
                _merge(own, reach)
                if version.settled:
                    _merge(firm, reach)
                waiting.extend(_reachable(self.db, other, version.spec or {}))
            if own:
                found[other.id] = {command_access.fingerprint([code, fp])
                                   for code, fps in own.items() for fp in fps}
                settled[other.id] = own == firm
        return found, settled


@contextmanager
def _everything():
    """Read past the request's project: a specialist can belong to another one."""
    with project_context(None):
        yield


def assess(db: Session, agent: Agent) -> Assessment:
    with _everything():
        return _Judge(db).assess(agent)


def paused(db: Session, agent: Agent) -> bool:
    return assess(db, agent).state == PAUSED


def require_open(db: Session, agent: Agent, *, code: str) -> None:
    """Refuse an outside caller's turn with an answer that is always the same."""
    if paused(db, agent):
        raise AppError(code, OUTSIDE_MESSAGE, status_code=403)


def require_open_for_new_entry(db: Session, agent: Agent) -> None:
    """Refuse a new share link or channel, and tell the console user why."""
    found = assess(db, agent)
    if found.state == PAUSED:
        raise AppError(
            "external_entry.paused",
            "this agent can run commands, or hand a question to one that can: an "
            "administrator must allow it before it answers outside callers",
            {"agent_id": agent.id, "reasons": found.reasons}, status_code=409,
        )


# ── an administrator's decision ────────────────────────────────────────────────


def _end(grant_id: str, reason: str, *, agent: Agent, actor: str | None = None) -> bool:
    """Close a grant once, in its own transaction: a turn that is refused must not undo it."""
    db = SessionLocal()
    try:
        with _everything():
            closed = db.execute(
                update(ExternalEntryGrant)
                .where(ExternalEntryGrant.id == grant_id, ExternalEntryGrant.ended_at.is_(None))
                .values(ended_at=datetime.now(UTC), end_reason=reason, ended_by=actor)
            ).rowcount == 1
            if closed and reason == "changed":
                record_audit_event(
                    workspace_id=agent.workspace_id or "", actor="system",
                    action="external_entry.end", target=agent.id, db=db,
                    project_id=agent.project_id)
            db.commit()
    finally:
        db.close()
    return closed


def _grant(
    db: Session, agent: Agent, accepted: dict[str, Any], *, actor: str,
    actor_user_id: str | None, note: str, action: str,
) -> ExternalEntryGrant:
    """A new open grant in the caller's transaction; the one before it is replaced."""
    with _everything():
        db.execute(
            update(ExternalEntryGrant)
            .where(ExternalEntryGrant.agent_id == agent.id, ExternalEntryGrant.ended_at.is_(None))
            .values(ended_at=datetime.now(UTC), end_reason="replaced", ended_by=actor)
        )
        row = ExternalEntryGrant(
            workspace_id=agent.workspace_id, project_id=agent.project_id, agent_id=agent.id,
            accepted=accepted, note=note.strip()[:500], granted_by=actor,
            granted_by_user_id=actor_user_id,
        )
        db.add(row)
        db.flush()
    record_audit_event(
        workspace_id=agent.workspace_id or "", actor=actor, action=action, target=agent.id,
        actor_user_id=actor_user_id, db=db, project_id=agent.project_id)
    return row


def allow(
    db: Session, agent: Agent, *, seen: str, actor: str, actor_user_id: str | None,
    note: str = "",
) -> ExternalEntryGrant:
    """Let outside callers reach the agent as it is now. ``seen``: the digest of what the
    administrator looked at. The caller commits."""
    found = assess(db, agent)
    if found.state == OPEN:
        raise AppError("external_entry.not_needed",
                       "this agent answers outside callers already", status_code=409)
    if NOT_DEPLOYED in found.reach:
        raise AppError("external_entry.not_deployed",
                       "deploy the agent first: there is no version to allow", status_code=409)
    if seen != found.digest():
        raise AppError(
            "external_entry.changed",
            "the agent can do something else than when this page was loaded: look at it again",
            status_code=409)
    return _grant(
        db, agent,
        {"reach": {k: sorted(v) for k, v in found.reach.items()},
         "specialists": {k: sorted(v) for k, v in found.specialists.items()},
         "deployments": []},
        actor=actor, actor_user_id=actor_user_id, note=note, action="external_entry.allow")


def revoke(db: Session, agent: Agent, *, actor: str, actor_user_id: str | None) -> None:
    with _everything():
        closed = db.execute(
            update(ExternalEntryGrant)
            .where(ExternalEntryGrant.agent_id == agent.id, ExternalEntryGrant.ended_at.is_(None))
            .values(ended_at=datetime.now(UTC), end_reason="revoked", ended_by=actor)
        ).rowcount
    if not closed:
        raise AppError("external_entry.not_allowed", "this agent is not allowed", status_code=409)
    record_audit_event(
        workspace_id=agent.workspace_id or "", actor=actor, action="external_entry.revoke",
        target=agent.id, actor_user_id=actor_user_id, db=db, project_id=agent.project_id)


@dataclass(frozen=True)
class Confirmation:
    """An administrator who publishes and says the agent stays allowed."""

    actor: str
    actor_user_id: str | None


def confirmation(identity: Any, wanted: bool) -> Confirmation | None:
    """From a publish request. Anybody else's is refused before anything is published."""
    if not wanted:
        return None
    if not identity.is_admin:
        raise AppError(
            "external_entry.admin_required",
            "only an administrator keeps an agent that can run commands open to outside callers",
            status_code=403)
    return Confirmation(identity.username, identity.user_id)


def standing(db: Session, agent: Agent, confirmed: Confirmation | None) -> Assessment | None:
    """The allowed agent a publish may carry over. Read before the publish: a paused agent
    is not opened by publishing it."""
    if confirmed is None:
        return None
    found = assess(db, agent)
    if found.state != ALLOWED:
        raise AppError(
            "external_entry.not_allowed",
            "this agent is not allowed for outside callers now, so a publish cannot keep it "
            "so: allow it after the publish", status_code=409)
    return found


def keep(
    db: Session, agent: Agent, before: Assessment | None, confirmed: Confirmation | None, *,
    spec: Mapping[str, Any], deployment_id: str | None,
) -> None:
    """Carry the grant over to the version being published, in the publish's transaction."""
    if before is None or confirmed is None:
        return
    with _everything():
        specialists, _ = _Judge(db)._specialists(agent, Served(None, spec))
    stored = (before.grant.accepted if before.grant else None) or {}
    accepted_specialists = {k: set(v) for k, v in (stored.get("specialists") or {}).items()}
    _merge(accepted_specialists, specialists)
    _grant(
        db, agent,
        {"reach": stored.get("reach") or {},
         "specialists": {k: sorted(v) for k, v in accepted_specialists.items()},
         "deployments": [*(stored.get("deployments") or []),
                         *([deployment_id] if deployment_id else [])][-50:]},
        actor=confirmed.actor, actor_user_id=confirmed.actor_user_id, note="",
        action="external_entry.keep")


def keep_version(
    db: Session, agent: Agent, before: Assessment | None, confirmed: Confirmation | None,
    version: str | None,
) -> None:
    """The same for a version that exists: a release signed, or rolled back to."""
    if before is None or confirmed is None:
        return
    snap = next((s for s in _snapshots(db, agent)
                 if version and str(s.aws_version) == str(version)), None)
    if snap is not None:
        keep(db, agent, before, confirmed, spec=snap.spec or {},
             deployment_id=snap.deployment_id)


# ── what the console shows ─────────────────────────────────────────────────────


def entries_of(db: Session, agents: list[Agent]) -> dict[str, dict[str, int]]:
    """The working links, channels and API keys that lead to each of these agents (of one
    workspace), by agent id."""
    from app.services import share_links

    if not agents:
        return {}
    workspace_id, now = agents[0].workspace_id, datetime.now(UTC)
    with _everything():
        links: dict[tuple[str, str | None, str], int] = {
            (target, project, kind): count for target, project, kind, count in db.execute(
                select(ShareLink.target_id, ShareLink.project_id, ShareLink.kind, func.count())
                .where(
                    ShareLink.workspace_id == workspace_id,
                    ShareLink.enabled.is_(True), ShareLink.revoked_at.is_(None),
                    or_(ShareLink.expires_at.is_(None), ShareLink.expires_at > now),
                ).group_by(ShareLink.target_id, ShareLink.project_id, ShareLink.kind))}
        keys = db.execute(select(ApiKey.project_id, ApiKey.agent_ids).where(
            ApiKey.workspace_id == workspace_id, ApiKey.enabled.is_(True),
            or_(ApiKey.expires_at.is_(None), ApiKey.expires_at > now))).all()
    return {
        a.id: {
            # a link of an agent that moved stays with the project it was made in
            "share_links": links.get((a.id, a.project_id, share_links.KIND_CHAT), 0),
            "channels": sum(links.get((a.id, a.project_id, k), 0)
                            for k in share_links.CHANNEL_KINDS),
            "api_keys": sum(1 for project, ids in keys
                            if project == a.project_id and (not ids or a.id in ids)),
        } for a in agents
    }


def describe(
    db: Session, agent: Agent, *, can_see: Any, is_admin: bool,
) -> dict[str, Any]:
    """One agent's state for the console. ``can_see(agent)``: whether this reader may know
    the name of another agent; the others are counted, never named."""
    found = assess(db, agent)
    with _everything():
        others = [db.get(Agent, agent_id) for agent_id in sorted(found.specialists)]
        last = db.scalars(select(ExternalEntryGrant).where(
            ExternalEntryGrant.agent_id == agent.id,
            ExternalEntryGrant.ended_at.is_not(None),
            ExternalEntryGrant.end_reason != "replaced",
        ).order_by(ExternalEntryGrant.ended_at.desc())).first()
        named = [a for a in others if a is not None and can_see(a)]
    from app.schemas.agent import display_name_of

    return {
        "agent_id": agent.id,
        "state": found.state,
        "reasons": found.reasons,
        "specialists": [
            {"id": a.id, "name": a.name, "display_name": display_name_of(a.spec)} for a in named],
        "specialists_hidden": len(others) - len(named),
        "entries": entries_of(db, [agent])[agent.id],
        # names of what looks like a secret where a command can read it, never a value
        "secrets": _secrets(db, agent) if set(found.reach) & set(command_access.CODES) else [],
        "seen": found.digest(),
        "can_allow": is_admin,
        "allowed": None if found.grant is None or found.state != ALLOWED else {
            "by": found.grant.granted_by, "at": _iso(found.grant.granted_at),
            "note": found.grant.note},
        "ended": None if last is None or found.state == ALLOWED else {
            "reason": last.end_reason, "at": _iso(last.ended_at), "by": last.ended_by},
    }


def _secrets(db: Session, agent: Agent) -> list[str]:
    with _everything():
        names = [name for entry in served(db, agent)
                 for name in command_access.secret_names(entry.spec or {})]
    return list(dict.fromkeys(names))


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def paused_agents(
    db: Session, workspace_id: str, *, project_id: str | None = None
) -> list[tuple[Agent, Assessment, dict[str, int]]]:
    """The agents that had an entry for outside callers and do not answer them now."""
    with _everything():
        wanted = select(Agent).where(
            Agent.workspace_id == workspace_id, Agent.status == "active",
            Agent.system_key.is_(None))
        if project_id is not None:
            wanted = wanted.where(Agent.project_id == project_id)
        judge = _Judge(db)
        out = []
        agents = [a for a in db.scalars(wanted.order_by(Agent.name))
                  if (a.spec or {}).get("protocol") != "mcp"]
        entries = entries_of(db, agents)
        for agent in agents:
            if not any(entries[agent.id].values()):
                continue
            found = judge.assess(agent)
            if found.state == PAUSED:
                out.append((agent, found, entries[agent.id]))
    return out
