"""Why an evaluation failed, as one caller reads it.

An evaluation fails with what its agent or a judge answered, and the same text is on the run, on
its scenarios and sessions, on a judge's record and on a report. All of it follows the rule of
the agent's own failures (``services/spec_view``): whole for who may deploy the agent, one
sentence for the rest, credentials for nobody; also in rows that were stored before.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from sqlalchemy.orm import Session

from app.evaluation.models import EvalRun
from app.models.ledger import Agent
from app.services.spec_view import Reader, Shown

# an agent's id, or None for a run of a log source → how its failures are shown
Failures = Callable[[str | None], Shown]

# the console reads from it how much of a run was scored (`lib/evaluation.ts` runCoverage)
_COUNTED = re.compile(r"\d+\s+of\s+\d+\s+sessions?\s+failed", re.IGNORECASE)


def nobody(agent_id: str | None) -> Shown:
    """For a caller that was not handed on."""
    return Reader.NOBODY.of(None)


def failures_for(db: Session, reader: Reader) -> Failures:
    """For one request: an agent is read once, however many runs it has."""
    agents: dict[str | None, Shown] = {}

    def of(agent_id: str | None) -> Shown:
        if agent_id not in agents:
            agents[agent_id] = reader.of(db.get(Agent, agent_id) if agent_id else None)
        return agents[agent_id]
    return of


def run_error(text: str | None, shown: Shown) -> str | None:
    """The error of a run or a batch. A short one still says how many sessions failed."""
    said = shown.failure(text)
    counted = _COUNTED.search(text or "")
    if said is None or counted is None or counted[0] in said:
        return said
    return f"{counted[0]} — {said}"


def scenarios_and_sessions(run: EvalRun, shown: Shown) -> dict[str, Any]:
    sessions = run.session_failures
    if sessions and sessions.get("sessions"):
        sessions = {**sessions, "sessions": [
            {**s, "message": shown.failure(s.get("message")) or ""} for s in sessions["sessions"]]}
    return {
        # dataset scenarios the agent failed after every retry
        "scenario_failures": [{**f, "error": shown.failure(f.get("error")) or ""}
                              for f in run.scenario_failures or []],
        # sessions a partially failed batch skipped, and why (null when none / older row)
        "session_failures": sessions,
    }


def shown_results(read: dict[str, Any], shown: Shown) -> dict[str, Any]:
    """``service.run_results``: a judge that failed says why on its record."""
    return {**read, "sessions": [
        {**s, "results": [
            {**r, "error_message": shown.failure(r["error_message"])} if r.get("error_message")
            else r for r in s.get("results") or []]}
        for s in read.get("sessions") or []]}
