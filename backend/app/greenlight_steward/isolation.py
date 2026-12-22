"""Running the plugin isolated: narrowed credentials inside an OS sandbox.

Opt-in (``greenlight_steward.isolation``). When it is set, every plugin action runs
through the root-owned launcher (``host/launcher.py``, installed by
``scripts/greenlight_isolation.py``) and signs only with temporary credentials of the
dedicated plugin role, narrowed by a session policy to the conversation's scope. There
is no private AWS config, no ``credential_process`` and no ``helper.json``.

It fails closed: a launcher that is missing, changed or not root-owned, a sandbox whose
boundaries do not check out from inside, a role that cannot be assumed or a session
policy that does not fit all refuse the action with ``reason: isolation_failed``.
Nothing here ever falls back to the unisolated runner.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from sqlalchemy.engine import make_url

from app.core.config import DATA_DIR, REPO_ROOT, get_settings
from app.core.errors import AppError

from . import binding, commands
from .scopes import GreenlightScope

logger = logging.getLogger("launchpad.greenlight")

PROTOCOL = 1
LAUNCHER_SOURCE = Path(__file__).resolve().parent / "host" / "launcher.py"
SUDO = "/usr/bin/sudo"
# STS refuses a longer inline session policy
MAX_SESSION_POLICY_CHARS = 2048
# the run limit (15 minutes) and room for Greenlight's result writes after it; role
# chaining allows at most an hour
CREDENTIALS_S = 1500
# the launcher stops a run at its own limit; the backend waits this much longer for it
LAUNCHER_MARGIN_S = 30
EXIT_REFUSED = 112
EXIT_PREFLIGHT = 113
CHECK_TTL_S = 300.0
CHECK_RETRY_S = 30.0
CHECK_TIMEOUT_S = 120


class IsolationError(RuntimeError):
    """Isolation is configured but cannot be set up: the plugin does not run."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# ---------------------------------------------------------------------------
# narrowed credentials
# ---------------------------------------------------------------------------


def _allow(action: str | list[str], resource: str | list[str]) -> dict[str, Any]:
    return {"Effect": "Allow", "Action": action, "Resource": resource}


def session_policy(scope: GreenlightScope) -> str:
    """The session policy of one scope, as compact JSON. STS grants the intersection of
    this and the plugin role's own policy, so nothing outside these resources is
    reachable whatever the command gate lets through."""
    gateway = [scope.gateway_arn, f"{scope.gateway_arn}/*"]
    engine = [scope.engine_arn, f"{scope.engine_arn}/*"]
    bucket = f"arn:aws:s3:::{scope.results_bucket}"
    logs = f"arn:aws:logs:{scope.region}:{scope.account}:log-group:"
    # The plugin role's own policy (infra/greenlight/plugin-role.yaml) is the list of
    # actions; this pins the resources. Kept short: STS takes 2048 characters.
    statements: list[dict[str, Any]] = [
        _allow("bedrock-agentcore:*", [*gateway, *engine]),
        # the results SimulatePolicies writes are written as the caller (FAS)
        _allow("s3:*Object*", f"{bucket}/{scope.results_prefix}*"),
        _allow("s3:ListBucket", bucket),
        _allow(["cloudwatch:PutDashboard", "logs:FilterLogEvents"], [
            f"arn:aws:cloudwatch::{scope.account}:dashboard/{scope.dashboard}",
            *[f"{logs}{name}:*" for name in scope.log_groups],
        ]),
        # actions IAM cannot limit to a resource
        _allow(["greenlight:*", "bedrock-agentcore:ListGateways", "logs:DescribeDeliver*",
                "logs:GetDeliveryDestination"], "*"),
    ]
    if scope.gateway_role_arn:
        # PassRole always carries iam:PassedToService; the reads never do
        statements.append({
            **_allow(["iam:PassRole", "iam:Get*", "iam:List*"], scope.gateway_role_arn),
            "Condition": {"StringEqualsIfExists": {
                "iam:PassedToService": "bedrock-agentcore.amazonaws.com"}},
        })
    if scope.context_read:
        statements.append(_allow(["context:*", "bedrock:Retrieve",
                                  "bedrock:GetDocumentContent"], "*"))
    policy = json.dumps({"Version": "2012-10-17", "Statement": statements},
                        separators=(",", ":"))
    if len(policy) > MAX_SESSION_POLICY_CHARS:
        raise IsolationError(
            "policy_too_large",
            f"the session policy of this gateway is {len(policy)} characters; STS takes "
            f"at most {MAX_SESSION_POLICY_CHARS} (shorter gateway, engine or log group names, "
            "or fewer log deliveries)")
    return policy


_CREDENTIALS: dict[str, Any] = {"state": "unknown"}


