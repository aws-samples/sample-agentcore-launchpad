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

import logging
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, defer

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.models.external_entry import ExternalEntryGrant
from app.models.ledger import Agent, ApiKey, Deployment, ShareLink, SpecSnapshot
from app.services import command_access
from app.services.audit import record_audit_event
from app.services.runtime_discovery import DISCOVERED_METHOD

logger = logging.getLogger(__name__)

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


# the image a deployment runs: built for it, or brought
_DIGEST = func.coalesce(Deployment.image_digest, Deployment.brought_digest).label("digest")


@dataclass(frozen=True)
class _Snap:
    """A snapshot without its spec, which only the versions in use are read for."""

    id: str
    seq: int
    version: str | None
    deployment_id: str | None


def _canary_versions(row: Any) -> dict[str, Mapping[str, Any] | None]:
    """The versions a running canary sends traffic to, with the spec it kept of them."""
    artifacts = row.artifacts or {}
    setup = artifacts.get("setup") or {}
    found: dict[str, Mapping[str, Any] | None] = {}
    if setup.get("v_current"):
        found[str(setup["v_current"])] = None
    if setup.get("v_candidate"):
        edited = artifacts.get("edited_spec")
        found[str(setup["v_candidate"])] = edited if isinstance(edited, Mapping) else None
    return found


def _grouped(rows: Iterable[tuple[str, Any]]) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for key, value in rows:
        out.setdefault(key, []).append(value)
    return out


class _Versions:
    """Which versions of some agents a caller can reach now, each with the spec it was
    published from. Read in one go: an agent that may hand on to any other needs them all."""

    def __init__(self, db: Session, agents: list[Agent]):
        from app.optimization.models import RuntimeCanary

        ids = [a.id for a in agents]
        self.db = db
        self.snaps = _grouped((row.agent_id, _Snap(
            row.id, row.seq, str(row.aws_version) if row.aws_version else None,
            row.deployment_id)) for row in db.execute(select(
                SpecSnapshot.id, SpecSnapshot.agent_id, SpecSnapshot.seq,
                SpecSnapshot.aws_version, SpecSnapshot.deployment_id,
            ).where(SpecSnapshot.agent_id.in_(ids)).order_by(SpecSnapshot.seq.desc())))
        self.canaries: dict[str, Any] = {}
        for row in db.scalars(select(RuntimeCanary).where(
                RuntimeCanary.champion_agent_id.in_(ids), RuntimeCanary.status == "running",
        ).order_by(RuntimeCanary.created_at.desc())):
            self.canaries.setdefault(row.champion_agent_id, row)
        # (agent id, [Served, or (snapshot, version, settled) to read])
        planned = {a.id: self._plan(a) for a in agents}
        wanted = {e[0].id for entries in planned.values() for e in entries if isinstance(e, tuple)}
        read = {row.id: (row.spec or {}, row.digest) for row in db.execute(
            select(SpecSnapshot.id, SpecSnapshot.spec, _DIGEST).outerjoin(
                Deployment, Deployment.id == SpecSnapshot.deployment_id,
            ).where(SpecSnapshot.id.in_(wanted)))}
        self.of = {agent_id: [
            e if isinstance(e, Served) else Served(
                e[1], read[e[0].id][0], e[0].deployment_id, read[e[0].id][1], e[2])
            for e in entries] for agent_id, entries in planned.items()}

    def _plan(self, agent: Agent) -> list[Any]:
        from app.dlc import releases

        if not agent.arn and not agent.version:
            return []
        snaps: list[_Snap] = self.snaps.get(agent.id, [])
        by_version: dict[str, _Snap] = {}
        for snap in snaps:
            if snap.version:
                by_version.setdefault(snap.version, snap)
        live = agent.endpoint_mode == releases.LIVE
        out: list[Any] = []
        known: set[str] = set()

        def add(version: str, *, settled: bool, kept: Mapping[str, Any] | None = None) -> None:
            if version in known:
                return
            known.add(version)
            if version in by_version:
                out.append((by_version[version], version, settled))
            elif kept is not None:
                out.append(Served(version, kept, settled=settled))
            elif not snaps:
                # published before specs were kept, and not since: the row is what it was
                out.append(Served(version, agent.spec or {}, settled=settled))
            else:
                # made outside the pipeline, or not stamped yet: no other spec than the last
                # one published and the one on the row
                last = next((s for s in snaps if s.version), None)
                out.append(Served(version, agent.spec or {}, settled=settled))
                if last is not None:
                    out.append((last, version, settled))
                if last is None or live:
                    out.append(Served(version, None, settled=settled))

        if live:
            # AWS decides what `live` serves (`releases.settle`). Until it has said so, it is
            # any version there was; while it is asked to move, both.
            if agent.live_confirmed:
                add(str(agent.live_confirmed), settled=True)
            else:
                for version in dict.fromkeys([*by_version, str(
                        releases.live_version(self.db, agent) or "")]):
                    add(version, settled=False)
            for version in agent.live_asked or []:
                add(str(version), settled=False)
        else:
            add(str(agent.version or ""), settled=True)
        canary = self.canaries.get(agent.id)
        for version, kept in (_canary_versions(canary) if canary is not None else {}).items():
            add(version, settled=True, kept=kept)
        if live:
            return out
        # DEFAULT serves a new version from the deploy stage on, before the ledger says so
        newest = next((s.seq for s in snaps if s.version), 0)
        for snap in snaps:
            if snap.version or snap.seq < newest or not snap.deployment_id:
                continue
            deployment = self.db.get(Deployment, snap.deployment_id)
            stages = {s.get("name"): s.get("status")
                      for s in (deployment.stages if deployment else [])}
            if stages.get("deploy") in ("running", "succeeded", "failed"):
                out.append((snap, None, False))
        return out


