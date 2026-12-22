"""What a caller may read of the account's telemetry through the evaluation routes.

CloudWatch log groups and span service names are account-wide, and these routes let the
caller name them, so the ledger's visibility rules have to be applied to raw records:

* a record of a session the caller may not see is dropped, whichever format rule reads
  it and before anything (samples, field paths, counts) is built from it;
* a caller whose view is restricted (``Viewer.restricts``) gets no record that cannot be
  tied to a session, because nothing shows whose it is — except a record in the runtime
  log group of an agent the caller sees, where the group says so;
* a preset withheld from the caller (``greenlight_steward.admin_only``) is also refused
  by name: its log groups and its span service, and any record that names them. That
  covers a session the ledger no longer knows (a deleted conversation).
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.assistant.sessions import PrivateSessions
from app.core.project_scope import current_project, project_context
from app.evaluation import log_streams, pipeline_logs
from app.models.ledger import Agent
from app.services.agent_access import HiddenAgents, agent_clause, hidden_agent_ids
from app.services.observability import RUNTIME_LOG_GROUP_PREFIX
from app.services.visibility import Viewer

_TOKEN = re.compile(r"[A-Za-z0-9_\-]{8,}")
# where AgentCore and OTel records carry their session
_SESSION_PATHS = ("attributes.session.id", "sessionId", "session_id", "session.id")


def _group_of(row: dict[str, str]) -> str:
    return (row.get("@log") or "").split(":", 1)[-1]  # "<account>:<group>"


def _platform_group(group: str) -> bool:
    """An AWS-made group (``/aws/…``, ``aws/spans``), or one the row does not name."""
    return not group or group.lstrip("/").startswith("aws/")


def _base(resource_id: str) -> str:
    return resource_id.rsplit("-", 1)[0]


class _OwnRuntimeGroups:
    """The runtime log groups of the agents a restricted caller sees. System presets are
    left out: theirs hold the private turns of several people."""

    def __init__(self, db: Session, workspace_id: str, viewer: Viewer):
        seen = db.query(Agent).filter(
            Agent.workspace_id == workspace_id, Agent.resource_id.isnot(None),
            Agent.status != "deleted", Agent.system_key.is_(None), agent_clause(viewer),
        ).all()
        self.runtimes = {a.resource_id for a in seen
                         if a.method != "harness" and not a.resource_id.startswith("harness_")}
        self.harnesses = {_base(a.resource_id) for a in seen if a.method == "harness"}
        if not self.harnesses:
            return
        # a harness's backing runtime is joined by name only: a name that a hidden (or
        # deleted and hidden, or another project's) harness also had is nobody's proof
        project = current_project()
        with project_context(None):
            hidden = hidden_agent_ids(db, viewer, workspace_id)
            rows = db.query(Agent.id, Agent.resource_id, Agent.project_id).filter(
                Agent.workspace_id == workspace_id, Agent.method == "harness",
                Agent.resource_id.isnot(None),
            ).all()
        self.harnesses -= {
            _base(resource_id) for agent_id, resource_id, pid in rows
            if agent_id in hidden or (project is not None and pid not in (None, project))
        }

    def __contains__(self, group: str) -> bool:
        if not group.startswith(RUNTIME_LOG_GROUP_PREFIX):
            return False
        # ``<runtime id>-<endpoint>``; an endpoint name holds no hyphen
        runtime = group.removeprefix(RUNTIME_LOG_GROUP_PREFIX).rpartition("-")[0]
        if runtime in self.runtimes:
            return True
        backing = runtime.rpartition("-")[0]
        return backing.startswith("harness_") and backing[len("harness_"):] in self.harnesses


class CallerSessions(PrivateSessions):
    """``PrivateSessions`` plus the caller's viewer. A snapshot: a background run keeps
    the view of whoever started it."""

    def __init__(self, db: Session, workspace_id: str, principal: str | None, *,
                 viewer: Viewer, admin: bool):
        super().__init__(db, workspace_id, principal, admin=admin)
        self.admin = admin
        self.restricted = viewer.restricts
        self._withheld = viewer.withheld
        log_hidden: set[str] = set()
        if viewer.restricts:
            with project_context(None):  # deny-lists: another project must not shorten them
                if viewer.withheld:
                    preset_only = Viewer(user_id=None, filters=False, withheld=viewer.withheld)
                    self.hidden |= HiddenAgents(db, preset_only, workspace_id).session_ids
                if viewer.filters:
                    log_hidden = set(HiddenAgents(db, viewer, workspace_id).session_ids)
        self.log_hidden: set[str] = self.hidden | log_hidden
        self._untokened = [s for s in self.log_hidden if not _TOKEN.fullmatch(s)]
        self._own = _OwnRuntimeGroups(db, workspace_id, viewer) if viewer.restricts else ()

    def withholds(self, name: str | None) -> bool:
        """Whether a log group or service name is a withheld preset's."""
        from app.greenlight_steward.access import withholds_name

        return withholds_name(self._withheld, name)

    def log_session_visible(self, session_id: str | None) -> bool:
        return not session_id or session_id not in self.log_hidden

    def readable_rows(self, rows: list[dict[str, str]],
                      fmt: pipeline_logs.LogFormat) -> list[dict[str, str]]:
        """The log records this caller may read, in order."""
        if not self.log_hidden and not self.restricted:
            return rows
        return [row for row in rows if self._readable(row, fmt)]

    def left_out(self, read: int, kept: int, keyword: str | None) -> int | None:
        """How many of the ``read`` records were withheld. Over a keyword search, a count
        would tell whether a record the caller may not read contains the keyword, so
        when something could be left out it is not said: None for a member, and 0 for
        an administrator, who gets the ordinary result."""
        if (keyword or "").strip() and (self.log_hidden or self.restricted):
            return 0 if self.admin else None
        return read - kept

    def _readable(self, row: dict[str, str], fmt: pipeline_logs.LogFormat) -> bool:
        group, message = _group_of(row), row.get("@message") or ""
        record = pipeline_logs.parse_record(message)
        sessions = {log_streams.session_of_stream(row.get("@logStream") or "")}
        sessions |= {_session_at(record, path) for path in _SESSION_PATHS}
        # a model invocation log carries prompts and names no session at all: neither
        # the group it is in nor a field the caller picks says whose it is
        invocation = (record or {}).get("schemaType") == "ModelInvocationLog"
        own = self.restricted and not invocation and group in self._own
        # the format rule says where the session is in the caller's agent's own log, and
        # in an application's
        if self.restricted and not invocation and (own or not _platform_group(group)):
            sessions.add(_session_at(record, fmt.session_field))
        sessions.discard(None)
        if sessions & self.log_hidden or self._mentions(message):
            return False
        if self.restricted and not sessions and not own:
            return False
        return not (self.withholds(group) or self.withholds(message))

    def _mentions(self, message: str) -> bool:
        if not self.log_hidden:
            return False
        return (not self.log_hidden.isdisjoint(_TOKEN.findall(message))
                or any(s in message for s in self._untokened))


def _session_at(record: dict[str, Any] | None, path: str | None) -> str | None:
    if record is None or not path or path == pipeline_logs.STREAM_FIELD:
        return None
    value = pipeline_logs.get_path(record, path)
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    return log_streams._real_session(str(value))