def narrowed_credentials(steward: binding.Steward, context: Any = None) -> dict[str, Any]:
    """Temporary credentials of the plugin role for this conversation's scope."""
    from app.services import aws_clients

    cfg = steward.config.isolation
    if context is None:
        from app.services.workspace import context_for_workspace

        context = context_for_workspace(steward.workspace_id)
    if (context.account_id, context.region) != (steward.account, steward.region):
        raise IsolationError("wrong_workspace",
                             "the workspace is not in this conversation's account and Region")
    if cfg.role_arn.split(":")[4] != steward.account:
        raise IsolationError("wrong_account",
                             "the plugin role is not in the workspace's account")
    policy = session_policy(steward.scope)
    owner = hashlib.sha256(steward.owner.encode()).hexdigest()[:12]
    try:
        creds = aws_clients.scoped_role_credentials(
            context, role_arn=cfg.role_arn, session_policy=policy,
            session_name=f"greenlight-{owner}-{steward.scope.gateway_id}"[:64],
            duration_s=CREDENTIALS_S)
    except Exception as exc:  # noqa: BLE001 — any failure refuses the run
        code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
                   or type(exc).__name__)
        _CREDENTIALS["state"] = code
        logger.warning("greenlight: the plugin role was not assumed (%s)", code)
        raise IsolationError(
            "assume_role_failed",
            f"the plugin role could not be assumed ({code}): check that it exists and "
            "trusts the console's role") from exc
    _CREDENTIALS["state"] = "ok"
    return creds


# ---------------------------------------------------------------------------
# the launcher
# ---------------------------------------------------------------------------


