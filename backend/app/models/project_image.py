"""Images of the platform's repositories that a project may use without having built them
(`services/agent_images.py`).

An image a project's agent built is found through that agent and has no row here. A row is
written when a release copies an image into another workspace, when an administrator moves
an agent, and once, at the upgrade, for images that were in use before anything was checked.
A `copied` row is no permission: it says which digest was copied for an address, so that the
address goes on working when its own repository no longer has the image.
"""

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.project_scope import ProjectOwned
from app.models.ledger import _id, _now

PROMOTED = "promoted"
MOVED = "moved"
# in use at the upgrade, and nothing says whose it is; does not hold against evidence
# that another project built it
EARLIER = "earlier"
COPIED = "copied"


class ProjectImage(ProjectOwned, Base):
    __tablename__ = "project_images"
    # one row per (workspace, project, reference) is kept by the service: the
    # ledger-migration tests drop both columns, which an index over them forbids

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    # `sha256:…`; for `earlier` also `<repository>:<tag>`, as an agent named it
    reference: Mapped[str] = mapped_column(String(400), index=True)
    source: Mapped[str] = mapped_column(String(16))
    # of a `copied` row: what its `<repository>:<tag>` was copied from
    digest: Mapped[str | None] = mapped_column(String(80), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
