"""The steward's tool surface and the checks every plugin command passes. Pure.

The model sees three inline functions (``TOOLS``). It writes plugin commands exactly as
the plugin's own instructions do (``sh scripts/run <domain>.<module> <action> …``); this
module turns one into an argument vector or refuses it. Nothing here starts a process
or calls AWS, so every rule is unit-tested without the plugin.

The gate is an exact allowlist written for the plugin version ``binding`` pins
(``PLUGIN_VERSION``), so a new plugin version is a deliberate review, never a silent
widening. Rules, in order:

1. Only ``sh scripts/run <module> <action>``. No ``scripts/tool`` (no bare AWS CLI or
   dogwood), no shell: the vector is executed directly, never through a shell.
2. ``(module, action)`` is a key of ``ACTIONS``. Everything else is refused: the sample
   agent, Strands Box, access analysis, results-bucket creation, exports, IAM policy
   generation, the Analyze / Verify service calls the skill does not use, and any
   action a later plugin version adds.
3. Each action takes exactly the options ``ACTIONS`` lists for it. An unknown option, a
   short option, a positional argument, an option given twice (unless it repeats by
   design) or a bare ``--`` is refused. The plugin's parser accepts unique prefixes of
   its long options (argparse's default), so a prefix such as ``--project`` or
   ``--prof`` would reach a fixed option under another name; it is refused like any
   unknown option.
4. Fixed options: ``--project-dir`` is the conversation's project folder, ``--profile``
   the steward's one profile, ``--region`` / ``--account`` the scope's, ``--input`` only
   ``-`` (stdin, never a file), ``--bucket`` / ``--key-prefix`` the scope's results
   location, ``--gateway*`` / ``--log-group`` / ``--destination-arn`` the scope's own
   gateway and its log groups. ``--project-dir`` and ``--profile`` are added when the
   action takes them and the command left them out.
5. Every other value, and every string in the JSON on stdin, is checked against the
   active scope: an ARN, a Region name, a 12-digit account or an AgentCore-style id in
   it must be the scope's own (``scopes.GreenlightScope``). Control characters are
   refused. stdin must be JSON and is read only by a command with ``--input -``;
   ``project.config save``'s target, Region, account, profile and results location are
   written by Launchpad, whatever the model sent.
6. ``GATED`` actions (approving a policy set, and every apply/accept that changes what
   the gateway enforces) never run from ``greenlight_run``. They go through
   ``greenlight_request_change``, which only records a pending change; it runs when the
   user confirms it (``changes.confirm``).
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from dataclasses import dataclass, field
from typing import Any, Literal

from .scopes import GreenlightScope

MAX_COMMAND_CHARS = 4096
MAX_STDIN_BYTES = 256 * 1024
MAX_JSON_DEPTH = 64
PROJECT_PLACEHOLDERS = frozenset({"<project>", ".", "./", "<project dir>"})

# (module, action) → the options it takes. A trailing ``!`` marks an option that takes
# no value, ``*`` one that may repeat. Written from the plugin's own option definitions
# (``binding.PLUGIN_VERSION``); nothing else runs.
_SPEC: dict[str, str] = {
    # deploy: plan / choose / rollback / promote / engine / remove only plan, from AWS
    # reads; apply and accept are the writes (GATED)
    "agentcore.deploy plan": "--project-dir --mode --log-only* --stop-enforcing!",
    "agentcore.deploy choose": "--project-dir --deployment",
    "agentcore.deploy rollback": "--project-dir",
    "agentcore.deploy promote": "--project-dir",
    "agentcore.deploy engine": "--project-dir",
    "agentcore.deploy remove": "--project-dir",
    "agentcore.deploy status": "--project-dir",
    "agentcore.deploy observe": "--project-dir --start-ms",
    "agentcore.deploy apply": "--project-dir --deployment --answer --resume! --undo!",
    "agentcore.deploy accept": "--project-dir --answer",
    "agentcore.gateways list": "--profile --region --account --project-dir",
    "agentcore.gateways get": "--profile --region --gateway --project-dir",
    "agentcore.gateways tools": "--profile --region --gateway",
    "agentcore.gateways log-group": "--profile --region --gateway-arn",
    "agentcore.gateways log-location":
        "--profile --region --gateway-arn --destination-arn --account",
    "agentcore.policies fetch": "--project-dir",
    "agentcore.schema generate": "--project-dir",
    "agentcore.schema tools": "--project-dir --tool* --part",
    "agentcore.traces session-ids":
        "--profile --region --log-group --since --start-ms --end-ms",
    "agentcore.traces normalize": "--project-dir --fetch --answer",
    "agentcore.traces windows": "--profile --region --log-group --window*",
    "agentcore.traces response-fields": "--project-dir --fetch",
    "alignment.card findings-screen": "--project-dir --input --inline!",
    "alignment.card record": "--project-dir --input",
    "alignment.card show": "--project-dir --run",
    "alignment.digest sizes": "--project-dir --read*",
    "alignment.digest units": "--project-dir --source --slice --part",
    "alignment.digest check": "--project-dir --source --slice --input",
    "alignment.digest show": "--project-dir --part",
    "alignment.sources discover": "--project-dir",
    "alignment.sources screen": "--project-dir --input --inline! --context! --window",
    "authoring.gate check": "--project-dir --input",
    "authoring.requirements record": "--project-dir --input --entries*",
    "authoring.source documents": "--project-dir",
    "authoring.source read": "--project-dir --source --part",
    "authoring.source normalize": "--project-dir --source --name --role --units",
    "aws.profiles list": "",
    "aws.profiles identity": "--profile --project-dir --region",
    "aws.profiles options": "--profile* --project-dir",
    "aws.profiles account": "--project-dir --region",
    "aws.regions list": "",
    "aws.regions check": "--region",
    "cloudwatch.events has-events":
        "--profile --region --log-group --since --start-ms --end-ms",
    # no --source-id: a source names another log group or bucket (see _pin_settings)
    "cloudwatch.events fetch": "--project-dir --max-bytes --profile --region "
                               "--log-group --since --start-ms --end-ms",
    "context.discover cards": "--project-dir --gateway --profile --region",
    "context.discover search": "--project-dir --profile --graphs --input",
    "context.discover mark": "--project-dir --input",
    "context.graphs check": "--project-dir --profile --account --graphs",
    "context.read read": "--project-dir --profile --input",
    "environment.prerequisites check": "",
    # writes one probe object under the scope's own results prefix (both fixed)
    "environment.prerequisites results-bucket": "--profile --region --bucket --key-prefix",
    "project.approval review": "--project-dir",
    "project.approval approve": "--project-dir --answer --confirm* --breadth-answer*",
    "project.approval accept-rounding": "--project-dir --property --answer",
    "project.asks agent": "--project-dir",
    "project.asks source": "",
    "project.asks runtime": "--project-dir --profile --region --account --gateway",
    "project.asks window": "--input --project-dir",
    "project.asks region": "--profile --project-dir",
    "project.asks confirm": "--account --profile --region --target --sources --context "
                            "--note* --also* --data --add-account! --window --project-dir",
    "project.asks text": "--input",
    "project.asks answered": "--project-dir --input",
    "project.asks results-bucket": "--account --profile --region --bucket* --project-dir",
    "project.checks run": "--project-dir --input --engine --refused-policies",
    "project.config show": "--project-dir",
    "project.config save": "--project-dir --input --onboarding!",
    "project.deployments list": "--project-dir",
    "project.overview ask": "--project-dir",
    "project.overview progress": "--done --at --project-dir",
    "project.overview stage": "--at --url --project-dir",
    "project.overview reopen": "--project-dir",
    "project.policies list": "--project-dir --run",
    "project.policies show": "--project-dir --run",
    "project.policies untitled": "--project-dir",
    "project.policies describe":
        "--project-dir --policy --title --keeps-requirement! --name",
    "project.policies remove": "--project-dir --policy* --answer",
    "project.policies apply": "--project-dir --policy --answer",
    "project.policies keep": "--project-dir --policy --answer",
    "project.policies skip": "--project-dir --policy --answer",
    "project.policies answer": "--project-dir --input",
    "project.policies exclude": "--project-dir --policy* --answer --duplicate-of",
    "project.policies change": "--project-dir --policy --to --keep-both! --answer",
    "project.proposal summary": "--project-dir",
    "project.runs start": "--project-dir --operations --target-mode",
    "project.runs show": "--project-dir --run",
    "project.runs list": "--project-dir",
    "project.runs record": "--project-dir --input",
    "project.runs complete": "--project-dir --input",
    "project.runs abandon": "--project-dir --reason",
    "project.sources survey": "--project-dir --since --source --input",
    "project.sources choose": "--project-dir --input",
    "project.sources windows": "--project-dir --window*",
    "project.sources check": "--project-dir",
    "project.state status": "--project-dir",
    "project.state stage": "--project-dir",
    "project.state lock": "--project-dir --session",
    "project.state unlock": "--project-dir --session",
    "services.check ask": "--project-dir --input",
    "services.health ping": "--project-dir",
    "services.traffic_evidence analytics": "--project-dir",
    "services.traffic_evidence mine": "--project-dir --tool*",
    "services.traffic_evidence preconditions": "--project-dir --tool*",
    "services.traffic_evidence check": "--project-dir --input",
    "simulation.simulate run": "--project-dir --engine --refused-policies",
    "simulation.simulate evidence": "--project-dir --policy",
    "simulation.simulate questions": "--project-dir --input",
    "verification.properties record": "--project-dir --input",
    "verification.properties list": "--project-dir",
}


@dataclass(frozen=True)
class Option:
    name: str
    takes_value: bool
    repeats: bool


def _options(spec: str) -> dict[str, Option]:
    out: dict[str, Option] = {}
    for word in spec.split():
        repeats = word.endswith("*")
        flag = word.rstrip("*!")
        out[flag] = Option(flag, takes_value=not word.endswith("!"), repeats=repeats)
    return out


ACTIONS: dict[tuple[str, str], dict[str, Option]] = {
    tuple(key.split(" ", 1)): _options(spec) for key, spec in _SPEC.items()  # type: ignore[misc]
}
# Modules that read AWS Context graphs: only a scope that may read them (the refund lab)
CONTEXT_MODULES = frozenset({"context.discover", "context.graphs", "context.read"})

ChangeKind = Literal[
    "approve", "enforce", "deploy_log_only", "deploy_per_policy", "back_to_log_only",
    "switch_to_enforce", "switch_to_log_only", "rollback", "remove", "accept",
]
CHANGE_KINDS: tuple[str, ...] = (
    "approve", "enforce", "deploy_log_only", "deploy_per_policy", "back_to_log_only",
    "switch_to_enforce", "switch_to_log_only", "rollback", "remove", "accept",
)
# the kinds an `agentcore.deploy apply` can be, read from its plan (state.plan_kind)
APPLY_KINDS = frozenset({
    "enforce", "deploy_log_only", "deploy_per_policy", "back_to_log_only",
    "switch_to_enforce", "switch_to_log_only", "rollback", "remove",
})
# The actions that approve, or change what is enforced: (module, action) → the kinds
# such a change can be. The kind on the card is read from the project (``state``).
GATED: dict[tuple[str, str], frozenset[str]] = {
    ("project.approval", "approve"): frozenset({"approve"}),
    ("agentcore.deploy", "apply"): APPLY_KINDS,
    ("agentcore.deploy", "accept"): frozenset({"accept"}),
}
# the gated actions that change the gateway or its policies (approving a set writes only
# the project folder). Only these, once confirmed, get write permissions when isolated
WRITERS = frozenset({("agentcore.deploy", "apply"), ("agentcore.deploy", "accept")})

_MODULE = re.compile(r"^[a-z_]+\.[a-z_]+$")
_ACTION = re.compile(r"^[a-z][a-z-]{0,40}$")
_REGION_TEXT = (
    r"(?:us|eu|ap|ca|sa|me|af|il|mx|cn|eusc)(?:-(?:gov|iso|isob|isof|isoe))?-[a-z]+-[0-9]"
)
# a Region name inside a longer value (a label, a sentence): a whole word
_REGION_WORD = re.compile(rf"(?<![A-Za-z0-9-]){_REGION_TEXT}(?![A-Za-z0-9-])")
_ACCOUNT = re.compile(r"^[0-9]{12}$")
_ARN = re.compile(r"arn:[a-z-]+:[a-z0-9-]*:[a-z0-9-]*:[0-9]*:[^\s\"',]+", re.IGNORECASE)
# a bare AgentCore gateway / policy-engine id (``<name>-<10 lowercase alphanumerics>``)
_RESOURCE_ID = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*-[a-z0-9]{10}$")
_DEPLOYMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_MODES = frozenset({"log_only", "log-only", "enforce"})
_PLAN_MODES = frozenset({"enforce", "log-only", "log-only-engine", "per-policy"})
_SIMULATION_ENGINES = frozenset({"greenlight"})
# the one choice the plugin takes for ``--refused-policies``: replay the rest of the set
# without the policies SimulatePolicies refused (the user's pick, recorded beforehand)
_REFUSED_POLICIES = frozenset({"leave-out"})
# options whose value is a path inside the project folder, as the plugin reads it
_PROJECT_PATHS = frozenset({"--source", "--fetch", "--read"})
# options whose value names a resource, Region or account; every other option's value
# (a label, a title, a policy name, a reason) is free text: only ARNs and control
# characters are checked in it
_STRUCTURED_FLAGS = frozenset({
    "--region", "--account", "--gateway", "--gateway-arn", "--destination-arn",
    "--log-group", "--bucket", "--key-prefix", "--graphs",
})
_PROFILE_KEYS = frozenset({"profile", "readprofile"})
_STRUCTURED_KEYS = frozenset({"loggroup", "location", "bucket", "resultsbucket"})
_SIDE_PROFILE_KEYS = frozenset({"enforceprofile", "networkprofile"})


class CommandError(ValueError):
    """A command the steward refuses; ``reason`` is what the model branches on."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason

    def as_result(self) -> dict[str, str]:
        return {"error": str(self), "reason": self.reason}


