"""The learner's confirmation gate for every change the steward proposes.

``request`` records a pending change and returns what the MODEL sees: an id and an
instruction to stop — never the one-time code. The console shows the learner the
change, its exact command and the code; ``confirm`` runs the command only for the
conversation's owner, with that code, within ``TTL``, once. Before it runs, the stored
command passes ``commands.parse`` again, so a change recorded under an older rule set
is checked against today's.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.models.greenlight import GreenlightChange

from . import binding, commands, runner

TTL = timedelta(minutes=30)
KIND_LABELS = {
    "approve": "Approve",
    "enforce": "Enforce",
    "switch_to_enforce": "Switch to enforce",
    "rollback": "Rollback",
    "remove": "Remove",
    "accept": "Accept",
}
OPEN = ("pending",)


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def in_thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="greenlight-change").start()


def new_code() -> str:
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    return "".join(secrets.choice(alphabet) for _ in range(6))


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
    if kind not in command.gated_kinds:
        raise commands.CommandError(
            "wrong_kind", f"{command.module} {command.action} is "
            f"{' or '.join(sorted(command.gated_kinds))}, not {kind}"
        )
    db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.conversation_id == conversation_id,
               GreenlightChange.status.in_(OPEN))
        .values(status="superseded", decided_at=_now())
    )
    row = GreenlightChange(
        workspace_id=workspace_id,
        conversation_id=conversation_id,
        owner_principal=owner_principal,
        kind=kind,
        argv=list(command.argv),
        stdin=command.stdin,
        summary=(summary or "").strip()[:2000],
        code=new_code(),
    )
    db.add(row)
    db.commit()
    return row, {
        "status": "awaiting_learner",
        "change_id": row.id,
        "kind": KIND_LABELS[kind],
        "instruction": (
            "Nothing has run. Launchpad now shows the learner this change with a "
            "confirmation. Tell them in one or two sentences what it does and that they "
            "confirm or reject it in the console, then end your turn. Do not run it, "
            "and do not ask for a code."
        ),
    }


def projection(row: GreenlightChange, *, with_code: bool) -> dict[str, Any]:
    out = {
        "id": row.id,
        "conversation_id": row.conversation_id,
        "kind": row.kind,
        "label": KIND_LABELS.get(row.kind, row.kind),
        "command": commands.Command(module="", action="", argv=tuple(row.argv)).display(),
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


def expire(db: Session, row: GreenlightChange) -> bool:
    if row.status == "pending" and _now() - _aware(row.created_at) > TTL:
        row.status = "expired"
        row.decided_at = _now()
        db.commit()
        return True
    return False


def reject(db: Session, change_id: str, principal: str, username: str) -> GreenlightChange:
    row = owned(db, change_id, principal)
    if expire(db, row) or row.status != "pending":
        raise AppError("greenlight_change.closed", f"this change is {row.status}", status_code=409)
    row.status = "rejected"
    row.decided_by = username
    row.decided_at = _now()
    db.commit()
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
        raise AppError("greenlight_change.closed", f"this change is {row.status}", status_code=409)
    if not hmac.compare_digest((code or "").strip().upper(), row.code):
        raise AppError("greenlight_change.bad_code", "the confirmation code does not match",
                       status_code=422)
    # Re-check the stored command against the lab as it is now, before anything runs.
    try:
        checked = commands.parse(
            commands.Command(module="", action="", argv=tuple(row.argv)).display(),
            row.stdin,
            scope=commands.Scope.of(steward),
            project_dir=str(steward.project_dir),
            profile=binding.PROFILE,
        )
    except commands.CommandError as exc:
        raise AppError("greenlight_change.out_of_scope", str(exc), status_code=409) from exc
    if row.kind not in checked.gated_kinds:
        raise AppError("greenlight_change.out_of_scope", "the change no longer matches its kind",
                       status_code=409)
    # one transition pending → running: a second click or a racing request loses here
    claimed = db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.id == row.id, GreenlightChange.status == "pending")
        .values(status="running", decided_by=username, decided_at=_now())
    ).rowcount
    db.commit()
    if claimed != 1:
        raise AppError("greenlight_change.closed", "this change was already decided",
                       status_code=409)
    finish = _finisher(row.id, steward, checked)
    if background is None:
        finish()
    else:
        background(finish)
    db.refresh(row)
    return row


def _finisher(
    change_id: str, steward: binding.Steward, checked: commands.Command
) -> Callable[[], None]:
    """Run the confirmed command and record how it ended, in its own session (the
    plugin's apply can outlast the console's HTTP request)."""
    from app.core.db import SessionLocal

    def finish() -> None:
        outcome = runner.run(steward, checked)
        session = SessionLocal()
        try:
            row = session.get(GreenlightChange, change_id)
            row.exit_code = outcome.exit_code
            row.result = outcome.as_result()
            row.status = "executed" if outcome.exit_code == 0 else "failed"
            session.commit()
        finally:
            session.close()

    return finish


def unreported(db: Session, conversation_id: str) -> list[GreenlightChange]:
    """Decided changes the model has not been told about yet (oldest first)."""
    rows = (
        db.query(GreenlightChange)
        .filter(GreenlightChange.conversation_id == conversation_id,
                GreenlightChange.reported.is_(False),
                GreenlightChange.status.in_(
                    ("executed", "failed", "rejected", "expired", "superseded")))
        .order_by(GreenlightChange.created_at)
        .all()
    )
    return rows


def report_note(rows: list[GreenlightChange]) -> str:
    """The Launchpad note that opens the next turn: how each change ended."""
    lines = []
    for row in rows:
        label = KIND_LABELS.get(row.kind, row.kind)
        if row.status in ("executed", "failed"):
            lines.append(
                f"- {label} ({row.id}) was confirmed by the learner {row.decided_by} and "
                f"ran; exit code {row.exit_code}; result: "
                f"{json.dumps(row.result, ensure_ascii=False)[:20000]}"
            )
        else:
            lines.append(f"- {label} ({row.id}) was {row.status}; it did not run.")
    return "[Launchpad] Changes decided since your last turn:\n" + "\n".join(lines)
