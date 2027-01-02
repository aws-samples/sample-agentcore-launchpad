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
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from functools import cached_property, partial
from typing import Any, ClassVar

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from app.core import spec_values, url_credentials
from app.core.errors import AppError
from app.core.failure_reason import short_reason, whole_reason
from app.core.project_scope import project_context
from app.models.ledger import Agent, Job, Promotion, ReleaseBundle, SpecSnapshot
from app.services import studio_agents

_REDEPLOY = ("POST", "/api/agents/{agent_id}/redeploy")
_RELEASE = ("POST", "/api/promotions/{promotion_id}/execute")
_SIGN = ("POST", "/api/agents/{agent_id}/release/sign")
_QUOTED_FIELDS = ("env", "tools", "mcp")


# ── what else a failure may quote ────────────────────────────────────────────


def specs_before(db: Session | None, agent_ids: Iterable[str | None]) -> list[dict[str, Any]]:
    """The settings every publish of these agents had: an old deploy's failure quotes what a
    variable was then. Only the fields that are hidden, since a spec may hold whole files, and
    once each: most publishes change something else."""
    wanted = [agent_id for agent_id in agent_ids if agent_id]
    if db is None or not wanted:
        return []
    with project_context(None):
        rows = db.execute(select(*(SpecSnapshot.spec[name] for name in _QUOTED_FIELDS)).where(
            SpecSnapshot.agent_id.in_(wanted)).distinct())
        return [dict(zip(_QUOTED_FIELDS, row, strict=True)) for row in rows]


def specs_of_agents(db: Session, *where: Any) -> list[dict[str, Any]]:
    """The same of every agent that matches, as it is now and as it was before."""
    with project_context(None):
        rows = db.execute(select(Agent.id, *(Agent.spec[name] for name in _QUOTED_FIELDS)).where(
            *where)).all()
    return [*(dict(zip(_QUOTED_FIELDS, row[1:], strict=True)) for row in rows),
            *specs_before(db, [row[0] for row in rows])]


def _agent_ids(value: Any) -> Iterator[str]:
    """Every agent a payload names: ``agent_id`` at any depth, and the entries of ``agents``."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "agent_id" and isinstance(item, str):
                yield item
            elif key == "agents" and isinstance(item, list):
                yield from (str(e.get("id") or "") if isinstance(e, dict) else str(e)
                            for e in item)
            yield from _agent_ids(item)
    elif isinstance(value, list):
        for item in value:
            yield from _agent_ids(item)


def specs_of_job(db: Session, job: Job) -> list[dict[str, Any]]:
    """Of every agent a job works on. Only a deploy's names its agent: a release names its
    bundle, and a project's provisioning or migration its project."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    specs: list[dict[str, Any]] = []
    ids: set[str | None] = set()
    with project_context(None):
        promotion = db.get(Promotion, payload.get("promotion_id") or "")
        bundle_ids = {payload.get("bundle_id")}
        if promotion is not None:
            bundle_ids |= {promotion.bundle_id, promotion.previous_bundle_id}
            ids.add((promotion.execution or {}).get("target_agent_id"))
        for bundle in db.scalars(select(ReleaseBundle).where(
                ReleaseBundle.id.in_([b for b in bundle_ids if b]))):
            specs.append(bundle.spec or {})
            ids.add(bundle.agent_id)
    ids |= set(_agent_ids(payload))
    if project_id := payload.get("project_id"):
        specs += specs_of_agents(db, Agent.project_id == project_id)
    return [*specs, *specs_of_agents(db, Agent.id.in_([i for i in ids if i]))]