class Scope:
    """Helpers over the active ``scopes.GreenlightScope`` (what a command may name)."""

    @staticmethod
    def of(steward: Any) -> GreenlightScope:
        return steward.scope


@dataclass(frozen=True)
class Command:
    module: str
    action: str
    argv: tuple[str, ...]  # what runs, from the plugin's skill folder
    stdin: str | None = None
    gated_kinds: frozenset[str] = field(default_factory=frozenset)

    @property
    def gated(self) -> bool:
        return bool(self.gated_kinds)

    def display(self) -> str:
        return shlex.join(self.argv)

    def option(self, name: str) -> str | None:
        """The value of one option in the checked vector (``None`` when absent)."""
        argv = self.argv
        for i, token in enumerate(argv):
            if token == name and i + 1 < len(argv):
                return argv[i + 1]
        return None


def _out(what: str) -> CommandError:
    return CommandError("out_of_scope", f"{what}, which is not in this conversation's scope")


def _check_text(scope: GreenlightScope, text: str, where: str) -> None:
    """Any value, free text included: no control characters, valid Unicode, and every
    ARN in it is the scope's own."""
    if _CONTROL.search(text):
        raise CommandError("bad_command", f"{where} holds a control character")
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CommandError("bad_command", f"{where} is not valid text") from exc
    for arn in _ARN.findall(text):
        if not scope.arn_ok(arn.rstrip(".;)]}")):
            raise _out(f"{where} names {arn}")


