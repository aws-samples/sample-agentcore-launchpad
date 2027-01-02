"""What a conversation can make an agent run: commands, files of its own environment, code
the platform has not read.

An agent's environment holds its environment variables and the temporary credentials of its
execution role. Whoever can have a command run there can read both, so this is asked before
an agent answers outside callers (``services/external_entry.py``) and when the console
reminds a creator of it.

``reach(...)`` answers for one deployed version, from the spec that version was published
from. What cannot be told from the spec counts as "can". Each answer has a fingerprint of
the code or program it is about: a changed fingerprint is another program.
"""

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

from app.harness_tool_access import harness_reach
from app.services.runtime_discovery import DISCOVERED_METHOD

# the codes, in the order the console lists them
SHELL = "shell"  # a Harness's own command tool
FILES = "files"  # a Harness's own file tools
HARNESS_TOOLS_UNKNOWN = "harness_tools_unknown"  # deployed before the tools were chosen
OLD_TEMPLATE = "old_template"  # Claude Agent SDK, built before its tools were limited
LOCAL_PROGRAM = "local_program"  # Claude Agent SDK, an MCP server started by a command
ENVIRONMENT = "environment"  # a variable that decides which programs are loaded
CUSTOM_TOOL = "custom_tool"  # a member's Python tool inside the agent's own runtime
OWN_CODE = "own_code"  # uploaded code or image, or an exported Harness's code
CANVAS_CODE = "canvas_code"  # the retired Strands Studio canvas
IMPORTED = "imported"  # a Runtime or Harness the platform did not deploy
CODES = (SHELL, FILES, HARNESS_TOOLS_UNKNOWN, OLD_TEMPLATE, LOCAL_PROGRAM, ENVIRONMENT,
         CUSTOM_TOOL, OWN_CODE, CANVAS_CODE, IMPORTED)
# the ones a new version of the same template takes away
REPUBLISH_FIXES = frozenset({OLD_TEMPLATE})


