"""The console features that run on Anthropic Claude models only.

Three features drive Claude and nothing else: the Claude Agent SDK (``container``)
creation method, Strands Studio's AI fix (the Claude Agent SDK coding agent) and Skill
Lab (the ``claude`` CLI target and judge). An account that cannot invoke Claude on
Bedrock turns them off with ``claude_only_features_enabled: false`` (env
``LAUNCHPAD_CLAUDE_ONLY_FEATURES_ENABLED=false``). The console then hides them
(``GET /api/models/defaults`` carries the flag) and their routes refuse with 409
``features.claude_only_disabled`` before any AWS call, so a direct API call cannot
start a deploy or a job that would fail later on a refused model.

Existing agents of the ``container`` method stay readable, invocable and deletable.
"""

from __future__ import annotations

from typing import Literal

from app.core.config import get_settings
from app.core.errors import AppError

Feature = Literal["container", "ai_fix", "skill_lab"]

# creation methods that drive Claude only
CLAUDE_ONLY_METHODS: frozenset[str] = frozenset({"container"})

_LABELS: dict[str, str] = {
    "container": "the Claude Agent SDK creation method",
    "ai_fix": "Strands Studio AI fix",
    "skill_lab": "Skill Lab",
}


def enabled() -> bool:
    return bool(get_settings().claude_only_features_enabled)


def require(feature: Feature) -> None:
    """Raise 409 ``features.claude_only_disabled`` while the switch is off."""
    if enabled():
        return
    raise AppError(
        "features.claude_only_disabled",
        f"{_LABELS[feature]} runs on Anthropic Claude models only and is turned off on "
        "this console (claude_only_features_enabled)",
        {"feature": feature},
        status_code=409,
    )


def require_method(method: str | None) -> None:
    """Refuse a create or convert into a Claude-only creation method while it is off."""
    if method in CLAUDE_ONLY_METHODS:
        require("container")


def require_skill_lab() -> None:
    """FastAPI dependency of every Skill Lab route."""
    require("skill_lab")
