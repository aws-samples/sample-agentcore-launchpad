"""The steward's tool surface and the checks every plugin command passes. Pure.

The model sees three inline functions (``TOOLS``). It writes plugin commands exactly as
the plugin's own instructions do (``sh scripts/run <domain>.<module> <action> …``); this
module turns one into an argument vector or refuses it. Nothing here starts a process
or calls AWS, so every rule is unit-tested without the plugin.

Rules, in order:

1. Only ``sh scripts/run <module> <action>``. No ``scripts/tool`` (no bare AWS CLI or
   dogwood), no shell: the vector is executed directly, never through a shell.
2. ``<module>`` is on ``READ_MODULES`` and the action is not in ``DENIED``. Modules that
   create AWS resources Launchpad does not govern (the sample agent, Strands Box,
   access analysis's Network Access Analyzer scopes, the results-bucket create) are
   refused outright.
3. ``GATED`` actions — approving a policy set, and every apply/accept that changes what
   the gateway enforces — never run from ``greenlight_run``. They go through
   ``greenlight_request_change``, which only records a pending change; it runs when the
   learner confirms it (``changes.confirm``).
4. ``--project-dir`` always becomes the lab's project folder, ``--profile`` the
   steward's one profile, ``--region`` the lab Region; other profile flags are refused.
5. Every ARN, Region name or gateway/engine/runtime/bucket value in the arguments or the
   JSON on stdin must name the lab's own resources (``Scope``).
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass, field
from typing import Any, Literal

MAX_COMMAND_CHARS = 4096
MAX_STDIN_BYTES = 256 * 1024
PROJECT_PLACEHOLDERS = frozenset({"<project>", ".", "./", "<project dir>"})

# Modules whose actions only read AWS, call the Greenlight service, or write the local
# project folder. Anything not listed is refused.
READ_MODULES = frozenset({
    "agentcore.deploy",  # plan/choose/rollback/promote/engine/remove/status/observe/export
    "agentcore.gateways",
    "agentcore.policies",
    "agentcore.schema",
    "agentcore.traces",
    "alignment.card",
    "alignment.digest",
    "alignment.sources",
    "authoring.gate",
    "authoring.requirements",
    "authoring.source",
    "aws.permissions",
    "aws.profiles",
    "aws.regions",
    "cloudwatch.events",
    "context.discover",
    "context.graphs",
    "context.read",
    "environment.prerequisites",
    "project.approval",
    "project.asks",
    "project.checks",
    "project.config",
    "project.deployments",
    "project.overview",
    "project.policies",
    "project.proposal",
    "project.runs",
    "project.sources",
    "project.state",
    "services.check",
    "services.health",
    "services.traffic_evidence",
    "simulation.simulate",
    "verification.properties",
})
# (module, action) pairs refused even inside a listed module.
DENIED = frozenset({
    # creates an S3 bucket; the steward's results bucket is fixed (binding.results_bucket)
    ("environment.prerequisites", "create-results-bucket"),
    # `export` writes the policy set as files for a CDK/CLI project; check-export reads one
    ("agentcore.deploy", "check-export"),
    # sets an AgentCore CLI project's engine mode; the lab has no such project
    ("agentcore.deploy", "keep-engine-mode"),
})
ChangeKind = Literal["approve", "enforce", "switch_to_enforce", "rollback", "remove", "accept"]
# The actions that approve, or change what is enforced: (module, action) -> the kinds a
# request for it may declare.
GATED: dict[tuple[str, str], frozenset[str]] = {
    ("project.approval", "approve"): frozenset({"approve"}),
    ("agentcore.deploy", "apply"): frozenset(
        {"enforce", "switch_to_enforce", "rollback", "remove"}
    ),
    ("agentcore.deploy", "accept"): frozenset({"accept"}),
}
FORBIDDEN_FLAGS = frozenset({"--enforce-profile", "--network-profile"})

_MODULE = re.compile(r"^[a-z_]+\.[a-z_]+$")
_ACTION = re.compile(r"^[a-z][a-z-]{0,40}$")
_REGION = re.compile(r"^(?:us|eu|ap|ca|sa|me|af|il|mx)(?:-gov)?-[a-z]+-[0-9]$")
_ARN = re.compile(r"arn:[a-z-]+:[a-z0-9-]+:[a-z0-9-]*:[0-9]*:[^\s\"',]+")
_SCOPED_FLAG = re.compile(r"^--(?:gateway|engine|policy-engine|target|runtime|bucket)[a-z-]*$")


class CommandError(ValueError):
    """A command the steward refuses; ``reason`` is what the model branches on."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason

    def as_result(self) -> dict[str, str]:
        return {"error": str(self), "reason": self.reason}


