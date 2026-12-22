"""Running one checked plugin command, and reading the plugin's instruction files.

The command runs from the plugin's skill folder as an argument vector (never through a
shell), in its own process group, with an environment built here from nothing: no AWS
credential variables, no ``LAUNCHPAD_*`` settings and no instance metadata reach it. It
signs with ``binding.PROFILE``, a profile that exists only in the private AWS config
written below (outside the project folder), whose ``credential_process`` is
``greenlight_steward.credentials`` — the console's own identity for the conversation's
workspace (the hub's ambient credentials, or a spoke workspace's assumed role). The
helper's settings (the ledger's URL among them) are in a private file next to it, never
on the command line the plugin's own config readers can print.

With ``greenlight_steward.isolation`` set none of the above identity applies: the
command runs through ``isolation`` in an operating-system sandbox, signing with the
plugin role's narrowed temporary credentials.

Before every run the project's saved settings are checked against the scope
(``state.check``). The output is bounded while it is read, credential-shaped strings
are masked before anything reaches the model, and a run that outlives its time limit is
stopped with its whole process tree.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.config import REPO_ROOT

from . import binding, commands, isolation, state

ACTION_TIMEOUT_S = 900
STOP_GRACE_S = 5
MAX_OUTPUT_CHARS = 120_000
MAX_CAPTURE_BYTES = 4 * 1024 * 1024
MAX_READ_CHARS = 60_000
BACKEND_DIR = REPO_ROOT / "backend"
EXIT_TIMEOUT = 124
EXIT_TOO_LARGE = 125
REPICK = frozenset({("project.sources", "survey"), ("project.sources", "choose")})

_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()

# What the model must never see, even when an action prints it: access key ids,
# secret keys and session tokens (as INI or JSON members), and private key blocks.
_SECRETS = [
    re.compile(r"\b(?:AKIA|ASIA|AROA|AIDA)[A-Z0-9]{16}\b"),
    re.compile(r"(?i)(aws_secret_access_key|aws_session_token|aws_security_token)"
               r"(\s*[=:]\s*)[^\s\"',]+"),
    re.compile(r"(?i)(\"?(?:SecretAccessKey|SessionToken|secret_key|session_token)\"?"
               r"\s*:\s*\")[^\"]+(\")"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
               re.DOTALL),
]
MASK = "[redacted]"


def redact(text: str) -> str:
    text = _SECRETS[0].sub(MASK, text)
    text = _SECRETS[1].sub(lambda m: m.group(1) + m.group(2) + MASK, text)
    text = _SECRETS[2].sub(lambda m: m.group(1) + MASK + m.group(2), text)
    return _SECRETS[3].sub(MASK, text)


def project_lock(folder: Path) -> threading.Lock:
    """The lock of one project folder: one plugin action at a time in it (the plugin
    keeps its own lock), and none while the folder is archived (``reset``)."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(folder), threading.Lock())


def _lock(steward: binding.Steward) -> threading.Lock:
    return project_lock(steward.project_dir)


@dataclass(frozen=True)
class Outcome:
    exit_code: int
    stdout: str
    stderr: str
    # stopped at its time limit: what it changed is not known
    timed_out: bool = False

    def as_result(self) -> dict[str, Any]:
        """What the model gets back: the action's JSON (or its error JSON), bounded and
        with credential-shaped strings masked."""
        body = self.stdout if self.exit_code == 0 else (self.stderr or self.stdout)
        body = redact(body)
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


def _private_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def ensure_project_dir(steward: binding.Steward) -> Path:
    if steward.config.isolation is not None:
        # a run killed under the launcher may have left the folder with the sandbox user
        try:
            isolation.reclaim(steward.config.isolation, steward.project_dir)
        except isolation.IsolationError as exc:
            raise commands.CommandError("isolation_failed", f"isolation: {exc}") from exc
    for folder in (binding.STATE_ROOT, steward.project_dir.parent):
        _private_dir(folder)
    return _private_dir(steward.project_dir)


