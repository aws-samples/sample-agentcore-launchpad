"""Gate before traffic: `live` / `candidate` endpoints and release records (§6, §4.5).

A migrated agent (`endpoint_mode = "live"`) serves production through the named
endpoint **live**, which only moves when a release is decided. DEFAULT keeps
auto-rolling to every new version but carries no production traffic.

* `release_mode = direct` (workspace release policy, the default): after every
  successful deploy `live` follows the new version — today's behaviour, now through a
  named endpoint so a workspace can switch to gated without touching invoke paths.
* `release_mode = gated`: a deploy points **candidate** at the new version and opens a
  pending release record. Evaluations run against `candidate`; the gate report
  (dlc/gate.py) decides; a signer (≠ requester) releases, which re-points `live`.
  Rollback is re-pointing `live` at the previous live version — no rebuild.

Promotion executions are their own approval flow (promotion.approve + release gates in
the target) and keep `live` in lock-step with the deploy.

Storage (design storage-mounts §8): every open record carries the candidate's mount
diff against live (`attachments[kind=storage]`, also in the gate report); a new
read-write mount, `ro → rw`, or a change of storage / `data_class` under a mount must
be acknowledged when signing. A gate evaluation that writes shared-state storage in
production needs the runner's confirmation, recorded on the record.
"""

from __future__ import annotations

import logging
import threading
import time as _time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, or_, select
from sqlalchemy.orm import Session

from app.core.actor import same_actor, user_id_for
from app.core.errors import AppError, NotFoundError, next_step
from app.core.failure_reason import whole_reason
from app.dlc import calibration as calibration_svc
from app.dlc import criteria as criteria_svc
from app.dlc import gate as gate_engine
from app.dlc import golden as golden_svc
from app.evaluation.models import EvalRun
from app.models.dlc import ReleaseRecord, Waiver
from app.models.ledger import Agent, Workspace
from app.services.audit import record_audit_event

logger = logging.getLogger(__name__)

LIVE = "live"
CANDIDATE = "candidate"
GATEABLE_METHODS = ("harness", "zip_runtime", "studio", "container", "byoc")
# Endpoint deletion is asynchronous and a *harness* endpoint can sit in DELETING for
# many minutes, so the in-request wait is deliberately short: long enough for a runtime
# endpoint (seconds), not long enough to hold an HTTP delete open. What is still
# DELETING is finished by `scheduler.sweep_deleted_resources`, which retries the
# resource delete until AWS has let go.
ENDPOINT_DELETE_TIMEOUT_S = 45.0
ENDPOINT_DELETE_POLL_S = 5.0


def _sleep(seconds: float) -> None:
    """Seam: the tests replace this instead of really waiting."""
    _time.sleep(seconds)
MAX_WAIVER_DAYS = 30
OPEN_DECISIONS = ("pending", "evaluating", "blocked", "invalid")


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def release_mode(workspace: Workspace | None) -> str:
    return ((workspace.release_policy if workspace else None) or {}).get("release_mode") or (
        "direct"
    )


def gateable(agent: Agent) -> tuple[bool, str | None]:
    if agent.method not in GATEABLE_METHODS:
        return False, f"method '{agent.method}' has no named endpoints the platform manages"
    if (agent.spec or {}).get("protocol") == "a2a":
        return False, "A2A runtimes do not accept an endpoint qualifier"
    if (agent.spec or {}).get("protocol") == "mcp":
        return False, "MCP servers are served to agents through their Gateway target"
    if agent.system_key:
        return False, "system-managed presets are released by the platform"
    if not agent.resource_id or not agent.version:
        return False, "the agent has no deployed version yet"
    return True, None


# ── endpoints ──────────────────────────────────────────────────────────────────


def point_endpoint(control: Any, agent: Agent, name: str, version: str, *,
                   timeout_s: int = 600) -> dict[str, Any]:
    """Create or re-point a named endpoint at `version` and wait until it serves it: seconds
    on platform V1, minutes on V2, which prepares a snapshot of the version first."""
    if agent.method == "harness":
        from app.services.agentcore import harness as hc

        return hc.ensure_harness_endpoint(
            control, agent.resource_id, name, str(version),
            description=f"Launchpad {name}", timeout_s=timeout_s,
        )
    from app.services.agentcore import runtime as rt

    return rt.ensure_runtime_endpoint(
        control, runtime_id=agent.resource_id, endpoint_name=name, version=str(version),
        timeout_s=timeout_s,
    )


# ── one move of `live` at a time, and how it ended ─────────────────────────────
#
# A sign-off, a rollback and the first `live` endpoint wait for AWS inside the request, which
# can outlast a proxy in front of the console: its user gets a gateway timeout while the move
# goes on. So the running move, and for an hour the last one, can be asked for, and a second
# request for the same agent is refused meanwhile. Kept by the process that does the move: a
# restart ends the wait anyway, and doing it again then completes the ledger.

_MOVES: dict[str, dict[str, Any]] = {}
_MOVES_LOCK = threading.Lock()
MOVE_SHOWN_FOR = timedelta(hours=1)


@contextmanager
def moving(agent_id: str, action: str, request_id: str | None = None) -> Iterator[None]:
    """Around one such request, its commit included."""
    with _MOVES_LOCK:
        running = _MOVES.get(agent_id)
        if running and running["status"] in ("checking", "running"):
            raise AppError(
                "release.in_progress",
                "the live endpoint of this agent is being moved already — wait until that is "
                "done", {"action": running["action"], "version": running["version"]},
                status_code=409)
        earlier = running
        move = _MOVES[agent_id] = {
            "action": action, "version": None, "status": "checking", "request_id": request_id,
            "started_at": _now(), "finished_at": None, "error": None}
    failed: BaseException | None = None
    try:
        yield
    except BaseException as exc:
        failed = exc
        raise
    finally:
        with _MOVES_LOCK:
            if move["status"] == "checking":  # refused before AWS was asked for anything
                _MOVES.pop(agent_id)
                if earlier:
                    _MOVES[agent_id] = earlier
            else:
                move["status"] = "succeeded" if failed is None else "failed"
                move["finished_at"] = _now()
                if failed is not None:
                    move["error"] = {
                        "code": getattr(failed, "code", None) or type(failed).__name__,
                        "message": whole_reason(
                            str(getattr(failed, "message", None) or failed))}


# ── which version `live` serves ─────────────────────────────────────────────────
#
# AWS decides it, not the request that asked: a move can fail after AWS took it, time out and
# be done later, or be cut off with this process. So the version is written down before AWS is
# asked, in the ledger, and is taken off only when AWS says what `live` serves: at the end of
# the move, or later in `settle` (the release page, the scheduler).

_ASKING: dict[str, int] = {}  # agent id -> moves this process is waiting for
_ASKING_LOCK = threading.Lock()
_READ_AT: dict[str, datetime] = {}  # agent id -> when this process last read the endpoint
READ_AGAIN_EVERY = timedelta(hours=1)