@dataclass(frozen=True)
class Scope:
    """The lab resources a command may name (built from ``binding.Steward``)."""

    account: str
    region: str
    prefix: str
    gateway_id: str
    engine_id: str
    results_bucket: str
    runtime_prefix: str
    knowledge_base_id: str = ""

    @classmethod
    def of(cls, steward: Any) -> Scope:
        lab = steward.lab
        return cls(
            account=lab.account_id,
            region=lab.region,
            prefix=lab.prefix,
            gateway_id=lab.gateway_id,
            engine_id=lab.engine_id,
            results_bucket=steward.results_bucket,
            runtime_prefix=steward.runtime_prefix,
            knowledge_base_id=lab.knowledge_base_id,
        )

    def value_ok(self, value: str) -> bool:
        """A bare gateway / engine / runtime / bucket value (not an ARN)."""
        return (
            value in (self.gateway_id, self.engine_id, self.results_bucket)
            or value.startswith(self.runtime_prefix)
            or value.startswith(self.prefix + "-")
        )

    def arn_ok(self, arn: str) -> bool:
        parts = arn.split(":", 5)
        if len(parts) != 6 or parts[1] != "aws":
            return False
        _, _, service, region, account, resource = parts
        if account not in ("", self.account) or region not in ("", self.region):
            return False
        if service == "bedrock-agentcore":
            gateway = f"gateway/{self.gateway_id}"
            engine = f"policy-engine/{self.engine_id}"
            return (
                resource in (gateway, engine)
                or resource.startswith(gateway + "/")
                or resource.startswith(engine + "/")
                or resource.startswith("runtime/" + self.runtime_prefix)
            )
        if service == "iam":
            return resource.startswith(
                (f"role/{self.prefix}-", f"role/launchpad-agent-{self.prefix}-")
            )
        if service == "s3":
            bucket = resource.split("/", 1)[0]
            return bucket == self.results_bucket or bucket.startswith(self.prefix + "-")
        if service == "logs":
            return self.gateway_id in resource or self.prefix in resource or (
                self.runtime_prefix in resource
            )
        if service == "cloudwatch":
            return resource.startswith(f"dashboard/PolicyBuilder-{self.gateway_id}")
        if service == "lambda":
            return resource.startswith(f"function:{self.prefix}-")
        if service == "bedrock":
            return bool(self.knowledge_base_id) and resource == (
                f"knowledge-base/{self.knowledge_base_id}"
            )
        if service == "context":
            return account == self.account and region == self.region
        return False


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


def _check_text(scope: Scope, text: str, where: str) -> None:
    for arn in _ARN.findall(text):
        if not scope.arn_ok(arn.rstrip(".;)]}")):
            raise CommandError("out_of_scope", f"{where} names {arn}, which is not this lab's")