@dataclass(frozen=True)
class Shown:
    """One agent (or work on one) for one caller. ``values``: they read what is set in its
    spec; ``whole``: they read all of a failure."""

    values: bool
    whole: bool
    spec: dict[str, Any] | None = None
    # other specs a failure may quote: what the agent ran before, or every agent a job works
    # on. Asked for only when there is a failure to show.
    others: Callable[[], list[dict[str, Any]]] = list

    @property
    def details_hidden(self) -> bool:
        """The console says so, and whom to ask."""
        return not (self.values and self.whole)

    def spec_out(self) -> dict[str, Any] | None:
        out = studio_agents.hide_keys(url_credentials.mask_spec(self.spec))
        return out if self.values else spec_values.hide_values(out, self._set)

    def changes(self, changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """``snapshots.shown_changes`` rows. Compared before, so a value that changed is
        still a change."""
        if self.values:
            return changes
        return [{**row, **{side: spec_values.hide_change(row["field"], row[side], self._set)
                           for side in ("before", "after", "added", "removed") if side in row}}
                for row in changes]

    def document(self, value: Any, *, failed: bool = False, key: str = "") -> Any:
        """A document that holds specs and failures (a canary's artifacts, a migration's run), by
        what its fields are. Nothing else in it changes, whatever it says: who works on it sends
        it back. ``failed``: all of it is about something that failed."""
        if isinstance(value, list):
            return [self.failure(item) if isinstance(item, str) and key in _LINES_KEYS
                    else self.document(item, failed=failed, key=key) for item in value]
        if isinstance(value, dict):
            if key in _SPEC_KEYS:
                return replace(self, spec=value).spec_out()
            if key in _NAMED_TEXTS:  # the keys are tools' names, not fields
                return {name: self.document(item, failed=failed) for name, item in value.items()}
            failed = (failed or key in _ERROR_KEYS or value.get("status") == "failed"
                      or value.get("state") == "failed")
            return {name: self.document(item, failed=failed, key=str(name))
                    for name, item in value.items()}
        if not isinstance(value, str) or not value:
            return value
        if key in _ERROR_KEYS or (failed and key in _TEXT_KEYS):
            return self.failure(value)
        hide = url_credentials.mask_url if _ADDRESS.match(value) else url_credentials.mask_text
        return hide(value)

    def told(self, data: dict[str, Any]) -> dict[str, Any]:
        """The data of an ``error`` event, or an error's detail, of a turn that failed."""
        return {key: self.told(item) if isinstance(item, dict)
                else self.said(item) if isinstance(item, str) and key in _SAID_KEYS
                else item for key, item in data.items()}

    def job_payload(self, payload: Any, *, failed: bool) -> Any:
        """A job's own state. Every kind of job keeps what it works with there, so somebody
        who reads one sentence gets only what the console follows a job by."""
        if not self.whole and isinstance(payload, dict):
            payload = {key: item for key, item in payload.items() if key in _PAYLOAD_KEYS}
        return self.report(payload, failed=failed)

    def report(self, value: Any, *, failed: bool) -> Any:
        """What a job says of itself, or a summary of it: no text in it is anybody's own."""
        return self._said_deep(self.document(value, failed=failed))

    def _said_deep(self, value: Any) -> Any:
        """A kind of job added later may keep its error under any name."""
        if isinstance(value, dict):
            return {key: self._said_deep(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._said_deep(item) for item in value]
        return self.said(value) if isinstance(value, str) else value

    def stored_code(self, sent: str) -> str:
        """The code somebody sends who started from the code they were shown: the stored one
        when it is unchanged.

        Code runs with the agent's role and reads its environment, so other code is for who may
        deploy the agent, as a redeploy is. Anybody else is refused with the same words whatever
        they sent, the stored code included: a different answer would tell a right guess of what
        is hidden. Edited code must not carry what was hidden in it."""
        stored = (self.spec or {}).get("code")
        if stored is not None and sent == (self.spec_out() or {}).get("code"):
            return stored
        if not self.values:
            raise AppError(
                "canary.code_needs_deploy",
                "the candidate's code is not the code you were shown — you can start this canary "
                "with the agent's code as it is; to change the code, ask somebody who may deploy "
                "this agent",
                status_code=403,
            )
        spec_values.refuse_hidden({"candidate": {"code": sent}}, {"candidate": {"code": stored}})
        return url_credentials.restore_code(sent, self.spec or {})

    def stored_text(self, sent: str, stored: str | None, where: str) -> str:
        """The same for a text of a document (``document``): a password in an address is all it
        hides of one."""
        if stored and sent == self.document(stored):
            return stored
        spec_values.refuse_hidden({where: sent}, {where: stored})
        if url_credentials.is_hidden(sent) and not url_credentials.is_hidden(stored):
            raise spec_values.HiddenValuesError({where: None}, "***@")
        return sent

    def failure(self, text: str | None) -> str | None:
        """An error or a log line: whole without its credentials, or one sentence of it."""
        if not text:
            return None
        if text not in self._read:  # a deploy's row, stage and log say the same
            self._read[text] = self._told(text, self._quoted)
        return self._read[text]

    def _told(self, text: str, quoted: tuple[list[str], list[str]]) -> str | None:
        return (whole_reason if self.whole else short_reason)(text, *quoted)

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
        """Only a failed stage is worth the other specs: a list shows every agent's stages."""
        return [{**stage, "detail": self.failure(stage["detail"]) if stage.get(
                    "status") == "failed" else self._told(stage["detail"], self._quoted_now)}
                if stage.get("detail") else stage for stage in stages or []]

    def events(self, events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """Job log lines. A stack trace (``debug``) is no sentence, so it is left out for who
        reads one sentence."""
        return [{**event, "msg": self.failure(str(event["msg"]))} if event.get("msg") else event
                for event in events if self.whole or event.get("level") != "debug"]

    def code(self, text: str) -> str:
        """Code the platform wrote from the spec, which repeats what is set in it."""
        return text if self.values else spec_values.hide_code(
            text, self._set, exported=bool((self.spec or {}).get("code_bundle")))

    def output(self, text: str) -> str:
        """What the agent itself printed."""
        return text if self.values else self.said(text)

    def said(self, text: str) -> str:
        """A text that is no deploy's failure, whoever reads it: without its credentials, and
        without the values they do not read."""
        return whole_reason(text, *self._quoted) or ""

    @cached_property
    def _read(self) -> dict[str, str | None]:
        return {}

    @cached_property
    def _set(self) -> list[str]:
        """What the spec has set, for the code in it."""
        return spec_values.texts_of(self.spec, every=True)

    @cached_property
    def _quoted(self) -> tuple[list[str], list[str]]:
        """Addresses and values that a failure may repeat, also those of ``others``."""
        others = self.others()
        return self._quotes(self.spec, *others) if others else self._quoted_now

    @cached_property
    def _quoted_now(self) -> tuple[list[str], list[str]]:
        return self._quotes(self.spec)

    def _quotes(self, *specs: dict[str, Any] | None) -> tuple[list[str], list[str]]:
        known = dict.fromkeys(a for spec in specs for a in url_credentials.spec_addresses(spec))
        return list(known), spec_values.texts_of(*specs, every=not self.values)


# how a canary, an experiment and a migration call a failure, and the text beside a status
_ERROR_KEYS = frozenset({"error", "last_error", "tool_error", "system_prompt_error",
                         "failure_reason", "trace", "tools_error", "publish_error"})
_TEXT_KEYS = frozenset({"detail", "reason", "message"})
_SAID_KEYS = _ERROR_KEYS | _TEXT_KEYS | {"upstream_message"}
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")
_SPEC_KEYS = frozenset({"edited_spec", "spec"})
# {a tool's name: its description}, in an experiment and a canary
_NAMED_TEXTS = frozenset({"tools", "tool_descriptions", "accepted_tool_descriptions",
                          "tool_description_overrides"})
# the ids a job names, and its progress: `lib/assistant.ts` and the workspace pages read these
_PAYLOAD_KEYS = frozenset({
    "agent_id", "deployment_id", "promotion_id", "bundle_id", "project_id", "workspace_id",
    "conversation_id", "preset_key", "mode", "action", "direction", "op", "attempt", "platform",
    "stage", "stages", "step", "steps", "progress", "result", "blocker", "deleted", "agents",
    "actor", "note",
})
_LINES_KEYS = frozenset({"status_reasons", "errors", "reasons", "findings"})


@dataclass(frozen=True)
class Reader:
    """What the caller of one request may do with agents here. The default may nothing, so a
    caller that was not handed on shows less."""

    deploys: bool = False
    is_admin: bool = False
    # may run a release, and may move a gated agent's `live` endpoint: who does the work has
    # to read why it failed, and does not get to read what is set in the spec
    releases: bool = False
    signs: bool = False

    NOBODY: ClassVar[Reader]

    @classmethod
    def of_request(cls, request: Request) -> Reader:
        cached = getattr(request.state, "spec_reader", None)
        if isinstance(cached, Reader):
            return cached
        from app.core.route_policy import may_call  # import cycle
        from app.routers.auth import require_identity

        reader = cls(
            deploys=may_call(request, *_REDEPLOY), releases=may_call(request, *_RELEASE),
            signs=may_call(request, *_SIGN), is_admin=require_identity(request).is_admin,
        )
        request.state.spec_reader = reader
        return reader

    def of(self, agent: Agent | None, *, signing: bool = False,
           others: Callable[[], list[dict[str, Any]]] | None = None) -> Shown:
        """What they read of an agent; of work that belongs to none, without one.
        ``signing``: of its ``live`` endpoint. ``others``: default, what it ran before."""
        if agent is None:
            return Shown(self.deploys, self.deploys, None, others or list)
        may = self.is_admin if agent.system_key else self.deploys
        return Shown(may, may or (signing and self.signs), agent.spec,
                     others or partial(specs_before, object_session(agent), [agent.id]))

    def of_copy(self, spec: dict[str, Any] | None, agent_id: str | None, db: Session | None,
                *, releasing: bool = False) -> Shown:
        """Of a frozen copy of an agent's spec (a release, a canary). Presets have none."""
        return Shown(self.deploys, self.deploys or (releasing and self.releases), spec,
                     partial(specs_before, db, [agent_id]))


Reader.NOBODY = Reader()


def of_job(reader: Reader, db: Session, job: Job, agent: Agent | None = None) -> Shown:
    """A job's failure, for every agent it works on."""
    return reader.of(agent, others=partial(specs_of_job, db, job))


def require_reader(request: Request) -> Reader:
    """FastAPI dependency: the request's reader."""
    return Reader.of_request(request)
