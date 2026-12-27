"""Isolation for the platform's own child processes (the Skill Lab CLI runs).

The child is platform code: it keeps the backend's uid and may reach the backend's AWS
credentials. What it gets is its own process group, so a cancel or a timeout kills
everything it started, and resource ceilings, so a bug in it cannot take the control
plane down with it.
"""

import os
import resource
import signal
from typing import Any, Protocol

# The variables an AWS SDK reads credentials from. A child environment built from an
# allowlist (never ``os.environ.copy()``) adds these when the child calls AWS itself.
AWS_CREDENTIAL_ENV = frozenset({
    "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME", "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
})


class _Process(Protocol):
    pid: int

    def kill(self) -> None: ...


def spawn_kwargs(*, memory_mb: int, cpu_seconds: int, max_file_mb: int) -> dict[str, Any]:
    """``subprocess`` arguments: a new session plus the three ceilings.

    Only ``setrlimit`` runs in ``preexec_fn`` — it executes Python after a fork, which is
    deadlock-prone in a process with threads — and the values are computed here, before
    the fork. RLIMIT_NPROC is deliberately not set: it counts per uid, and the child
    shares the backend's, whose own threads already exceed any useful ceiling.
    """
    limits = [
        (resource.RLIMIT_AS, memory_mb * 1024 * 1024),
        (resource.RLIMIT_CPU, cpu_seconds),
        (resource.RLIMIT_FSIZE, max_file_mb * 1024 * 1024),
    ]

    def apply_limits() -> None:  # pragma: no cover - runs in the forked child
        for which, value in limits:
            try:
                resource.setrlimit(which, (value, value))
            except (ValueError, OSError):
                # Below an existing hard cap, or unsupported on this platform — the
                # caller's timeout and process-group kill still bound the run.
                pass

    return {
        "start_new_session": True,  # own process group, so kill_process_group works
        "preexec_fn": apply_limits,
    }


def kill_process_group(process: _Process) -> None:
    """Kill the child and everything it spawned (``start_new_session=True`` makes it its
    own process-group leader)."""
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        # Process already gone (or not ours) — fall back to a direct kill
        try:
            process.kill()
        except (ProcessLookupError, OSError):
            pass
