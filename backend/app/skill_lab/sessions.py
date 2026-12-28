"""The worker sessions of a job that are still running, and how to end them."""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from botocore.exceptions import ClientError

from app.core.errors import is_not_found
from app.services.agentcore.client import data_client
from app.services.agentcore.runtime import stop_runtime_session
from app.services.workspace import WorkspaceContext
from app.skill_lab import artifacts

# Read by the vendored runner; `live_dir` of the job it runs for.
LIVE_DIR_ENV = "SKILLOPT_AGENTCORE_LIVE_SESSIONS_DIR"
# The job's place in the queue is taken until its sessions are stopped, so not for long.
STOP_TIMEOUT_S = 60
RETRY_INTERVAL_S = 3
MAX_AGE_S = 8 * 3600  # AgentCore ends every session after this time (infra.WORKER_LIFECYCLE)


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
    out. A session that is just starting answers with a conflict, so each is tried until
    `STOP_TIMEOUT_S`. One that still runs then stays listed, and the next start of the
    backend tries again.
    """
    arn = str(workspace.resources.get("skill_lab_worker_runtime_arn") or "")
    if not (sessions and arn):
        return
    client = data_client(workspace, read_timeout=10)
    deadline = time.monotonic() + STOP_TIMEOUT_S

    def stop_one(session_id: str) -> None:
        while True:
            try:
                stop_runtime_session(
                    client, runtime_arn=arn, session_id=session_id, qualifier="DEFAULT"
                )
                log(f"stopped worker session {session_id}")
                break
            except Exception as exc:  # noqa: BLE001 — tried again, then reported
                if isinstance(exc, ClientError) and is_not_found(exc):
                    break  # it has ended by itself
                if time.monotonic() + RETRY_INTERVAL_S > deadline:
                    log(f"worker session {session_id} not stopped: {type(exc).__name__}")
                    return
            time.sleep(RETRY_INTERVAL_S)
        (live_dir(job_id) / session_id).unlink(missing_ok=True)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(stop_one, sessions))


def left_behind() -> dict[str, list[str]]:
    """Job id → sessions that could not be stopped and may still run. Forgets older ones."""
    found: dict[str, list[str]] = {}
    for marker in artifacts.JOBS_DIR.glob("*/live-sessions/*"):
        if time.time() - marker.stat().st_mtime > MAX_AGE_S:
            marker.unlink(missing_ok=True)
        else:
            found.setdefault(marker.parent.parent.name, []).append(marker.name)
    return {job_id: sorted(names) for job_id, names in found.items()}
