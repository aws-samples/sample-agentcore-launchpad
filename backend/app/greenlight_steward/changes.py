"""The user's confirmation gate for every change the steward proposes.

``request`` records a pending change and returns what the MODEL sees: an id and an
instruction to stop — never the one-time code. The kind the card shows is read from
the project itself (``state.plan_kind`` for an apply), not taken from the model, and
the request records a digest of the project's plans and policy sets
(``state.digest``). The console shows the user the change, its exact command and stdin,
the plan's own changes and the code; ``confirm`` runs the command only for the
conversation's owner, with that code, within ``TTL``, once, and only while the plans
and policy sets are still the ones the change was requested against. Before it runs,
the stored command passes ``commands.parse`` again, so a change recorded under an
older rule set is checked against today's.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.models.greenlight import GreenlightChange, GreenlightConversation

from . import binding, commands, reset, runner, state

logger = logging.getLogger(__name__)

TTL = timedelta(minutes=30)
# a change still `running` this long after it was confirmed outlived its run (the
# console restarted under it): its outcome is not known
RUNNING_STALE = timedelta(seconds=runner.ACTION_TIMEOUT_S + 300)
KIND_LABELS = {
    "approve": "Approve",
    "enforce": "Enforce",
    "deploy_log_only": "Deploy as log only",
    "deploy_per_policy": "Deploy per policy",
    "back_to_log_only": "Back to log only",
    "switch_to_enforce": "Switch to enforce",
    "switch_to_log_only": "Switch to log only",
    "rollback": "Rollback",
    "remove": "Remove",
    "accept": "Accept",
}
OPEN = ("pending",)
# `stale`: the plans or policy sets changed after the request, so it can never run
DECIDED = ("executed", "failed", "unknown", "rejected", "expired", "superseded", "stale")


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def in_thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="greenlight-change").start()


def new_code() -> str:
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


def full_deployment(steward: binding.Steward, command: commands.Command) -> commands.Command:
    """``--deployment`` as the plugin resolves it (an id prefix names the first
    matching deployment), written out in full so the card, the digest and the
    confirmation all name the same plan."""
    given = command.option("--deployment")
    if not given:
        return command
    full = state.resolve_deployment(steward.project_dir, given)
    if full == given:
        return command
    argv = list(command.argv)
    argv[argv.index("--deployment") + 1] = full
    return commands.Command(command.module, command.action, tuple(argv), command.stdin,
                            command.gated_kinds)


def derive_kind(steward: binding.Steward, command: commands.Command) -> str:
    """The kind of change ``command`` is, from the project's own records."""
    if (command.module, command.action) == ("agentcore.deploy", "apply"):
        deployment = command.option("--deployment")
        if not deployment:
            raise commands.CommandError("bad_command", "apply needs --deployment")
        return state.plan_kind(steward.project_dir, deployment)
    (kind,) = command.gated_kinds
    return kind


def _plan_words(project: Path, deployment: str, kind: str) -> str:
    """One plan as the refusal says it: its id, kind, mode and engine."""
    plan = state.plan_summary(project, deployment)
    engine = plan["engine"]
    parts = [f"mode {plan['mode'] or 'none'}"]
    if engine["from"] or engine["to"]:
        parts.append(f"engine {engine['from'] or '?'} to {engine['to'] or '?'}")
    elif engine["after"]:
        parts.append(f"engine {engine['after']} after")
    return f"plan {deployment} is {KIND_LABELS.get(kind, kind)} ({', '.join(parts)})"


