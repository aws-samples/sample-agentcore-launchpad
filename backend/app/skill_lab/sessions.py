"""The worker sessions of a job that are still running, and how to end them."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from app.services.agentcore.client import data_client
from app.services.agentcore.runtime import stop_runtime_session
from app.services.workspace import WorkspaceContext
from app.skill_lab import artifacts

# Read by the vendored runner; `live_dir` of the job it runs for.
LIVE_DIR_ENV = "SKILLOPT_AGENTCORE_LIVE_SESSIONS_DIR"


def live_dir(job_id: str) -> Path:
    """One empty file per worker session of the job that has not been stopped. Beside
    out/, so that the artifact browser does not show it."""
    return artifacts.job_dir(job_id) / "live-sessions"


def live(job_id: str) -> list[str]:
    return sorted(p.name for p in live_dir(job_id).glob("*"))


def stop(
    workspace: WorkspaceContext, job_id: str, sessions: list[str], log: Callable[[str], None]
) -> None:
    """End the sandboxes a finished job left running, and with them their access.

    The vendored runner stops each session itself, but not when it is killed (cancel, a
    backend restart): the Skill would go on, with the worker role, until its task times
    out. Best effort: one that cannot be stopped ends at its task's timeout.
    """
    arn = str(workspace.resources.get("skill_lab_worker_runtime_arn") or "")
    if not (sessions and arn):
        return
    client = data_client(workspace, read_timeout=30)
    for session_id in sessions:
        try:
            stop_runtime_session(
                client, runtime_arn=arn, session_id=session_id, qualifier="DEFAULT"
            )
            log(f"stopped worker session {session_id}")
        except Exception as exc:  # noqa: BLE001 — it may have ended by itself
            log(f"worker session {session_id} not stopped: {type(exc).__name__}")
        (live_dir(job_id) / session_id).unlink(missing_ok=True)
