"""What the plugin keeps in a conversation's project folder, as Launchpad checks it.

The plugin's later actions (plan, apply) take the gateway, Region, account and
results location from the project's saved settings (``.greenlight/config.json``), not
from their command line. So before every action and again before a confirmed change
runs, ``check`` reads those settings back and refuses to run when they name anything
outside the conversation's scope. ``digest`` fingerprints the plans and policy sets a
pending change depends on, so a confirmation is refused when they changed after the
change was requested. ``plan_kind`` reads what a deployment plan does, so the card
shows the plan's own kind rather than the model's description of it.

Pure file reads; no AWS call, no plugin process.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .commands import CommandError
from .scopes import GreenlightScope

STATE_DIR = ".greenlight"
# the files and folders a plan or an approved policy set lives in
_DIGESTED = (
    "config.json", "policy-set.json", "policy-set.dw", "enforcement.json",
    "policy-targets.json", "sets", "deployments", "verified",
)
MAX_DIGEST_BYTES = 64 * 1024 * 1024


def _state_dirs(project: Path) -> list[Path]:
    root = project / STATE_DIR
    dirs = [root]
    targets = root / "policy-targets"
    if targets.is_dir():
        dirs += sorted(p for p in targets.iterdir() if p.is_dir() and not p.is_symlink())
    return dirs


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _refuse(message: str) -> CommandError:
    return CommandError("project_out_of_scope", message + " — open a new conversation")


def _choose_again(message: str) -> CommandError:
    return CommandError("project_out_of_scope", message + ": run project.sources choose "
                        "again without it (only this gateway's own traces)")


def check(project: Path, scope: GreenlightScope, *, chosen: bool = True) -> None:
    """Refuse when the project's saved settings name another target than the scope, or
    any evidence source (another log group or bucket: Launchpad offers none). With
    ``chosen`` the onboarding's unsaved pick (``sources/chosen.json``) is checked too;
    ``project.sources survey`` and ``choose`` run without it, so a bad pick can be made
    again."""
    for folder in _state_dirs(project):
        picked = folder / "sources" / "chosen.json"
        if chosen and picked.exists():
            pick = _read_json(picked)
            if not isinstance(pick, dict):
                raise _refuse("the project's chosen sources do not read")
            if pick.get("sources"):
                raise _choose_again("the onboarding picked an evidence source outside "
                                    "this conversation's gateway")
            group = pick.get("targetLogGroup")
            if group not in (None, "") and not scope.log_group_ok(str(group)):
                raise _choose_again("the onboarding picked a log group that is not "
                                    "this gateway's")
        path = folder / "config.json"
        if not path.exists():
            continue
        settings = _read_json(path)
        if not isinstance(settings, dict):
            raise _refuse("the project's saved settings do not read")
        expected = {
            "region": scope.region,
            "account": scope.account,
            "resultsBucket": scope.results_bucket,
        }
        for key, want in expected.items():
            if key in settings and settings[key] != want:
                raise _refuse(f"the project's saved {key} is not this conversation's")
        if settings.get("sources"):
            raise _refuse("the project's saved settings read evidence sources outside "
                          "this conversation's gateway")
        if settings.get("targetType") not in (None, "agentcore"):
            raise _refuse("the project's saved target is not an AgentCore gateway")
        target = settings.get("target")
        if target is None:
            continue
        if not isinstance(target, dict):
            raise _refuse("the project's saved target does not read")
        if target.get("gatewayId") != scope.gateway_id or target.get("arn") != scope.gateway_arn:
            raise _refuse("the project's saved gateway is not this conversation's")
        engine = target.get("policyEngineArn")
        if engine not in (None, "", scope.engine_arn):
            raise _refuse("the project's saved policy engine is not this conversation's")
        log_group = target.get("logGroup")
        if log_group not in (None, "") and not scope.log_group_ok(str(log_group)):
            if not scope.deliveries_read:
                # the read failed this time; the group may well be the gateway's
                raise CommandError(
                    "deliveries_unread",
                    "the gateway's log deliveries could not be read just now, so its saved "
                    "log group cannot be checked: try again in a moment")
            raise _refuse("the project's saved log group is not this conversation's")


def digest(project: Path) -> str:
    """sha256 over the plans and policy sets (relative path and bytes of every file)."""
    h = hashlib.sha256()
    total = 0
    for folder in _state_dirs(project):
        for name in _DIGESTED:
            base = folder / name
            if base.is_symlink():
                continue
            files = [base] if base.is_file() else (
                sorted(p for p in base.rglob("*") if p.is_file() and not p.is_symlink())
                if base.is_dir() else []
            )
            for path in files:
                data = path.read_bytes()
                total += len(data)
                if total > MAX_DIGEST_BYTES:
                    raise CommandError("state_too_large", "the project's state is too large")
                h.update(str(path.relative_to(project)).encode() + b"\0")
                h.update(hashlib.sha256(data).digest())
    return "sha256:" + h.hexdigest()


def resolve_deployment(project: Path, deployment: str) -> str:
    """The full id of a deployment, as the plugin resolves it: the exact id, else the
    first one (in id order) that starts with ``<deployment>-``. Unknown ids come back
    as given."""
    for folder in _state_dirs(project):
        root = folder / "deployments"
        if not root.is_dir():
            continue
        names = sorted(p.name for p in root.iterdir()
                       if p.is_dir() and not p.is_symlink() and (p / "plan.json").is_file())
        if deployment in names:
            return deployment
        for name in names:
            if name.startswith(f"{deployment}-"):
                return name
    return deployment


def _plan(project: Path, deployment: str) -> dict[str, Any] | None:
    for folder in _state_dirs(project):
        path = folder / "deployments" / deployment / "plan.json"
        if path.is_file() and not path.is_symlink():
            plan = _read_json(path)
            return plan if isinstance(plan, dict) else None
    return None


def _engine_to(plan: dict[str, Any]) -> str | None:
    modes = [
        str(c.get("to") or "") for c in plan.get("changes") or []
        if isinstance(c, dict) and c.get("op") == "engineMode"
    ]
    return modes[-1].upper().replace("-", "_") if modes else None


def plan_kind(project: Path, deployment: str) -> str:
    """The change kind one deployment plan is: from the plan the plugin wrote."""
    plan = _plan(project, deployment)
    if plan is None:
        raise CommandError("plan_unknown", f"there is no plan {deployment} in the project: "
                           "plan it first")
    kind = plan.get("kind")
    if kind == "rollback":
        return "rollback"
    if kind in ("remove", "reset"):
        return "remove"
    engine = _engine_to(plan)
    if kind == "engine" or (engine and all(
        isinstance(c, dict) and c.get("op") == "engineMode" for c in plan.get("changes") or []
    )):
        to = engine or str(plan.get("engineAfter") or "").upper().replace("-", "_")
        if to == "ENFORCE":
            return "switch_to_enforce"
        if to == "LOG_ONLY":
            return "switch_to_log_only"
        raise CommandError("plan_unknown", f"plan {deployment} switches the engine to {to!r}")
    if kind == "deploy":
        if plan.get("stopEnforcing"):
            return "back_to_log_only"
        mode = plan.get("mode")
        if mode in ("log-only", "log-only-engine"):
            return "deploy_log_only"
        if mode == "per-policy":
            return "deploy_per_policy"
        return "enforce"
    raise CommandError("plan_unknown", f"plan {deployment} is a {kind!r} plan")


def engine_change(plan: dict[str, Any]) -> dict[str, str | None]:
    """The policy engine's mode a plan moves it to, as the plugin recorded it: the
    last ``engineMode`` change (its ``from`` and ``to``), and ``engineAfter``."""
    found: dict[str, Any] = {}
    for change in plan.get("changes") or []:
        if isinstance(change, dict) and change.get("op") == "engineMode":
            found = change
    after = plan.get("engineAfter")
    return {
        "from": str(found["from"]) if found.get("from") else None,
        "to": str(found["to"]) if found.get("to") else None,
        "after": str(after) if after else None,
    }


def plan_summary(project: Path, deployment: str) -> dict[str, Any]:
    """What the card shows of a deployment plan: its kind, mode, engine and each
    change's operation and name, as the plugin recorded them (read, never re-derived)."""
    plan = _plan(project, deployment) or {}
    changes = []
    for change in (plan.get("changes") or [])[:200]:
        if not isinstance(change, dict):
            continue
        changes.append({k: change.get(k) for k in ("op", "name", "policy", "to", "from")
                        if change.get(k) is not None})
    return {"deployment": deployment, "kind": plan.get("kind"), "mode": plan.get("mode"),
            "stop_enforcing": bool(plan.get("stopEnforcing")),
            "engine": engine_change(plan), "changes": changes}