def _structured_key(key: str) -> bool:
    """A stdin member that names a resource, Region or account (``*region*``,
    ``*account*``, ``*Id`` / ``*_id`` / ``*-id`` / ``id``, ``*Arn``, ``*Owner``,
    ``gateway*``, ``engine*``, the target's and a source's location fields), as opposed
    to free text (rule text, titles, descriptions, requirement units). The ``id`` and
    ``arn`` suffixes need a word boundary (camelCase, ``_`` or ``-``), so ``valid`` or
    ``paid`` stay free text."""
    low = key.lower().replace("_", "").replace("-", "")
    camel = any(key.endswith(suffix) and len(key) > len(suffix)
                and key[-len(suffix) - 1].isalnum() and not key[-len(suffix) - 1].isupper()
                for suffix in ("Id", "ID", "Arn", "ARN", "Owner"))
    snake = key.lower().endswith(("_id", "-id", "_arn", "-arn", "_owner", "-owner"))
    return (
        "region" in low or "account" in low or camel or snake
        or key.lower() in ("id", "arn")
        or low.startswith(("gateway", "engine", "policyengine"))
        or low in _STRUCTURED_KEYS
    )


def _check_value(scope: GreenlightScope, text: str, where: str) -> None:
    """A structured value: ``_check_text``, and a Region name, a 12-digit account or an
    AgentCore-style id in it is the scope's own."""
    _check_text(scope, text, where)
    value = text.strip()
    for region in _REGION_WORD.findall(text):
        if region != scope.region:
            raise _out(f"{where} names Region {region}")
    if _ACCOUNT.fullmatch(value) and value != scope.account:
        raise _out(f"{where} names account {value}")
    if _RESOURCE_ID.fullmatch(value) and not scope.value_ok(value):
        raise _out(f"{where} names {value}")


