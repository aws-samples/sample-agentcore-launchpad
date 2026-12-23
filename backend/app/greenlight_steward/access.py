"""``greenlight_steward.admin_only`` beyond the steward's own routes.

The steward preset is an agent like any other to the rest of the console: Chat and
``/v1`` would run it (and continue a conversation's Harness session, whose history is in
its Memory), and Observability shows its sessions and transcripts. With ``admin_only``
set, a caller who is not an administrator therefore does not see the preset agent or
any session of a steward conversation: they read as missing, through the same choke
points as workspace isolation (``services.agent_access``, ``PrivateSessions``), and the
evaluation routes that read a log group or service the caller names refuse the preset's
(``evaluation.log_access``).
Off by default, and then nothing here filters anything.

``members_read`` opens only the steward's own page to members, read-only
(``routers.view_only``); it changes nothing here.
"""

from __future__ import annotations

import re
from functools import lru_cache

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.project_scope import project_context
from app.models.greenlight import GreenlightConversation

from . import binding


def admin_only() -> bool:
    """Whether members are kept from the steward. It fails closed: a setting that does
    not validate (a typo, an unknown or misspelt key, an emptied ``isolation``, an
    ``admin_only`` that is not a boolean) turns the plugin off but leaves the installed
    preset and its sessions, so it hides them unless it plainly says ``admin_only:
    false``. No setting at all hides nothing."""
    cfg = binding.config()
    if cfg is not None:
        return cfg.admin_only
    raw = get_settings().greenlight_steward
    return bool(raw) and raw.get("admin_only") is not False


def withheld_system_keys(is_admin: bool) -> frozenset[str]:
    """``Agent.system_key`` values this caller does not see."""
    if is_admin or not admin_only():
        return frozenset()
    from app.system_agents.presets import GREENLIGHT_STEWARD_KEY

    return frozenset({GREENLIGHT_STEWARD_KEY})


@lru_cache(maxsize=1)
def _preset_names() -> tuple[tuple[str, ...], re.Pattern[str]]:
    from app.system_agents.presets import GREENLIGHT_STEWARD

    from .memory import MEMORY_NAME

    # the harness name; its backing runtime is ``harness_<name>`` (log group
    # ``/aws/bedrock-agentcore/runtimes/harness_<name>-<id>-<endpoint>``, span
    # service ``harness_<name>.<endpoint>``)
    names = (GREENLIGHT_STEWARD.name.replace("-", "_").lower(), MEMORY_NAME.lower())
    return names, re.compile(
        rf"(?<![a-z0-9_])(?:(?:harness_)?{names[0]}|{names[1]})(?![a-z0-9_])")


def withholds_name(withheld: frozenset[str], text: str | None) -> bool:
    """Whether ``text`` — a log group, a service, or a whole record — names the steward
    preset's runtime or Memory while the preset is withheld. The name may be inside an
    ARN or a list; a leading part of the preset's log group counts too."""
    from app.system_agents.presets import GREENLIGHT_STEWARD_KEY

    if not text or GREENLIGHT_STEWARD_KEY not in withheld:
        return False
    names, pattern = _preset_names()
    lowered = text.lower()
    if any(name in lowered for name in names) and pattern.search(lowered):
        return True
    return f"/aws/bedrock-agentcore/runtimes/harness_{names[0]}-".startswith(lowered)


def conversation_session_ids(db: Session, workspace_id: str | None) -> set[str]:
    """The Harness session of every steward conversation of the workspace, whatever its
    project: a deny-list, so the project filter must not shorten it."""
    with project_context(None):
        return set(db.execute(
            select(GreenlightConversation.harness_session_id).where(
                GreenlightConversation.workspace_id == workspace_id)
        ).scalars())