def served(db: Session, agent: Agent) -> list[Served]:
    """Every version a caller can reach now, each with the spec it was published from."""
    return _Versions(db, [agent]).of[agent.id]


def _reach_of(agent: Agent, entry: Served) -> Reach:
    if entry.spec is None:
        return {VERSION_UNKNOWN: {command_access.fingerprint(entry.version)}}
    return command_access.reach(
        agent.method, entry.spec, artifact=entry.artifact, version=entry.version,
        tool_contract=(agent.tool_contracts or {}).get(str(entry.version or "")),
        deployment_id=entry.deployment_id,
    )


# ── who a question can be handed to ────────────────────────────────────────────


def _may_still_run(agent: Agent) -> bool:
    """Whether AWS may still have the resource of an agent that was removed: the platform
    never deletes an imported one, and a delete can wait for AWS (`sweep_deleted_resources`,
    which takes the marks off). Whoever calls it by its ARN still reaches it."""
    return bool(agent.arn) and (agent.method == DISCOVERED_METHOD
                                or agent.teardown_pending_at is not None
                                or agent.endpoint_mode == "live")


@dataclass
class _Node:
    """One agent as others reach it. ``agent`` None: an id that no row explains."""

    agent: Agent | None
    entries: list[tuple[Served, Reach, list[str]]]  # a version, what it can do, whom it calls
    removed: bool = False
    grant: ExternalEntryGrant | None = None
    accepted: dict[str, Any] = field(default_factory=dict)

    def own(self) -> tuple[set[str], bool]:
        """What this agent can do, as another one's grant names it; and whether that is
        what it serves for sure."""
        every: Reach = {}
        firm: Reach = {}
        for entry, reach, _ in self.entries:
            _merge(every, reach)
            if entry.settled:
                _merge(firm, reach)
        return ({command_access.fingerprint([code, fp]) for code, fps in every.items()
                 for fp in fps}, every == firm)


# ── the judgement ──────────────────────────────────────────────────────────────


