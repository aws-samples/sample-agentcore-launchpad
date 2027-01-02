"""`make dev` (scripts/dev.sh): loopback by default, no open console on a reachable address,
and a frontend that forwards to the backend started beside it.

The script runs for real with stand-ins for `uv` and `npm` that record how they were
started, in its own session because its exit trap signals the whole process group. It is
copied next to the real start.py, so that this checkout's configuration is not read.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SETTINGS = (
    "LAUNCHPAD_HOST", "LAUNCHPAD_API_HOST", "LAUNCHPAD_API", "LAUNCHPAD_AUTH_PASSWORD",
    "LAUNCHPAD_ALLOW_OPEN_CONSOLE", "PLATFORM_API_PORT", "PLATFORM_UI_PORT",
)
PASSWORD = {"LAUNCHPAD_AUTH_PASSWORD": "fake-password"}


@pytest.fixture
def run_dev(tmp_path):
    """Run the script; returns (stderr, backend arguments, frontend arguments + target)."""
    repo, tools = tmp_path / "repo", tmp_path / "tools"
    for folder in (repo / "scripts", repo / "backend", repo / "frontend", tools):
        folder.mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "dev.sh", repo / "scripts")
    shutil.copy(ROOT / "start.py", repo)
    stand_ins = {
        # `uv run python …` is the script's own check and has to run
        "uv": f'if [ "$2" = python ]; then shift 2; exec "{sys.executable}" "$@"; fi\n'
              f'echo "$@" > "{tools}/uv.log"\n',
        "npm": f'echo "$@ target=$LAUNCHPAD_API" > "{tools}/npm.log"\n',
    }
    for name, body in stand_ins.items():
        (tools / name).write_text(f"#!/bin/sh\n{body}")
        (tools / name).chmod(0o755)

    def run(**env):
        base = {key: value for key, value in os.environ.items() if key not in SETTINGS}
        done = subprocess.run(
            ["bash", str(repo / "scripts" / "dev.sh")],
            env={**base, "PATH": f"{tools}:{base['PATH']}", **env},
            start_new_session=True, timeout=30, check=False, capture_output=True, text=True,
        )
        logs = [tools / f"{name}.log" for name in ("uv", "npm")]
        return done.stderr, *(log.read_text() if log.exists() else None for log in logs)

    return run


@pytest.mark.parametrize(
    ("env", "api_host", "ui_host"),
    [
        ({}, "127.0.0.1", "127.0.0.1"),
        ({"LAUNCHPAD_API_HOST": "", "LAUNCHPAD_HOST": ""}, "127.0.0.1", "127.0.0.1"),
        ({"LAUNCHPAD_API_HOST": "192.0.2.10", **PASSWORD}, "192.0.2.10", "127.0.0.1"),
        ({"LAUNCHPAD_HOST": "192.0.2.10", **PASSWORD}, "127.0.0.1", "192.0.2.10"),
    ],
)
def test_binds_loopback_unless_an_address_is_named(run_dev, env, api_host, ui_host):
    _, backend, frontend = run_dev(**env)
    assert f"--host {api_host} " in backend
    assert f"--host {ui_host} " in frontend


@pytest.mark.parametrize("name", ["LAUNCHPAD_HOST", "LAUNCHPAD_API_HOST"])
@pytest.mark.parametrize("address", ["0.0.0.0", "192.0.2.10", "::"])
def test_refuses_a_reachable_address_without_a_password(run_dev, name, address):
    stderr, backend, frontend = run_dev(**{name: address})
    assert "refusing to serve an unauthenticated console" in stderr
    assert backend is None and frontend is None


@pytest.mark.parametrize(
    ("env", "target"),
    [
        ({}, "http://127.0.0.1:8000"),
        ({"PLATFORM_API_PORT": "18441"}, "http://127.0.0.1:18441"),
        ({"LAUNCHPAD_API_HOST": "0.0.0.0", **PASSWORD}, "http://127.0.0.1:8000"),
        ({"LAUNCHPAD_API_HOST": "::", **PASSWORD}, "http://[::1]:8000"),
        ({"LAUNCHPAD_API_HOST": "::1"}, "http://[::1]:8000"),
        ({"LAUNCHPAD_API": "http://localhost:8011"}, "http://localhost:8011"),
    ],
)
def test_the_frontend_forwards_to_this_backend(run_dev, env, target):
    assert run_dev(**env)[2].strip().endswith(f"target={target}")
