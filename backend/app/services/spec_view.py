"""How much of an agent's settings and failures one caller reads.

Everybody who sees an agent sees what it is made of. The values of its environment and of its
tools' request headers (``core/spec_values``), and the whole text of a failure, are for who
may re-publish it: an administrator, or a member for whom ``POST /api/agents/{id}/redeploy``
passes here — ``agents.deploy`` in the request's project, and not a production workspace,
where members do not deploy. A system preset is re-published by administrators only. Anybody
else reads the names, and one sentence of a failure.

The rule is the role's, not the creator's: whoever may re-publish an agent they can see could
read its values by publishing other code. Which agents a caller sees at all is
``services/agent_access``.

Credentials that are recognised by their shape or name are hidden from everybody, in every
failure and log line, also in rows written before this existed: it is done when a row is read.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any, ClassVar

from fastapi import Request

from app.core import spec_values, url_credentials
from app.core.failure_reason import short_reason, whole_reason, without_values
from app.services import studio_agents

if TYPE_CHECKING:
    from app.models.ledger import Agent

_REDEPLOY = ("POST", "/api/agents/{agent_id}/redeploy")


@dataclass(frozen=True)
class Shown:
    """One agent (or work on one) for one caller. ``values``: they read what is set in its
    spec; ``whole``: they read all of a failure."""

    values: bool
    whole: bool
    spec: dict[str, Any] | None = None

    @property
    def details_hidden(self) -> bool:
        """The console says so, and whom to ask."""
        return not (self.values and self.whole)

    def spec_out(self) -> dict[str, Any] | None:
        out = studio_agents.hide_keys(url_credentials.mask_spec(self.spec))
        return out if self.values else spec_values.hide_values(out)

    def changes(self, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """``snapshots.shown_changes`` rows. Compared before, so a value that changed is
        still a change."""
        if self.values:
            return changes
        return [{**row, **{side: spec_values.hide_change(row["field"], row[side])
                           for side in ("before", "after", "added", "removed") if side in row}}
                for row in changes]

    def document(self, value: Any) -> Any:
        """A document that holds specs and failures (a canary's artifacts)."""
        out = studio_agents.hide_keys_deep(
            url_credentials.mask_value(url_credentials.mask_specs(value)))
        return self._failures(out if self.values else spec_values.hide_values_deep(out))

    def _failures(self, value: Any) -> Any:
        if isinstance(value, list):
            return [self._failures(item) for item in value]
        if not isinstance(value, dict):
            return value
        failed = value.get("status") == "failed"
        return {
            key: [self.failure(line) if isinstance(line, str) else line for line in item]
            if key == "status_reasons" and isinstance(item, list)
            else self._failures(item) if not isinstance(item, str)
            else self.failure(item) if key in _ERROR_KEYS or (failed and key in _TEXT_KEYS)
            # what a step says of itself: all of it, without what nobody is shown
            else whole_reason(item, *self._quoted) or item if key in _TEXT_KEYS
            else item
            for key, item in value.items()
        }

    def failure(self, text: str | None) -> str | None:
        """An error or a log line: whole without its credentials, or one sentence of it."""
        if not text:
            return None
        if text not in self._read:  # a deploy's row, stage and log say the same
            self._read[text] = (whole_reason if self.whole else short_reason)(
                text, *self._quoted)
        return self._read[text]

    def step_failure(self, text: str | None) -> str | None:
        """The same for "<step>: <error>": the console reads the step from it."""
        step = re.match(r"\w+: (?=\S)", text or "")
        if text is None or step is None:
            return self.failure(text)
        return f"{step[0]}{self.failure(text[step.end():]) or ''}"

    def summary(self, text: str | None) -> str | None:
        """One sentence of an error, whoever reads it."""
        if not self.whole:
            return self.failure(text)
        return short_reason(text, *self._quoted) if text else None

    def stages(self, stages: Iterable[dict[str, Any]] | None) -> list[dict[str, Any]]:
        return [{**stage, "detail": self.failure(stage["detail"])} if stage.get("detail")
                else stage for stage in stages or []]

    def events(self, events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """Job log lines. A stack trace (``debug``) is no sentence, so it is left out for who
        reads one sentence."""
        return [{**event, "msg": self.failure(str(event["msg"]))} if event.get("msg") else event
                for event in events if self.whole or event.get("level") != "debug"]

    def code(self, text: str) -> str:
        """Code the platform wrote from the spec, which repeats what is set in it."""
        return text if self.values else without_values(text, self._quoted[1])

    def output(self, text: str) -> str:
        """What the agent itself printed."""
        return text if self.values else whole_reason(text, *self._quoted) or ""

    @cached_property
    def _read(self) -> dict[str, str | None]:
        return {}

    @cached_property
    def _quoted(self) -> tuple[list[str], list[str]]:
        """Addresses and values of the spec that a text may repeat."""
        return (url_credentials.spec_addresses(self.spec),
                spec_values.texts_of(self.spec, every=not self.values))


# how a canary, an experiment and a migration call a failure, and the text beside a status
_ERROR_KEYS = frozenset({"error", "last_error", "tool_error", "system_prompt_error",
                         "failure_reason", "trace", "tools_error", "publish_error"})
_TEXT_KEYS = frozenset({"detail", "reason", "message"})


@dataclass(frozen=True)
class Reader:
    """What the caller of one request may do with agents here. The default may nothing, so a
    caller that was not handed on shows less."""

    deploys: bool = False
    is_admin: bool = False
    keys: frozenset[str] = frozenset()

    NOBODY: ClassVar[Reader]

    @classmethod
    def of_request(cls, request: Request) -> Reader:
        cached = getattr(request.state, "spec_reader", None)
        if isinstance(cached, Reader):
            return cached
        from app.core.route_policy import may_call  # import cycle
        from app.routers.auth import require_identity

        identity = require_identity(request)
        project = getattr(request.state, "project", None)
        reader = cls(
            deploys=may_call(request, *_REDEPLOY), is_admin=identity.is_admin,
            keys=project.permissions if project is not None else identity.permissions,
        )
        request.state.spec_reader = reader
        return reader

    def of(self, agent: Agent | None) -> Shown:
        """What they read of an agent; of work that belongs to none, without one."""
        if agent is None:
            return Shown(self.deploys, self.deploys)
        may = self.is_admin if agent.system_key else self.deploys
        return Shown(may, may, agent.spec)

    def of_spec(self, spec: dict[str, Any] | None, *keys: str) -> Shown:
        """Of a frozen copy of a spec (a snapshot, a release, a canary). Presets have none.
        ``keys``: other permissions whose holder does this work, so has to read why it
        failed; what is set in the spec stays hidden from them."""
        return Shown(self.deploys, self.deploys or not self.keys.isdisjoint(keys), spec)


Reader.NOBODY = Reader()


def require_reader(request: Request) -> Reader:
    """FastAPI dependency: the request's reader."""
    return Reader.of_request(request)
