"""What a caller may read of the account's telemetry through the evaluation routes.

CloudWatch log groups and span service names are account-wide, and these routes let the
caller name them, so the ledger's visibility rules have to be applied to raw records:

* a record of a session the caller may not see is dropped, whichever format rule reads
  it and before anything (samples, field paths, counts) is built from it;
* a caller whose view is restricted (``Viewer.restricts``) gets no record that cannot be
  tied to a session, because nothing shows whose it is;
* a preset withheld from the caller (``greenlight_steward.admin_only``) is also refused
  by name: its log groups and its span service, and any record that names them. That
  covers a session the ledger no longer knows (a deleted conversation).
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.orm import Session

from app.assistant.sessions import PrivateSessions
from app.core.project_scope import project_context
from app.evaluation import log_streams, pipeline_logs
from app.services.agent_access import HiddenAgents
from app.services.visibility import Viewer

_TOKEN = re.compile(r"[A-Za-z0-9_\-]{8,}")
# where AgentCore and OTel records carry their session
_SESSION_PATHS = ("attributes.session.id", "sessionId", "session_id", "session.id")


def _group_of(row: dict[str, str]) -> str:
    return (row.get("@log") or "").split(":", 1)[-1]  # "<account>:<group>"


def _platform_group(group: str) -> bool:
    """An AWS-made group (``/aws/…``, ``aws/spans``), or one the row does not name."""
    return not group or group.lstrip("/").startswith("aws/")


class CallerSessions(PrivateSessions):
    """``PrivateSessions`` plus the caller's viewer. A snapshot: a background run keeps
    the view of whoever started it."""

    def __init__(self, db: Session, workspace_id: str, principal: str | None, *,
                 viewer: Viewer, admin: bool):
        super().__init__(db, workspace_id, principal, admin=admin)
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

    def _readable(self, row: dict[str, str], fmt: pipeline_logs.LogFormat) -> bool:
        group, message = _group_of(row), row.get("@message") or ""
        record = pipeline_logs.parse_record(message)
        sessions = {log_streams.session_of_stream(row.get("@logStream") or "")}
        sessions |= {_session_at(record, path) for path in _SESSION_PATHS}
        if self.restricted and not _platform_group(group):
            # an application's own log: the format rule says where its session is. A
            # model invocation log carries prompts and names no session at all
            if (record or {}).get("schemaType") != "ModelInvocationLog":
                sessions.add(_session_at(record, fmt.session_field))
        sessions.discard(None)
        if sessions & self.log_hidden or self._mentions(message):
            return False
        if self.restricted and not sessions:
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
