"""Running one checked plugin command, and reading the plugin's instruction files.

The command runs from the plugin's skill folder as an argument vector (never through a
shell), with an environment built here from nothing: no AWS credential variables and
no ``LAUNCHPAD_*`` settings reach it. It signs with ``binding.PROFILE``, a profile that
exists only in the private AWS config written below, whose ``credential_process`` is
``greenlight_steward.credentials`` — the console's own identity for the conversation's
workspace (the hub's ambient credentials, or a spoke workspace's assumed role).
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import REPO_ROOT

from . import binding, commands

ACTION_TIMEOUT_S = 900
MAX_OUTPUT_CHARS = 120_000
MAX_READ_CHARS = 60_000
BACKEND_DIR = REPO_ROOT / "backend"

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock(steward: binding.Steward) -> threading.Lock:
    """One plugin action at a time per lab project (the plugin keeps its own lock too)."""
    key = str(steward.project_dir)
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    stdout: str
    stderr: str

    def as_result(self) -> dict[str, Any]:
        """What the model gets back: the action's JSON (or its error JSON), bounded."""
        body = self.stdout if self.exit_code == 0 else (self.stderr or self.stdout)
        try:
            parsed: Any = json.loads(body) if body.strip() else {}
        except ValueError:
            parsed = {"output": body}
        result = {"exitCode": self.exit_code, "result": parsed}
        text = json.dumps(result, ensure_ascii=False)
        if len(text) > MAX_OUTPUT_CHARS:
            return {
                "exitCode": self.exit_code,
                "truncated": True,
                "result": text[:MAX_OUTPUT_CHARS],
            }
        return result


def ensure_project_dir(steward: binding.Steward) -> Path:
    path = steward.project_dir
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def aws_config_text(steward: binding.Steward) -> str:
    """The private AWS config: one profile, credentials from the console's own session."""
    # The helper must resolve credentials exactly as the console does, not from the
    # private config below (which its own environment would otherwise point at).
    home = Path.home()
    passthrough = [
        "AWS_CONFIG_FILE=" + os.environ.get("AWS_CONFIG_FILE", str(home / ".aws" / "config")),
        "AWS_SHARED_CREDENTIALS_FILE="
        + os.environ.get("AWS_SHARED_CREDENTIALS_FILE", str(home / ".aws" / "credentials")),
    ]
    if os.environ.get("AWS_PROFILE"):
        passthrough.append("AWS_PROFILE=" + os.environ["AWS_PROFILE"])
    # the helper reopens the ledger to rebuild the workspace (a spoke workspace's
    # assumed role included), so it needs the console's own database URL
    for name in ("LAUNCHPAD_DATABASE_URL",):
        if os.environ.get(name):
            passthrough.append(f"{name}={os.environ[name]}")
    process = shlex.join([
        "env", *passthrough, f"PYTHONPATH={BACKEND_DIR}",
        sys.executable, "-m", "app.greenlight_steward.credentials",
        steward.workspace_id, steward.account, steward.region,
    ])
    return (
        f"[profile {binding.PROFILE}]\n"
        f"region = {steward.region}\n"
        f"credential_process = {process}\n"
    )


def environment(steward: binding.Steward) -> dict[str, str]:
    folder = ensure_project_dir(steward)
    config = folder / "aws-config"
    config.write_text(aws_config_text(steward), encoding="utf-8")
    config.chmod(0o600)
    uv = binding.uv_path(steward.config)
    path = ["/usr/local/bin", "/usr/bin", "/bin"]
    if uv:
        path.insert(0, str(Path(uv).parent))
    env = {
        "PATH": ":".join(path),
        # the service user's own home: uv's managed Pythons and the installer's
        # ~/policy-builder-deps/bin are found there; AWS config comes only from below
        "HOME": str(Path.home()),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "AWS_CONFIG_FILE": str(config),
        "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
        "AWS_REGION": steward.region,
        "AWS_DEFAULT_REGION": steward.region,
        # uv keeps the plugin's environment in its cache, outside the read-only plugin
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(Path.home() / ".cache" / "uv")),
        "BROWSER": "true",  # a report never opens a browser on the console host
    }
    if steward.config.dogwood:
        env["GREENLIGHT_DOGWOOD"] = steward.config.dogwood
    return env


def run(steward: binding.Steward, command: commands.Command) -> Outcome:
    with _lock(steward):
        try:
            done = subprocess.run(  # noqa: S603 — an argument vector, never a shell
                list(command.argv),
                cwd=steward.plugin_dir,
                env=environment(steward),
                input=command.stdin if command.stdin is not None else None,
                capture_output=True,
                text=True,
                timeout=ACTION_TIMEOUT_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return Outcome(124, "", json.dumps({
                "error": f"the action ran longer than {ACTION_TIMEOUT_S} s and was stopped",
                "reason": "timeout",
            }))
        except OSError as exc:
            return Outcome(127, "", json.dumps({"error": str(exc), "reason": "not_runnable"}))
    return Outcome(done.returncode, done.stdout, done.stderr)


def read(steward: binding.Steward, path: str, offset: int = 0) -> dict[str, Any]:
    rel = commands.read_target(path)
    root = steward.plugin_dir.resolve()
    target = (root / rel).resolve()
    if root not in target.parents or not target.is_file():
        raise commands.CommandError("bad_path", f"{rel} is not in the skill")
    text = target.read_text(encoding="utf-8")
    offset = max(0, int(offset or 0))
    chunk = text[offset: offset + MAX_READ_CHARS]
    end = offset + len(chunk)
    return {"path": rel, "offset": offset, "end": end, "total": len(text),
            "complete": end >= len(text), "text": chunk}