@contextmanager
def _asking(db: Session, agent: Agent, version: str) -> Iterator[None]:
    """Around one request to AWS to serve ``version`` at `live`. Commits first, which also
    keeps the ledger free for others while AWS works."""
    version = str(version)
    with _ASKING_LOCK:
        _ASKING[agent.id] = _ASKING.get(agent.id, 0) + 1
    try:
        db.refresh(agent, ["live_asked"])
        agent.live_asked = list(dict.fromkeys([*(agent.live_asked or []), version]))
        db.commit()
        yield
        with _ASKING_LOCK:
            alone = _ASKING[agent.id] == 1
        if alone:  # of two at once nobody here knows which was last: `settle` asks
            agent.live_confirmed, agent.live_asked = version, None
    finally:
        with _ASKING_LOCK:
            _ASKING[agent.id] -= 1
            if not _ASKING[agent.id]:
                del _ASKING[agent.id]


def unsettled(agent: Agent) -> bool:
    """Whether `live` may serve another version than the ledger has."""
    return agent.endpoint_mode == LIVE and bool(agent.live_asked or not agent.live_confirmed)


def settle(agent_id: str, control: Any) -> bool:
    """Ask AWS what `live` serves, and keep the answer once no move is under way there.
    False: still not known, so every version it was asked for goes on counting."""
    from app.core.db import SessionLocal
    from app.core.project_scope import project_context
    from app.services.agentcore import harness, runtime

    db = SessionLocal()
    try:
        with project_context(None):
            agent = db.get(Agent, agent_id)
            if agent is None or agent.endpoint_mode != LIVE or agent_id in _ASKING:
                return False
            detail = _endpoint(control, agent, LIVE) or {}
            serves, target = (str(detail.get(k) or "") for k in ("liveVersion", "targetVersion"))
            status = detail.get("status")
            failed = harness.TERMINAL_FAILURES if agent.method == "harness" \
                else runtime.TERMINAL_FAILURES
            if not serves or not (
                    status in failed or (status == "READY" and target in ("", serves))):
                return False
            with _ASKING_LOCK:  # a move that began meanwhile has the say
                if agent_id in _ASKING:
                    return False
                if (agent.live_confirmed, agent.live_asked) != (serves, None):
                    agent.live_confirmed, agent.live_asked = serves, None
                    db.commit()
            _READ_AT[agent_id] = _now()
            return True
    except Exception as exc:  # noqa: BLE001 — asked again on the next tick
        logger.warning("live version of agent %s not read: %s", agent_id, type(exc).__name__)
        return False
    finally:
        db.close()


def settle_all(db: Session) -> dict[str, Any]:
    """The scheduler's: every agent whose `live` version is not confirmed, and after a start
    and then every hour the others, which something else than this process may have moved."""
    from app.services.agentcore.client import control_client
    from app.services.workspace import context_for_workspace

    open_moves = or_(Agent.live_confirmed.is_(None), Agent.live_asked.is_not(None))
    every = db.execute(select(Agent.id, Agent.workspace_id, open_moves).where(
        Agent.endpoint_mode == LIVE, Agent.status != "deleted",
    ).order_by(open_moves.desc(), Agent.updated_at)).all()
    due = _now() - READ_AGAIN_EVERY
    rows = [(agent_id, workspace_id) for agent_id, workspace_id, open_move in every
            if open_move or _READ_AT.get(agent_id, due) <= due][:50]
    db.rollback()  # nothing is held open while AWS answers
    done = 0
    for agent_id, workspace_id in rows:
        try:
            done += settle(agent_id, control_client(context_for_workspace(workspace_id)))
        except Exception as exc:  # noqa: BLE001 — one workspace must not stop the others
            logger.warning("live version of agent %s not read: %s", agent_id, type(exc).__name__)
    return {"asked": len(rows), "settled": done}


def _started(agent_id: str, version: str | None) -> None:
    with _MOVES_LOCK:
        move = _MOVES.get(agent_id)
        if move and move["status"] == "checking":  # none when it is not a request
            move["status"], move["version"] = "running", version


def running_moves() -> list[dict[str, Any]]:
    """What a restart of this process would interrupt (`services/system_update.py`)."""
    with _MOVES_LOCK:
        return [{"agent_id": agent_id, **move} for agent_id, move in _MOVES.items()
                if move["status"] == "running"]


def move_state(agent_id: str) -> dict[str, Any] | None:
    """The running or last move of the agent's `live` endpoint, for the release page. Its error
    is not cut either."""
    with _MOVES_LOCK:
        move = _MOVES.get(agent_id)
        if move is None or move["status"] == "checking" or (
                move["finished_at"] and _now() - move["finished_at"] > MOVE_SHOWN_FOR):
            return None
        return {**move, **{k: move[k].isoformat() if move[k] else None
                           for k in ("started_at", "finished_at")}}


def _point_live(control: Any, agent: Agent, version: str, *, role_changed: bool = False) -> None:
    from app.services.agent_images import move_endpoint

    try:
        move_endpoint(lambda seconds: point_endpoint(
            control, agent, LIVE, version, timeout_s=seconds), role_changed=role_changed)
    except TimeoutError as exc:
        raise AppError(
            "release.endpoint_slow",
            f"AWS has not finished moving the live endpoint to version {version}; it may still "
            "do so. Look at the live version in a few minutes, and repeat this then",
            {"version": version}, status_code=504) from exc
    except RuntimeError as exc:
        raise AppError(
            "release.endpoint_failed",
            f"the live endpoint could not be moved to version {version}: {exc}",
            {"version": version}, status_code=502) from exc


def _expect(what: str, shown: str | None, actual: str | None) -> None:
    """The caller decided on what a page showed; it may have changed since."""
    if shown is not None and str(shown) != str(actual or ""):
        raise AppError(
            "release.changed_meanwhile",
            f"the {what} is version {actual or '?'} now, not {shown} — reload the page and "
            "decide again", {"shown": shown, "actual": actual}, status_code=409)


def _endpoint(control: Any, agent: Agent, name: str) -> dict[str, Any] | None:
    """The named endpoint as AWS has it, None when there is none."""
    try:
        if agent.method == "harness":
            from app.services.agentcore import harness as hc

            return hc.get_harness_endpoint(control, agent.resource_id, name)
        from app.services.agentcore import runtime as rt

        return rt.get_runtime_endpoint(
            control, runtime_id=agent.resource_id, endpoint_name=name
        )
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in ("ResourceNotFoundException", "NotFoundException"):
            return None
        raise


def endpoint_version(control: Any, agent: Agent, name: str) -> str | None:
    detail = _endpoint(control, agent, name)
    if detail is None:
        return None
    value = detail.get("liveVersion") or detail.get("targetVersion")
    return str(value) if value is not None else None


def migrate_agent(db: Session, agent: Agent, control: Any, *, actor: str) -> Agent:
    """Create `live` at the current version and switch production traffic onto it."""
    ok, reason = gateable(agent)
    if not ok:
        raise AppError("release.not_gateable", reason or "agent cannot use a live endpoint",
                       status_code=409, next=[next_step("agent.open", agent_id=agent.id)])
    if agent.status != "active":
        raise AppError("release.not_active", "migrate an active agent", status_code=409,
                       next=[next_step("agent.open", agent_id=agent.id)])
    _started(agent.id, agent.version)
    with _asking(db, agent, agent.version):
        _point_live(control, agent, agent.version)
    agent.endpoint_mode = "live"
    record_audit_event(workspace_id=agent.workspace_id, actor=actor,
                       action="release.migrate_live", target=agent.id, db=db)
    db.flush()
    return agent