def fingerprint(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def local_programs(spec: Mapping[str, Any]) -> dict[str, Any]:
    """The MCP servers a Claude Agent SDK agent starts as programs: name → command line."""
    try:
        servers = json.loads((spec.get("env") or {}).get("LAUNCHPAD_MCP_SERVERS") or "{}")
    except (TypeError, ValueError):
        return {}
    if not isinstance(servers, dict):
        return {}
    shadowed = {
        str(t.get("name")) for t in spec.get("tools") or []
        if isinstance(t, Mapping) and t.get("type") == "mcp" and (t.get("config") or {}).get("url")
    }
    return {
        str(name): [server.get("command"), server.get("args")]
        for name, server in servers.items()
        if name not in shadowed and isinstance(server, Mapping)
        and (server.get("command") or not server.get("url"))
    }


# Variables that name a file, a directory or a plugin that the agent's own programs load and
# run: the interpreters', the Claude Code command line's, OpenSSL's and the AWS SDK's. Claude
# Code has many and gets new ones, so of its names only the harmless are listed.
_LOADS = re.compile(
    r"^(CLAUDE|BUN_|PYTHON)|^(NODE_OPTIONS|NODE_PATH|LD_PRELOAD|LD_LIBRARY_PATH|LD_AUDIT|PATH|HOME"
    r"|OPENSSL_CONF|AWS_CONFIG_FILE|AWS_SHARED_CREDENTIALS_FILE)$")
_LOADS_NOTHING = re.compile(
    r"^(CLAUDE_CODE_(DISABLE_\w+|MAX_\w+|USE_BEDROCK|SUBAGENT_MODEL|EFFORT_LEVEL)"
    r"|PYTHON(UNBUFFERED|DONTWRITEBYTECODE|IOENCODING|UTF8|HASHSEED))$")


def loading_variables(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        str(name): value for name, value in (spec.get("env") or {}).items()
        if value and _LOADS.search(str(name)) and not _LOADS_NOTHING.search(str(name))
    }


def reach(
    method: str, spec: Mapping[str, Any], *, tool_contract: str | None = None,
    artifact: str | None = None, version: str | None = None, deployment_id: str | None = None,
) -> dict[str, set[str]]:
    """{code: fingerprints} for one version. ``tool_contract``: what its packaged Claude
    Agent SDK entrypoint promises (``Agent.tool_contracts``). ``artifact``: the digest of the
    image that was deployed; an image without one may be another with every
    ``deployment_id``, since its tag can be moved."""
    found: dict[str, set[str]] = {}
    if variables := loading_variables(spec):
        found[ENVIRONMENT] = {fingerprint([k, v]) for k, v in variables.items()}
    if method == DISCOVERED_METHOD:
        return {IMPORTED: {fingerprint(version)}}
    if method == "harness":
        native = harness_reach(spec)
        if native is None:
            return {**found, HARNESS_TOOLS_UNKNOWN: {"1"}}
        return {**found, **{code: {"1"} for code in (SHELL, FILES) if code in native}}
    if method == "byoc":
        byoc = dict(spec.get("byoc") or {})
        source = {k: byoc.get(k) for k in ("artifact_kind", "upload_id", "image_uri", "entrypoint")}
        if byoc.get("artifact_kind") != "code_zip" and not artifact:
            artifact = f"unknown:{deployment_id or version}"
        return {OWN_CODE: {fingerprint([source, artifact])}}
    if method == "studio":
        return {CANVAS_CODE: {fingerprint(spec.get("code"))}}
    if spec.get("code") or spec.get("code_bundle"):
        found[OWN_CODE] = {fingerprint([spec.get("code"), spec.get("code_bundle")])}
    if method == "container":
        if not tool_contract:
            found[OLD_TEMPLATE] = {"1"}
        if programs := local_programs(spec):
            found[LOCAL_PROGRAM] = {fingerprint([k, v]) for k, v in programs.items()}
    elif method == "zip_runtime":
        tools = [
            t for t in spec.get("custom_tools") or []
            if (t.get("execution") or "runtime") == "runtime"
        ]
        if tools:
            found[CUSTOM_TOOL] = {
                fingerprint([t.get("name"), t.get("code"), t.get("requirements")]) for t in tools
            }
    else:
        found[OWN_CODE] = {fingerprint(spec)}  # a method this module does not know
    return found


# ── a secret next to a command line ────────────────────────────────────────────

_SECRET_NAME = re.compile(
    r"(secret|passw(or)?d|passphrase|token|credential|api[-_]?key|access[-_]?key|private[-_]?key"
    r"|authorization|cookie|signature|\bkey\b|[-_]key$|^key[-_]|[-_]pwd$|^pwd$)", re.IGNORECASE)
_SECRET_VALUE = re.compile(
    r"(^(bearer|basic|token)\s+\S{6,}|^(sk|pk|rk|xox[a-z]|gh[pousr]|glpat|AKIA|ASIA)[-_A-Za-z0-9]{12,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY|://[^/\s:@]+:[^/\s@]+@)", re.IGNORECASE)
# set by the platform, or names that hold an identifier and not a secret
_NOT_SECRET = re.compile(r"^(LAUNCHPAD_|OTEL_|MODEL_ID$|MEMORY_)|(_ARN|_ID|_URL|_NAME|_REGION)$")


def _looks_secret(name: str, value: Any) -> bool:
    if not isinstance(value, str) or not value.strip() or value.startswith("${arn:"):
        return False
    if _SECRET_VALUE.search(value.strip()):
        return True
    return bool(_SECRET_NAME.search(name)) and not _NOT_SECRET.search(name)


def secret_names(spec: Mapping[str, Any]) -> list[str]:
    """Where the spec seems to hold a secret: names only, never a value. ``NAME`` for an
    environment variable, ``server: Header`` for an MCP server's header or variable."""
    env = spec.get("env") or {}
    names = [
        str(name) for name, value in env.items()
        if name != "LAUNCHPAD_MCP_SERVERS" and _looks_secret(str(name), value)
    ]
    try:
        servers = json.loads(env.get("LAUNCHPAD_MCP_SERVERS") or "{}")
    except (TypeError, ValueError):
        servers = {}
    for server, config in (servers.items() if isinstance(servers, dict) else ()):
        if not isinstance(config, Mapping):
            continue
        for part in ("headers", "env"):
            values = config.get(part)
            names += [
                f"{server}: {name}" for name, value in
                (values.items() if isinstance(values, Mapping) else ())
                if _looks_secret(str(name), value)
            ]
        if _looks_secret("url", config.get("url")):
            names.append(f"{server}: url")
    return list(dict.fromkeys(names))
