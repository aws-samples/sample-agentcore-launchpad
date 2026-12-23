"""The steward's conversation history: what the list shows, what is read-only, and the
one place a conversation is deleted.

A conversation is listed for its gateway (its scope) to everyone who can use the steward
there, each labelled with who started it. The title is the first user question and cannot
be edited. The status is derived from the conversation's changes, never stored:

* a change still waiting for the user's confirmation → ``awaiting``;
* else the last change that ran closed the plugin's run (``result.run.closed``) →
  ``completed``;
* else ``in_progress``. There is no "abandoned" state.

Without a gateway the page lists the current project's conversations on all of them
(``list_project_conversations``).

Read-only (``read_only_reason``): the gateway started over since the conversation began
(``reset``: a full Remove archived the plugin's project folders), or somebody else started
it (``not_owner``). The reasons are checked in that order; whichever applies, no turn runs
and no card is confirmed. A **completed** conversation is not read-only for the one who
started it: an apply that closes the plugin's run only changes its status, so a chat can
go on to the next change (the lab does Approve, Enforce and Switch to enforce in one).

A member who may only view the steward (``members_read``) reads every conversation, their
own included, as ``view_only`` and never with a change's one-time code (``for_viewer``).
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.models.greenlight import GreenlightChange, GreenlightConversation

from . import binding
from . import changes as changes_mod
from . import memory as steward_memory

logger = logging.getLogger(__name__)

LIST_LIMIT = 100
CHANGES_LIMIT = 100
TITLE_MAX = 200
# the page reopens one's own unfinished conversation when it was active this recently
RESUME_WINDOW = timedelta(hours=24)
# how long a delete request removes Memory events itself before the rest goes on in the
# background (well inside a proxy's timeout)
DELETE_WAIT_S = 10.0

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


def read_only_reason(
    row: GreenlightConversation, principal: str, *, view_only: bool = False
) -> str | None:
    """Why ``principal`` can only read the conversation, or ``None``. The derived status
    plays no part: completed is a label, not a lock. ``view_only`` (a member under
    ``members_read``) comes first: it holds whoever started the conversation."""
    if view_only:
        return "view_only"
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
    moment: datetime | None = None, *, view_only: bool = False,
) -> dict[str, Any]:
    moment = moment or now()
    status = derive_status(rows, moment)
    reason = read_only_reason(row, principal, view_only=view_only)
    return {
        "id": row.id,
        "title": title_of(row),
        "owner": row.owner,
        "owned": row.owner_principal == principal,
        "status": status,
        "read_only": reason is not None,
        "read_only_reason": reason,
        "started_over": row.reset_at is not None,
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
    *, limit: int = LIST_LIMIT, moment: datetime | None = None, view_only: bool = False,
) -> dict[str, Any]:
    """The conversations on one scope (the current project's), newest activity first."""
    moment = moment or now()
    rows = (
        db.query(GreenlightConversation)
        .filter(GreenlightConversation.workspace_id == workspace_id,
                GreenlightConversation.scope_kind == scope_kind,
                GreenlightConversation.scope_ref == scope_ref,
                GreenlightConversation.deleting_at.is_(None))
        .all()
    )
    rows.sort(key=lambda r: (activity(r), r.id), reverse=True)
    rows = rows[: max(1, min(limit, 200))]
    grouped = changes_by_conversation(db, workspace_id, [r.id for r in rows])
    items = [summary(r, grouped.get(r.id, []), principal, moment, view_only=view_only)
             for r in rows]
    return {"items": items, "resume": resumable(items, moment)}


def list_project_conversations(
    db: Session, workspace_id: str, project_id: str, principal: str,
    *, limit: int = LIST_LIMIT, moment: datetime | None = None, view_only: bool = False,
) -> dict[str, Any]:
    """The project's conversations on every gateway of the workspace, newest activity
    first: what the page shows before a gateway is named. ``capped`` says that older ones
    were left out; nothing is reopened from here (``resume`` is always null).

    The project is named, not left to the session's project filter alone: without a current
    project that filter lets the whole workspace through. A gateway that is gone keeps its
    conversations here, because the ledger does not know and its history still reads. The
    refund lab's are not on a gateway and are left out (the lab project's page opens them)."""
    moment = moment or now()
    limit = max(1, min(limit, LIST_LIMIT))
    last_seen = func.coalesce(  # ``activity``, in the database
        GreenlightConversation.last_activity_at, GreenlightConversation.updated_at,
        GreenlightConversation.created_at)
    rows = (
        db.query(GreenlightConversation)
        .filter(GreenlightConversation.workspace_id == workspace_id,
                GreenlightConversation.project_id == project_id,
                GreenlightConversation.scope_kind == "gateway",
                GreenlightConversation.deleting_at.is_(None))
        .order_by(last_seen.desc(), GreenlightConversation.id.desc())
        .limit(limit + 1)
        .all()
    )
    capped, rows = len(rows) > limit, rows[:limit]
    grouped = changes_by_conversation(db, workspace_id, [r.id for r in rows])
    return {
        "items": [summary(r, grouped.get(r.id, []), principal, moment, view_only=view_only)
                  for r in rows],
        "resume": None,
        "capped": capped,
    }


def scope_changes(
    db: Session, workspace_id: str, scope_kind: str, scope_ref: str, principal: str,
    *, limit: int = CHANGES_LIMIT, view_only: bool = False,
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
                GreenlightConversation.id.in_(ids),
                GreenlightConversation.deleting_at.is_(None)).all()
    } if ids else {}
    out = []
    for row in rows:
        changes_mod.expire(db, row)
        changes_mod.settle_stale(db, row)
        conv = conversations.get(row.conversation_id)
        card = changes_mod.projection(
            row, with_code=not view_only and row.owner_principal == principal)
        card["conversation"] = {
            "id": row.conversation_id,
            "exists": conv is not None,
            "title": title_of(conv) if conv else "",
            "owner": conv.owner if conv else None,
        }
        out.append(card)
    return out