def _project_path(value: str, project_dir: str, flag: str) -> str:
    """A path the plugin reads relative to the project folder: it must stay inside."""
    if value.startswith("~"):
        raise _out(f"{flag} {value} leaves the project folder")
    if value.startswith("/"):
        norm = posixpath.normpath(value)
        if norm != project_dir and not norm.startswith(project_dir.rstrip("/") + "/"):
            raise _out(f"{flag} {value} leaves the project folder")
        return value
    if ".." in value.replace("\\", "/").split("/"):
        raise _out(f"{flag} {value} leaves the project folder")
    return value


def _value(
    module: str, action: str, flag: str, value: str, *, scope: GreenlightScope,
    project_dir: str, profile: str,
) -> str:
    """The checked (or fixed) value of one option."""
    if value.startswith("--"):
        raise CommandError("bad_command", f"{flag} needs a value")
    if flag == "--project-dir":
        if value not in PROJECT_PLACEHOLDERS and value != project_dir:
            raise CommandError("out_of_scope", "--project-dir is fixed by Launchpad: use "
                               "<project>")
        return project_dir
    if flag == "--profile":
        return profile
    if flag in _STRUCTURED_FLAGS:
        _check_value(scope, value, flag)
    else:
        _check_text(scope, value, flag)
    if flag == "--region" and value != scope.region:
        raise CommandError("out_of_scope", f"--region must be {scope.region}")
    if flag == "--account" and value != scope.account:
        raise CommandError("out_of_scope", f"--account must be {scope.account}")
    if flag == "--input" and value != "-":
        raise CommandError("bad_command", "--input takes only - (the JSON on stdin)")
    named = (module, action) == ("project.asks", "runtime") and value == scope.gateway_name
    if flag == "--gateway" and value not in (scope.gateway_id, scope.gateway_arn) and not named:
        raise _out(f"--gateway {value}")
    if flag == "--gateway-arn" and value != scope.gateway_arn:
        raise _out(f"--gateway-arn {value}")
    if flag == "--destination-arn" and not scope.arn_ok(value):
        raise _out(f"--destination-arn {value}")
    if flag == "--log-group" and not scope.log_group_ok(value):
        if not scope.deliveries_read:
            # as state.check: the gateway's deliveries were not read this time
            raise CommandError(
                "deliveries_unread",
                "the gateway's log deliveries could not be read just now, so --log-group "
                f"{value} cannot be checked: try again in a moment")
        raise _out(f"--log-group {value}")
    if flag == "--bucket" and value != scope.results_bucket:
        raise _out(f"--bucket {value}")
    if flag == "--key-prefix" and value != scope.results_prefix:
        raise CommandError("out_of_scope", f"--key-prefix must be {scope.results_prefix}")
    if flag == "--engine" and value not in _SIMULATION_ENGINES:
        raise CommandError("bad_command", f"--engine {value} is not a simulation engine")
    if flag == "--refused-policies" and value not in _REFUSED_POLICIES:
        raise CommandError("bad_command", f"--refused-policies {value} is not a choice")
    if flag == "--target-mode" and value.lower() not in _MODES:
        raise CommandError("bad_command", f"--target-mode {value} is not a mode")
    if flag == "--mode" and value not in _PLAN_MODES:
        raise CommandError("bad_command", f"--mode {value} is not a deployment mode")
    if flag == "--deployment" and not _DEPLOYMENT.fullmatch(value):
        raise CommandError("bad_command", f"--deployment {value} is not a deployment id")
    if flag in _PROJECT_PATHS:
        return _project_path(value, project_dir, flag)
    return value


