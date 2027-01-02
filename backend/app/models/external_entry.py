"""An administrator's decision to let an agent that can run commands answer outside callers
(`services/external_entry.py`).

One row per decision, kept as history: at most one row of an agent is open
(`ended_at IS NULL`). In the agent's project, or in none for a platform preset; no
database-level foreign keys, as in `models/projects.py`."""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.project_scope import ProjectShared
from app.models.ledger import _id, _now

# revoked: an administrator took it back; changed: the agent can do more than was allowed;
# replaced: a newer decision took its place
END_REASONS = ("revoked", "changed", "replaced")


class ExternalEntryGrant(ProjectShared, Base):
    __tablename__ = "external_entry_grants"
    __project_parent__ = ("agent_id", ("agents",))

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str | None] = mapped_column(String(32), index=True, default=None)
    agent_id: Mapped[str] = mapped_column(String(32), index=True)
    # what was accepted: {"reach": {code: [fingerprint]}, "specialists": {agent id:
    # [fingerprint]}, "deployments": [deployment id confirmed while it was published]}
    accepted: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    note: Mapped[str] = mapped_column(Text, default="")
    granted_by: Mapped[str] = mapped_column(String(64), default="")
    granted_by_user_id: Mapped[str | None] = mapped_column(String(32), default=None)
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    end_reason: Mapped[str | None] = mapped_column(String(16), default=None)
    ended_by: Mapped[str | None] = mapped_column(String(64), default=None)