def _refuse_wrong_plan(project: Path, command: commands.Command, deployment: str,
                       derived: str, claimed: str) -> None:
    """An apply is a pick the user made (Log only, Enforce, Rollback ...) carried out by
    the plan made for it. Refuse to ask the learner to confirm a plan that is not the
    one they picked: a plan of another kind than the model says the user chose, or one
    the project has since planned something else after (the user picked again). The
    refusal tells the model to plan again, never to rewrite its claim to fit."""
    if not claimed:
        raise commands.CommandError(
            "plan_mismatch",
            "say which change the user chose in `kind` (what they picked, not what the "
            f"plan is): Launchpad compares it with {deployment}. Nothing was proposed.")
    if claimed not in KIND_LABELS:
        raise commands.CommandError("plan_mismatch", f"{claimed!r} is not a kind of change")
    redo = ("Do not change `kind` to fit the plan: the user's pick is what counts. Plan "
            "again in the mode they picked, read the plan's whole output (never cut it "
            "with head or tail, or you miss the new deployment id), and ask for that "
            "deployment. Nothing was proposed.")
    if claimed != derived:
        raise commands.CommandError(
            "plan_mismatch",
            f"you said the user chose {KIND_LABELS[claimed]}, but "
            f"{_plan_words(project, deployment, derived)}. {redo}")
    if "--resume" in command.argv or "--undo" in command.argv:
        return  # finishing or undoing an apply that stopped is not a new pick
    newer = state.newer_plan_that_differs(project, deployment)
    if newer is not None:
        newer_id, newer_kind = newer
        raise commands.CommandError(
            "plan_superseded",
            f"{_plan_words(project, deployment, derived)}, but {newer_id} was planned "
            f"after it and is {KIND_LABELS.get(newer_kind, newer_kind)}: the user "
            "has picked again since. If they picked the newer one, ask for "
            f"{newer_id}; if they picked this one, plan it again so it is the newest. "
            "Nothing was proposed.")


def request(
    db: Session,
    steward: binding.Steward,
    *,
    workspace_id: str,
    conversation_id: str,
    owner_principal: str,
    kind: str,
    command: commands.Command,
    summary: str,
) -> tuple[GreenlightChange, dict[str, Any]]:
    """Record one pending change (superseding any other still open in the
    conversation) and return it with the model's tool result."""
    if not command.gated:
        raise commands.CommandError(
            "not_a_change", f"{command.module} {command.action} needs no confirmation: "
            "run it with greenlight_run"
        )
    project = runner.ensure_project_dir(steward)
    state.check(project, steward.scope)
    command = full_deployment(steward, command)
    derived = derive_kind(steward, command)
    deployment = command.option("--deployment")
    if (command.module, command.action) == ("agentcore.deploy", "apply"):
        _refuse_wrong_plan(project, command, deployment or "", derived, kind)
    db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.conversation_id == conversation_id,
               GreenlightChange.status.in_(OPEN))
        .values(status="superseded", decided_at=_now())
    )
    scope = steward.scope
    row = GreenlightChange(
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        owner_principal=owner_principal,
        scope_kind=scope.kind,
        scope_ref=scope.gateway_id if scope.kind == "gateway" else "",
        kind=derived,
        argv=list(command.argv),
        stdin=command.stdin,
        summary=(summary or "").strip()[:2000],
        code=new_code(),
        state_digest=state.digest(project),
        plan=state.plan_summary(project, deployment) if deployment else None,
    )
    db.add(row)
    db.commit()
    result = {
        "status": "awaiting_learner",
        "change_id": row.id,
        "kind": KIND_LABELS[derived],
        "instruction": (
            "Nothing has run. Launchpad now shows the user this change with a "
            "confirmation. Tell them in one or two sentences what it does and that they "
            "confirm or reject it in the console, then end your turn. Do not run it, "
            "and do not ask for a code."
        ),
    }
    if kind and kind != derived:
        result["note"] = (f"The plan is a {KIND_LABELS[derived]} change, not "
                          f"{KIND_LABELS.get(kind, kind)}; describe it as such.")
    return row, result


def projection(row: GreenlightChange, *, with_code: bool) -> dict[str, Any]:
    out = {
        "id": row.id,
        "conversation_id": row.conversation_id,
        "kind": row.kind,
        "label": KIND_LABELS.get(row.kind, row.kind),
        "command": commands.Command(module="", action="", argv=tuple(row.argv)).display(),
        "stdin": row.stdin,
        "plan": row.plan,
        "summary": row.summary,
        "status": row.status,
        "decided_by": row.decided_by,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "expires_at": (_aware(row.created_at) + TTL).isoformat() if row.created_at else None,
        "exit_code": row.exit_code,
        "result": row.result,
    }
    if with_code and row.status == "pending":
        out["code"] = row.code
    return out