def _walk(scope: GreenlightScope, value: Any, profile: str, path: str, depth: int,
          structured: bool = False) -> Any:
    """Every string in the stdin JSON is checked (``_check_value`` under a structured
    key, ``_check_text`` in free text); profile members are pinned."""
    if depth > MAX_JSON_DEPTH:
        raise CommandError("bad_command", "stdin nests too deep")
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower().replace("_", "").replace("-", "")
            here = f"{path}.{key}"
            _check_text(scope, str(key), f"{path} key")
            if low in _PROFILE_KEYS:
                if not isinstance(item, str):
                    raise CommandError("bad_command", f"{here} must be a profile name")
                out[key] = profile
            elif "bucket" in low and isinstance(item, (str, list, dict)):
                # a bucket member names the scope's results bucket, or nothing
                names = item if isinstance(item, list) else [item]  # a dict is refused below
                for name in names:
                    if not isinstance(name, str):
                        raise CommandError("bad_command", f"{here} must be a bucket name")
                    if name and name != scope.results_bucket:
                        raise _out(f"{here} names bucket {name}")
                out[key] = _walk(scope, item, profile, here, depth + 1, True)
            elif low == "location" and isinstance(item, str) and item.startswith("s3://"):
                # an S3 location names a folder of the scope's results bucket only
                bucket = item.removeprefix("s3://").split("/", 1)[0]
                if bucket != scope.results_bucket:
                    raise _out(f"{here} names bucket {bucket}")
                out[key] = _walk(scope, item, profile, here, depth + 1, True)
            elif low == "loggroup" and item not in (None, ""):
                if not isinstance(item, str) or not scope.log_group_ok(item):
                    raise _out(f"{here} names log group {item}")
                out[key] = item
            elif low in _SIDE_PROFILE_KEYS:
                if item not in ("", None, profile):
                    raise CommandError("out_of_scope", f"{here} must be {profile} or empty")
                out[key] = item
            else:
                out[key] = _walk(scope, item, profile, here, depth + 1,
                                 _structured_key(str(key)))
        return out
    if isinstance(value, list):
        return [_walk(scope, item, profile, f"{path}[]", depth + 1, structured)
                for item in value]
    if isinstance(value, str):
        (_check_value if structured else _check_text)(scope, value, path)
    return value


