"""Conversations with the steward preset, and the turn loop that serves its tools.

One turn: the user's message (opened by a ``[Launchpad]`` note for every change
decided since the last turn) goes to the steward Harness with the three inline
functions as invoke-time tool overrides. Each time the Harness stops on one, the call
is answered here — a skill file, a checked plugin action run under the console's
identity, or a pending change for the learner — and sent back on the SAME session
(harness-tools devguide, "Inline function calls"), until the model ends its turn.
"""

from __future__ import annotations

import dataclasses
import json
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from app.core.errors import AppError, NotFoundError
from app.core.project_scope import project_context
from app.models.greenlight import GreenlightConversation
from app.services.agentcore import harness as hc
from app.services.memory import scoped_actor
from app.system_agents import presets as catalogue

from . import binding, changes, commands, runner

MAX_TOOL_CALLS = 80  # per turn, across every handoff
MAX_MESSAGE_CHARS = 20_000
TRANSCRIPT_MAX = 400
HEARTBEAT_S = 10.0
STALE_CLAIM = timedelta(minutes=45)


def _now() -> datetime:
    return datetime.now(UTC)


def installed_agent(db: Session, workspace_id: str):
    from app.system_agents.service import find_installed

    agent = find_installed(db, workspace_id, catalogue.GREENLIGHT_STEWARD)
    if agent is None or agent.status != "active" or not agent.arn:
        raise AppError(
            "greenlight_steward.not_installed",
            "An administrator installs the Greenlight steward preset first "
            "(System presets).",
            status_code=409,
        )
    return agent


def opening_note(steward: binding.Steward) -> str:
    facts = "\n".join(f"- {k}: {v}" for k, v in steward.facts().items())
    return (
        "[Launchpad] Fixed values of this conversation's scope (use exactly these):\n"
        + facts + "\n"
        "Onboard with the AgentCore gateway target above and the results bucket and key "
        "prefix above; the user does not choose them."
    )


def open_conversation(
    db: Session, workspace_id: str, steward: binding.Steward, owner: str, principal: str
) -> GreenlightConversation:
    scope = steward.scope
    row = GreenlightConversation(
        workspace_id=workspace_id,
        owner=owner,
        owner_principal=principal,
        harness_session_id=hc.new_session_id(),
        transcript=[],
        scope_kind=scope.kind,
        scope_ref=scope.gateway_id if scope.kind == "gateway" else "",
        scope_engine=scope.engine_id,
    )
    db.add(row)
    db.commit()
    return row


def owned_conversation(
    db: Session, workspace_id: str, conversation_id: str, principal: str
) -> GreenlightConversation:
    row = db.get(GreenlightConversation, conversation_id)
    if row is None or row.workspace_id != workspace_id or row.owner_principal != principal:
        raise NotFoundError("greenlight conversation", conversation_id)
    return row


def conversation_steward(ws: Any, project: str | None, row: GreenlightConversation,
                         control: Any = None) -> binding.Steward:
    """The conversation's scope as it is now, with the owner's own project folder;
    refused when its gateway's engine changed."""
    steward = binding.resolve_scope(ws, project, row.scope_kind, row.scope_ref, control)
    steward = dataclasses.replace(steward, owner=row.owner_principal)
    if row.scope_engine and steward.scope.engine_id != row.scope_engine:
        raise AppError(
            "greenlight_steward.scope_changed",
            "The gateway's policy engine changed since this conversation opened; open a "
            "new conversation for it.",
            status_code=409,
        )
    return steward


