"""`make dev` (scripts/dev.sh) listens on loopback unless a host is named.

The script runs for real with stand-ins for `uv` and `npm` that record their
arguments, in its own session because its exit trap signals the whole process group.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "dev.sh"


@pytest.mark.parametrize(
    ("env", "api_host", "ui_host"),
    [
        ({}, "127.0.0.1", "127.0.0.1"),
        ({"LAUNCHPAD_API_HOST": "192.0.2.10"}, "192.0.2.10", "127.0.0.1"),
        ({"LAUNCHPAD_HOST": "192.0.2.10"}, "127.0.0.1", "192.0.2.10"),
    ],
)
def test_dev_script_binds_loopback_by_default(tmp_path, env, api_host, ui_host):
    for name in ("uv", "npm"):
        stand_in = tmp_path / name
        stand_in.write_text(f'#!/bin/sh\necho "$@" > "{tmp_path}/{name}.args"\n')
        stand_in.chmod(0o755)
    base = {
        key: value
        for key, value in os.environ.items()
        if key not in {"LAUNCHPAD_HOST", "LAUNCHPAD_API_HOST"}
    }
    subprocess.run(
        ["bash", str(SCRIPT)],
        env={**base, "PATH": f"{tmp_path}:{base['PATH']}", **env},
        start_new_session=True,
        timeout=30,
        check=False,
        capture_output=True,
    )
    assert f"--host {api_host} " in (tmp_path / "uv.args").read_text()
    assert f"--host {ui_host} " in (tmp_path / "npm.args").read_text()