def _pin_settings(scope: GreenlightScope, data: Any, profile: str) -> Any:
    """``project.config save``: the target, Region, account, profile and results
    location are Launchpad's, whatever the model wrote (the plugin's later actions
    read the gateway from here, not from their command line)."""
    if not isinstance(data, dict):
        raise CommandError("bad_command", "project.config save takes a JSON object")
    if data.get("targetType") not in (None, "agentcore"):
        raise CommandError("out_of_scope", "the target type is an AgentCore gateway")
    if "endpointsAcknowledged" in data:
        # acknowledged network endpoints are the owner's answer in the plugin's access
        # analysis, which the steward does not offer; the plugin refuses it here too
        raise CommandError("not_available", "endpointsAcknowledged is not saved here: "
                           "Launchpad's steward does not run access analysis")
    target = data.get("target")
    if target is not None and not isinstance(target, dict):
        raise CommandError("bad_command", "target must be an object")
    # sources are evidence from other accounts or other log groups and buckets; Launchpad
    # offers only the scope's own gateway, so none is saved (state.check refuses them)
    pinned = {k: v for k, v in data.items() if k != "sources"}
    pinned.update({
        "profile": profile,
        "account": scope.account,
        "region": scope.region,
        "resultsBucket": scope.results_bucket,
        "resultsKeyPrefix": scope.results_prefix,
    })
    if target is not None or "targetType" in data:
        log_group = (target or {}).get("logGroup")
        if log_group not in (None, "") and not (
            isinstance(log_group, str) and scope.log_group_ok(log_group)
        ):
            raise _out(f"target.logGroup {log_group}")
        fixed = {
            **(target or {}),
            "gatewayId": scope.gateway_id,
            "arn": scope.gateway_arn,
            "policyEngineArn": scope.engine_arn,
        }
        # the plugin shows the name in plans and pages: always the scope's gateway's
        fixed["name"] = scope.gateway_name
        if scope.gateway_role_arn:
            # the plugin's shape: the target's own gateway and the role's ARN
            fixed["gatewayRole"] = {"gatewayId": scope.gateway_id,
                                    "arn": scope.gateway_role_arn}
        else:
            fixed.pop("gatewayRole", None)
        if log_group in (None, ""):
            fixed.pop("logGroup", None)
        pinned["targetType"] = "agentcore"
        pinned["target"] = fixed
    return pinned