# a one-time code in one piece (``changes.new_code``: six letters or digits), also right
# after a JSON escape, whose own letter or digits would otherwise count as part of it
_CODE_SHAPE = re.compile(
    r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt])|(?<=\\u[0-9A-Fa-f]{4}))[A-Za-z0-9]{6}(?![A-Za-z0-9])")
MASK = "••••••"

# a conversation owner's project folder on the server (``binding.Steward.project_dir``),
# archived or not and under any data folder: an earlier release may have recorded another.
# The first group is what stands before the path in the same token (a JSON escape's letter)
_PATH_CHAR = r"""[^\s"'`\\()=,:;<>]"""
_NOT_SLASH = _PATH_CHAR.replace("^", "^/")
_PROJECT_FOLDER = re.compile(
    rf"(?<!{_PATH_CHAR})({_NOT_SLASH}*)/(?:{_PATH_CHAR}*/)?greenlight-steward/projects/"
    r"(?:archive/)?[\w.-]*\w")
PROJECT = "<project>"


def without_project_folder(text: str) -> str:
    """``text`` with every project folder's server path written as ``<project>``."""
    projects = "/greenlight-steward/projects/"
    if projects not in text:
        return text
    # this installation's own path may hold a space: shorten it to what the pattern takes
    text = text.replace(f"{binding.STATE_ROOT / 'projects'}/", projects)
    return _PROJECT_FOLDER.sub(rf"\1{PROJECT}", text)