def _write_private(path: Path, text: str) -> None:
    """Create (or replace) a 0600 file without a moment at a wider mode."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    path.chmod(0o600)


def helper_settings(steward: binding.Steward) -> dict[str, Any]:
    """What the credential helper needs to resolve credentials exactly as the console
    does: the console's own AWS config files and profile, and the ledger it reopens to
    rebuild the workspace (a spoke workspace's assumed role included)."""
    home = Path.home()
    env = {
        "AWS_CONFIG_FILE": os.environ.get("AWS_CONFIG_FILE", str(home / ".aws" / "config")),
        "AWS_SHARED_CREDENTIALS_FILE": os.environ.get(
            "AWS_SHARED_CREDENTIALS_FILE", str(home / ".aws" / "credentials")),
    }
    for name in ("AWS_PROFILE", "LAUNCHPAD_DATABASE_URL"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return {"env": env, "workspace_id": steward.workspace_id, "account": steward.account,
            "region": steward.region}


def aws_config_text(steward: binding.Steward, settings_path: Path) -> str:
    """The private AWS config: one profile, credentials from the console's own session."""
    process = shlex.join([
        "env", f"PYTHONPATH={BACKEND_DIR}",
        sys.executable, "-m", "app.greenlight_steward.credentials", str(settings_path),
    ])
    return (
        f"[profile {binding.PROFILE}]\n"
        f"region = {steward.region}\n"
        f"credential_process = {process}\n"
    )


def write_private_config(steward: binding.Steward) -> Path:
    _private_dir(steward.private_dir.parent)
    folder = _private_dir(steward.private_dir)
    settings = folder / "helper.json"
    _write_private(settings, json.dumps(helper_settings(steward)))
    config = folder / "aws-config"
    _write_private(config, aws_config_text(steward, settings))
    return config


def environment(steward: binding.Steward) -> dict[str, str]:
    ensure_project_dir(steward)
    config = write_private_config(steward)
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
        "AWS_PROFILE": binding.PROFILE,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_REGION": steward.region,
        "AWS_DEFAULT_REGION": steward.region,
        # uv keeps the plugin's environment in its cache, outside the read-only plugin
        "UV_CACHE_DIR": os.environ.get("UV_CACHE_DIR", str(Path.home() / ".cache" / "uv")),
        "BROWSER": "true",  # a report never opens a browser on the console host
    }
    if steward.config.dogwood:
        env["GREENLIGHT_DOGWOOD"] = steward.config.dogwood
    return env


def _stop(proc: subprocess.Popen) -> None:
    """SIGTERM the whole process group, then SIGKILL what is left of it."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            proc.wait(timeout=STOP_GRACE_S)
        except subprocess.TimeoutExpired:
            continue
        if sig == signal.SIGTERM:
            # the leader ended; the rest of the group may not have
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        return


def _execute(argv: list[str], *, cwd: Path, env: dict[str, str], stdin: str | None,
             timeout: float) -> Outcome:
    proc = subprocess.Popen(  # noqa: S603 — an argument vector, never a shell
        argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, start_new_session=True,
    )
    chunks: dict[str, list[bytes]] = {"out": [], "err": []}
    sizes = {"out": 0, "err": 0}
    too_large = threading.Event()

    def drain(name: str, stream) -> None:
        for block in iter(lambda: stream.read(65536), b""):
            if sizes[name] + len(block) > MAX_CAPTURE_BYTES:
                too_large.set()
                break
            chunks[name].append(block)
            sizes[name] += len(block)
        stream.close()

    def feed() -> None:
        try:
            if stdin is not None:
                proc.stdin.write(stdin.encode("utf-8"))
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    readers = [threading.Thread(target=drain, args=("out", proc.stdout), daemon=True),
               threading.Thread(target=drain, args=("err", proc.stderr), daemon=True),
               threading.Thread(target=feed, daemon=True)]
    for thread in readers:
        thread.start()
    deadline = time.monotonic() + timeout
    while proc.poll() is None and not too_large.is_set() and time.monotonic() < deadline:
        time.sleep(0.05)
    timed_out = proc.poll() is None and not too_large.is_set()
    if proc.poll() is None:
        _stop(proc)
    else:
        # the leader exited; anything it left behind in its group goes too
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for thread in readers:
        thread.join(timeout=STOP_GRACE_S)
    out = b"".join(chunks["out"]).decode("utf-8", "replace")
    err = b"".join(chunks["err"]).decode("utf-8", "replace")
    if timed_out:
        return timeout_outcome(out, timeout)
    if too_large.is_set():
        return too_large_outcome()
    return Outcome(proc.returncode, out, err)


def too_large_outcome() -> Outcome:
    return Outcome(EXIT_TOO_LARGE, "", json.dumps({
        "error": f"the action printed more than {MAX_CAPTURE_BYTES} bytes and was stopped",
        "reason": "output_too_large",
    }), timed_out=True)


def interrupted_outcome(stdout: str) -> Outcome:
    """A run cut off from outside (the sandbox launcher stopped or lost): like a timeout,
    what it changed is not known."""
    return Outcome(EXIT_TIMEOUT, stdout, json.dumps({
        "error": "the action was interrupted before it ended; what it changed is not known: "
                 "check the gateway and its policies (read only) before anything else",
        "reason": "interrupted",
    }), timed_out=True)


def timeout_outcome(stdout: str, timeout: float) -> Outcome:
    return Outcome(EXIT_TIMEOUT, stdout, json.dumps({
        "error": f"the action ran longer than {int(timeout)} s and was stopped; what it "
                 "changed is not known: check the gateway and its policies (read only) "
                 "before anything else",
        "reason": "timeout",
    }), timed_out=True)


def run(steward: binding.Steward, command: commands.Command,
        *, timeout: float = ACTION_TIMEOUT_S, confirmed: bool = False) -> Outcome:
    """Run one checked command. ``confirmed`` is set only by ``changes.confirm``: when
    isolated, it is what gives a change write permissions."""
    with _lock(steward):
        try:
            # survey and choose rewrite the onboarding's pick, so a bad pick can be redone
            redo = (command.module, command.action) in REPICK
            state.check(ensure_project_dir(steward), steward.scope, chosen=not redo)
        except commands.CommandError as exc:
            return Outcome(126, "", json.dumps(exc.as_result()))
        if steward.config.isolation is not None:
            # configured: the sandbox or nothing (isolation fails closed)
            return isolation.run(steward, command, timeout=timeout, confirmed=confirmed)
        try:
            return _execute(list(command.argv), cwd=steward.plugin_dir,
                            env=environment(steward), stdin=command.stdin, timeout=timeout)
        except (OSError, ValueError) as exc:
            return Outcome(127, "", json.dumps({"error": str(exc), "reason": "not_runnable"}))


def read(steward: binding.Steward, path: str, offset: int = 0) -> dict[str, Any]:
    rel = commands.read_target(path)
    root = steward.plugin_dir.resolve()
    target = (root / rel).resolve()
    if root not in target.parents or not target.is_file():
        raise commands.CommandError("bad_path", f"{rel} is not in the skill")
    text = target.read_text(encoding="utf-8")
    try:
        offset = max(0, int(offset or 0))
    except (TypeError, ValueError):
        offset = 0
    chunk = text[offset: offset + MAX_READ_CHARS]
    end = offset + len(chunk)
    return {"path": rel, "offset": offset, "end": end, "total": len(text),
            "complete": end >= len(text), "text": chunk}