def _no_constants(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


def parse(
    command: str,
    stdin: str | None,
    *,
    scope: GreenlightScope,
    project_dir: str,
    profile: str,
) -> Command:
    """One model-written command → a checked argument vector, or ``CommandError``."""
    if not isinstance(command, str) or not command.strip():
        raise CommandError("bad_command", "command is empty")
    if len(command) > MAX_COMMAND_CHARS:
        raise CommandError("bad_command", f"command is longer than {MAX_COMMAND_CHARS} chars")
    if stdin is not None and len(stdin.encode("utf-8", "surrogatepass")) > MAX_STDIN_BYTES:
        raise CommandError("bad_command", f"stdin is larger than {MAX_STDIN_BYTES} bytes")
    if _CONTROL.search(command):
        raise CommandError("bad_command", "the command holds a control character")
    text = command.strip()
    # the plugin's own form starts with `cd "<skill directory>" && `: the runner is there
    if text.startswith("cd ") and "&&" in text:
        text = text.split("&&", 1)[1].strip()
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise CommandError("bad_command", f"command does not parse: {exc}") from exc
    if any(t in ("|", "||", "&&", ";", "&", ">", ">>", "<", "2>", "2>&1") for t in tokens):
        raise CommandError("bad_command", "one plugin action per call, with no shell operators")
    if tokens[:2] == ["sh", "scripts/tool"] or (tokens and tokens[0] in ("aws", "dogwood")):
        raise CommandError(
            "not_available",
            "the AWS CLI and the dogwood CLI are not available to the steward; use the "
            "plugin's scripts/run actions",
        )
    if tokens[:2] != ["sh", "scripts/run"] or len(tokens) < 4:
        raise CommandError("bad_command", "only `sh scripts/run <module> <action> …` runs here")
    module, action, rest = tokens[2], tokens[3], tokens[4:]
    if not _MODULE.fullmatch(module) or not _ACTION.fullmatch(action):
        raise CommandError("bad_command", f"{module} {action} is not a plugin action")
    options = ACTIONS.get((module, action))
    if options is None or (module in CONTEXT_MODULES and not scope.context_read):
        raise CommandError(
            "not_available", f"{module} {action} is not available to the Launchpad steward"
        )
    argv: list[str] = ["sh", "scripts/run", module, action]
    seen: set[str] = set()
    i = 0
    while i < len(rest):
        token = rest[i]
        if token.startswith("<<"):
            raise CommandError(
                "bad_command",
                "no heredoc here: put the text between the heredoc markers in the "
                "`stdin` field and write `--input -`",
            )
        if not token.startswith("--") or token == "--":
            raise CommandError(
                "bad_command",
                f"{token!r}: only the action's long options are taken here (no short "
                "options or positional arguments)",
            )
        flag, eq, inline = token.partition("=")
        option = options.get(flag)
        if option is None:
            raise CommandError(
                "unknown_option", f"{module} {action} takes no {flag} here (options are "
                "written in full; take them from the skill's instructions)",
            )
        if flag in seen and not option.repeats:
            raise CommandError("bad_command", f"{flag} is given twice")
        seen.add(flag)
        if not option.takes_value:
            if eq:
                raise CommandError("bad_command", f"{flag} takes no value")
            argv.append(flag)
            i += 1
            continue
        if eq:
            value, i = inline, i + 1
        elif i + 1 < len(rest):
            value, i = rest[i + 1], i + 2
        else:
            raise CommandError("bad_command", f"{flag} needs a value")
        argv += [flag, _value(module, action, flag, value, scope=scope,
                              project_dir=project_dir, profile=profile)]
    if "--project-dir" in options and "--project-dir" not in seen:
        argv += ["--project-dir", project_dir]
    if "--profile" in options and "--profile" not in seen:
        argv += ["--profile", profile]
    if (module, action) == ("environment.prerequisites", "results-bucket"):
        if "--bucket" not in seen:
            argv += ["--bucket", scope.results_bucket]
        if "--key-prefix" not in seen:
            argv += ["--key-prefix", scope.results_prefix]
    reads_stdin = "--input" in seen
    if stdin is not None and stdin.strip():
        if not reads_stdin:
            raise CommandError("bad_command", "stdin is read only by a command with --input -")
        try:
            data = json.loads(stdin, parse_constant=_no_constants)
        except RecursionError as exc:
            raise CommandError("bad_command", "stdin nests too deep") from exc
        except ValueError as exc:
            raise CommandError("bad_command", "stdin must be JSON") from exc
        if (module, action) == ("project.sources", "survey") and isinstance(data, dict) \
                and data.get("locations"):
            # Launchpad offers no evidence sources: no S3 location to preview either
            raise CommandError("not_available", "project.sources survey takes no locations "
                               "here: Launchpad reads only this gateway's own traces")
        data = _walk(scope, data, profile, "input", 0)
        if (module, action) == ("project.config", "save"):
            data = _pin_settings(scope, data, profile)
        stdin = json.dumps(data, ensure_ascii=False)
    else:
        stdin = None
    return Command(
        module=module,
        action=action,
        argv=tuple(argv),
        stdin=stdin,
        gated_kinds=GATED.get((module, action), frozenset()),
    )


# ---------------------------------------------------------------------------
# the inline functions the Harness offers the model
# ---------------------------------------------------------------------------

READ_TOOL = "greenlight_read"
RUN_TOOL = "greenlight_run"
REQUEST_TOOL = "greenlight_request_change"
TOOL_NAMES = frozenset({READ_TOOL, RUN_TOOL, REQUEST_TOOL})
# ``allowedTools`` admits an inline function as ``@<name>`` (submission.ALLOWED_PATTERN)
ALLOWED_TOOLS = [f"@{name}" for name in sorted(TOOL_NAMES)]

_COMMAND_PROPS = {
    "command": {
        "type": "string",
        "description": "Exactly one `sh scripts/run <domain>.<module> <action> [options]`, "
        "as the plugin's instructions write it, with every option in full. Use "
        "<project> for --project-dir and `--input -` for JSON input.",
    },
    "stdin": {
        "type": "string",
        "description": "The JSON the command reads when it takes `--input -`.",
    },
}

TOOLS: list[dict[str, Any]] = [
    {
        "type": "inline_function",
        "name": READ_TOOL,
        "config": {"inlineFunction": {
            "description": (
                "Read one of the AWS Greenlight for Agents skill's instruction files: "
                "`SKILL.md` or `references/<name>.md`. Read SKILL.md first, then each "
                "reference it tells you to, whole."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {"type": "integer", "description": "character offset"},
                },
                "required": ["path"],
            },
        }},
    },
    {
        "type": "inline_function",
        "name": RUN_TOOL,
        "config": {"inlineFunction": {
            "description": (
                "Run one AWS Greenlight action from the skill folder and return its "
                "JSON. Approve and every apply/accept are refused here: use "
                f"{REQUEST_TOOL} for those."
            ),
            "inputSchema": {
                "type": "object", "properties": _COMMAND_PROPS, "required": ["command"],
            },
        }},
    },
    {
        "type": "inline_function",
        "name": REQUEST_TOOL,
        "config": {"inlineFunction": {
            "description": (
                "Ask the learner to confirm one change: Approve (`project.approval "
                "approve`), Enforce / Switch to enforce / Rollback / Remove "
                "(`agentcore.deploy apply`) or Accept (`agentcore.deploy accept`). It "
                "runs nothing: Launchpad shows the learner a confirmation, and runs the "
                "command only when they confirm. Then end your turn."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    **_COMMAND_PROPS,
                    "kind": {
                        "type": "string",
                        "description": "The change the USER picked (Enforce, Log only, "
                        "Rollback ...). Required for an apply: Launchpad refuses it when "
                        "the plan is another kind, or when a newer plan of another kind "
                        "exists (plan again, in the mode they picked, and read the whole "
                        "output). The card shows the kind read from the plan itself.",
                        "enum": list(CHANGE_KINDS),
                    },
                    "summary": {
                        "type": "string",
                        "description": "What it changes, in the learner's language, "
                        "in at most a few sentences.",
                    },
                },
                "required": ["command", "summary"],
            },
        }},
    },
]


def read_target(path: str) -> str:
    """The plugin file ``greenlight_read`` may return: SKILL.md or references/*.md."""
    clean = (path or "").strip().lstrip("./")
    if clean.startswith("skills/agent-policies/"):
        clean = clean[len("skills/agent-policies/"):]
    if clean == "SKILL.md" or re.fullmatch(r"references/[a-z0-9][a-z0-9-]{0,63}\.md", clean):
        return clean
    raise CommandError("bad_path", "only SKILL.md and references/<name>.md can be read")