@dataclass
class Assessment:
    state: str
    reach: Reach = field(default_factory=dict)
    # agents that can run commands and that this one can hand a question to
    specialists: dict[str, set[str]] = field(default_factory=dict)
    # those that could as well, and have a standing grant of their own
    allowed_specialists: set[str] = field(default_factory=set)
    grant: ExternalEntryGrant | None = None
    # the grant accepted less than the agent can do now; and that is what it serves for sure
    outgrown: bool = False
    ends: bool = False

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
    """Reads only. The agents asked about and all they can hand a question to are read
    together, and agents that call each other are decided together: a grant stands as long as
    what the agent can do, and everybody it reaches without a standing grant of their own,
    was accepted. No order of asking changes the answer."""

    def __init__(self, db: Session):
        self.db = db
        self.nodes: dict[str, _Node] = {}
        self.standing: set[str] = set()  # agents whose grant covers them now
        self._open: dict[tuple[str | None, str | None], list[str]] = {}
        self._isolation: dict[str | None, bool] = {}

    def assess(self, agents: list[Agent]) -> dict[str, Assessment]:
        self._load(agents)
        self._settle()
        return {a.id: self._result(a.id) for a in agents}

    def specialists_of(self, agent: Agent, spec: Mapping[str, Any]) -> dict[str, set[str]]:
        """Who ``agent`` could hand on to with a spec that is not published yet."""
        self._load([agent])
        calls = self._calls(agent, spec)
        self._load(self._rows(calls))
        self._settle()
        return self._specialists(agent.id, calls, set())[0]

    # reading

    def _isolated(self, project_id: str | None) -> bool:
        if project_id not in self._isolation:
            from app.services import project_telemetry

            self._isolation[project_id] = project_telemetry.attributed(project_id)
        return self._isolation[project_id]

    def _found_by_search(self, agent: Agent) -> list[str]:
        """Every agent Delegation can find without an allow-list (ADR-0002)."""
        isolated = self._isolated(agent.project_id)
        key = (agent.workspace_id, agent.project_id if isolated else None)
        if key not in self._open:
            rows = self.db.execute(select(Agent.id, Agent.project_id).where(
                Agent.workspace_id == agent.workspace_id, Agent.arn.is_not(None),
                Agent.registry_record_id.is_not(None), Agent.system_key.is_(None),
                or_(Agent.status != "deleted", Agent.teardown_pending_at.is_not(None)),
                *([Agent.project_id == agent.project_id] if isolated else []))).all()
            self._open[key] = [row.id for row in rows
                               if isolated or not self._isolated(row.project_id)]
        return self._open[key]

    def _calls(self, agent: Agent, spec: Mapping[str, Any]) -> list[str]:
        """The agents one version can call: its agent tools, its Delegation allow-list, or,
        with an empty list, every agent Delegation can find."""
        ids = [str(t.get("agent_id")) for t in spec.get("agent_tools") or []]
        delegation = spec.get("delegation")
        if delegation is not None:
            allow = [str(a.get("agent_id")) for a in delegation.get("allow") or []]
            ids += allow or self._found_by_search(agent)
        return [i for i in dict.fromkeys(ids) if i != agent.id]

    def _rows(self, ids: Iterable[str]) -> list[Agent]:
        """The rows of those not read yet; an id without a row is kept as unknown."""
        missing = [i for i in dict.fromkeys(ids) if i not in self.nodes]
        if not missing:
            return []
        rows = list(self.db.scalars(select(Agent).options(defer(Agent.spec)).where(
            Agent.id.in_(missing))))
        for unknown in set(missing) - {r.id for r in rows}:
            self.nodes[unknown] = _Node(None, [
                (Served(None, None), {VERSION_UNKNOWN: {command_access.fingerprint(unknown)}}, [])])
        return rows

    def _load(self, agents: list[Agent]) -> None:
        asked = {a.id for a in agents}  # these are judged whatever their state is
        waiting = [a for a in agents if a.id not in self.nodes]
        while waiting:
            there = [a for a in waiting if a.id in asked or a.arn and (
                a.status != "deleted" or _may_still_run(a))]
            versions = _Versions(self.db, there)
            following: list[str] = []
            for agent in waiting:
                node = self.nodes[agent.id] = _Node(
                    agent, [], removed=agent.status == "deleted")
                for entry in versions.of.get(agent.id, []):
                    calls = self._calls(agent, entry.spec or {})
                    node.entries.append((entry, _reach_of(agent, entry), calls))
                    following += calls
            self._read_grants([self.nodes[a.id] for a in there])
            waiting = self._rows(following)

    def _read_grants(self, nodes: list[_Node]) -> None:
        agents = {n.agent.id: n for n in nodes if n.agent is not None and not n.removed}
        for grant in self.db.scalars(select(ExternalEntryGrant).where(
                ExternalEntryGrant.agent_id.in_(agents), ExternalEntryGrant.ended_at.is_(None),
        ).order_by(ExternalEntryGrant.granted_at)):
            node = agents[grant.agent_id]
            # an agent that moved to another project needs that project's own decision
            if grant.project_id == node.agent.project_id:
                node.grant, node.accepted = grant, self._accepted(node.agent, grant)

    def _accepted(self, agent: Agent, grant: ExternalEntryGrant) -> dict[str, Any]:
        stored = grant.accepted or {}
        reach: Reach = {k: set(v) for k, v in (stored.get("reach") or {}).items()}
        deployments = set(stored.get("deployments") or [])
        if deployments:  # a version confirmed while it was published: its code is known by now
            for snap, digest in self.db.execute(select(SpecSnapshot, _DIGEST).join(
                    Deployment, Deployment.id == SpecSnapshot.deployment_id,
            ).where(SpecSnapshot.deployment_id.in_(deployments))):
                _merge(reach, _reach_of(agent, Served(
                    snap.aws_version, snap.spec or {}, snap.deployment_id, digest)))
        return {"reach": reach, "deployments": deployments,
                "specialists": {k: set(v) for k, v in (stored.get("specialists") or {}).items()}}

    # deciding

    def _settle(self) -> None:
        """The largest set of grants that hold together: start from all, drop what does not."""
        self.standing = {i for i, n in self.nodes.items() if n.grant is not None}
        while True:
            fallen = {i for i in self.standing if self._result(i).outgrown}
            if not fallen:
                return
            self.standing -= fallen

    def _specialists(
        self, agent_id: str, calls: Iterable[str], allowed: set[str]
    ) -> tuple[dict[str, set[str]], dict[str, bool]]:
        """The agents that can run commands among those a question can get to, over any
        number of hops. One an administrator allowed for outside callers ends the way, and
        is added to ``allowed``."""
        found: dict[str, set[str]] = {}
        settled: dict[str, bool] = {}
        seen = {agent_id}
        waiting = list(calls)
        while waiting:
            other = waiting.pop()
            if other in seen:
                continue
            if other in self.standing:
                allowed.add(other)
                continue
            seen.add(other)
            node = self.nodes[other]
            own, firm = node.own()
            for _, _, onward in node.entries:
                waiting.extend(onward)
            if own:
                found[other], settled[other] = own, firm
        return found, settled

    def _result(self, agent_id: str) -> Assessment:
        node = self.nodes[agent_id]
        if not node.entries:
            return Assessment(PAUSED, {NOT_DEPLOYED: {"1"}}, grant=node.grant)
        accepted = node.accepted or {"reach": {}, "deployments": set(), "specialists": {}}
        out = Assessment(OPEN, grant=node.grant)
        beyond = {True: False, False: False}  # settled -> more than was accepted
        for entry, own, calls in node.entries:
            _merge(out.reach, own)
            if own and not (entry.deployment_id and entry.deployment_id in accepted["deployments"]):
                beyond[entry.settled] |= any(
                    not fps <= accepted["reach"].get(code, set()) for code, fps in own.items())
            specialists, settled = self._specialists(
                agent_id, calls, out.allowed_specialists)
            _merge(out.specialists, specialists)
            for other, fps in specialists.items():
                if not fps <= accepted["specialists"].get(other, set()):
                    beyond[entry.settled and settled[other]] = True
        if not out.reach and not out.specialists:
            return out
        if node.grant is None:
            out.state = PAUSED
        elif beyond[True] or beyond[False]:
            out.state, out.outgrown = PAUSED, True
            out.ends = beyond[True]
        else:
            out.state = ALLOWED
        return out