def owned(db: Session, change_id: str, principal: str) -> GreenlightChange:
    row = db.get(GreenlightChange, change_id)
    if row is None or row.owner_principal != principal:
        raise NotFoundError("greenlight change", change_id)
    return row


def _transition(db: Session, row: GreenlightChange, values: dict[str, Any],
                status_from: str = "pending") -> bool:
    """One conditional status change: whoever moves the row first wins."""
    moved = db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.id == row.id, GreenlightChange.status == status_from)
        .values(**values)
    ).rowcount
    db.commit()
    db.refresh(row)
    return moved == 1


def expire(db: Session, row: GreenlightChange) -> bool:
    if row.status == "pending" and _now() - _aware(row.created_at) > TTL:
        return _transition(db, row, {"status": "expired", "decided_at": _now()})
    return False


def settle_stale(db: Session, row: GreenlightChange) -> bool:
    """A change left `running` past its run's time limit: the console restarted under
    it, so what it changed is not known."""
    if row.status == "running" and row.decided_at and (
        _now() - _aware(row.decided_at) > RUNNING_STALE
    ):
        return _transition(db, row, {
            "status": "unknown",
            "result": {"exitCode": None, "result": {
                "error": "the console stopped while this change ran; what it changed is "
                         "not known: check the gateway and its policies (read only)",
                "reason": "interrupted"}},
        }, status_from="running")
    return False


def _closed(row: GreenlightChange) -> AppError:
    return AppError("greenlight_change.closed", f"this change is {row.status}", status_code=409)


def reject(db: Session, change_id: str, principal: str, username: str) -> GreenlightChange:
    row = owned(db, change_id, principal)
    if expire(db, row) or row.status != "pending":
        raise _closed(row)
    if not _transition(db, row, {"status": "rejected", "decided_by": username,
                                 "decided_at": _now()}):
        raise _closed(row)
    return row


def confirm(
    db: Session,
    steward: binding.Steward,
    change_id: str,
    principal: str,
    username: str,
    code: str,
    background: Callable[[Callable[[], None]], None] | None = in_thread,
) -> GreenlightChange:
    row = owned(db, change_id, principal)
    if expire(db, row) or row.status != "pending":
        raise _closed(row)
    typed = (code or "").strip().upper().encode("utf-8")
    if not hmac.compare_digest(typed, row.code.encode("utf-8")):
        raise AppError("greenlight_change.bad_code", "the confirmation code does not match",
                       status_code=422)
    # Re-check the stored command against the scope as it is now, before anything runs.
    try:
        checked = commands.parse(
            commands.Command(module="", action="", argv=tuple(row.argv)).display(),
            row.stdin,
            scope=commands.Scope.of(steward),
            project_dir=str(steward.project_dir),
            profile=binding.PROFILE,
        )
        project = runner.ensure_project_dir(steward)
        state.check(project, steward.scope)
        kind = derive_kind(steward, checked)
        current = state.digest(project)
    except commands.CommandError as exc:
        raise AppError("greenlight_change.out_of_scope", str(exc), status_code=409) from exc
    if not checked.gated:
        raise AppError("greenlight_change.out_of_scope", "the change no longer matches its kind",
                       status_code=409)
    if kind != row.kind or (row.state_digest and current != row.state_digest):
        # it can never run as requested: say so on the card instead of leaving it pending
        _transition(db, row, {"status": "stale", "decided_by": username,
                              "decided_at": _now()})
        raise AppError(
            "greenlight_change.state_changed",
            "the project's plans or policy sets changed after this change was requested; "
            "ask the steward for it again",
            status_code=409,
        )
    # one transition pending → running: a second click or a racing request loses here
    if not _transition(db, row, {"status": "running", "decided_by": username,
                                 "decided_at": _now()}):
        raise AppError("greenlight_change.closed", "this change was already decided",
                       status_code=409)
    finish = _finisher(row.id, steward, checked)
    if background is None:
        finish()
    else:
        background(finish)
    db.refresh(row)
    return row


CLOSE_RUN = "sh scripts/run project.runs complete --project-dir <project>"
CLOSE_RUN_TIMEOUT_S = 120


