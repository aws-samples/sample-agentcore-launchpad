"""Ledger rows of the Greenlight steward (``app.greenlight_steward``).

* ``greenlight_conversations`` — one member's conversation with the steward preset
  about one scope (the refund lab, or one managed gateway): the Harness session it
  continues, and a bounded transcript for the console (text and, since the history
  list, one row per tool call: its name and whether it worked, never its output).
* ``greenlight_changes`` — every change the model asked the learner to confirm
  (Approve, Enforce, Switch to enforce, Rollback, Remove, Accept): the exact checked
  command, what the model said it does, a one-time code, and who confirmed or rejected
  it, when, and what the plugin returned. A change runs at most once, and only after
  its owner confirms it with its code.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.project_scope import ProjectOwned
from app.models.ledger import _id, _now


class GreenlightConversation(ProjectOwned, Base):
    __tablename__ = "greenlight_conversations"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    owner: Mapped[str] = mapped_column(String(64))
    # assistant.principal.principal_of: ``user:<id>`` / ``config-admin`` / ...
    owner_principal: Mapped[str] = mapped_column(String(96), index=True)
    harness_session_id: Mapped[str] = mapped_column(String(100))
    # what the conversation may act on (greenlight_steward.scopes): `refund_lab`, or
    # `gateway` with the gateway id and the policy engine it had when it opened — a
    # gateway whose engine changed since is refused, not silently retargeted
    scope_kind: Mapped[str] = mapped_column(String(16), default="refund_lab")
    scope_ref: Mapped[str] = mapped_column(String(128), default="")
    scope_engine: Mapped[str] = mapped_column(String(128), default="")
    # [{role: user|assistant|tool|launchpad, text, at[, ok]}] — display only; the Harness
    # session (and, after it is reclaimed, the dedicated Memory) carries the model's context
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    busy: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    # the first user question, shown as the history entry's title (not editable); NULL on
    # a conversation from before the history list (the transcript's first row stands in)
    title: Mapped[str | None] = mapped_column(String(200), default=None)
    # the last turn, change request or decision (``updated_at`` is the turn claim's clock);
    # NULL on an older row (``updated_at`` stands in). Retention counts from here.
    last_activity_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), default=None)
    # the gateway started over (a full Remove archived its project folders) after this
    # conversation began: it can only be read back (decision 15)
    reset_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # its owner (or retention) deleted it and Memory events are still being removed: it is
    # shown to nobody, and the row stays until none is left (``history.finish_deletions``)
    deleting_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    # the dedicated Memory this conversation's turns are written to, and the actor id they
    # are written under (``greenlight_steward.memory``): where a delete removes the events
    # from. NULL = the conversation has no Memory events (before the Memory, or none).
    memory_id: Mapped[str | None] = mapped_column(String(128), default=None)
    memory_actor: Mapped[str | None] = mapped_column(String(200), default=None)


class GreenlightChange(ProjectOwned, Base):
    __tablename__ = "greenlight_changes"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=_id)
    workspace_id: Mapped[str] = mapped_column(String(32), index=True)
    conversation_id: Mapped[str] = mapped_column(String(32), index=True)
    owner_principal: Mapped[str] = mapped_column(String(96))
    kind: Mapped[str] = mapped_column(String(32))
    argv: Mapped[list[str]] = mapped_column(JSON)
    stdin: Mapped[str | None] = mapped_column(Text, default=None)
    summary: Mapped[str] = mapped_column(Text, default="")
    code: Mapped[str] = mapped_column(String(16))
    # pending → running → executed | failed | unknown (stopped at its time limit, or
    # the console restarted while it ran); pending → rejected | expired | superseded |
    # stale (the plans or policy sets changed before the confirmation)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # the project's plans and policy sets when the change was requested
    # (greenlight_steward.state.digest): a confirmation after they changed is refused
    state_digest: Mapped[str | None] = mapped_column(String(80), default=None)
    # what the deployment plan holds, read from the project (state.plan_summary)
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    decided_by: Mapped[str | None] = mapped_column(String(64), default=None)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    exit_code: Mapped[int | None] = mapped_column(default=None)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON, default=None)
    # whether the next turn already told the model how the change ended
    reported: Mapped[bool] = mapped_column(default=False)
    # the scope of the conversation that produced it, kept here so the gateway's "all
    # changes" list still has the card after that conversation was deleted
    scope_kind: Mapped[str | None] = mapped_column(String(16), default=None)
    scope_ref: Mapped[str | None] = mapped_column(String(128), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