@contextmanager
def _everything():
    """Read past the request's project: a specialist can belong to another one."""
    with project_context(None):
        yield


def assess(db: Session, agent: Agent) -> Assessment:
    """Reads only, so it can be asked inside a publish."""
    with _everything():
        return _Judge(db).assess([agent])[agent.id]


def look(db: Session, agent: Agent) -> Assessment:
    """``assess``, and a grant that the agent has outgrown ends, so going back to what it was
    does not bring it back. Only the grant of the agent that is asked about."""
    found = assess(db, agent)
    if found.grant is not None and found.ends:
        _end_outgrown(db, found.grant, agent)
    if found.state != ALLOWED:
        found.grant = None
    return found


def outgrown(db: Session, agent: Agent) -> None:
    """After a version went into service: end a grant it has outgrown, whoever asks next.
    Never raises: the version is up either way."""
    try:
        look(db, agent)
    except Exception as exc:  # noqa: BLE001
        logger.warning("outside access of %s not looked at: %s", agent.id, type(exc).__name__)


def paused(db: Session, agent: Agent) -> bool:
    return look(db, agent).state == PAUSED


def answering(db: Session, agents: list[Agent]) -> list[Agent]:
    """Those of ``agents`` that answer outside callers now."""
    with _everything():
        found = _Judge(db).assess(agents)
    return [a for a in agents if found[a.id].state != PAUSED]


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


