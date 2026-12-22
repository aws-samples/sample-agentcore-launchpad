"""``greenlight_steward.admin_only`` beyond the steward's own routes.

The steward preset is an agent like any other to the rest of the console: Chat and
``/v1`` would run it (and continue a conversation's Harness session, whose history is in
its Memory), and Observability shows its sessions and transcripts. With ``admin_only``
set, a caller who is not an administrator therefore does not see the preset agent or
any session of a steward conversation: they read as missing, through the same choke
points as workspace isolation (``services.agent_access``, ``PrivateSessions``).
Off by default, and then nothing here filters anything.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.project_scope import project_context
from app.models.greenlight import GreenlightConversation

from . import binding


def admin_only() -> bool:
    cfg = binding.config()
    return bool(cfg and cfg.admin_only)


def withheld_system_keys(is_admin: bool) -> frozenset[str]:
    """``Agent.system_key`` values this caller does not see."""
    if is_admin or not admin_only():
        return frozenset()
    from app.system_agents.presets import GREENLIGHT_STEWARD_KEY

    return frozenset({GREENLIGHT_STEWARD_KEY})


def conversation_session_ids(db: Session, workspace_id: str | None) -> set[str]:
    """The Harness session of every steward conversation of the workspace, whatever its
    project: a deny-list, so the project filter must not shorten it."""
    with project_context(None):
        return set(db.execute(
            select(GreenlightConversation.harness_session_id).where(
                GreenlightConversation.workspace_id == workspace_id)
        ).scalars())