def launcher_problem(path: str, source: Path | None = None) -> str | None:
    """Why the installed launcher may not be run with ``sudo`` (``None``: it may)."""
    source = source or LAUNCHER_SOURCE
    target = Path(path)
    if not target.is_absolute():
        return "the launcher path is not absolute"
    try:
        for entry in (target, *target.parents):
            info = entry.lstat()
            if stat.S_ISLNK(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                return f"{entry} must be owned and writable by root only"
        if target.read_bytes() != source.read_bytes():
            return (f"{path} differs from this release's launcher; run "
                    "scripts/greenlight_isolation.py install again")
    except FileNotFoundError:
        return f"the launcher {path} is not installed (scripts/greenlight_isolation.py)"
    except OSError as exc:
        return f"the launcher cannot be checked ({type(exc).__name__})"
    return None


def hidden_paths() -> list[str]:
    """What the sandbox must not be able to read; the preflight checks each from inside."""
    paths = [
        DATA_DIR / "launchpad.db",
        DATA_DIR / "greenlight-steward" / "private",
        binding.STATE_ROOT / "private",
        REPO_ROOT / "config" / "launchpad.yaml",
        REPO_ROOT / ".env",
        REPO_ROOT / "backend" / ".env",
        Path.home() / ".aws",
    ]
    try:
        url = make_url(get_settings().database_url)
        if url.get_backend_name() == "sqlite" and url.database and url.database != ":memory:":
            paths.append(Path(url.database).resolve())
    except Exception:  # noqa: BLE001 — an unreadable URL names no file
        pass
    for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE"):
        value = os.environ.get(name)
        if value and value != os.devnull:
            paths.append(Path(value))
    return sorted({os.path.abspath(p) for p in paths})


def _sudo_env() -> dict[str, str]:
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8"}


def _launcher_argv(cfg: binding.IsolationConfig, mode: str) -> list[str]:
    return [SUDO, "-n", "--", cfg.launcher, mode]


def _request(steward_config: binding.StewardConfig, region: str) -> dict[str, Any]:
    return {"protocol": PROTOCOL, "plugin_dir": steward_config.plugin_dir, "region": region,
            "hidden": hidden_paths()}


def _refusal(message: str) -> str:
    return json.dumps({"error": f"isolation: {message}", "reason": "isolation_failed"})


def _message(stderr: str) -> str:
    try:
        return str(json.loads(stderr.strip().splitlines()[-1])["error"])
    except (ValueError, KeyError, IndexError, TypeError):
        return stderr.strip()[-400:] or "no message"


def reclaim(cfg: binding.IsolationConfig, project: Path) -> None:
    """Take back a project folder a killed run left owned by the sandbox user."""
    if not project.exists() or project.stat().st_uid == os.getuid():
        return
    problem = launcher_problem(cfg.launcher)
    if problem:
        raise IsolationError("launcher", problem)
    done = subprocess.run(  # noqa: S603 — a fixed vector, the path goes on stdin
        _launcher_argv(cfg, "reclaim"),
        input=json.dumps({"protocol": PROTOCOL, "project_dir": os.path.realpath(project)}),
        capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, env=_sudo_env(), check=False)
    if done.returncode != 0:
        raise IsolationError("reclaim_failed", _message(done.stderr))


def run(steward: binding.Steward, command: commands.Command, *, timeout: float,
        execute: Any) -> Any:
    """One checked plugin action in the sandbox; ``execute`` is ``runner._execute``."""
    from . import runner

    cfg = steward.config.isolation
    try:
        problem = launcher_problem(cfg.launcher)
        if problem:
            raise IsolationError("launcher", problem)
        creds = narrowed_credentials(steward)
        # left over from an unisolated run: the sandbox has no use for it
        shutil.rmtree(steward.private_dir, ignore_errors=True)
        # the launcher binds one real folder: name it the same way on the command line
        project = str(steward.project_dir)
        real = os.path.realpath(project)
        argv = [real + a[len(project):] if a == project or a.startswith(project + "/") else a
                for a in command.argv]
        request = {
            **_request(steward.config, steward.region),
            "project_dir": real,
            "argv": argv,
            "stdin": command.stdin,
            "timeout": timeout,
            "profile": binding.PROFILE,
            "credentials": {k: creds[k] for k in
                            ("access_key_id", "secret_access_key", "session_token")},
        }
        outcome = execute(
            _launcher_argv(cfg, "run"), cwd=Path("/"), env=_sudo_env(),
            stdin=json.dumps(request), timeout=timeout + LAUNCHER_MARGIN_S)
    except IsolationError as exc:
        return runner.Outcome(EXIT_REFUSED, "", _refusal(str(exc)))
    except Exception as exc:  # noqa: BLE001 — fail closed, never the unisolated path
        logger.exception("greenlight: the isolated run could not start")
        return runner.Outcome(EXIT_REFUSED, "", _refusal(type(exc).__name__))
    if outcome.exit_code == runner.EXIT_TIMEOUT and not outcome.timed_out:
        return runner._timeout_outcome(outcome.stdout, timeout)
    if outcome.exit_code == 1 and outcome.stderr.lstrip().startswith("sudo:"):
        return runner.Outcome(EXIT_REFUSED, "", _refusal(
            "sudo refused the launcher (the backend's user needs the installer's sudoers rule)"))
    return outcome


# ---------------------------------------------------------------------------
# state (GET /api/greenlight-steward, and before a turn or a confirmation)
# ---------------------------------------------------------------------------

_CHECKS: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
_CHECK_LOCK = threading.Lock()


def reset_for_tests() -> None:
    _CHECKS.clear()
    _CREDENTIALS["state"] = "unknown"


def self_check(cfg: binding.StewardConfig, region: str) -> dict[str, Any]:
    """Run the sandbox with no credentials and report what it verified from inside."""
    isolation = cfg.isolation
    problem = launcher_problem(isolation.launcher)
    if problem:
        return {"ready": False, "reason": problem}
    try:
        done = subprocess.run(  # noqa: S603 — a fixed vector, the request goes on stdin
            _launcher_argv(isolation, "check"), input=json.dumps(_request(cfg, region)),
            capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, env=_sudo_env(),
            cwd="/", check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ready": False, "reason": f"the self-check did not run ({type(exc).__name__})"}
    if done.returncode != 0:
        return {"ready": False, "reason": _message(done.stderr)}
    try:
        verified = json.loads(done.stdout)["ok"] is True
    except (ValueError, KeyError, TypeError):
        verified = False
    return {"ready": verified, "reason": None if verified else "the self-check did not answer"}


def state(cfg: binding.StewardConfig | None, region: str) -> dict[str, Any]:
    """``{configured, ready, reason, credentials}``; the self-check is cached (5 minutes,
    30 s after a failure). No AWS API call."""
    if cfg is None or cfg.isolation is None:
        return {"configured": False}
    key = (cfg.isolation.launcher, cfg.plugin_dir, region)
    with _CHECK_LOCK:
        now = time.monotonic()
        cached = _CHECKS.get(key)
        if cached is None or now - cached[0] > (CHECK_TTL_S if cached[1]["ready"]
                                                else CHECK_RETRY_S):
            cached = (now, self_check(cfg, region))
            _CHECKS[key] = cached
    return {"configured": True, "credentials": _CREDENTIALS["state"], **cached[1]}


def require_ready(cfg: binding.StewardConfig, region: str) -> None:
    """Refuse a turn or a confirmation before anything starts when isolation is
    configured but does not verify (each run checks again from inside)."""
    info = state(cfg, region)
    if info["configured"] and not info["ready"]:
        raise AppError(
            "greenlight_steward.isolation_unavailable",
            "The Greenlight plugin is configured to run isolated, and the isolation cannot "
            f"be verified, so it does not run: {info['reason']}",
            {"isolation": info}, status_code=409)