_SEQUENCE = re.compile(r"^([0-9]+)-")


def _effect(plan: dict[str, Any], kind: str) -> tuple[str, Any, bool]:
    """What applying a plan does to the target, as far as the user's pick goes: its
    kind, its mode and whether it stops enforcing."""
    return kind, plan.get("mode"), bool(plan.get("stopEnforcing"))


def newer_plan_that_differs(project: Path, deployment: str) -> tuple[str, str] | None:
    """A plan made after ``deployment`` (plan ids start with their number) that does
    something else: another kind, mode or stop-enforcing. ``None`` when there is none
    (then the plan is current as far as the user's pick goes).

    Otherwise ``(id, kind)`` of the plan to tell the model to ask for: the newest later
    plan of the *same kind* as ``deployment`` (the kind the user chose), even when its
    effect matches an older one, because that is the plan the user's pick lands on
    (Enforce, Log only, Enforce: for 0001 it is 0003, not the Log only 0002 that only
    caused the refusal). With no later plan of that kind, the newest later plan.

    A deployment is chosen by the user's pick at the time it is planned; planning
    again in another mode (Log only, then Enforce) leaves the earlier plan in the
    project, and only the newer one carries out the later pick. Applying the earlier
    one then does what the user chose before."""
    match = _SEQUENCE.match(deployment)
    if not match:
        return None
    for folder in _state_dirs(project):
        root = folder / "deployments"
        own = root / deployment / "plan.json"
        if not own.is_file() or own.is_symlink():
            continue
        plan = _read_json(own)
        if not isinstance(plan, dict):
            return None
        try:
            my_kind = plan_kind(project, deployment)
        except CommandError:
            return None
        mine = _effect(plan, my_kind)
        sequence = int(match.group(1))
        newer: list[tuple[int, str, str]] = []
        same_kind: list[tuple[int, str, str]] = []
        for path in root.iterdir():
            later = _SEQUENCE.match(path.name)
            if (not later or int(later.group(1)) <= sequence or path.is_symlink()
                    or not (path / "plan.json").is_file()):
                continue
            other = _read_json(path / "plan.json")
            if not isinstance(other, dict):
                continue
            try:
                kind = plan_kind(project, path.name)
            except CommandError:
                continue
            found = (int(later.group(1)), path.name, kind)
            if kind == my_kind:
                same_kind.append(found)
            if _effect(other, kind) != mine:
                newer.append(found)
        if not newer:
            return None
        return max(same_kind or newer)[1:]
    return None