def for_viewer(db: Session, workspace_id: str, payload: Any) -> Any:
    """``payload`` as a member who may only view reads it (``members_read``): the server's
    path of a project folder reads ``<project>``, and every one-time code of the workspace
    is masked where it stands in one piece. The projections leave the ``code`` field out;
    a user can still have typed a code into the chat, from where it reaches the
    transcript, the title and what the model writes about a change. The codes are a
    deny-list, so the project filter must not shorten it."""
    with project_context(None):
        codes = {code.upper() for code in db.scalars(
            select(GreenlightChange.code).where(GreenlightChange.workspace_id == workspace_id))}

    def text(value: str) -> str:
        return _CODE_SHAPE.sub(
            lambda m: MASK if m.group().upper() in codes else m.group(),
            without_project_folder(value))

    def walk(value: Any) -> Any:
        if isinstance(value, str):
            return text(value)
        if isinstance(value, dict):
            return {walk(k): walk(v) for k, v in value.items()}
        return [walk(v) for v in value] if isinstance(value, list) else value

    return walk(payload)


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

    The Memory events go first: when they cannot be removed (anything but throttling or
    the Memory being gone) the conversation is kept and the error says so, so no event is
    left that nothing points at. When there are more than ``DELETE_WAIT_S`` allows under
    the service quota, the conversation is hidden at once (``deleting_at``; its row
    stays) and ``finish_deletions`` removes the rest and then the row."""
    if row.busy and (now() - (aware(row.updated_at or row.created_at) or now())) < timedelta(
        minutes=45
    ):
        raise AppError("greenlight_steward.busy", "a turn is running here: wait for it to end",
                       status_code=409)
    conversation_id = row.id
    deleted_events, done = 0, True
    if row.memory_id and row.memory_actor:
        row.deleting_at = now()  # first: no turn starts, and a restart finishes the job
        db.commit()
        try:
            deleted_events, done = _delete_memory(row, workspace, memory_client, DELETE_WAIT_S)
        except Exception as exc:  # noqa: BLE001
            logger.warning("greenlight conversation %s: Memory events not deleted: %s",
                           row.id, type(exc).__name__)
            row.deleting_at = None
            db.commit()
            raise AppError(
                "greenlight_steward.memory_delete_failed",
                "The conversation's Memory events could not be deleted just now, so the "
                "conversation was kept. Try again in a moment.",
                status_code=502,
            ) from exc
    _detach_changes(db, row)
    if done:
        db.delete(row)
    db.commit()
    if not done:
        finish_deletions_in_background()
        return {"deleted": conversation_id, "memory_events": deleted_events, "pending": True}
    return {"deleted": conversation_id, "memory_events": deleted_events}


def _delete_memory(
    row: GreenlightConversation, workspace: Any, client: Any, budget_s: float | None,
) -> tuple[int, bool]:
    """``memory.delete_events`` for one conversation; a Memory that is gone has no events."""
    try:
        if workspace is None:
            from app.services.workspace import context_for_workspace

            workspace = context_for_workspace(row.workspace_id)
        return steward_memory.delete_events(
            workspace, row.memory_id, row.memory_actor, row.harness_session_id,
            client=client, budget_s=budget_s)
    except Exception as exc:  # noqa: BLE001
        if not _memory_gone(exc):
            raise
        logger.info("greenlight conversation %s: its Memory is gone", row.id)
        return 0, True


def _detach_changes(db: Session, row: GreenlightConversation) -> None:
    db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.conversation_id == row.id,
               GreenlightChange.scope_kind.is_(None))
        .values(scope_kind=row.scope_kind, scope_ref=row.scope_ref)
    )
    db.execute(
        update(GreenlightChange)
        .where(GreenlightChange.conversation_id == row.id,
               GreenlightChange.status == "pending")
        .values(status="expired", decided_at=now())
    )


def pending_deletions(db: Session) -> list[str]:
    """The conversations whose deletion is not finished, oldest request first."""
    rows = (
        db.query(GreenlightConversation.id)
        .filter(GreenlightConversation.deleting_at.is_not(None))
        .order_by(GreenlightConversation.deleting_at, GreenlightConversation.id)
        .all()
    )
    return [conversation_id for (conversation_id,) in rows]


def finish_deletions(
    db: Session, *, workspace_of: Callable[[str], Any] | None = None, memory_client: Any = None,
) -> dict[str, int]:
    """Remove the events, then the row, of every conversation marked for deletion, one
    at a time (one stream of deletes against the quota). One that fails stays marked and
    is tried again (the hourly retention pass, or a restart)."""
    deleted = kept = 0
    tried: set[str] = set()
    while waiting := [i for i in pending_deletions(db) if i not in tried]:
        conversation_id = waiting[0]
        tried.add(conversation_id)
        row = db.get(GreenlightConversation, conversation_id)
        if row is None:
            continue
        try:
            workspace = workspace_of(row.workspace_id) if workspace_of else None
            _delete_memory(row, workspace, memory_client, None)
            _detach_changes(db, row)
            db.delete(row)
            db.commit()
            deleted += 1
        except Exception as exc:  # noqa: BLE001
            db.rollback()
            kept += 1
            logger.warning("greenlight conversation %s: deletion not finished (%s)",
                           conversation_id, type(exc).__name__)
    return {"deleted": deleted, "kept": kept}


def resume_deletions(db: Session | None = None) -> bool:
    """Start the finisher when a deletion is unfinished (a restart, or a failure):
    called at startup and by the hourly retention pass."""
    session = db or SessionLocal()
    try:
        waiting = bool(pending_deletions(session))
    finally:
        if db is None:
            session.close()
    if waiting:
        finish_deletions_in_background()
    return waiting


_finishing = threading.Lock()


def _spawn(fn: Callable[[], None]) -> None:
    """Run ``fn`` on a daemon thread (tests replace this to run inline)."""
    threading.Thread(target=fn, name="greenlight-delete", daemon=True).start()


def finish_deletions_in_background() -> None:
    def run() -> None:
        with _finishing:  # one at a time; a later one finds what the first did not see
            db = SessionLocal()
            try:
                finish_deletions(db)
            except Exception:  # noqa: BLE001 — never an unhandled thread error
                logger.exception("greenlight: unfinished deletions were not processed")
            finally:
                db.close()

    _spawn(run)


def _memory_gone(exc: Exception) -> bool:
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code", "")
    return code in ("ResourceNotFoundException", "NotFoundException")


def stamp_change_scope(change: GreenlightChange, conversation: GreenlightConversation) -> None:
    change.scope_kind = conversation.scope_kind
    change.scope_ref = conversation.scope_ref