def after_deploy(db: Session, agent: Agent, *, note: str | None, actor: str | None,
                 actor_user_id: str | None = None) -> None:
    """Called when a deploy job succeeds. Never raises (the deploy itself succeeded)."""
    if getattr(agent, "endpoint_mode", None) != "live" or not agent.version:
        return
    try:
        from app.services.agentcore.client import control_client
        from app.services.workspace import context_for_workspace

        workspace = db.get(Workspace, agent.workspace_id)
        control = control_client(context_for_workspace(agent.workspace_id))
        promotion_driven = bool(note) and str(note).startswith(
            ("promotion ", "rollback of promotion", "revert after failed promotion")
        )
        if release_mode(workspace) != "gated" or promotion_driven:
            with _asking(db, agent, agent.version):
                point_endpoint(control, agent, LIVE, agent.version)
            return
        if unsettled(agent) and settle(agent.id, control):
            db.refresh(agent, ["live_confirmed", "live_asked"])
        previous = endpoint_version(control, agent, LIVE)
        point_endpoint(control, agent, CANDIDATE, agent.version)
        criteria_set = criteria_svc.agent_set(db, agent.workspace_id, agent.id)
        for stale in db.scalars(
            select(ReleaseRecord).where(
                ReleaseRecord.agent_id == agent.id,
                ReleaseRecord.decision.in_(OPEN_DECISIONS),
            )
        ).all():
            stale.decision = "superseded"
            stale.note = f"superseded by version {agent.version}"
        record = ReleaseRecord(
            workspace_id=agent.workspace_id,
            agent_id=agent.id,
            candidate_version=str(agent.version),
            candidate_endpoint=CANDIDATE,
            previous_live_version=previous,
            criteria_set_id=criteria_set.id if criteria_set else None,
            criteria_set_version=criteria_set.version if criteria_set else None,
            decision="pending",
            requested_by=actor or agent.created_by_name or agent.owner or "",
            # with no actor the requester is the agent's creator, whose id is on the row
            requested_by_user_id=(
                user_id_for(actor, actor_user_id) if actor
                else agent.created_by if agent.created_by_name else None
            ),
            note=note or "",
        )
        db.add(record)
        db.flush()
        try:
            refresh_storage(db, record, agent)
            db.flush()
        except Exception as exc:  # noqa: BLE001 — the gate recomputes it
            logger.warning("storage evidence of release %s failed: %s", record.id, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("release bookkeeping after deploy of %s failed: %s", agent.id, exc)


# ── records ────────────────────────────────────────────────────────────────────


def get_record(db: Session, workspace_id: str, record_id: str) -> ReleaseRecord:
    row = db.get(ReleaseRecord, record_id)
    if row is None or row.workspace_id != workspace_id:
        raise NotFoundError("release.not_found", "release record not found")
    return row


def records_for(db: Session, workspace_id: str, agent_id: str, limit: int = 50) -> list:
    return list(db.scalars(
        select(ReleaseRecord).where(
            ReleaseRecord.workspace_id == workspace_id, ReleaseRecord.agent_id == agent_id
        ).order_by(ReleaseRecord.created_at.desc()).limit(limit)
    ).all())


def pending_for(db: Session, workspace_id: str, agent_id: str) -> ReleaseRecord | None:
    return db.scalars(
        select(ReleaseRecord).where(
            ReleaseRecord.workspace_id == workspace_id,
            ReleaseRecord.agent_id == agent_id,
            ReleaseRecord.decision.in_(OPEN_DECISIONS),
        ).order_by(ReleaseRecord.created_at.desc())
    ).first()


def latest_decided(db: Session, workspace_id: str, agent_id: str) -> ReleaseRecord | None:
    """The newest release record that carries a gate report, open or already decided.

    The scorecard asks "what did the gate last say", which outlives the open release:
    reading only the pending record made a freshly released agent show no verdict at all.
    """
    for row in db.scalars(
        select(ReleaseRecord).where(
            ReleaseRecord.workspace_id == workspace_id,
            ReleaseRecord.agent_id == agent_id,
        ).order_by(ReleaseRecord.created_at.desc()).limit(20)
    ).all():
        if (row.gate_report or {}).get("verdict"):
            return row
    return None


def record_out(row: ReleaseRecord) -> dict[str, Any]:
    return {
        "id": row.id,
        "agent_id": row.agent_id,
        "promotion_id": row.promotion_id,
        "candidate_version": row.candidate_version,
        "candidate_endpoint": row.candidate_endpoint,
        "previous_live_version": row.previous_live_version,
        "criteria_set_id": row.criteria_set_id,
        "criteria_set_version": row.criteria_set_version,
        "golden_versions": row.golden_versions or {},
        "evaluator_set_hash": row.evaluator_set_hash,
        "run_ids": row.run_ids or [],
        "gate_report": row.gate_report or {},
        "decision": row.decision,
        "requested_by": row.requested_by,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "note": row.note,
        "waiver_ids": row.waiver_ids or [],
        "rollback_target": row.rollback_target or {},
        "attachments": row.attachments or [],
        # the mount diff against live (storage-mounts §8.1); None before it is computed
        "storage": _attachment(row, STORAGE_EVIDENCE),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ── storage evidence (storage-mounts §8) ───────────────────────────────────────

STORAGE_EVIDENCE = "storage"
STORAGE_WRITE_CONFIRMATION = "storage_write_confirmation"


def _attachment(row: ReleaseRecord, kind: str) -> dict[str, Any] | None:
    return next((a for a in row.attachments or [] if a.get("kind") == kind), None)


def _set_attachment(row: ReleaseRecord, kind: str, value: dict[str, Any]) -> None:
    # a new list: the JSON column only notices a reassignment
    row.attachments = [a for a in row.attachments or [] if a.get("kind") != kind] + [
        {**value, "kind": kind}
    ]


def version_spec(db: Session, agent: Agent, version: str | None) -> dict[str, Any] | None:
    """The spec `version` was published from: its snapshot (T18), else the agent row
    while the row still is that version. None when nothing records it."""
    if not version:
        return None
    from app.models.ledger import SpecSnapshot

    snap = db.scalars(select(SpecSnapshot).where(
        SpecSnapshot.agent_id == agent.id, SpecSnapshot.aws_version == str(version),
    ).order_by(SpecSnapshot.seq.desc())).first()
    if snap is not None:
        return snap.spec or {}
    if str(agent.version or "") == str(version):
        return agent.spec or {}
    return None


def live_version(db: Session, agent: Agent) -> str | None:
    """The version `live` serves, as the ledger records it (`endpoint_version` asks AWS):
    the one AWS last confirmed; `live_asked` has the ones it may have moved to since.

    Before it confirmed any, what the records say. A direct publish moves `live` and leaves no
    record; a gated one opens a record and leaves `live` where it was until the record is
    released. That can be after a rollback that is newer than the record, so a release counts
    from when it was signed."""
    from app.models.ledger import SpecSnapshot

    if getattr(agent, "live_confirmed", None):
        return agent.live_confirmed
    since = case((ReleaseRecord.decision == "released", ReleaseRecord.decided_at),
                 else_=ReleaseRecord.created_at)
    newest = db.execute(select(ReleaseRecord, since).where(
        ReleaseRecord.agent_id == agent.id).order_by(since.desc())).first()
    if newest is None:
        return agent.version
    record, moved = newest
    published = db.scalars(select(SpecSnapshot.created_at).where(
        SpecSnapshot.agent_id == agent.id, SpecSnapshot.aws_version == str(agent.version or ""),
    ).order_by(SpecSnapshot.seq.desc())).first()
    if published is not None and _aware(published) > _aware(moved):
        return agent.version
    if record.decision == "released" or record.candidate_endpoint == LIVE:
        return record.candidate_version
    return record.previous_live_version or agent.version


def versions_to_keep(db: Session, agent: Agent) -> set[str]:
    """The versions the agent's role must go on working for: the one `live` serves, and the
    one `rollback` would point it back at. For what a role reads (memory) and pulls (images)."""
    if getattr(agent, "endpoint_mode", None) != LIVE:
        return set()
    return {str(v) for v in (
        live_version(db, agent), rollback_version(db, agent), *(agent.live_asked or [])) if v}


def memory_specs_in_use(db: Session, agent: Agent) -> dict[str, dict[str, Any] | None]:
    """The `memory` of every version a publish must not cut off, by version: the one being
    replaced (sessions stay on it, and it keeps serving when the publish fails), and those of
    `versions_to_keep`. None: not recorded."""
    from app.models.ledger import SpecSnapshot

    versions = versions_to_keep(db, agent) | ({str(agent.version)} if agent.version else set())
    out: dict[str, dict[str, Any] | None] = {}
    for version in sorted(versions):
        snap = db.scalars(select(SpecSnapshot).where(
            SpecSnapshot.agent_id == agent.id, SpecSnapshot.aws_version == version,
        ).order_by(SpecSnapshot.seq.desc())).first()
        out[version] = None if snap is None else (snap.spec or {}).get("memory") or {}
    return out


def _live_mounts(db: Session, record: ReleaseRecord, agent: Agent) -> list[dict] | None:
    """The live version's mounts, with the `data_class` each had when that version was
    signed (so a reclassification since then shows as a change). `[]` for a first
    release; None when the live version's spec is unknown."""
    from app.services import storage_dlc

    if not record.previous_live_version:
        return []
    spec = version_spec(db, agent, record.previous_live_version)
    if spec is None:
        return None
    mounts = storage_dlc.with_catalog(db, agent.workspace_id, storage_dlc.mounts_of(spec))
    signed = db.scalars(select(ReleaseRecord).where(
        ReleaseRecord.agent_id == agent.id,
        ReleaseRecord.candidate_version == str(record.previous_live_version),
        ReleaseRecord.decision.in_(("released", "rolled_back")),
        ReleaseRecord.candidate_endpoint != LIVE,  # the record of a rollback has no evidence
    ).order_by(ReleaseRecord.created_at.desc())).first()
    then = _attachment(signed, STORAGE_EVIDENCE) if signed is not None else None
    classes = {m["mount_path"]: m.get("data_class") for m in (then or {}).get("candidate") or []}
    for mount in mounts:
        if classes.get(mount["mount_path"]) and mount.get("storage_id"):
            mount["data_class"] = classes[mount["mount_path"]]
    return mounts


def storage_evidence(db: Session, record: ReleaseRecord, agent: Agent) -> dict[str, Any]:
    """The candidate's mounts against live's, freshly read (§8.1)."""
    from app.services import storage_dlc

    out = storage_dlc.evidence(
        db, agent.workspace_id, version_spec(db, agent, record.candidate_version),
        _live_mounts(db, record, agent),
    )
    confirmed = _attachment(record, STORAGE_WRITE_CONFIRMATION)
    if confirmed:
        out["write_confirmation"] = {k: v for k, v in confirmed.items() if k != "kind"}
    return out


def refresh_storage(db: Session, record: ReleaseRecord, agent: Agent) -> dict[str, Any]:
    """Recompute the evidence and keep it on the record; returned for the report.
    An acknowledgement already given survives only while the evidence is unchanged."""
    out = storage_evidence(db, record, agent)
    previous = _attachment(record, STORAGE_EVIDENCE) or {}
    if previous.get("acknowledged_by") and previous.get("changes") == out["changes"]:
        out["acknowledged_by"] = previous["acknowledged_by"]
        out["acknowledged_at"] = previous.get("acknowledged_at")
    _set_attachment(record, STORAGE_EVIDENCE, out)
    return out


# ── gate evaluation ────────────────────────────────────────────────────────────


def _gate_plan(
    db: Session, record: ReleaseRecord, agent: Agent
) -> tuple[list[Any], list[str], dict[str, Any]]:
    """What a gate evaluation runs: the criteria rows, their evaluators and the golden
    set's splits. Raises the AppError a release that cannot be evaluated answers."""
    if not record.criteria_set_id:
        raise AppError("release.no_criteria",
                       "publish a criteria set for this agent before evaluating a release",
                       status_code=409,
                       next=[next_step("criteria.publish", agent_id=agent.id)])
    cset = db.get(criteria_svc.CriteriaSet, record.criteria_set_id)
    rows = criteria_svc.criteria_of(db, record.criteria_set_id)
    evaluators = sorted({
        (r.executor or {}).get("evaluator_id") for r in rows
        if (r.executor or {}).get("kind") == "evaluator" and (r.executor or {}).get("evaluator_id")
    })
    parent = golden_svc.for_criteria(db, agent.workspace_id, cset.lineage_id)
    if parent is not None and _lent_by(db, parent, agent.project_id):
        # another project's golden set (§11.2): a gate runs on it only at `use` level
        from app.models.shares import KIND_EVAL_DATASET
        from app.services import resource_shares

        if resource_shares.refused_ids(db, KIND_EVAL_DATASET, [parent.id], "use",
                                       project_id=agent.project_id):
            raise AppError("release.golden_share_read_only",
                           f"golden set '{parent.name}' is shared with this project "
                           "read-only — ask its project for use access", status_code=409)
    if parent is None:
        raise AppError("release.no_golden",
                       "create the golden set for these criteria before evaluating a release",
                       status_code=409,
                       next=[next_step("golden.create", agent_id=agent.id,
                                       lineage_id=cset.lineage_id)],
                       needs="perm:golden.admit")
    return rows, evaluators, golden_svc.splits_of(db, parent)


def gate_estimate(
    db: Session, record: ReleaseRecord, agent: Agent, workspace_ctx: Any, *, repeats: int = 1
) -> dict[str, Any]:
    """The cost of `start_evaluation` for this release: both gate splits × `repeats`,
    priced with the criteria's evaluators — the same estimate the gate enforces."""
    from app.dlc import cost as cost_svc

    rows, evaluators, splits = _gate_plan(db, record, agent)
    gate_items = [
        item for name in ("regression", "holdout") if splits.get(name)
        for item in golden_svc.active_items(splits[name])
    ]
    return cost_svc.estimate(
        db, agent=agent, workspace=db.get(Workspace, record.workspace_id),
        workspace_ctx=workspace_ctx, items=gate_items, evaluators=evaluators,
        repeats=repeats, criteria_rows=rows,
    )


def start_evaluation(
    db: Session,
    record: ReleaseRecord,
    agent: Agent,
    workspace_ctx: Any,
    *,
    actor: str,
    repeats: int = 1,
    submit: Any = None,
    confirm_cost: bool = False,
    is_admin: bool = False,
    confirm_storage: bool = False,
) -> list[str]:
    """Queue the regression + holdout runs the gate reads, against `candidate`.

    Priced first: the estimate covers both splits × `repeats`, and the workspace's
    `eval_cost_confirm_usd` / `eval_cost_max_usd` are enforced here, not only shown.
    A candidate that mounts shared-state storage read-write writes into it during the
    replay: 409 `storage.write_confirm_required` unless `confirm_storage` (§8.2, D-3);
    the confirmation is recorded on the record and in the audit journal.
    """
    if record.decision not in ("pending", "invalid", "blocked"):
        raise AppError("release.not_open", "this release is already decided", status_code=409)
    rows, evaluators, splits = _gate_plan(db, record, agent)
    from app.evaluation import agentcore_eval as ac

    if len(evaluators) > ac.MAX_BATCH_EVALUATORS:
        raise AppError("release.too_many_evaluators",
                       f"the criteria use {len(evaluators)} evaluators; a run applies at most "
                       f"{ac.MAX_BATCH_EVALUATORS}", status_code=422)
    from app.dlc import cost as cost_svc

    estimate = gate_estimate(db, record, agent, workspace_ctx, repeats=repeats)
    cost_svc.assert_allowed(estimate, confirmed=confirm_cost, is_admin=is_admin)
    from app.services import release_gates, storage_dlc

    # the agent's project's monthly budget (§11.3): a used-up budget refuses the run
    release_gates.assert_eval_budget(db, agent.project_id, estimate)

    writes = storage_dlc.require_write_confirmation(
        db, record.workspace_id, version_spec(db, agent, record.candidate_version),
        confirmed=confirm_storage, action="release.evaluate",
    )
    if submit is None:
        from app.evaluation import service as eval_service

        submit = eval_service.submit_run
    run_ids: list[str] = []
    golden_versions: dict[str, Any] = {}
    for name in ("regression", "holdout"):
        split = splits.get(name)
        items = golden_svc.active_items(split) if split else []
        if not items:
            continue
        golden_versions[name] = {"dataset_id": split.id,
                                 "version": golden_svc._version_label(split),
                                 "items": len(items)}
        lent = _lent_by(db, split, agent.project_id)
        if lent:  # the evidence names the project whose golden set it was (§11.2)
            golden_versions[name]["shared_from"] = lent
        run = submit(
            agent=agent,
            workspace=workspace_ctx,
            dataset_items=items,
            dataset_id=split.id,
            dataset_name=split.name,
            evaluators=evaluators,
            name=f"release {record.candidate_version} · {name}"[:64],
            description=f"gate evaluation of release {record.id}",
            repeats=repeats,
            qualifier=record.candidate_endpoint or CANDIDATE,
            criteria_set_id=record.criteria_set_id,
            criteria_set_version=record.criteria_set_version,
            split=name,
            agent_version=record.candidate_version,
        )
        run_ids.append(run.id)
    if not run_ids:
        parent_id = next((s.split_of for s in splits.values() if s.split_of), None)
        raise AppError("release.empty_golden",
                       "the golden set has no regression or holdout items", status_code=409,
                       next=[next_step("golden.open", agent_id=agent.id, dataset_id=parent_id)],
                       needs="perm:golden.admit")
    record.run_ids = run_ids
    record.golden_versions = golden_versions
    record.decision = "evaluating"
    record.gate_report = {}
    from app.evaluation.service import evaluator_set_hash

    record.evaluator_set_hash = evaluator_set_hash(evaluators)
    if writes:
        _set_attachment(record, STORAGE_WRITE_CONFIRMATION,
                        storage_dlc.confirmation(writes, actor))
        record_audit_event(workspace_id=record.workspace_id, actor=actor,
                           action="storage.write_confirmed",
                           target=f"{record.id}:{','.join(m['storage_id'] for m in writes)}",
                           db=db)
    record_audit_event(workspace_id=record.workspace_id, actor=actor,
                       action="release.evaluate", target=record.id, db=db)
    db.flush()
    return run_ids


def _lent_by(db: Session, row: Any, project_id: str | None) -> dict[str, str] | None:
    """`{project_id, name}` of the project that lent `row` (a criteria set, a golden
    split) to `project_id` through a share (§11.2); None for the project's own row."""
    owner = getattr(row, "project_id", None)
    if not owner or not project_id or owner == project_id:
        return None
    from app.services import resource_shares

    return {"project_id": owner,
            "name": resource_shares.project_names(db, {owner}).get(owner, owner)}


def shared_evidence(db: Session, record: ReleaseRecord, cset: Any | None) -> list[str]:
    """The release evidence's notes on resources another project lent: "used project
    X's criteria vN" / "used project X's golden set <split> vN" (§11.2)."""
    notes: list[str] = []
    lent = _lent_by(db, cset, record.project_id) if cset is not None else None
    if lent:
        notes.append(f"used project {lent['name']}'s criteria v{cset.version}")
    for split, entry in (record.golden_versions or {}).items():
        lent = (entry or {}).get("shared_from")
        if lent:
            version = entry.get("version")
            label = f"v{version}" if version else "(unpublished)"
            notes.append(f"used project {lent.get('name') or lent.get('project_id')}'s "
                         f"golden set {split} {label}")
    return notes


def provenance(
    db: Session, record: ReleaseRecord, runs: list[EvalRun], workspace: Workspace | None
) -> dict[str, Any]:
    issues: list[str] = []
    cset = db.get(criteria_svc.CriteriaSet, record.criteria_set_id) if record.criteria_set_id \
        else None
    if cset is None:
        issues.append("no criteria set")
    elif not cset.signed_by:
        issues.append(f"criteria v{cset.version} is not signed by the business owner")
    for run in runs:
        if str(run.agent_version or "") != str(record.candidate_version or ""):
            issues.append(f"run {run.id} evaluated version {run.agent_version}, "
                          f"not the candidate {record.candidate_version}")
        if (run.endpoint_qualifier or "") != (record.candidate_endpoint or CANDIDATE):
            issues.append(f"run {run.id} did not invoke the candidate endpoint")
        if run.criteria_set_id != record.criteria_set_id:
            issues.append(f"run {run.id} used another criteria version")
    golden = record.golden_versions or {}
    if "holdout" not in golden:
        issues.append("no holdout split was evaluated")
    return {
        "criteria_set_version": record.criteria_set_version,
        "criteria_signed_by": cset.signed_by if cset else None,
        "golden_versions": golden,
        "evaluator_set_hash": record.evaluator_set_hash,
        "candidate_version": record.candidate_version,
        "previous_live_version": record.previous_live_version,
        "shared": shared_evidence(db, record, cset),
        "issues": issues,
    }


_OUTCOME_KEYS = ("verdict", "redline_violations", "invalid", "gate_failures", "waived")


def _same_outcome(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """Whether two gate reports reach the same decision from the same runs."""
    def run_ids(report: dict[str, Any]) -> list[str]:
        return sorted(str(r.get("id")) for r in report.get("runs") or [])
    return run_ids(old) == run_ids(new) and all(
        old.get(k) == new.get(k) for k in _OUTCOME_KEYS
    )


def evaluate(db: Session, record: ReleaseRecord) -> dict[str, Any]:
    """Compute (or refresh) the gate report once every gate run has completed."""
    runs = [db.get(EvalRun, rid) for rid in record.run_ids or []]
    runs = [r for r in runs if r is not None]
    if not runs:
        raise AppError("release.not_evaluated", "start the gate evaluation first",
                       status_code=409,
                       next=[next_step("gate.open", agent_id=record.agent_id)])
    active = [r for r in runs if r.status not in ("completed", "failed", "stopped")]
    if active:
        return {"status": "evaluating", "runs": [{"id": r.id, "status": r.status} for r in runs]}
    failed = [r for r in runs if r.status != "completed"]
    rows = criteria_svc.criteria_of(db, record.criteria_set_id)
    workspace = db.get(Workspace, record.workspace_id)
    policy = calibration_svc.policy_of(workspace.release_policy if workspace else None)
    calibration = calibration_svc.calibrated_keys(db, record.workspace_id, record.agent_id,
                                                  rows, policy)
    waivers = list(db.scalars(select(Waiver).where(
        Waiver.workspace_id == record.workspace_id, Waiver.agent_id == record.agent_id,
    )).all())
    prov = provenance(db, record, runs, workspace)
    if failed:
        prov["issues"].append(f"{len(failed)} gate run(s) did not complete")
    missing_summary = [r.id for r in runs if not (r.criteria_summary or {}).get("criteria")]
    if missing_summary:
        prov["issues"].append("criterion results are missing for run(s) "
                              + ", ".join(missing_summary))
    previous = db.scalars(
        select(ReleaseRecord).where(
            ReleaseRecord.agent_id == record.agent_id, ReleaseRecord.decision == "released",
        ).order_by(ReleaseRecord.decided_at.desc())
    ).first()
    report = gate_engine.decide(
        rows=rows,
        summaries=[r.criteria_summary or {} for r in runs if r.status == "completed"],
        calibration=calibration,
        waivers=waivers,
        provenance=prov,
        previous=(previous.gate_report if previous else None),
    )
    report["runs"] = [{"id": r.id, "split": r.split, "status": r.status,
                       "denominator": r.denominator} for r in runs]
    # Every read of the gate re-derives the report, so `decide` stamps "now". The
    # verdict was reached when the outcome last changed, not when someone opened the
    # page: keep the earlier stamp while the same runs give the same outcome.
    stored = record.gate_report or {}
    if stored.get("decided_at") and _same_outcome(stored, report):
        report["decided_at"] = stored["decided_at"]
    agent = db.get(Agent, record.agent_id)
    if agent is not None:
        report["storage"] = refresh_storage(db, record, agent)
    record.gate_report = report
    record.waiver_ids = [w["waiver"]["id"] for w in report["criteria"] if w.get("waiver")]
    record.decision = {"PASS": "pending", "BLOCKED": "blocked", "INVALID": "invalid"}[
        report["verdict"]
    ]
    db.flush()
    return {"status": "decided", "report": report}


def sign(db: Session, record: ReleaseRecord, agent: Agent, control: Any, *, actor: str,
         note: str = "", actor_user_id: str | None = None,
         storage_ack: bool = False, expect_version: str | None = None) -> ReleaseRecord:
    """Release the candidate. A storage change that needs sign-off (§8.1) needs
    `storage_ack`: 409 `release.storage_ack_required` otherwise, with the changes.
    `expect_version`: the candidate the signer saw."""
    _expect("candidate", expect_version, record.candidate_version)
    report = record.gate_report or {}
    if report.get("verdict") != "PASS":
        raise AppError("release.gate_not_passed",
                       "only a release whose gate report is PASS can be released",
                       {"verdict": report.get("verdict")}, status_code=409,
                       next=[next_step("gate.open", agent_id=agent.id)])
    if record.decision != "pending":
        raise AppError("release.not_open", "this release is already decided", status_code=409)
    actor_user_id = user_id_for(actor, actor_user_id)
    # the same person by account id when both sides carry one (design §3.6), else by name
    if same_actor(record.requested_by, record.requested_by_user_id, actor, actor_user_id):
        raise AppError("release.self_sign", "the requester cannot sign their own release",
                       status_code=409, needs="perm:release.sign")
    # `live` may have moved since the candidate was deployed. Kept before the move, which can
    # outlast this request; where `live` is at the candidate already, this repeats a sign-off
    current = endpoint_version(control, agent, LIVE)
    if current and current not in (record.candidate_version, record.previous_live_version):
        record.previous_live_version = current
        db.commit()
    storage = refresh_storage(db, record, agent)
    if storage["requires_ack"]:
        if not storage_ack:
            raise AppError(
                "release.storage_ack_required",
                "this release changes read-write storage mounts — acknowledge the storage "
                "changes to sign it",
                {"changes": [c for c in storage["changes"] if c["requires_ack"]]},
                status_code=409,
            )
    _started(agent.id, record.candidate_version)
    with _asking(db, agent, record.candidate_version):
        _point_live(control, agent, record.candidate_version)
    if storage["requires_ack"]:
        storage["acknowledged_by"], storage["acknowledged_at"] = actor, _now().isoformat()
        _set_attachment(record, STORAGE_EVIDENCE, storage)
    record.decision = "released"
    record.decided_by = actor
    record.decided_by_user_id = actor_user_id
    record.decided_at = _now()
    record.note = note[:2000] or record.note
    record.rollback_target = {"version": record.previous_live_version}
    record_audit_event(workspace_id=record.workspace_id, actor=actor,
                       action="release.sign", target=record.id, db=db)
    if storage["requires_ack"]:
        record_audit_event(workspace_id=record.workspace_id, actor=actor,
                           action="release.storage_ack", target=record.id, db=db)
    db.flush()
    return record


def block(db: Session, record: ReleaseRecord, *, actor: str, note: str,
          actor_user_id: str | None = None) -> ReleaseRecord:
    if record.decision in ("released", "rolled_back", "superseded"):
        raise AppError("release.not_open", "this release is already decided", status_code=409)
    record.decision = "blocked"
    record.decided_by = actor
    record.decided_by_user_id = user_id_for(actor, actor_user_id)
    record.decided_at = _now()
    record.note = note[:2000]
    record_audit_event(workspace_id=record.workspace_id, actor=actor,
                       action="release.block", target=record.id, db=db)
    db.flush()
    return record


def last_released(db: Session, agent_id: str) -> ReleaseRecord | None:
    """The release a rollback takes back; the next one, once that is rolled back."""
    return db.scalars(
        select(ReleaseRecord).where(
            ReleaseRecord.agent_id == agent_id, ReleaseRecord.decision == "released",
        ).order_by(ReleaseRecord.decided_at.desc())
    ).first()


def rollback_version(db: Session, agent: Agent) -> str | None:
    """The version `rollback` goes back to next, for which the agent's role keeps what the
    version needs. None once something was published past the gate since the last release:
    that release may be long ago, and going back over it gives the role what it needs first
    (`agent_images.before_rollback`)."""
    current = live_version(db, agent)
    last, _ = _last_to_take_back(db, agent, current)
    if last is None or current != last.candidate_version:
        return None
    return last.previous_live_version


def _last_to_take_back(
    db: Session, agent: Agent, current: str | None,
) -> tuple[ReleaseRecord | None, bool]:
    """The release a rollback takes back, and whether it was never recorded as one: its
    sign-off waited longer than the request or the process lasted, and AWS moved `live` to the
    candidate after that. Going by the records alone would skip the version before it."""
    last = last_released(db, agent.id)
    if current is None or (last is not None and current == last.candidate_version):
        return last, False
    newer = [ReleaseRecord.created_at > last.created_at] if last is not None else []
    unrecorded = db.scalars(
        select(ReleaseRecord).where(
            ReleaseRecord.agent_id == agent.id, ReleaseRecord.candidate_version == current,
            ReleaseRecord.candidate_endpoint == CANDIDATE,
            ReleaseRecord.decision.not_in(("released", "rolled_back")),
            ReleaseRecord.previous_live_version.is_not(None), *newer,
        ).order_by(ReleaseRecord.created_at.desc())
    ).first()
    return (unrecorded, True) if unrecorded is not None else (last, False)


def rollback(db: Session, agent: Agent, control: Any, *, actor: str, note: str = "",
             actor_user_id: str | None = None, expect_version: str | None = None) -> dict:
    """Re-point `live` at the version it served before the last release, also when that
    release happened but could not be recorded. `expect_version`: the live version the caller
    saw; without it, asking twice goes back twice."""
    if getattr(agent, "endpoint_mode", None) != "live":
        raise AppError("release.not_live", "this agent does not serve through a live endpoint",
                       status_code=409, next=[next_step("release.migrate", agent_id=agent.id)])
    current = endpoint_version(control, agent, LIVE)
    last, unrecorded = _last_to_take_back(db, agent, current)
    if last is None or not last.previous_live_version:
        raise AppError("release.nothing_to_roll_back",
                       "no released version with a previous live version", status_code=409)
    _expect("live version", expect_version, current)
    from app.services import agent_images
    from app.services.workspace import context_for_workspace

    _started(agent.id, last.previous_live_version)
    changed = agent_images.before_rollback(
        agent, context_for_workspace(agent.workspace_id), control, last.previous_live_version)
    with _asking(db, agent, last.previous_live_version):
        _point_live(control, agent, last.previous_live_version, role_changed=changed)
    last.decision = "rolled_back"
    if unrecorded:
        last.decided_by, last.decided_at = actor, _now()
        last.decided_by_user_id = user_id_for(actor, actor_user_id)
        last.note = f"{last.note} (served without a recorded sign-off)".strip()[:2000]
    rolled = ReleaseRecord(
        workspace_id=agent.workspace_id, agent_id=agent.id,
        candidate_version=last.previous_live_version, candidate_endpoint=LIVE,
        previous_live_version=current, criteria_set_id=last.criteria_set_id,
        criteria_set_version=last.criteria_set_version, decision="rolled_back",
        requested_by=actor, decided_by=actor, decided_at=_now(),
        requested_by_user_id=user_id_for(actor, actor_user_id),
        decided_by_user_id=user_id_for(actor, actor_user_id),
        note=note[:2000] or f"rollback of release {last.id}",
        rollback_target={"from_release": last.id},
    )
    db.add(rolled)
    waiting = pending_for(db, agent.workspace_id, agent.id)
    if waiting is not None:  # its page shows what it replaces, and what a rollback returns to
        waiting.previous_live_version = last.previous_live_version
    record_audit_event(workspace_id=agent.workspace_id, actor=actor,
                       action="release.rollback", target=agent.id, db=db)
    db.flush()
    return {"live_version": last.previous_live_version, "record_id": rolled.id}


def live_state(control: Any, agent: Agent) -> dict[str, Any]:
    """Its ``error`` is not cut: what the agent has set is hidden in it first (`routers/dlc.py`)."""
    state: dict[str, Any] = {"endpoint_mode": agent.endpoint_mode or "default",
                             "ledger_version": agent.version}
    ok, reason = gateable(agent)
    state["gateable"], state["gateable_reason"] = ok, reason
    if agent.endpoint_mode == "live" and control is not None:
        try:
            state["live_version"] = endpoint_version(control, agent, LIVE)
            state["candidate_version"] = endpoint_version(control, agent, CANDIDATE)
        except Exception as exc:  # noqa: BLE001
            state["error"] = whole_reason(f"{type(exc).__name__}: {exc}")
    return state


# ── waivers ────────────────────────────────────────────────────────────────────


def request_waiver(
    db: Session,
    *,
    workspace_id: str,
    agent_id: str,
    criterion_key: str,
    actual: float | None,
    threshold: float | None,
    reason: str,
    risk_owner: str,
    compensating_control: str,
    expires_on: datetime,
    actor: str,
    actor_user_id: str | None = None,
) -> Waiver:
    cset = criteria_svc.agent_set(db, workspace_id, agent_id)
    if cset is None:
        raise AppError("waiver.no_criteria", "the agent has no published criteria set",
                       status_code=409, next=[next_step("criteria.publish", agent_id=agent_id)])
    row = next((c for c in criteria_svc.criteria_of(db, cset.id) if c.key == criterion_key),
               None)
    if row is None:
        raise NotFoundError("waiver.unknown_criterion", "criterion not in the agent's set")
    if row.tier == "redline":
        raise AppError("waiver.redline", "red lines are never waived", status_code=409,
                       next=[next_step("criteria.open", agent_id=agent_id,
                                       lineage_id=cset.lineage_id, criterion=criterion_key)])
    expires = _aware(expires_on)
    if expires is None or expires <= _now():
        raise AppError("waiver.bad_expiry", "a waiver expires in the future")
    if expires > _now() + timedelta(days=MAX_WAIVER_DAYS):
        raise AppError("waiver.too_long",
                       f"a waiver lasts at most {MAX_WAIVER_DAYS} days")
    if not reason.strip() or not risk_owner.strip():
        raise AppError("waiver.incomplete", "a waiver names its reason and risk owner")
    waiver = Waiver(
        workspace_id=workspace_id, agent_id=agent_id, criterion_key=criterion_key,
        criteria_lineage_id=cset.lineage_id, criteria_set_version=cset.version,
        actual=actual, threshold=threshold, reason=reason[:2000], risk_owner=risk_owner[:64],
        compensating_control=compensating_control[:2000], expires_on=expires,
        status="requested", requested_by=actor,
        requested_by_user_id=user_id_for(actor, actor_user_id),
    )
    db.add(waiver)
    record_audit_event(workspace_id=workspace_id, actor=actor, action="waiver.request",
                       target=f"{agent_id}:{criterion_key}", db=db)
    db.flush()
    return waiver


def decide_waiver(db: Session, waiver: Waiver, *, actor: str, approve: bool,
                  note: str = "", actor_user_id: str | None = None) -> Waiver:
    if waiver.status != "requested":
        raise AppError("waiver.not_open", "this waiver is already decided", status_code=409)
    actor_user_id = user_id_for(actor, actor_user_id)
    if approve and same_actor(waiver.requested_by, waiver.requested_by_user_id,
                              actor, actor_user_id):
        raise AppError("waiver.self_approve", "the requester cannot approve their own waiver",
                       status_code=409, needs="perm:waiver.approve")
    waiver.status = "approved" if approve else "rejected"
    waiver.approved_by = actor
    waiver.approved_by_user_id = actor_user_id
    waiver.approved_at = _now()
    waiver.note = note[:2000]
    record_audit_event(workspace_id=waiver.workspace_id, actor=actor,
                       action=f"waiver.{'approve' if approve else 'reject'}",
                       target=waiver.id, db=db)
    db.flush()
    return waiver


def revoke_waiver(db: Session, waiver: Waiver, *, actor: str) -> Waiver:
    if waiver.status not in ("requested", "approved"):
        raise AppError("waiver.not_open", "this waiver is no longer open", status_code=409)
    waiver.status = "revoked"
    record_audit_event(workspace_id=waiver.workspace_id, actor=actor, action="waiver.revoke",
                       target=waiver.id, db=db)
    db.flush()
    return waiver


def waiver_out(w: Waiver, *, history: int | None = None) -> dict[str, Any]:
    expires = _aware(w.expires_on)
    return {
        "id": w.id,
        "agent_id": w.agent_id,
        "criterion_key": w.criterion_key,
        "criteria_set_version": w.criteria_set_version,
        "actual": w.actual,
        "threshold": w.threshold,
        "reason": w.reason,
        "risk_owner": w.risk_owner,
        "compensating_control": w.compensating_control,
        "expires_on": expires.isoformat() if expires else None,
        "expired": bool(expires and expires <= _now()),
        "active": gate_engine.waiver_active(w),
        "status": w.status,
        "requested_by": w.requested_by,
        "approved_by": w.approved_by,
        "approved_at": w.approved_at.isoformat() if w.approved_at else None,
        "note": w.note,
        "times_waived": history,
        "created_at": w.created_at.isoformat() if w.created_at else None,
    }


def endpoint_status(agent: Agent, control: Any, name: str) -> str | None:
    """`READY` / `DELETING` / … for a named endpoint, or None once AWS forgot it."""
    try:
        if agent.method == "harness":
            from app.services.agentcore import harness as hc

            detail = hc.get_harness_endpoint(control, agent.resource_id, name)
        else:
            from app.services.agentcore import runtime as rt

            detail = rt.get_runtime_endpoint(
                control, runtime_id=agent.resource_id, endpoint_name=name
            )
    except Exception as exc:  # noqa: BLE001
        if type(exc).__name__ in ("ResourceNotFoundException", "NotFoundException"):
            return None
        raise
    return str((detail or {}).get("status") or "UNKNOWN")


def _endpoint_gone(agent: Agent, control: Any, name: str) -> bool:
    """True once AWS no longer knows this endpoint."""
    return endpoint_status(agent, control, name) is None


def delete_runtime_or_defer(agent: Any, client: Any) -> None:
    """Delete ``agent``'s AgentCore Runtime after its named endpoints were asked to go.

    A gated agent's ``live`` / ``candidate`` endpoints can stay DELETING past
    `delete_endpoints`' wait, and AgentCore answers ``DeleteAgentRuntime`` with a
    ConflictException until they are gone. Like the harness path, that is reported as
    ``AppError("agent.teardown_pending")``: the route marks the row deleted and
    `dlc.scheduler.sweep_deleted_resources` finishes the AWS delete, instead of the
    console answering 409 to an operator who can only retry by hand.
    """
    from app.core.errors import AppError
    from app.services.agentcore import runtime as rt

    try:
        rt.delete_runtime(client, agent.resource_id)
    except client.exceptions.ResourceNotFoundException:
        pass
    except client.exceptions.ConflictException as exc:
        raise AppError(
            "agent.teardown_pending",
            "the runtime endpoints are still being deleted on AWS; the agent is removed "
            "from the console and the runtime is deleted automatically once AWS lets go",
            {"resource_id": agent.resource_id},
        ) from exc


def delete_endpoints(
    agent: Agent, control: Any, *, log: Any = None, timeout_s: float = ENDPOINT_DELETE_TIMEOUT_S,
) -> list[dict[str, Any]]:
    """Delete the named endpoints a gated agent serves through, and WAIT for them.

    AgentCore will not delete a runtime/harness that still has endpoints, and
    `DeleteHarnessEndpoint` / `DeleteAgentRuntimeEndpoint` are asynchronous — the
    endpoint sits in DELETING for a while. Returning as soon as the calls are issued
    made the agent delete fail with "has endpoints that must be deleted first", which
    is exactly the trap this function exists to avoid. So both deletes are issued
    first (AWS removes them in parallel) and then each is waited out.

    Every failure is reported rather than raised: a stuck endpoint must not make an
    agent undeletable, and the caller's own delete will say so if it still cannot run.
    """
    out: list[dict[str, Any]] = []
    if not agent.resource_id or getattr(agent, "endpoint_mode", None) != "live":
        return out
    issued: list[str] = []
    for name in (CANDIDATE, LIVE):
        status = "deleted"
        try:
            if agent.method == "harness":
                from app.services.agentcore import harness as hc

                if not hc.delete_harness_endpoint(control, agent.resource_id, name):
                    status = "absent"
            else:
                from app.services.agentcore import runtime as rt

                rt.delete_runtime_endpoint(control, runtime_id=agent.resource_id,
                                           endpoint_name=name)
        except Exception as exc:  # noqa: BLE001 — never block the agent's deletion
            kind = type(exc).__name__
            if kind in ("ResourceNotFoundException", "NotFoundException"):
                status = "absent"
            else:
                # already DELETING from an earlier attempt still has to be waited out
                status = "deleting" if kind == "ConflictException" else f"skipped:{kind}"
                if status.startswith("skipped"):
                    logger.warning("agent %s: could not delete endpoint %s: %s: %s",
                                   agent.id, name, kind, exc)
        if status in ("deleted", "deleting"):
            issued.append(name)
        out.append({"endpoint": name, "status": status})
        if log:
            log(f"endpoint {name}: {status}")
    deadline = _time.monotonic() + timeout_s
    for name in issued:
        row = next(r for r in out if r["endpoint"] == name)
        while _time.monotonic() < deadline:
            try:
                if _endpoint_gone(agent, control, name):
                    row["status"] = "deleted"
                    break
            except Exception as exc:  # noqa: BLE001
                row["status"] = f"unknown:{type(exc).__name__}"
                break
            _sleep(ENDPOINT_DELETE_POLL_S)
        else:
            row["status"] = "timeout"
            logger.warning("agent %s: endpoint %s still present after %ss",
                           agent.id, name, timeout_s)
        if log:
            log(f"endpoint {name}: {row['status']}")
    return out
