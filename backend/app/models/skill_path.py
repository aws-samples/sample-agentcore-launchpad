"""The Skill files a project may use (`services/skill_paths.py`).

A spec names a Skill by the S3 prefix the console was given. That says nothing about whose
files they are, so the prefixes a project was given are kept here: written when a Skill is
uploaded for an agent, when an approved plan's Skills are copied, when an agent is moved
into the project, and when an agent of the project is saved with a Skill of the Registry
(whose record may be deleted later while the agent keeps its files).
"""

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.project_scope import ProjectOwned
from app.models.ledger import _id, _now

UPLOAD = "upload"
COPY = "copy"
REGISTRY = "registry"
MOVED = "moved"  # an administrator moved an agent that uses it into the project
EARLIER = "earlier"  # an agent used it before these rows existed (once, at the upgrade)


class SkillPath(ProjectOwned, Base):
    __tablename__ = "skill_paths"
    # one row per (workspace, project, prefix) is kept by the service: the
    # ledger-migration tests drop both columns, which an index over them forbids

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    prefix: Mapped[str] = mapped_column(String(512), index=True)  # `skills/<name>/`, no bucket
    source: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class SkillEdit(Base):
    """A change of a Skill's files that is going on (`services/skill_edits.py`). While it is
    there, no agent is saved with that Skill. It is gone once the files are written."""

    __tablename__ = "skill_edits"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    prefix: Mapped[str] = mapped_column(String(512), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