def _check_json(scope: Scope, value: Any, profile: str, path: str = "input") -> Any:
    """Walk the stdin JSON: pin profile/region/bucket members, check every string."""
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            low = str(key).lower()
            here = f"{path}.{key}"
            if isinstance(item, str) and low in ("profile", "readprofile"):
                out[key] = profile
                continue
            if isinstance(item, str) and low in ("enforceprofile", "networkprofile"):
                if item not in ("", profile):
                    raise CommandError("out_of_scope", f"{here} must be {profile} or empty")
                out[key] = item
                continue
            if isinstance(item, str) and low == "region" and item != scope.region:
                raise CommandError("out_of_scope", f"{here} must be {scope.region}")
            if isinstance(item, str) and low == "resultsbucket" and item and (
                item != scope.results_bucket
            ):
                raise CommandError("out_of_scope", f"{here} must be {scope.results_bucket}")
            if isinstance(item, str) and low == "bucket" and item and not (
                item == scope.results_bucket or item.startswith(scope.prefix + "-")
            ):
                raise CommandError("out_of_scope", f"{here} {item} is not this lab's bucket")
            out[key] = _check_json(scope, item, profile, here)
        return out
    if isinstance(value, list):
        return [_check_json(scope, item, profile, f"{path}[]") for item in value]
    if isinstance(value, str):
        _check_text(scope, value, path)
        if _REGION.fullmatch(value) and value != scope.region:
            raise CommandError("out_of_scope", f"{path} names Region {value}")
    return value


def parse(
    command: str,
    stdin: str | None,
    *,
    scope: Scope,
    project_dir: str,
    profile: str,
) -> Command:
    """One model-written command → a checked argument vector, or ``CommandError``."""
    if not isinstance(command, str) or not command.strip():
        raise CommandError("bad_command", "command is empty")
    if len(command) > MAX_COMMAND_CHARS:
        raise CommandError("bad_command", f"command is longer than {MAX_COMMAND_CHARS} chars")
    if stdin is not None and len(stdin.encode("utf-8")) > MAX_STDIN_BYTES:
        raise CommandError("bad_command", f"stdin is larger than {MAX_STDIN_BYTES} bytes")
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
    if module not in READ_MODULES or (module, action) in DENIED:
        raise CommandError(
            "not_available", f"{module} {action} is not available in the Launchpad lab"
        )
    argv: list[str] = ["sh", "scripts/run", module, action]
    i = 0
    while i < len(rest):
        token = rest[i]
        flag, eq, inline = token.partition("=")
        takes_value = flag.startswith("--") and not eq and i + 1 < len(rest) and (
            not rest[i + 1].startswith("--")
        )
        value = inline if eq else (rest[i + 1] if takes_value else None)
        step = 1 if eq or not takes_value else 2
        if flag in FORBIDDEN_FLAGS:
            raise CommandError("out_of_scope", f"{flag} is fixed by Launchpad")
        if flag == "--project-dir":
            if value not in PROJECT_PLACEHOLDERS and value != project_dir:
                raise CommandError(
                    "out_of_scope", "--project-dir is fixed by Launchpad: use <project>"
                )
            argv += ["--project-dir", project_dir]
        elif flag == "--profile":
            argv += ["--profile", profile]
        elif flag == "--region":
            if value != scope.region:
                raise CommandError("out_of_scope", f"--region must be {scope.region}")
            argv += ["--region", scope.region]
        else:
            if flag.startswith("--") and value is not None and _SCOPED_FLAG.fullmatch(flag):
                if not value.startswith("arn:") and not scope.value_ok(value):
                    raise CommandError("out_of_scope", f"{flag} {value} is not this lab's")
            for piece in (token,) if step == 1 else (token, rest[i + 1]):
                _check_text(scope, piece, flag if flag.startswith("--") else "argument")
                if _REGION.fullmatch(piece) and piece != scope.region:
                    raise CommandError("out_of_scope", f"Region {piece} is not the lab's")
            argv += [token] if step == 1 else [token, rest[i + 1]]
        i += step
    if stdin is not None and stdin.strip():
        try:
            data = json.loads(stdin)
        except ValueError:
            _check_text(scope, stdin, "stdin")
        else:
            stdin = json.dumps(_check_json(scope, data, profile), ensure_ascii=False)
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
        "as the plugin's instructions write it. Use <project> for --project-dir.",
    },
    "stdin": {
        "type": "string",
        "description": "What the command reads on stdin when it takes `--input -`.",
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
                        "enum": [
                            "approve", "enforce", "switch_to_enforce", "rollback",
                            "remove", "accept",
                        ],
                    },
                    "summary": {
                        "type": "string",
                        "description": "What it changes, in the learner's language, "
                        "in at most a few sentences.",
                    },
                },
                "required": ["command", "kind", "summary"],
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
