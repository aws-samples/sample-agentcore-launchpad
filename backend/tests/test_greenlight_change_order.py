# ruff: noqa: F811  (the imported `steward` fixture is requested by name)
"""The conversation's change list is newest first (spike finding: lab 5, event 7c435278):
a failed Switch to enforce read above the Switch that ran after it."""

from datetime import UTC, datetime

from app.core.db import SessionLocal
from app.greenlight_steward import service
from app.models.greenlight import GreenlightChange
from tests.test_greenlight_runner import _conversation, steward  # noqa: F401


def _row(conversation_id, status, minute, label):
    return GreenlightChange(
        workspace_id="default", conversation_id=conversation_id, owner_principal="user:1",
        kind="switch_to_enforce", argv=["sh", "scripts/run", "agentcore.deploy", "apply"],
        code="ABCDEF", status=status, summary=label,
        created_at=datetime(2026, 12, 20, 7, minute, tzinfo=UTC),
    )


def test_the_conversations_changes_come_back_newest_first(steward):
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        db.add_all([
            _row(conv.id, "failed", 38, "first attempt (PassRole refused)"),
            _row(conv.id, "executed", 41, "second attempt"),
            _row(conv.id, "executed", 44, "remove"),
        ])
        db.commit()
        listed = service.projection(db, conv, "user:1")["pending_changes"]
        assert [c["summary"] for c in listed] == [
            "remove", "second attempt", "first attempt (PassRole refused)"]
        assert [c["status"] for c in listed] == ["executed", "executed", "failed"]
    finally:
        db.close()