def _other_pending(session: Session, change_id: str) -> bool:
    """Whether some other change on the same gateway scope, for the same owner (so the
    same project folder and run), still waits for the user's confirmation."""
    row = session.get(GreenlightChange, change_id)
    conversation = session.get(GreenlightConversation, row.conversation_id) if row else None
    if row is None or conversation is None:
        return True
    return session.query(GreenlightChange.id).join(
        GreenlightConversation, GreenlightConversation.id == GreenlightChange.conversation_id
    ).filter(
        GreenlightChange.id != change_id,
        GreenlightChange.status.in_(OPEN),
        GreenlightChange.owner_principal == row.owner_principal,
        GreenlightConversation.scope_kind == conversation.scope_kind,
        GreenlightConversation.scope_ref == conversation.scope_ref,
    ).first() is not None


def settle_run(
    steward: binding.Steward, checked: commands.Command, status: str, change_id: str,
    session_factory: Callable[[], Session],
) -> dict[str, Any] | None:
    """What became of the plugin's run once an apply ended (``None`` for anything else).

    The run an apply belongs to stays open until ``project.runs complete``, which the
    skill leaves to the model's next turn. But the model learns an apply ran only when
    the learner writes again, so a conversation that ends at the card leaves the run
    open, and the next ``enforce`` / ``remove`` (in any chat) is refused with
    ``run_in_progress``. So an apply that RAN (exit 0) and leaves nothing else waiting
    for the learner's confirmation completes its run here, with the plugin's own
    ``project.runs complete``: it changes nothing on the gateway, refuses a run that
    changes a policy set (``needs_approval``: approving is the user's step), refuses an
    apply that stopped partway, and ends a run whose last deploy failed ``failed``. The
    outcome is recorded on the change, so the card and the report to the model say it.
    An apply that failed or was stopped leaves its run open for a retry: the card says
    so."""
    if (checked.module, checked.action) != ("agentcore.deploy", "apply"):
        return None
    if status != "executed":
        return {"closed": False, "reason": "not_applied"}
    try:
        session = session_factory()
        try:
            waiting = _other_pending(session, change_id)
        finally:
            session.close()
        if waiting:
            return {"closed": False, "reason": "change_waiting"}
        command = commands.parse(
            CLOSE_RUN, None, scope=commands.Scope.of(steward),
            project_dir=str(steward.project_dir), profile=binding.PROFILE)
        outcome = runner.run(steward, command, timeout=CLOSE_RUN_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 — the change itself stays as it ended
        logger.exception("greenlight change %s: its run was not closed", change_id)
        return {"closed": False, "reason": "not_runnable", "message": type(exc).__name__}
    body = outcome.as_result().get("result")
    body = body if isinstance(body, dict) else {}
    if outcome.exit_code == 0:
        return {"closed": True, "id": body.get("run"), "status": body.get("status")}
    reason = str(body.get("reason") or "error")
    if reason == "no_open_run":
        return None  # the model closed it first
    return {"closed": False, "reason": reason, "message": str(body.get("error") or "")[:300]}


def _gateway_started_over(
    steward: binding.Steward, change_id: str, status: str, exit_code: int | None,
    session_factory: Callable[[], Session],
) -> dict[str, Any] | None:
    """After a full Remove ran (exit 0): archive the gateway's project folders and mark
    its earlier conversations read-only (``reset``). ``None`` for any other change, a
    failed or stopped apply, and a removal that leaves policies in place."""
    if status != "executed" or exit_code != 0:
        return None
    session = session_factory()
    try:
        row = session.get(GreenlightChange, change_id)
        if row is None or row.kind != "remove" or not reset.removes_everything(row.plan):
            return None
        return reset.after_full_remove(steward, session)
    except Exception as exc:  # noqa: BLE001 — the Remove itself has run; it stays as it ended
        logger.exception("greenlight change %s: the gateway was not reset", change_id)
        return {"archived": [], "conversations": 0, "error": type(exc).__name__}
    finally:
        session.close()


def _finisher(
    change_id: str, steward: binding.Steward, checked: commands.Command
) -> Callable[[], None]:
    """Run the confirmed command and record how it ended, in its own session (the
    plugin's apply can outlast the console's HTTP request). Whatever happens, the row
    leaves `running`."""
    from app.core.db import SessionLocal

    def finish() -> None:
        try:
            outcome = runner.run(steward, checked, confirmed=True)
            status = ("unknown" if outcome.timed_out
                      else "executed" if outcome.exit_code == 0 else "failed")
            result = outcome.as_result()
            run = settle_run(steward, checked, status, change_id, SessionLocal)
            if run is not None:
                result = {**result, "run": run}
            started_over = _gateway_started_over(steward, change_id, status, outcome.exit_code,
                                                 SessionLocal)
            if started_over is not None:
                result = {**result, "gateway_reset": started_over}
            values = {"exit_code": outcome.exit_code, "result": result, "status": status}
        except BaseException as exc:  # noqa: BLE001 — recorded, then re-raised
            logger.exception("greenlight change %s did not finish", change_id)
            values = {"status": "failed", "result": {"exitCode": None, "result": {
                "error": f"Launchpad could not run the change: {type(exc).__name__}",
                "reason": "not_runnable"}}}
            if not isinstance(exc, Exception):
                _record(SessionLocal, change_id, values)
                raise
        _record(SessionLocal, change_id, values)

    return finish


def _record(session_factory: Callable[[], Session], change_id: str,
            values: dict[str, Any]) -> None:
    session = session_factory()
    try:
        session.execute(
            update(GreenlightChange)
            .where(GreenlightChange.id == change_id, GreenlightChange.status == "running")
            .values(**values)
        )
        session.commit()
    finally:
        session.close()


def unreported(db: Session, conversation_id: str) -> list[GreenlightChange]:
    """Decided changes the model has not been told about yet (oldest first)."""
    running = (
        db.query(GreenlightChange)
        .filter(GreenlightChange.conversation_id == conversation_id,
                GreenlightChange.status == "running")
        .all()
    )
    for row in running:
        settle_stale(db, row)
    return (
        db.query(GreenlightChange)
        .filter(GreenlightChange.conversation_id == conversation_id,
                GreenlightChange.reported.is_(False),
                GreenlightChange.status.in_(DECIDED))
        .order_by(GreenlightChange.created_at)
        .all()
    )


def run_words(row: GreenlightChange) -> str:
    """What the report to the model says of the plugin's run once an apply ended."""
    run = (row.result or {}).get("run") if isinstance(row.result, dict) else None
    if not isinstance(run, dict):
        return ""
    if run.get("closed"):
        return (f" Launchpad then completed the run ({run.get('id') or 'the open run'}, "
                f"{run.get('status') or 'complete'}), as the skill's last step: do not run "
                "`project.runs complete` for it again.")
    if run.get("reason") == "not_applied":
        return (" The run is still open so the apply can be retried or undone; when the "
                "user is done with it, close it (`project.runs complete`, or `project.runs "
                "abandon` to discard it) so it does not block the next change.")
    return (f" Launchpad could not complete the run ({run.get('reason') or 'unknown'}): "
            "it is still open. Say so, and complete it (`project.runs complete`) or "
            "discard it (`project.runs abandon`) when the user agrees.")


def report_note(rows: list[GreenlightChange]) -> str:
    """The Launchpad note that opens the next turn: how each change ended."""
    lines = []
    for row in rows:
        label = KIND_LABELS.get(row.kind, row.kind)
        if row.status in ("executed", "failed"):
            lines.append(
                f"- {label} ({row.id}) was confirmed by the user {row.decided_by} and "
                f"ran; exit code {row.exit_code}; result: "
                f"{json.dumps(row.result, ensure_ascii=False)[:20000]}"
                f"{run_words(row)}"
            )
        elif row.status == "unknown":
            lines.append(
                f"- {label} ({row.id}) was confirmed by the user {row.decided_by}, but its "
                "run was stopped before it ended: what it changed is not known. Read the "
                "gateway, its engine and policies back (read only) and tell the user "
                f"before anything else. Details: "
                f"{json.dumps(row.result, ensure_ascii=False)[:4000]}"
            )
        elif row.status == "stale":
            lines.append(
                f"- {label} ({row.id}) was not run: the project's plans or policy sets "
                "changed after it was requested. Plan it again if the user still wants it."
            )
        else:
            lines.append(f"- {label} ({row.id}) was {row.status}; it did not run.")
    return "[Launchpad] Changes decided since your last turn:\n" + "\n".join(lines)
