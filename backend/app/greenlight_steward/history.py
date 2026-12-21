"""The steward's conversation history: what the list shows, what is read-only, and the
one place a conversation is deleted.

A conversation is listed for its gateway (its scope) to everyone who can use the steward
there, each labelled with who started it. The title is the first user question and cannot
be edited. The status is derived from the conversation's changes, never stored:

* a change still waiting for the user's confirmation → ``awaiting``;
* else the last change that ran closed the plugin's run (``result.run.closed``) →
  ``completed``;
* else ``in_progress``. There is no "abandoned" state.

Read-only (``read_only_reason``): the gateway started over since the conversation began
(``reset``: a full Remove archived the plugin's project folders), or somebody else started
it (``not_owner``). The reasons are checked in that order; whichever applies, no turn runs
and no card is confirmed. A **completed** conversation is not read-only for the one who
started it: an apply that closes the plugin's run only changes its status, so a chat can
go on to the next change (the lab does Approve, Enforce and Switch to enforce in one).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.models.greenlight import GreenlightChange, GreenlightConversation

from . import changes as changes_mod
from . import memory as steward_memory

logger = logging.getLogger(__name__)

LIST_LIMIT = 100
CHANGES_LIMIT = 100
TITLE_MAX = 200
# the page reopens one's own unfinished conversation when it was active this recently
RESUME_WINDOW = timedelta(hours=24)

AWAITING = "awaiting"
IN_PROGRESS = "in_progress"
COMPLETED = "completed"


def now() -> datetime:
    return datetime.now(UTC)


def aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def activity(row: GreenlightConversation) -> datetime:
    """When the conversation last saw a turn, a request or a decision."""
    return aware(row.last_activity_at or row.updated_at or row.created_at) or now()


def touch(row: GreenlightConversation, at: datetime | None = None) -> None:
    row.last_activity_at = at or now()


def title_of(row: GreenlightConversation) -> str:
    """The first user question (a conversation from before the list falls back to its
    transcript's first user row)."""
    if row.title:
        return row.title
    for entry in row.transcript or []:
        if entry.get("role") == "user" and str(entry.get("text") or "").strip():
            return make_title(str(entry["text"]))
    return ""


def make_title(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= TITLE_MAX else one_line[: TITLE_MAX - 1] + "…"


# ---------------------------------------------------------------------------
# status and read-only
# ---------------------------------------------------------------------------


def _pending_live(row: GreenlightChange, moment: datetime) -> bool:
    """Still waiting for the user: pending and inside its 30 minutes."""
    created = aware(row.created_at)
    return row.status == "pending" and (created is None or moment - created <= changes_mod.TTL)


def run_closed(row: GreenlightChange) -> bool:
    """Whether the change ran and its apply closed the plugin's run."""
    result = row.result if isinstance(row.result, dict) else {}
    run = result.get("run")
    return bool(isinstance(run, dict) and run.get("closed") is True)


def derive_status(rows: list[GreenlightChange], moment: datetime | None = None) -> str:
    moment = moment or now()
    if any(_pending_live(r, moment) for r in rows):
        return AWAITING
    executed = [r for r in rows if r.status == "executed"]
    if executed:
        last = max(executed, key=lambda r: (aware(r.decided_at or r.created_at) or moment, r.id))
        if run_closed(last):
            return COMPLETED
    return IN_PROGRESS


def read_only_reason(row: GreenlightConversation, principal: str) -> str | None:
    """Why ``principal`` can only read the conversation, or ``None``. The derived status
    plays no part: completed is a label, not a lock."""
    if row.reset_at is not None:
        return "reset"
    if row.owner_principal != principal:
        return "not_owner"
    return None


def changes_by_conversation(
    db: Session, workspace_id: str, ids: list[str]
) -> dict[str, list[GreenlightChange]]:
    out: dict[str, list[GreenlightChange]] = {i: [] for i in ids}
    if not ids:
        return out
    rows = (
        db.query(GreenlightChange)
        .filter(GreenlightChange.workspace_id == workspace_id,
                GreenlightChange.conversation_id.in_(ids))
        .all()
    )
    for row in rows:
        out.setdefault(row.conversation_id, []).append(row)
    return out


def context_lost(row: GreenlightConversation, moment: datetime | None = None) -> bool:
    """The assistant has no memory of this conversation's earlier part: it has turns, the
    Runtime session that held them has probably been reclaimed (idle past its timeout),
    and no Memory events can rebuild it (the conversation began before the Memory, or
    without one)."""
    moment = moment or now()
    return bool(row.transcript) and not row.memory_id and (
        moment - activity(row) > timedelta(seconds=steward_memory.RUNTIME_IDLE_S)
    )


def summary(
    row: GreenlightConversation, rows: list[GreenlightChange], principal: str,
    moment: datetime | None = None,
) -> dict[str, Any]:
    moment = moment or now()
    status = derive_status(rows, moment)
    reason = read_only_reason(row, principal)
    return {
        "id": row.id,
        "title": title_of(row),
        "owner": row.owner,
        "owned": row.owner_principal == principal,
        "status": status,
        "read_only": reason is not None,
        "read_only_reason": reason,
        "context_lost": context_lost(row, moment),
        "scope": {"kind": row.scope_kind, "gateway_id": row.scope_ref or None},
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "last_activity_at": activity(row).isoformat(),
    }


def resumable(items: list[dict[str, Any]], moment: datetime | None = None) -> str | None:
    """The conversation the page reopens when the URL names none: the caller's own most
    recent one that is awaiting confirmation or in progress, still writable, with activity
    in the last 24 hours. ``items`` come newest activity first."""
    moment = moment or now()
    for item in items:
        if not item["owned"] or item["read_only"] or item["status"] == COMPLETED:
            continue
        seen = datetime.fromisoformat(item["last_activity_at"])
        if moment - (aware(seen) or moment) <= RESUME_WINDOW:
            return item["id"]
    return None


def list_conversations(
    db: Session, workspace_id: str, scope_kind: str, scope_ref: str, principal: str,
    *, limit: int = LIST_LIMIT, moment: datetime | None = None,
) -> dict[str, Any]:
    """The conversations on one scope (the current project's), newest activity first."""
    moment = moment or now()
    rows = (
        db.query(GreenlightConversation)
        .filter(GreenlightConversation.workspace_id == workspace_id,
                GreenlightConversation.scope_kind == scope_kind,
                GreenlightConversation.scope_ref == scope_ref)
        .all()
    )
    rows.sort(key=lambda r: (activity(r), r.id), reverse=True)
    rows = rows[: max(1, min(limit, 200))]
    grouped = changes_by_conversation(db, workspace_id, [r.id for r in rows])
    items = [summary(r, grouped.get(r.id, []), principal, moment) for r in rows]
    return {"items": items, "resume": resumable(items, moment)}


def scope_changes(
    db: Session, workspace_id: str, scope_kind: str, scope_ref: str, principal: str,
    *, limit: int = CHANGES_LIMIT,
) -> list[dict[str, Any]]:
    """Every change on one scope, newest first, each with the conversation that produced
    it (``conversation.exists`` is false once that conversation was deleted; the change
    stays). The one-time code of a pending change goes only to its owner."""
    rows = (
        db.query(GreenlightChange)
        .filter(GreenlightChange.workspace_id == workspace_id,
                GreenlightChange.scope_kind == scope_kind,
                GreenlightChange.scope_ref == scope_ref)
        .order_by(GreenlightChange.created_at.desc(), GreenlightChange.id.desc())
        .limit(max(1, min(limit, 200)))
        .all()
    )
    ids = sorted({r.conversation_id for r in rows})
    conversations = {
        c.id: c for c in db.query(GreenlightConversation)
        .filter(GreenlightConversation.workspace_id == workspace_id,
                GreenlightConversation.id.in_(ids)).all()
    } if ids else {}
    out = []
    for row in rows:
        changes_mod.expire(db, row)
        changes_mod.settle_stale(db, row)
        conv = conversations.get(row.conversation_id)
        card = changes_mod.projection(row, with_code=row.owner_principal == principal)
        card["conversation"] = {
            "id": row.conversation_id,
            "exists": conv is not None,
            "title": title_of(conv) if conv else "",
            "owner": conv.owner if conv else None,
        }
        out.append(card)
    return out


# ---------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------


def require_writable(row: GreenlightConversation, principal: str) -> None:
    """No new turn in a read-only conversation (409, with the reason)."""
    reason = read_only_reason(row, principal)
    if reason is not None:
        raise AppError(
            _READ_ONLY_CODES[reason],
            _READ_ONLY_MESSAGES[reason],
            {"reason": reason},
            status_code=409,
        )


_READ_ONLY_CODES = {
    "reset": "greenlight_steward.read_only_reset",
    "not_owner": "greenlight_steward.read_only_not_owner",
}
_READ_ONLY_MESSAGES = {
    "reset": "This gateway has started over; this conversation is read-only.",
    "not_owner": "This conversation was started by someone else and is read-only.",
}


def delete_conversation(
    db: Session, row: GreenlightConversation, workspace: Any = None,
    *, memory_client: Any = None,
) -> dict[str, Any]:
    """Delete one conversation and its Memory events. The change cards and every audit
    record stay (the changes are stamped with their scope first, so the gateway's
    "all changes" list keeps them, and a card still waiting for confirmation expires).

    The Memory events go first: when they cannot be removed (anything but the Memory
    being gone) the conversation is kept and the error says so, so no event is left that
    nothing points at."""
    if row.busy and (now() - (aware(row.updated_at or row.created_at) or now())) < timedelta(
        minutes=45
    ):
        raise AppError("greenlight_steward.busy", "a turn is running here: wait for it to end",
                       status_code=409)
    deleted_events = 0
    if row.memory_id and row.memory_actor:
        try:
            if workspace is None:
                from app.services.workspace import context_for_workspace

                workspace = context_for_workspace(row.workspace_id)
            deleted_events = steward_memory.delete_events(
                workspace, row.memory_id, row.memory_actor, row.harness_session_id,
                client=memory_client)
        except Exception as exc:  # noqa: BLE001
            if _memory_gone(exc):
                logger.info("greenlight conversation %s: its Memory is gone", row.id)
            else:
                logger.warning("greenlight conversation %s: Memory events not deleted: %s",
                               row.id, type(exc).__name__)
                raise AppError(
                    "greenlight_steward.memory_delete_failed",
                    "The conversation's Memory events could not be deleted just now, so the "
                    "conversation was kept. Try again in a moment.",
                    status_code=502,
                ) from exc
    conversation_id = row.id
    db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.conversation_id == conversation_id,
               GreenlightChange.scope_kind.is_(None))
        .values(scope_kind=row.scope_kind, scope_ref=row.scope_ref)
    )
    db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.conversation_id == conversation_id,
               GreenlightChange.status == "pending")
        .values(status="expired", decided_at=now())
    )
    db.delete(row)
    db.commit()
    return {"deleted": conversation_id, "memory_events": deleted_events}


def _memory_gone(exc: Exception) -> bool:
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
    return code in ("ResourceNotFoundException", "NotFoundException")


def stamp_change_scope(change: GreenlightChange, conversation: GreenlightConversation) -> None:
    change.scope_kind = conversation.scope_kind
    change.scope_ref = conversation.scope_ref
