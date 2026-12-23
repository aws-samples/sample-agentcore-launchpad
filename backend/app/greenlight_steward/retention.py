"""Retention of the steward's conversations: 90 days after the last activity.

A conversation (its transcript, its Memory events) is deleted ``RETENTION`` after its
last activity, the ones from before the history list included (their activity is their
last turn). The change cards and the audit records stay. The project folders a full
Remove archived (``reset``) are purged on the same clock. One scheduler task
(``dlc.scheduler``) runs this every hour; each conversation is its own unit, so one whose
Memory cannot be reached is kept (and tried again) and the rest go.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.greenlight import GreenlightConversation

from . import history, reset

logger = logging.getLogger(__name__)

RETENTION = timedelta(days=90)
BATCH = 200


def expired_conversations(
    db: Session, now: datetime, limit: int = BATCH
) -> list[GreenlightConversation]:
    cutoff = now - RETENTION
    last = func.coalesce(GreenlightConversation.last_activity_at,
                         GreenlightConversation.updated_at, GreenlightConversation.created_at)
    return db.query(GreenlightConversation).filter(
        last < cutoff, GreenlightConversation.deleting_at.is_(None)).limit(limit).all()


def run(db: Session, *, now: datetime | None = None, workspace_of: Any = None) -> dict[str, Any]:
    """One pass: ``{"conversations": n, "kept": n, "archive": [names]}``. ``workspace_of``
    maps a workspace id to its context (default: the ledger's)."""
    moment = now or datetime.now(UTC)
    if workspace_of is None:
        from app.services.workspace import context_for_workspace as workspace_of
    deleted = kept = 0
    history.resume_deletions(db)  # the ones a restart or a failure left unfinished
    contexts: dict[str, Any] = {}
    for row in expired_conversations(db, moment):
        try:
            workspace = None
            if row.memory_id:
                if row.workspace_id not in contexts:
                    contexts[row.workspace_id] = workspace_of(row.workspace_id)
                workspace = contexts[row.workspace_id]
            history.delete_conversation(db, row, workspace)
            deleted += 1
        except Exception as exc:  # noqa: BLE001 — kept, and tried again next hour
            db.rollback()
            kept += 1
            logger.warning("greenlight retention: conversation %s kept (%s)", row.id,
                           type(exc).__name__)
    return {"conversations": deleted, "kept": kept, "archive": reset.purge_archive(now=moment)}