def _end_outgrown(db: Session, grant: ExternalEntryGrant, agent: Agent) -> None:
    """Close it once, in its own transaction: a turn that is refused must not undo it. The
    answer does not wait for it: the agent is paused either way, and where the ledger is
    being written to (by this caller too), the next question closes it."""
    connection = db.connection().connection.dbapi_connection
    if getattr(connection, "in_transaction", False):
        return
    own = SessionLocal()
    try:
        with _everything():
            if own.get_bind().dialect.name == "sqlite":
                own.execute(text("PRAGMA busy_timeout = 250"))
            closed = own.execute(
                update(ExternalEntryGrant)
                .where(ExternalEntryGrant.id == grant.id, ExternalEntryGrant.ended_at.is_(None))
                .values(ended_at=datetime.now(UTC), end_reason="changed", ended_by=None)
            ).rowcount == 1
            if closed:
                record_audit_event(
                    workspace_id=agent.workspace_id or "", actor="system",
                    action="external_entry.end", target=agent.id, db=own,
                    project_id=agent.project_id)
            own.commit()
    except OperationalError as exc:
        own.rollback()
        logger.info("the outside access of %s is ended later: %s", agent.id, exc.orig)
    finally:
        own.close()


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
        specialists = _Judge(db).specialists_of(agent, spec)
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
    snap = db.scalars(select(SpecSnapshot).where(
        SpecSnapshot.agent_id == agent.id, SpecSnapshot.aws_version == str(version or ""),
    ).order_by(SpecSnapshot.seq.desc())).first()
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
    from app.dlc import releases

    found = look(db, agent)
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
            # removed from the console, while AWS may still run it
            {"id": a.id, "name": a.name, "display_name": display_name_of(a.spec),
             "removed": a.status == "deleted"} for a in named],
        "specialists_hidden": sum(a is not None for a in others) - len(named),
        "specialists_missing": sum(a is None for a in others),  # no row says what they are
        "specialists_allowed": len(found.allowed_specialists),
        # which version answers, where that is not simply the last one published
        "live": None if agent.endpoint_mode != releases.LIVE else {
            "confirmed": not releases.unsettled(agent), "serves": agent.live_confirmed,
            "latest": agent.version},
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
        agents = [a for a in db.scalars(wanted.order_by(Agent.name))
                  if (a.spec or {}).get("protocol") != "mcp"]
        entries = entries_of(db, agents)
        reached = [a for a in agents if any(entries[a.id].values())]
        found = _Judge(db).assess(reached)
    return [(a, found[a.id], entries[a.id]) for a in reached if found[a.id].state == PAUSED]