def projection(row: GreenlightConversation, pending: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": row.id,
        "scope": {"kind": row.scope_kind, "gateway_id": row.scope_ref or None},
        "owner": row.owner,
        "busy": row.busy,
        "transcript": row.transcript or [],
        "pending_changes": pending,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


class ToolHandler:
    """Answers one turn's inline calls. Separate from the Harness loop for tests."""

    def __init__(
        self,
        db: Session,
        steward: binding.Steward,
        conversation: GreenlightConversation,
        *,
        run: Callable[[binding.Steward, commands.Command], runner.Outcome] = runner.run,
        read: Callable[..., dict[str, Any]] = runner.read,
    ) -> None:
        self.db = db
        self.steward = steward
        # plain values: the handler runs on the turn's worker thread, with its own session
        self.conversation_id = conversation.id
        self.workspace_id = conversation.workspace_id
        self.owner_principal = conversation.owner_principal
        self.scope = commands.Scope.of(steward)
        self.calls = 0
        self.requested: list[dict[str, Any]] = []
        self._run = run
        self._read = read

    def _parse(self, data: dict[str, Any]) -> commands.Command:
        stdin = data.get("stdin")
        return commands.parse(
            str(data.get("command") or ""),
            stdin if isinstance(stdin, str) else None,
            scope=self.scope,
            project_dir=str(self.steward.project_dir),
            profile=binding.PROFILE,
        )

    def handle(self, name: str, raw_input: str) -> dict[str, Any]:
        self.calls += 1
        if self.calls > MAX_TOOL_CALLS:
            return {"error": f"more than {MAX_TOOL_CALLS} tool calls in one turn: stop and "
                    "summarize for the learner", "reason": "turn_budget"}
        try:
            data = json.loads(raw_input or "{}")
        except ValueError:
            return {"error": "the tool input is not JSON", "reason": "bad_input"}
        if not isinstance(data, dict):
            return {"error": "the tool input must be an object", "reason": "bad_input"}
        try:
            if name == commands.READ_TOOL:
                return self._read(self.steward, str(data.get("path") or ""),
                                  int(data.get("offset") or 0))
            if name == commands.RUN_TOOL:
                command = self._parse(data)
                if command.gated:
                    return {
                        "error": f"{command.module} {command.action} needs the learner's "
                        f"confirmation: call {commands.REQUEST_TOOL}",
                        "reason": "needs_confirmation",
                    }
                result = self._run(self.steward, command).as_result()
                note_access(self.steward, command, result)
                note_open_run(result)
                return result
            if name == commands.REQUEST_TOOL:
                command = self._parse(data)
                row, result = changes.request(
                    self.db, self.steward,
                    workspace_id=self.workspace_id,
                    conversation_id=self.conversation_id,
                    owner_principal=self.owner_principal,
                    kind=str(data.get("kind") or ""),
                    command=command,
                    summary=str(data.get("summary") or ""),
                )
                self.requested.append(changes.projection(row, with_code=True))
                return result
        except commands.CommandError as exc:
            return exc.as_result()
        return {"error": f"unknown tool {name}", "reason": "bad_input"}


# Plugin modules whose actions sign a call to the Greenlight service itself.
GREENLIGHT_CALL_MODULES = frozenset({
    "project.checks", "simulation.simulate", "verification.properties", "services.check",
})
_DENIED_REASONS = frozenset({"access_denied", "not_allowlisted", "account_not_allowlisted"})


RUN_OPEN_NOTE = (
    "An earlier run is still open, usually because its last change ran after the "
    "learner's turn ended, so nobody completed it. Nothing was read or changed on the "
    "gateway. Tell the learner which run it is (`project.runs show`) and, from "
    "`project.deployments list`, whether its last deployment applied. Then offer to "
    "close it: `project.runs complete` when that deployment applied, `project.runs "
    "abandon --reason <why>` to discard it otherwise. Closing a run changes nothing on "
    "the gateway; run the one the learner picks, then start the new run."
)


def note_open_run(result: dict) -> None:
    """Add what to do about ``run_in_progress`` (the plugin's wording only says to
    complete or abandon the run, not who closes it or when)."""
    body = result.get("result") if isinstance(result.get("result"), dict) else {}
    if result.get("exitCode") != 0 and body.get("reason") == "run_in_progress":
        result["launchpad_note"] = RUN_OPEN_NOTE


def note_access(steward: binding.Steward, command: commands.Command, result: dict) -> None:
    """Remember whether Greenlight answered this account (``binding.availability``)."""
    if command.module not in GREENLIGHT_CALL_MODULES:
        return
    body = result.get("result") if isinstance(result.get("result"), dict) else {}
    if result.get("exitCode") == 0:
        binding.record_access(steward.account, steward.region, "ok")
    elif str(body.get("reason") or "") in _DENIED_REASONS:
        binding.record_access(steward.account, steward.region, "denied")


def _claim(db: Session, conversation_id: str) -> None:
    """One turn at a time; a claim older than ``STALE_CLAIM`` (a restart mid-turn) is
    taken over."""
    claimed = db.execute(
        update(GreenlightConversation)
        .where(GreenlightConversation.id == conversation_id,
               or_(GreenlightConversation.busy.is_(False),
                   GreenlightConversation.updated_at < _now() - STALE_CLAIM))
        .values(busy=True, updated_at=_now())
    ).rowcount
    db.commit()
    if claimed != 1:
        raise AppError("greenlight_steward.busy", "a turn is already running here",
                       status_code=409)


def _append(row: GreenlightConversation, role: str, text: str) -> None:
    transcript = list(row.transcript or [])
    transcript.append({"role": role, "text": text, "at": _now().isoformat()})
    row.transcript = transcript[-TRANSCRIPT_MAX:]


def run_turn(
    db: Session,
    workspace: Any,
    steward: binding.Steward,
    conversation: GreenlightConversation,
    text: str,
    *,
    client_factory: Callable[[], Any] | None = None,
    handler_factory: Callable[..., ToolHandler] = ToolHandler,
    session_factory: Callable[[], Session] | None = None,
) -> Iterator[dict[str, Any]]:
    """Run one learner turn; yields ``delta`` / ``tool`` / ``change`` / ``heartbeat``
    events, then ``done``. The conversation is claimed for the turn's length."""
    if not text.strip() or len(text) > MAX_MESSAGE_CHARS:
        raise AppError("greenlight_steward.bad_message",
                       f"a message is 1-{MAX_MESSAGE_CHARS} characters", status_code=422)
    agent = installed_agent(db, conversation.workspace_id)
    binding.require_usable(steward.account, steward.region, steward.config)
    _claim(db, conversation.id)
    try:
        notes = []
        if not conversation.transcript:
            notes.append(opening_note(steward))
        decided = changes.unreported(db, conversation.id)
        if decided:
            notes.append(changes.report_note(decided))
        prompt = "\n\n".join([*notes, text]) if notes else text
        _append(conversation, "user", text)
        db.commit()
    except BaseException:
        db.rollback()
        conversation.busy = False
        db.commit()
        raise
    # the worker thread does not inherit this context: pending changes it records are
    # stamped with the conversation's own project
    project = conversation.project_id

    if session_factory is None:
        from app.core.db import SessionLocal as session_factory
    handler_session = session_factory()
    handler = handler_factory(handler_session, steward, conversation)
    if client_factory is None:
        from app.services.agentcore.client import data_client

        def client_factory() -> Any:
            return data_client(workspace)

    events: queue.Queue = queue.Queue()
    parts: list[str] = []
    actor = scoped_actor(agent.id, conversation.owner)

    def produce() -> None:
        with project_context(project):
            _produce()

    def _produce() -> None:
        try:
            client = client_factory()
            request: list[dict[str, Any]] = [{"role": "user", "content": [{"text": prompt}]}]
            while True:
                handoff = None
                with closing(hc.invoke_harness_events(
                    client, agent.arn, request,
                    session_id=conversation.harness_session_id, actor_id=actor,
                    tools=commands.TOOLS, allowed_tools=commands.ALLOWED_TOOLS,
                    inline_tools=commands.TOOL_NAMES,
                )) as stream:
                    for event in stream:
                        if event["event"] == "handoff":
                            handoff = event["data"]["calls"]
                        elif event["event"] in ("delta", "tool"):
                            events.put(("event", event))
                if not handoff:
                    break
                results = []
                for call in handoff:
                    events.put(("event", {"event": "tool_call", "data": {"name": call["name"]}}))
                    answer = handler.handle(call["name"], call["input"])
                    results.append({"toolResult": {
                        "toolUseId": call["id"], "status": "success",
                        "content": [{"text": json.dumps(answer, ensure_ascii=False)}],
                    }})
                request = [{"role": "user", "content": results}]
            events.put(("end", None))
        except BaseException as exc:  # surfaced to the consumer
            events.put(("error", exc))
        finally:
            handler_session.close()

    worker = threading.Thread(target=produce, daemon=True, name="greenlight-turn")
    failure: BaseException | None = None
    try:
        worker.start()
        while True:
            try:
                kind, event = events.get(timeout=HEARTBEAT_S)
            except queue.Empty:
                yield {"event": "heartbeat", "data": {}}
                continue
            if kind == "end":
                break
            if kind == "error":
                failure = event
                break
            if event["event"] == "delta":
                parts.append(event["data"]["text"])
            yield event
    finally:
        db.refresh(conversation)
        for row in decided:
            row.reported = True
        reply = "".join(parts).strip()
        if reply:
            _append(conversation, "assistant", reply)
        if failure is not None:
            _append(conversation, "launchpad", "the turn failed: " + str(failure)[:500])
        conversation.busy = False
        conversation.updated_at = _now()
        db.commit()
    for change in handler.requested:
        yield {"event": "change", "data": change}
    if failure is not None:
        code = getattr(failure, "code", "greenlight_steward.turn_failed")
        yield {"event": "error", "data": {"code": code, "message": str(failure)[:500]}}
        return
    yield {"event": "done", "data": {"conversation_id": conversation.id}}
