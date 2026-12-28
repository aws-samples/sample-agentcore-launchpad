"""Harness → runtime conversion: export via the agentcore CLI, graft the
launchpad config-bundle contract, and materialize an AgentSpec code_bundle.

Why the graft is mandatory: the exported main.py bakes DEFAULT_SYSTEM_PROMPT
as a constant and never reads get_config_bundle() — deployed as-is, config-
bundle A/B experiments would no-op exactly as they do against the managed
harness (the trap this feature exists to remove). A conversion whose graft
anchors are missing FAILS instead of shipping a silently non-A/B-able agent.

Shared-Gateway MCP **is** wired: the converted spec carries the source Harness's
gateway ToolRefs (so the exec role keeps its AgentCore Identity grants and the
invoke chain sends the `runtimeUserId` that makes a workload token exist),
`discover_env` resolves the `GATEWAY_*_URL` the export reads, and
`graft_gateway_softfail` wraps the export's module-scope client construction so a
token failure degrades to "no gateway tools" instead of crashing the runtime at
import. The KB gateway is still replaced rather than wired — conversion grafts
direct `kb_search`/`kb_deep_search` tools, and wiring the KB gateway URL as well
would give the runtime two duplicate retrieval surfaces.
"""

import ast
import fnmatch
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.config import DATA_DIR
from app.core.errors import AppError
from app.harness_tool_access import NATIVE_HARNESS_TOOLS, selected_native_tools
from app.schemas.agent import (
    AgentSpec,
    KnowledgeBaseRef,
    MemoryConfig,
    ToolRef,
    agent_default_model_id,
)
from app.schemas.requirements import MAX_RANGE_ENTRIES, is_plain_range, resolve_pins
from app.services import memory_ownership
from app.services.workspace import WorkspaceContext
from app.templates.attachment_support import render_attachment_source
from app.templates.kb_support import (
    KB_DEEP_TOOL_NAME,
    KB_TOOL_NAME,
    kb_deep_tool_description,
    kb_prompt_section,
    kb_tool_description,
    mounted_kb_refs,
    render_direct_kb_source,
)

EXPORT_TIMEOUT_S = 120
SCRATCH_PROJECT = "harnessexport"
_SCRATCH_DIR = DATA_DIR / "harness-export"
MANAGED_AGENTCORE_CLI = (
    DATA_DIR / "agentcore-cli" / "node_modules" / ".bin" / "agentcore"
)

# deterministic codegen anchors of the pinned CLI (0.21.1)
_PROMPT_CONST_RE = re.compile(
    r'^DEFAULT_SYSTEM_PROMPT\s*=\s*(?:"""|\'\'\')', re.MULTILINE
)
_PROMPT_USE = "system_prompt=DEFAULT_SYSTEM_PROMPT"
_RESOLVED_PROMPT_USE = "system_prompt=resolve_system_prompt()"
_AGENT_APPLY_CALL = "_launchpad_apply_tool_descriptions(agent)"
_ENV_KEY_RE = re.compile(r'os\.(?:environ\.get|getenv)\(\s*["\']([A-Z0-9_]+)["\']')
_TOOLS_COLLECTION_RE = re.compile(r"^tools = \[\]\s*$", re.MULTILINE)

GRAFT_START = "# <launchpad-config-bundle:v2>"
GRAFT_END = "# </launchpad-config-bundle:v2>"
KB_GRAFT_START = "# <launchpad-direct-kb:v1>"
KB_GRAFT_END = "# </launchpad-direct-kb:v1>"
NATIVE_GRAFT_START = "# <launchpad-native-tools:v1>"
NATIVE_GRAFT_END = "# </launchpad-native-tools:v1>"
# The installed CLI's own codegen template: grafted native tools are the exact
# implementation the export would have emitted.
NATIVE_TOOL_TEMPLATE = (
    DATA_DIR / "agentcore-cli" / "node_modules" / "@aws" / "agentcore" / "dist" / "assets"
    / "python" / "http" / "strands" / "base" / "main.py"
)
_NATIVE_TEMPLATE_FLAGS = {"shell": "hasShell", "file_operations": "hasFileOperations"}
_NATIVE_TEMPLATE_IMPORTS = {"shell": "import subprocess", "file_operations": "import os"}
GW_SOFTFAIL_START = "# <launchpad-gateway-softfail:v1>"
GW_SOFTFAIL_END = "# </launchpad-gateway-softfail:v1>"
GW_LAZY_TOKEN_MARK = "_launchpad_lazy_gateway_transport"
GW_NO_BUNDLE_CLIENT = "_LaunchpadMCPClient"
_MCP_CLIENT_IMPORT = "from strands.tools.mcp.mcp_client import MCPClient\n"
# A converted twin runs behind the experiment Gateway, which hands it the routed
# configuration bundle as OTel baggage. OTel's threading/asyncio instrumentation
# carries that baggage onto the twin's own Gateway MCP calls, and launchpad-gw then
# tries to resolve the (percent-encoded, truncated) bundle on tools/list and answers
# 400 — every A/B session fails at tool load. The twin already applies its bundle
# itself (config-bundle graft), so its Gateway calls go out without those keys.
_NO_BUNDLE_CLIENT_SOURCE = '''

_LAUNCHPAD_BUNDLE_BAGGAGE = ("aws.agentcore.configbundle_arn", "aws.agentcore.configbundle_version")


def _launchpad_attach_without_bundle_baggage():
    from opentelemetry import baggage, context

    current = context.get_current()
    for key in _LAUNCHPAD_BUNDLE_BAGGAGE:
        current = baggage.remove_baggage(key, context=current)
    return context.attach(current)


class _LaunchpadMCPClient(MCPClient):
    """Gateway MCP client whose calls never carry the caller's config-bundle baggage.

    ``start()`` spawns the session thread and every call is handed to it with the
    caller's OTel context, so both run with those baggage keys removed.

    Both overrides forward ``*args, **kwargs`` untouched: ``_invoke_on_background_thread``
    is a private Strands method whose signature moves between releases (1.68 added
    ``cancel_signal`` / ``cancellation_state``), and a narrower override turns every
    tool call into a ``TypeError`` the model sees as a failed tool.
    """

    def start(self, *args, **kwargs):
        from opentelemetry import context

        token = _launchpad_attach_without_bundle_baggage()
        try:
            return super().start(*args, **kwargs)
        finally:
            context.detach(token)

    def _invoke_on_background_thread(self, coro, *args, **kwargs):
        from opentelemetry import context

        token = _launchpad_attach_without_bundle_baggage()
        try:
            return super()._invoke_on_background_thread(coro, *args, **kwargs)
        finally:
            context.detach(token)
'''
GW_SIGV4_TRANSPORT = "_launchpad_sigv4_streamablehttp"
# An AWS_IAM Gateway (e.g. a Registry-attached remote MCP behind its own Gateway)
# authorizes the caller's SigV4 signature as bedrock-agentcore:InvokeGateway — the
# grant agent_iam already scopes to the spec's gateway ids. There is no token to mint,
# so the rebuilt client signs every MCP request with the runtime role instead.
_SIGV4_TRANSPORT_SOURCE = "\n\n" + (
    Path(__file__).resolve().parents[1] / "templates" / "sigv4_gateway_transport.py.tmpl"
).read_text(encoding="utf-8")
_GW_SIGV4_CLIENT_RE = re.compile(
    r"^(?P<indent>[ \t]*)return MCPClient\(lambda: " + GW_SIGV4_TRANSPORT + r"\(",
    re.MULTILINE,
)
ATTACHMENT_GRAFT_START = "# <launchpad-attachments:v1>"
ATTACHMENT_GRAFT_END = "# </launchpad-attachments:v1>"
_ATTACHMENT_INVOKE = '''    if payload.get("attachments"):
        prompt = _launchpad_attachment_messages(prompt, payload["attachments"])
        yield {"event": "attachments", "contract": "v1"}
'''

# The export's eager token fetch, one occurrence per attached gateway. It bakes the
# Authorization header at MODULE scope, which is the reason a converted runtime
# could never authenticate: the workload access token only exists inside a request
# context, and this runs at import.
_GW_EAGER_TOKEN_RE = re.compile(
    r"^(?P<indent>[ \t]*)token = (?P<fetch>_get_bearer_token_\w+\(\))[ \t]*\n"
    r"(?P=indent)headers = \{\"Authorization\": f\"Bearer \{token\}\"\}"
    r" if token else \{\}[ \t]*\n"
    r"(?P=indent)return MCPClient\("
    r"lambda: streamablehttp_client\(url, headers=headers\)",
    re.MULTILINE,
)


def _call_close_index(source: str, start: int) -> int | None:
    """Index of the ``)`` that closes a call whose ``(`` ends just before ``start``.

    A balanced scan that skips string literals and comments, so the tail of the
    ``MCPClient(...)`` call may hold nested calls and parentheses inside strings
    (``tool_filters={'allowed': [re.compile('(?s:x.*)\\Z')]}``). ``None`` when the call
    never closes.
    """
    depth, i, n = 1, start, len(source)
    while i < n:
        ch = source[i]
        if ch == "#":
            i = source.find("\n", i)
            if i < 0:
                return None
        elif ch in "'\"":
            quote = source[i:i + 3] if source[i:i + 3] in ("'''", '"""') else ch
            i += len(quote)
            while i < n and not source.startswith(quote, i):
                i += 2 if source[i] == "\\" else 1
            i += len(quote) - 1
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None

# The export's module-scope MCP-client construction — the import-time crash site
# the v1 conversion caveat was protecting against. The CLI emits one line per kind
# (`get_all_gateway_mcp_clients()` and/or `get_all_remote_mcp_clients()`).
# `[ \t]*`, not `\s*`: `\s` matches newlines, so a greedy tail would swallow the
# blank line after the call and silently reflow the exported source.
_GW_CLIENTS_CALL_RE = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?P<call>mcp_clients[ \t]*\+=[ \t]*get_all_(?P<kind>gateway|remote)_mcp_clients\(\)[ \t]*)$",
    re.MULTILINE,
)
_GW_CLIENTS_DEF = "def get_all_gateway_mcp_clients("
_LEGACY_GRAFT_RE = re.compile(
    r"\n# ─── Launchpad platform contract: config bundles \(A/B experiments\)"
    r"[\s\S]*?# ─{10,}\n"
)


def _bundle_graft(
    default_system_prompt: str | None,
    tool_description_overrides: dict[str, str] | None,
) -> str:
    prompt_default = (
        repr(default_system_prompt)
        if default_system_prompt is not None
        else "DEFAULT_SYSTEM_PROMPT"
    )
    tool_defaults = repr(tool_description_overrides or {})
    return f'''

{GRAFT_START}
from bedrock_agentcore.runtime.context import BedrockAgentCoreContext as _LPContext

_LAUNCHPAD_DEFAULT_SYSTEM_PROMPT = {prompt_default}
_LAUNCHPAD_DEFAULT_TOOL_DESCRIPTIONS = {tool_defaults}


def _launchpad_config_bundle():
    """Active Launchpad config bundle for this request ({{}} when none routed)."""
    try:
        return _LPContext.get_config_bundle() or {{}}
    except Exception:
        return {{}}


def resolve_system_prompt() -> str:
    """Bundle prompt wins; the promoted production prompt is the fallback."""
    return str(
        _launchpad_config_bundle().get("system_prompt")
        or _LAUNCHPAD_DEFAULT_SYSTEM_PROMPT
    )


def _launchpad_tool_descriptions():
    bundle = _launchpad_config_bundle()
    descriptions = dict(_LAUNCHPAD_DEFAULT_TOOL_DESCRIPTIONS)
    descriptions.update(bundle.get("tool_descriptions") or {{}})
    tools = bundle.get("tools") or {{}}
    if isinstance(tools, dict):
        descriptions.update({{
            name: value.get("description", "")
            for name, value in tools.items()
            if isinstance(value, dict)
        }})
    return descriptions


def _launchpad_apply_tool_descriptions(agent):
    registry = getattr(getattr(agent, "tool_registry", None), "registry", {{}})
    for name, description in _launchpad_tool_descriptions().items():
        tool = registry.get(name) if hasattr(registry, "get") else None
        if tool is not None and description:
            try:
                tool.tool_spec["description"] = str(description)
            except Exception:
                pass
    return agent
{GRAFT_END}
'''


BUNDLE_GRAFT = _bundle_graft(None, {})


class ConversionError(Exception):
    pass


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    # Callers assemble argv from fixed CLI verbs; values never enter a shell.
    return subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
        cmd, cwd=cwd, capture_output=True, text=True, timeout=EXPORT_TIMEOUT_S
    )


def resolve_agentcore_cli() -> str:
    """Return the repository-managed CLI path or the stable API error boundary."""
    if not MANAGED_AGENTCORE_CLI.is_file() or not os.access(
        MANAGED_AGENTCORE_CLI, os.X_OK
    ):
        raise AppError(
            "agent.convert_cli_missing",
            "the managed AgentCore CLI is missing or unusable; run `make bootstrap` "
            f"to install it at {MANAGED_AGENTCORE_CLI}",
            status_code=502,
        )
    return str(MANAGED_AGENTCORE_CLI)


def _run_agentcore(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    try:
        return _run([resolve_agentcore_cli(), *args], cwd=cwd)
    except subprocess.TimeoutExpired as exc:
        raise ConversionError(
            f"agentcore CLI timed out after {EXPORT_TIMEOUT_S} seconds"
        ) from exc
    except OSError as exc:
        raise AppError(
            "agent.convert_cli_missing",
            "the managed AgentCore CLI is missing or unusable; run `make bootstrap`",
            status_code=502,
        ) from exc


def _last_json(stdout: str) -> dict[str, Any]:
    """The CLI prints the result object on one line, sometimes followed by
    update notices — take the last parseable JSON line."""
    for line in reversed([ln for ln in stdout.splitlines() if ln.strip()]):
        try:
            body = json.loads(line)
        except ValueError:
            continue
        if isinstance(body, dict):
            return body
    raise ConversionError(f"agentcore CLI returned no JSON: {stdout[-300:]}")


def ensure_scratch_project() -> Path:
    """One reusable agentcore project dir — the CLI refuses to export
    outside a project cwd."""
    project = _SCRATCH_DIR / SCRATCH_PROJECT
    if (project / "agentcore").exists() or (project / "agentcore.json").exists() \
            or project.exists():
        return project
    _SCRATCH_DIR.mkdir(parents=True, exist_ok=True)
    proc = _run_agentcore(
        ["create", "--project-name", SCRATCH_PROJECT, "--no-agent", "--json"],
        cwd=_SCRATCH_DIR,
    )
    body = _last_json(proc.stdout)
    if not body.get("success"):
        raise ConversionError(f"scratch project creation failed: {body.get('error')}")
    project_path = body.get("projectPath")
    if not isinstance(project_path, str) or not project_path:
        raise ConversionError("scratch project creation returned no projectPath")
    return Path(project_path)


def export_harness(harness_arn: str) -> dict[str, str]:
    """Run the CLI export; return {relpath: content} for the generated project.

    Exports into a **unique, immediately-discarded** target agent name. The CLI
    derives `<harnessName>Agent` by default and refuses to overwrite it, so with
    the default name the shared scratch project accumulates one directory per
    harness and every *second* conversion of the same harness dies with
    `A runtime agent named "…" already exists`. A per-call name also keeps two
    concurrent conversions of different harnesses from tripping over each other's
    export directory.

    The generated tree is read into memory and is not an artifact of record — the
    spec's `code_bundle` is — so it is removed once read.
    """
    project = ensure_scratch_project()
    target = f"lpexport{uuid4().hex[:10]}Agent"
    proc = _run_agentcore(
        [
            "export",
            "harness",
            "--arn",
            harness_arn,
            "--target-agent-name",
            target,
            "--build",
            "CodeZip",
            "--json",
        ],
        cwd=project,
    )
    body = _last_json(proc.stdout)
    if not body.get("success"):
        raise ConversionError(f"harness export failed: {body.get('error')}")
    exported_path = body.get("agentPath")
    if not isinstance(exported_path, str) or not exported_path:
        raise ConversionError("harness export returned no agentPath")
    agent_path = Path(exported_path)
    files: dict[str, str] = {}
    try:
        for path in agent_path.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(agent_path).as_posix()
            if rel.startswith(".") or rel.endswith((".md", ".gitignore")):
                continue  # docs/git housekeeping — not runtime source
            files[rel] = path.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(agent_path, ignore_errors=True)
    if "main.py" not in files:
        raise ConversionError("export produced no main.py")
    return files


def has_config_bundle_graft(main_py: str) -> bool:
    """Whether source contains a Launchpad-owned prompt bundle contract."""
    return (
        GRAFT_START in main_py
        or (
            "Launchpad platform contract: config bundles" in main_py
            and "def resolve_system_prompt()" in main_py
        )
    )


def graft_direct_kb_tools(main_py: str) -> str:
    """Register the materialized direct KB tools on an exported Harness."""
    if KB_GRAFT_START in main_py and KB_GRAFT_END in main_py:
        return main_py
    match = _TOOLS_COLLECTION_RE.search(main_py)
    if match is None:
        raise ConversionError(
            "direct KB graft anchor missing: tools = [] collection not found "
            "(agentcore CLI codegen changed?)"
        )
    graft = f"""{KB_GRAFT_START}
from launchpad_kb_tools import kb_deep_search, kb_search
{KB_GRAFT_END}

{match.group(0)}
tools.extend([kb_search, kb_deep_search])"""
    return main_py[:match.start()] + graft + main_py[match.end():]


def native_tool_block(template: str, name: str) -> str:
    """The ``@tool def <name>`` block of the CLI template, ending with its append.

    The template gates it as ``{{#if <flag>}} ... {{/if}}`` without nested
    Handlebars; anything else means the CLI codegen changed."""
    flag = _NATIVE_TEMPLATE_FLAGS[name]
    for body in re.findall(r"\{\{#if " + flag + r"\}\}\n(.*?)\n\{\{/if\}\}", template, re.S):
        if f"def {name}(" in body:
            if "{{" in body or not body.rstrip().endswith(f"tools.append({name})"):
                break
            return body.rstrip()
    raise ConversionError(
        f"native tool graft: no self-contained {name} block in the agentcore CLI template "
        "(agentcore CLI codegen changed?)"
    )


def graft_native_tools(main_py: str, names: list[str], template: str) -> str:
    """Add the native Harness tools the export dropped.

    The Harness accepts a bare builtin name (``file_operations``) in
    allowedTools, but the CLI export only enables a builtin when an entry
    matches ``builtin/<name>`` — a bare entry is silently dropped, and the
    Runtime twin can no longer read its Skills' ``references/`` files."""
    if NATIVE_GRAFT_START in main_py and NATIVE_GRAFT_END in main_py:
        return main_py
    missing = [n for n in names if not re.search(rf"^def {n}\(", main_py, re.M)]
    if not missing:
        return main_py
    match = _TOOLS_COLLECTION_RE.search(main_py)
    if match is None:
        raise ConversionError(
            "native tool graft anchor missing: tools = [] collection not found "
            "(agentcore CLI codegen changed?)"
        )
    imports = "\n".join(
        _NATIVE_TEMPLATE_IMPORTS[n] for n in missing
        if not re.search(rf"^{_NATIVE_TEMPLATE_IMPORTS[n]}$", main_py, re.M)
    )
    blocks = "\n\n".join(native_tool_block(template, n) for n in missing)
    parts = (NATIVE_GRAFT_START, imports, blocks, NATIVE_GRAFT_END)
    graft = "\n\n".join(part for part in parts if part)
    head = main_py[:match.start()] + match.group(0).rstrip()
    return head + "\n\n" + graft + "\n\n" + main_py[match.end():].lstrip("\n")


def _is_agent_apply(node: ast.AST) -> bool:
    if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
        return False
    call = node.value
    return (
        isinstance(call.func, ast.Name)
        and call.func.id == "_launchpad_apply_tool_descriptions"
        and len(call.args) == 1
        and not call.keywords
        and isinstance(call.args[0], ast.Name)
        and call.args[0].id == "agent"
    )


def _agent_assignment(main_py: str) -> tuple[ast.Assign, bool]:
    try:
        tree = ast.parse(main_py)
    except SyntaxError as exc:
        raise ConversionError(
            f"graft anchor invalid Python: {exc.msg} at line {exc.lineno}"
        ) from exc

    matches: list[ast.Assign] = []
    statement_locations: dict[int, tuple[list[ast.stmt], int]] = {}
    for parent in ast.walk(tree):
        for _, value in ast.iter_fields(parent):
            if not isinstance(value, list):
                continue
            for index, child in enumerate(value):
                if isinstance(child, ast.stmt):
                    statement_locations[id(child)] = (value, index)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        call = node.value
        if not (
            isinstance(target, ast.Name)
            and target.id == "agent"
            and isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "get_or_create_agent"
            and not call.keywords
            and all(isinstance(arg, ast.Name) for arg in call.args)
            and tuple(arg.id for arg in call.args) in (
                (),  # CLI export without Memory or Skills.
                ("_skill_plugins",),  # Skills enabled, Memory disabled.
                ("session_id", "user_id"),
                ("session_id", "user_id", "_skill_plugins"),
            )
        ):
            continue
        matches.append(node)

    if len(matches) != 1:
        raise ConversionError(
            "graft anchor missing: expected exactly one "
            "supported agent = get_or_create_agent(...) assignment "
            "(no arguments, _skill_plugins, session_id/user_id, "
            "or session_id/user_id/_skill_plugins) "
            "(agentcore CLI codegen changed?)"
        )
    assignment = matches[0]
    body, index = statement_locations[id(assignment)]
    apply_calls = [node for node in ast.walk(tree) if _is_agent_apply(node)]
    apply_follows = index + 1 < len(body) and _is_agent_apply(body[index + 1])
    if apply_calls and (not apply_follows or len(apply_calls) != 1):
        raise ConversionError(
            "graft anchor invalid: expected the tool-description apply call "
            "exactly once, immediately after the supported agent assignment"
        )
    return assignment, apply_follows


def _insert_agent_apply(main_py: str, assignment: ast.Assign) -> str:
    lines = main_py.splitlines(keepends=True)
    if assignment.end_lineno is None or assignment.end_col_offset is None:
        raise ConversionError("graft anchor missing: agent assignment has no end position")
    source_line = lines[assignment.lineno - 1]
    end_line = lines[assignment.end_lineno - 1]
    if (
        source_line[: assignment.col_offset].strip()
        or (
            end_line[assignment.end_col_offset :].strip()
            and not end_line[assignment.end_col_offset :].lstrip().startswith("#")
        )
    ):
        raise ConversionError(
            "graft anchor invalid: supported agent assignment must occupy "
            "its own statement line"
        )
    indent = source_line[: len(source_line) - len(source_line.lstrip())]
    before = "".join(lines[: assignment.end_lineno])
    after = "".join(lines[assignment.end_lineno :])
    separator = "" if before.endswith(("\n", "\r")) else "\n"
    return f"{before}{separator}{indent}{_AGENT_APPLY_CALL}\n{after}"


def graft_config_bundle(
    main_py: str,
    *,
    default_system_prompt: str | None = None,
    tool_description_overrides: dict[str, str] | None = None,
) -> str:
    """Insert or upgrade the owned config-bundle contract idempotently."""
    try:
        ast.parse(main_py)
    except SyntaxError as exc:
        raise ConversionError(
            f"graft anchor invalid Python: {exc.msg} at line {exc.lineno}"
        ) from exc
    match = _PROMPT_CONST_RE.search(main_py)
    if match is None:
        raise ConversionError(
            "graft anchor missing: DEFAULT_SYSTEM_PROMPT constant not found "
            "(agentcore CLI codegen changed?)"
        )
    if _PROMPT_USE not in main_py and _RESOLVED_PROMPT_USE not in main_py:
        raise ConversionError(
            "graft anchor missing: system_prompt=DEFAULT_SYSTEM_PROMPT "
            "construction site not found (agentcore CLI codegen changed?)"
        )
    graft = _bundle_graft(default_system_prompt, tool_description_overrides)
    if GRAFT_START in main_py:
        start = main_py.index(GRAFT_START)
        end = main_py.index(GRAFT_END, start) + len(GRAFT_END)
        grafted = main_py[:start] + graft.strip("\n") + main_py[end:]
    elif _LEGACY_GRAFT_RE.search(main_py):
        grafted = _LEGACY_GRAFT_RE.sub(graft, main_py, count=1)
    else:
        # Insert helpers immediately after the triple-quoted prompt constant.
        quote = main_py[match.end() - 3:match.end()]
        const_end = main_py.index(quote, match.end()) + 3
        grafted = main_py[:const_end] + graft + main_py[const_end:]

    grafted = grafted.replace(_PROMPT_USE, _RESOLVED_PROMPT_USE)
    assignment, apply_follows = _agent_assignment(grafted)
    if not apply_follows:
        grafted = _insert_agent_apply(grafted, assignment)
    return grafted


def graft_runtime_attachments(main_py: str) -> str:
    """Hydrate files and acknowledge before streaming on the checked CLI entrypoint."""
    helper = (
        ATTACHMENT_GRAFT_START + "\nLAUNCHPAD_ATTACHMENT_CONTRACT = 'v1'\n\n"
        + render_attachment_source() + ATTACHMENT_GRAFT_END + "\n\n"
    )
    # Only our complete, unmodified graft is idempotent. A partial or displaced
    # graft must not declare a contract that the entrypoint no longer implements.
    previous = main_py
    has_graft = ATTACHMENT_GRAFT_START in main_py or ATTACHMENT_GRAFT_END in main_py
    if has_graft:
        if main_py.count(helper) != 1 or main_py.count(_ATTACHMENT_INVOKE) != 1:
            raise ConversionError("attachment graft invalid: partial or modified owned graft")
        main_py = main_py.replace(helper, "", 1).replace(_ATTACHMENT_INVOKE, "", 1)
    if "LAUNCHPAD_ATTACHMENT_CONTRACT" in main_py or "_launchpad_attachment_messages" in main_py:
        raise ConversionError("attachment graft invalid: unrecognized existing contract")
    try:
        tree = ast.parse(main_py)
    except SyntaxError as exc:
        raise ConversionError("attachment graft anchor invalid Python") from exc
    invocations = [
        node for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "invoke"
    ]
    if len(invocations) != 1:
        raise ConversionError("attachment graft anchor missing: one async invoke required")
    invoke = invocations[0]
    if (
        len(invoke.decorator_list) != 1
        or ast.unparse(invoke.decorator_list[0]) != "app.entrypoint"
    ):
        raise ConversionError("attachment graft anchor missing: @app.entrypoint")
    assignments = [
        node for node in invoke.body
        if isinstance(node, ast.Assign)
        and ast.unparse(node) == "prompt = _extract_prompt(payload)"
    ]
    prompt_writes = [
        node for node in ast.walk(invoke)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id == "prompt"
    ]
    streams = [
        node for node in ast.walk(invoke)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "stream_async"
    ]
    if (
        len(assignments) != 1 or len(prompt_writes) != 1 or len(streams) != 1
        or ast.unparse(streams[0]) != "agent.stream_async(prompt)"
        or not any(
            isinstance(node, ast.AsyncFor) and node.iter is streams[0]
            for node in ast.walk(invoke)
        )
    ):
        raise ConversionError("attachment graft anchor missing: prompt extraction / stream_async")
    assignment = assignments[0]
    if streams[0].lineno <= assignment.lineno or any(
        isinstance(node, (ast.Yield, ast.YieldFrom)) and node.lineno < assignment.lineno
        for node in ast.walk(invoke)
    ):
        raise ConversionError("attachment graft invalid: model events precede input adaptation")
    lines = main_py.splitlines(keepends=True)
    if lines[assignment.lineno - 1].strip() != "prompt = _extract_prompt(payload)":
        raise ConversionError("attachment graft invalid: extraction must occupy its own line")
    lines.insert(assignment.end_lineno, _ATTACHMENT_INVOKE)
    lines.insert(invoke.decorator_list[0].lineno - 1, helper)
    grafted = "".join(lines)
    if has_graft and grafted != previous:
        raise ConversionError("attachment graft invalid: misplaced owned graft")
    return grafted


def graft_mantle_attachment_model(model_py: str) -> str:
    """Subclass the exported Responses model, retaining auth and other SDK overrides."""
    marker = "# <launchpad-mantle-attachments:v1>"
    helper = marker + "\n" + render_attachment_source() + "\n"
    if marker in model_py:
        if model_py.count(helper) != 1:
            raise ConversionError("Mantle attachment graft invalid: modified helper")
        model_py = model_py.replace(helper, "", 1)
    try:
        tree = ast.parse(model_py)
    except SyntaxError as exc:
        raise ConversionError("Mantle attachment graft anchor invalid Python") from exc
    loads = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_model"]
    if len(loads) != 1:
        raise ConversionError("Mantle attachment graft anchor missing: load_model")
    calls = [
        node for node in ast.walk(loads[0])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id in ("OpenAIResponsesModel", "MantleCompatResponsesModel")
    ]
    # On a second pass the class name is already inside the factory call.
    adapted = [
        node for node in ast.walk(loads[0])
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        and node.func.id == "_launchpad_mantle_model_class"
        and len(node.args) == 1 and isinstance(node.args[0], ast.Name)
        and node.args[0].id in ("OpenAIResponsesModel", "MantleCompatResponsesModel")
    ]
    if len(calls) + len(adapted) != 1:
        raise ConversionError("Mantle attachment graft anchor missing: Responses model constructor")
    if calls:
        func = calls[0].func
        lines = model_py.splitlines(keepends=True)
        line = lines[func.lineno - 1]
        lines[func.lineno - 1] = (
            line[:func.col_offset] + f"_launchpad_mantle_model_class({func.id})"
            + line[func.end_col_offset:]
        )
        model_py = "".join(lines)
    lines = model_py.splitlines(keepends=True)
    lines.insert(loads[0].lineno - 1, helper)
    return "".join(lines)


def _gateway_url_for(key: str, resources: Any) -> str | None:
    """The shared-Gateway URL a `GATEWAY_<id>_URL` env key is asking for.

    The agentcore CLI bakes the gateway id into the key, upper-cased with
    hyphens turned into underscores (live export:
    `GATEWAY_GATEWAY_LAUNCHPAD_GW_A1B2C3D4E5_URL` for
    `launchpad-gw-a1b2c3d4e5`), so the key is matched back against the ids the
    bootstrap config knows.

    The KB gateway is deliberately NOT resolved here: conversion replaces the
    Harness KB gateway with grafted direct-retrieval tools, so wiring its URL as
    well would give the converted runtime two duplicate retrieval surfaces.
    """
    gateway_id = str(resources.get("gateway_id") or "")
    gateway_url = str(resources.get("gateway_url") or "")
    if not (gateway_id and gateway_url):
        return None
    return gateway_url if gateway_id.upper().replace("-", "_") in key else None


def discover_env(
    files: dict[str, str], workspace: WorkspaceContext
) -> dict[str, str | None]:
    """Env keys the exported code reads → wired value or None (degrades).

    Both the launchpad memory id and the shared Gateway URL are wired. The
    Gateway URL used to be withheld because the exported client crashes at
    *import* when the URL is set and the M2M token fetch fails — that is real
    (`mcp_client/client.py` calls `requires_access_token`, which raises inside a
    container when no workload access token is present, from a module-scope
    `mcp_clients += get_all_gateway_mcp_clients()`). Two changes make wiring it
    safe rather than reworded:

    - the converted spec now carries the source Harness's gateway ToolRefs, so the
      exec role gets its identity grants and `runtimeUserId` is sent on invoke
      (which is what makes a workload token exist at all); and
    - `graft_gateway_softfail` wraps that module-scope call, so a token failure
      degrades to "no gateway tools" instead of taking the runtime down.

    The KB gateway's own `GATEWAY_*_URL` stays unset on purpose — conversion
    replaces it with grafted direct-retrieval tools.
    """
    resources = workspace.resources
    keys: set[str] = set()
    for content in files.values():
        keys.update(_ENV_KEY_RE.findall(content))
    env: dict[str, str | None] = {}
    for key in sorted(keys):
        if key in ("AWS_REGION", "AWS_DEFAULT_REGION"):
            continue  # runtime-provided
        if key.startswith("MEMORY_MEMORY_") and resources.get("memory_id"):
            env[key] = resources["memory_id"]
        elif key.startswith("GATEWAY_") and key.endswith("_URL"):
            env[key] = _gateway_url_for(key, resources)
        else:
            env[key] = None
    return env


def graft_lazy_gateway_token(client_py: str) -> str:
    """Defer the export's outbound token fetch from import time to session-open time.

    The exported ``mcp_client/client.py`` does::

        token = _get_bearer_token_launchpad_gw()          # module scope!
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return MCPClient(lambda: streamablehttp_client(url, headers=headers), ...)

    and ``main.py`` calls ``get_all_gateway_mcp_clients()`` at module scope. So the
    token is fetched before any request exists — and the workload access token the
    M2M exchange needs is a **per-request** context value (the Runtime injects it as
    a header). Measured on a live conversion: the SDK found no context token, fell
    through to its *local dev* branch and died on
    ``AccessDeniedException … CreateWorkloadIdentity``.

    ``MCPClient`` is a lazy ``ToolProvider`` — its transport callable does not run
    until ``load_tools()``, which happens inside the request — so moving just the
    fetch into that callable is enough. The connection was already lazy; only the
    header was eager.

    Idempotent. Raises ``ConversionError`` if the anchor is gone (codegen drift),
    same posture as the other grafts: better a failed conversion than a runtime that
    reports active and reaches no tools.
    """
    if GW_LAZY_TOKEN_MARK in client_py or f"class {GW_NO_BUNDLE_CLIENT}(" in client_py:
        return client_py
    if "MCPClient(" not in client_py or _GW_CLIENTS_DEF not in client_py:
        # No Gateway client is constructed, so there is no eager fetch to defer
        # (remote MCP clients fetch no token). Checked before the anchor so "no
        # gateway client" stays benign while "a gateway client whose shape we no
        # longer recognise" still fails loudly below.
        return client_py

    def _replacement(match: re.Match[str], rest: str) -> str:
        indent = match.group("indent")
        return (
            f"{indent}def {GW_LAZY_TOKEN_MARK}():\n"
            f"{indent}    # <launchpad-lazy-gateway-token:v1> fetched at session-open\n"
            f"{indent}    # time, not import time: the workload access token only\n"
            f"{indent}    # exists inside a request context.\n"
            f"{indent}    _token = {match.group('fetch')}\n"
            f"{indent}    return streamablehttp_client(\n"
            f"{indent}        url,\n"
            f'{indent}        headers={{"Authorization": f"Bearer {{_token}}"}}'
            f" if _token else {{}},\n"
            f"{indent}    )\n"
            f"\n"
            f"{indent}return {GW_NO_BUNDLE_CLIENT}({GW_LAZY_TOKEN_MARK}{rest})"
        )

    # The call's tail (prefix=..., tool_filters=...) can hold nested calls such as
    # ``re.compile(...)`` for a glob allowlist, so the closing paren is found by a
    # balanced scan rather than a regex.
    parts: list[str] = []
    cursor = count = 0
    for match in _GW_EAGER_TOKEN_RE.finditer(client_py):
        close = _call_close_index(client_py, match.end())
        if close is None or client_py[close + 1:].split("\n", 1)[0].strip():
            continue
        parts += [client_py[cursor:match.start()],
                  _replacement(match, client_py[match.end():close])]
        cursor, count = close + 1, count + 1
    grafted = "".join(parts) + client_py[cursor:]
    # AWS_IAM clients fetch nothing, but they need the same baggage-free wrapper.
    grafted, signed = _GW_SIGV4_CLIENT_RE.subn(
        lambda m: f"{m.group('indent')}return {GW_NO_BUNDLE_CLIENT}(lambda: "
        f"{GW_SIGV4_TRANSPORT}(", grafted,
    )
    if count + signed == 0:
        raise ConversionError(
            "graft anchor missing: eager 'token = _get_bearer_token_*()' + "
            "MCPClient(lambda: streamablehttp_client(url, headers=headers)) shape not "
            "found in mcp_client/client.py (agentcore CLI codegen changed?)"
        )
    if "lambda: streamablehttp_client(url, headers=headers)" in grafted:
        # One client matched and another did not: shipping that would keep the eager
        # import-time token fetch for the unmatched one.
        raise ConversionError(
            "graft anchor partial: an eager Gateway token fetch in mcp_client/client.py "
            "was not rewritten (agentcore CLI codegen changed?)"
        )
    if _MCP_CLIENT_IMPORT not in grafted:
        raise ConversionError(
            "graft anchor missing: 'from strands.tools.mcp.mcp_client import MCPClient' "
            "not found in mcp_client/client.py (agentcore CLI codegen changed?)"
        )
    return grafted.replace(_MCP_CLIENT_IMPORT, _MCP_CLIENT_IMPORT + _NO_BUNDLE_CLIENT_SOURCE, 1)


_STALE_NO_BUNDLE_CLIENT_RE = re.compile(
    r"\n\n_LAUNCHPAD_BUNDLE_BAGGAGE = [\s\S]*?^class _LaunchpadMCPClient\(MCPClient\):\n"
    r"(?:[ \t]+.*\n|[ \t]*\n)*",
    re.MULTILINE,
)


def refresh_no_bundle_client(client_py: str) -> str:
    """Swap an already-grafted ``_LaunchpadMCPClient`` block for the current source.

    A twin keeps its exported ``mcp_client/client.py`` in ``spec.code_bundle`` and every
    rebuild (redeploy, resumed job, canary mint) ships it verbatim, while
    ``graft_lazy_gateway_token`` is a no-op once the class is present. A twin converted
    while the override had a pre-Strands-1.68 signature would therefore keep failing
    every Gateway tool call after the platform moved on. The package stage calls this
    on each build so the block always matches this release; only the block between the
    ``MCPClient`` import and the end of the class is replaced, the rest of the file is
    untouched. A no-op for files without the class or already current.
    """
    if f"class {GW_NO_BUNDLE_CLIENT}(" not in client_py:
        return client_py
    block = _NO_BUNDLE_CLIENT_SOURCE
    if block in client_py:
        return client_py
    def _swap(match: re.Match[str]) -> str:
        # The pattern also swallows the blank lines after the class; give them back.
        trailing = len(match.group(0)) - len(match.group(0).rstrip("\n"))
        return block + "\n" * max(trailing - 1, 0)

    return _STALE_NO_BUNDLE_CLIENT_RE.sub(_swap, client_py, count=1)


GW_CLIENTS_MARK = "# <launchpad-gateway-clients:v1>"
_MCP_CLIENTS_INIT_RE = re.compile(r"^mcp_clients = \[\][ \t]*$", re.MULTILINE)
_GLOB_CHARS = set("*?[")


def _gateway_allowlist(alias: str, allowed_tools: list[str] | None) -> list[str] | None:
    """The tool names `allowedTools` selects on one Gateway alias.

    ``None`` = every tool (``*``, ``@alias`` or no allowlist at all); ``[]`` = the
    alias is not selected, so the converted runtime must not mount it either.
    """
    if allowed_tools is None or "*" in allowed_tools or f"@{alias}" in allowed_tools:
        return None
    prefix = f"@{alias}/"
    return [entry[len(prefix):] for entry in allowed_tools if entry.startswith(prefix)]


def graft_missing_gateway_clients(
    files: dict[str, str],
    harness_tools: list[dict[str, Any]],
    allowed_tools: list[str] | None,
    *,
    skip_gateway_arns: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Restore the Gateway MCP clients the CLI export drops for a narrowed Harness.

    agentcore CLI 0.21.x only emits ``mcp_client/client.py`` Gateway clients (and the
    module-scope ``mcp_clients += get_all_gateway_mcp_clients()``) when the Harness
    ``allowedTools`` is ``*``. The platform deploys target-scoped selectors
    (``@launchpad_gw/<target>___<tool>``), so the export silently loses every Gateway
    and the converted Runtime would answer without its business tools.

    The clients are rebuilt from the live Harness tool definitions in the CLI's own
    shape (so the lazy-token and soft-fail grafts apply unchanged), with the
    Harness narrowing carried over as Strands ``tool_filters``. An OAuth Gateway
    mints its M2M bearer token; an AWS_IAM Gateway (``outboundAuth.awsIam``) gets a
    SigV4-signing transport with its URL built from the ARN, because the platform
    wires only the shared Gateway's URL into the env. Gateways in
    ``skip_gateway_arns`` (the KB gateway, replaced by direct retrieval) and aliases
    the allowlist does not select are left out. Idempotent; a no-op when the export
    already constructs clients.
    """
    client_py = files.get("mcp_client/client.py") or ""
    # Remote MCP clients also construct MCPClient(...): only an exported Gateway
    # getter means the CLI kept the Gateways.
    if GW_CLIENTS_MARK in client_py or _GW_CLIENTS_DEF in client_py:
        return files
    gateways = []
    for tool in harness_tools:
        config = (tool.get("config") or {}).get("agentCoreGateway") or {}
        arn = config.get("gatewayArn")
        if tool.get("type") != "agentcore_gateway" or not arn or arn in skip_gateway_arns:
            continue
        allow = _gateway_allowlist(str(tool.get("name") or ""), allowed_tools)
        if allow == []:
            continue
        outbound = config.get("outboundAuth") or {}
        oauth = outbound.get("oauth") or {}
        if not oauth.get("providerArn") and "awsIam" not in outbound:
            raise ConversionError(
                f"gateway {tool.get('name')!r} has neither OAuth nor AWS_IAM outbound "
                "auth; the converted runtime cannot authenticate to it"
            )
        gateways.append((str(tool["name"]), arn, oauth or None, allow))
    if not gateways:
        return files
    if "main.py" not in files or not _MCP_CLIENTS_INIT_RE.search(files["main.py"]):
        raise ConversionError(
            "graft anchor missing: module-scope 'mcp_clients = []' not found "
            "(agentcore CLI codegen changed?)"
        )

    lines = [GW_CLIENTS_MARK,
             "# Rebuilt by Launchpad: the CLI export drops Gateways of a narrowed Harness."]
    head = ["import os", "import logging"]
    if any(allow and any(set(name) & _GLOB_CHARS for name in allow) for *_, allow in gateways):
        head.append("import re")
    signed = any(oauth is None for _, _, oauth, _ in gateways)
    if signed:
        head += ["import boto3", "import httpx", "from botocore.auth import SigV4Auth",
                 "from botocore.awsrequest import AWSRequest"]
    head += ["from mcp.client.streamable_http import streamablehttp_client",
             "from strands.tools.mcp.mcp_client import MCPClient"]
    if not all(oauth is None for _, _, oauth, _ in gateways):
        head.append("from bedrock_agentcore.identity import requires_access_token")
    getters = []
    for alias, arn, oauth, allow in gateways:
        ident = re.sub(r"\W", "_", alias)
        rest = f", prefix={alias!r}"
        if allow is not None:
            matchers = ", ".join(
                f"re.compile({fnmatch.translate(name)!r})" if set(name) & _GLOB_CHARS
                else repr(name)
                for name in allow
            )
            rest += f", tool_filters={{'allowed': [{matchers}]}}"
        if oauth is None:
            region, gateway_id = arn.split(":")[3], arn.rsplit("/", 1)[-1]
            url = f"https://{gateway_id}.gateway.bedrock-agentcore.{region}.amazonaws.com/mcp"
            lines += [
                "",
                f"def get_{ident}_mcp_client() -> MCPClient | None:",
                f"    url = {url!r}  # AWS_IAM Gateway: SigV4 with the runtime role",
                f"    return MCPClient(lambda: {GW_SIGV4_TRANSPORT}(url, {region!r}){rest})",
            ]
            getters.append(ident)
            continue
        env_key = "GATEWAY_GATEWAY_" + arn.rsplit("/", 1)[-1].upper().replace("-", "_") + "_URL"
        provider = oauth["providerArn"].rsplit("/", 1)[-1]
        scopes = list(oauth.get("scopes") or [])
        lines += [
            "",
            "@requires_access_token(",
            f"    provider_name={provider!r},",
            f"    scopes={scopes!r},",
            '    auth_flow="M2M",',
            ")",
            f"def _get_bearer_token_{ident}(*, access_token: str):",
            "    return access_token",
            "",
            f"def get_{ident}_mcp_client() -> MCPClient | None:",
            f'    url = os.environ.get("{env_key}")',
            "    if not url:",
            f'        logger.warning("{env_key} not set — {alias} gateway tools unavailable")',
            "        return None",
            f"    token = _get_bearer_token_{ident}()",
            '    headers = {"Authorization": f"Bearer {token}"} if token else {}',
            f"    return MCPClient(lambda: streamablehttp_client(url, headers=headers){rest})",
        ]
        getters.append(ident)
    lines += ["", "def get_all_gateway_mcp_clients() -> list[MCPClient]:", "    clients = []"]
    for ident in getters:
        lines += [f"    client = get_{ident}_mcp_client()", "    if client:",
                  "        clients.append(client)"]
    lines.append("    return clients")
    # Every name the rebuilt clients use, whatever the export's scaffold already had.
    missing = [line for line in head if line.startswith(("import ", "from "))
               and line not in client_py.splitlines()]
    if "logger = logging.getLogger(__name__)" not in client_py:
        missing.append("logger = logging.getLogger(__name__)")
    grafted = dict(files)
    grafted["mcp_client/client.py"] = (
        (client_py.rstrip() + "\n\n" if client_py.strip() else "")
        + "\n".join(missing) + "\n"
        + (_SIGV4_TRANSPORT_SOURCE if signed else "")
        + "\n" + "\n".join(lines) + "\n"
    )
    grafted.setdefault("mcp_client/__init__.py", "")
    grafted["main.py"] = _MCP_CLIENTS_INIT_RE.sub(
        "mcp_clients = []\n"
        "from mcp_client.client import get_all_gateway_mcp_clients  "
        "# <launchpad-gateway-clients:v1>\n"
        "mcp_clients += get_all_gateway_mcp_clients()",
        files["main.py"], count=1,
    )
    return grafted


REMOTE_MCP_CLIENTS_MARK = "# <launchpad-remote-mcp-clients:v1>"
_REMOTE_CLIENTS_DEF = "def get_all_remote_mcp_clients("


def graft_missing_remote_mcp_clients(
    files: dict[str, str],
    mcp_tools: list[ToolRef],
    allowed_tools: list[str] | None,
) -> dict[str, str]:
    """Restore the remote MCP clients the CLI export drops for a narrowed Harness.

    The platform deploys a ``type="mcp"`` ToolRef as a Harness ``remote_mcp`` tool
    (unauthenticated streamable-http, ``deployer/harness.py``). Like Gateways, the
    CLI 0.21.x export of a Harness whose ``allowedTools`` is not ``*`` emits an
    empty ``mcp_clients = []`` — so the twin would answer without those tools, and
    the soft-fail graft found no call to wrap and failed the whole conversion.

    The clients are rebuilt from the source spec in the CLI's own remote-MCP shape
    (``get_<name>_mcp_client`` / ``get_all_remote_mcp_clients``), narrowed by the
    spec's ``allowed_tools`` the same way the Gateway rebuild is. Idempotent; a
    no-op when the export already constructs remote clients.
    """
    client_py = files.get("mcp_client/client.py") or ""
    main_py = files.get("main.py") or ""
    if (REMOTE_MCP_CLIENTS_MARK in client_py or _REMOTE_CLIENTS_DEF in client_py
            or "get_all_remote_mcp_clients" in main_py):
        return files
    servers = []
    for ref in mcp_tools:
        url = (ref.config or {}).get("url")
        if ref.type != "mcp" or not url:
            continue
        allow = _gateway_allowlist(ref.name, allowed_tools)
        if allow == []:
            continue
        servers.append((ref.name, str(url), allow))
    if not servers:
        return files
    if not _MCP_CLIENTS_INIT_RE.search(main_py):
        raise ConversionError(
            "graft anchor missing: module-scope 'mcp_clients = []' not found "
            "(agentcore CLI codegen changed?)"
        )
    head = ["from mcp.client.streamable_http import streamablehttp_client",
            "from strands.tools.mcp.mcp_client import MCPClient"]
    if any(allow and any(set(name) & _GLOB_CHARS for name in allow) for *_, allow in servers):
        head.insert(0, "import re")
    lines = [REMOTE_MCP_CLIENTS_MARK,
             "# Rebuilt by Launchpad: the CLI export drops remote MCP servers of a "
             "narrowed Harness."]
    getters = []
    for name, url, allow in servers:
        ident = re.sub(r"\W", "_", name)
        rest = ""
        if allow is not None:
            matchers = ", ".join(
                f"re.compile({fnmatch.translate(tool)!r})" if set(tool) & _GLOB_CHARS
                else repr(tool)
                for tool in allow
            )
            rest = f", tool_filters={{'allowed': [{matchers}]}}"
        lines += [
            "",
            f"def get_{ident}_mcp_client() -> MCPClient | None:",
            f'    """Returns an MCP Client for the {name} remote MCP server."""',
            f"    url = {url!r}",
            f"    return MCPClient(lambda: streamablehttp_client(url){rest})",
        ]
        getters.append(ident)
    lines += [
        "",
        "def get_all_remote_mcp_clients() -> list[MCPClient]:",
        '    """Returns all configured remote MCP clients."""',
        f"    clients = [{', '.join(f'get_{ident}_mcp_client()' for ident in getters)}]",
        "    return [c for c in clients if c is not None]",
    ]
    missing = [line for line in head if line not in client_py.splitlines()]
    grafted = dict(files)
    grafted["mcp_client/client.py"] = (
        (client_py.rstrip() + "\n\n" if client_py.strip() else "")
        + "\n".join(missing) + "\n\n" + "\n".join(lines) + "\n"
    )
    grafted.setdefault("mcp_client/__init__.py", "")
    grafted["main.py"] = _MCP_CLIENTS_INIT_RE.sub(
        "mcp_clients = []\n"
        "from mcp_client.client import get_all_remote_mcp_clients  "
        "# <launchpad-remote-mcp-clients:v1>\n"
        "mcp_clients += get_all_remote_mcp_clients()",
        main_py, count=1,
    )
    return grafted


def graft_gateway_softfail(main_py: str) -> str:
    """Make the exported module-scope MCP-client construction fail soft.

    The export ends up with, at import time, one or both of:

        mcp_clients += get_all_gateway_mcp_clients()
        mcp_clients += get_all_remote_mcp_clients()

    The Gateway call raises when the outbound M2M token cannot be fetched; a remote
    server's getter can raise too. A crash there is worse than missing tools: the
    runtime never starts, the deploy pipeline's health signal still reports the
    agent `active`, and every invoke fails. Each call is wrapped on its own, so a
    failing remote server does not also take the Gateway tools down.

    Idempotent — re-grafting an already-grafted bundle is a no-op.
    """
    if GW_SOFTFAIL_START in main_py:
        return main_py

    def _wrap(match: re.Match[str]) -> str:
        indent = match.group("indent")
        return (
            f"{indent}{GW_SOFTFAIL_START}\n"
            f"{indent}try:\n"
            f"{indent}    {match.group('call').strip()}\n"
            f"{indent}except Exception as _launchpad_gw_exc:\n"
            f"{indent}    print(\n"
            f"{indent}        '[launchpad] {match.group('kind')} MCP clients unavailable: '\n"
            f"{indent}        f'{{type(_launchpad_gw_exc).__name__}}: {{_launchpad_gw_exc}}',\n"
            f"{indent}        flush=True,\n"
            f"{indent}    )\n"
            f"{indent}{GW_SOFTFAIL_END}"
        )

    grafted, count = _GW_CLIENTS_CALL_RE.subn(_wrap, main_py)
    if count == 0:
        raise ConversionError(
            "graft anchor missing: module-scope 'mcp_clients += "
            "get_all_gateway_mcp_clients()' / 'get_all_remote_mcp_clients()' not found "
            "while mcp_client/client.py constructs MCP clients "
            "(agentcore CLI codegen changed?)"
        )
    return grafted


def flatten_requirements(files: dict[str, str], platform: list[str]) -> list[str]:
    """pyproject [project].dependencies → extras not already satisfied by the
    platform's own requirement lists (the platform wins on package-name conflicts).

    `platform` must be the FULL platform contribution for the spec being built
    (`zip_runtime.platform_requirements(...)`), not just the template base list —
    otherwise a project the platform names in an extras list (Mantle's `openai`)
    survives here and is emitted a second time into the spec.

    Consequence of "the platform wins": a source Harness whose own floor is higher
    than the platform's range loses that floor. That is the safe direction — the
    platform's range is what the runtime template's code was verified against.
    """
    pyproject = files.get("pyproject.toml", "")
    deps: list[str] = []
    in_deps = False
    for line in pyproject.splitlines():
        stripped = line.strip()
        if stripped.startswith("dependencies"):
            in_deps = True
            continue
        if in_deps:
            if stripped.startswith("]"):
                break
            entry = stripped.strip('",').strip("',")
            if entry:
                deps.append(entry)
    taken = {re.split(r"[<>=!\[ ]", req, maxsplit=1)[0].lower() for req in platform}
    return [d for d in deps
            if re.split(r"[<>=!\[ ]", d, maxsplit=1)[0].lower() not in taken]


def discover_skills(files: dict[str, str]) -> tuple[list[str], list[str]]:
    """Skill sources the exported code will fetch → `(s3_uris, other_uris)`.

    The export bakes the harness's skill bundles into module-level list literals
    (`s3_skill_sources = ["s3://…/skills/<name>/"]`, and a git equivalent), and
    resolves them at request time via its own `skills/fetcher.py`. Read from the
    code rather than only the source agent's ledger row because the code is what
    actually performs the fetch — the exec role has to allow exactly that, and a
    grant derived from a stale ledger row would be authorized for the wrong thing.
    """
    s3_uris: list[str] = []
    other: list[str] = []
    for name, content in files.items():
        if not name.endswith(".py"):
            continue
        try:
            tree = ast.parse(content)
        except SyntaxError:
            continue  # a graft anchor check elsewhere owns malformed exports
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.List):
                continue
            if not any(
                isinstance(t, ast.Name) and t.id.endswith("_skill_sources")
                for t in node.targets
            ):
                continue
            for element in node.value.elts:
                if not isinstance(element, ast.Constant) or not isinstance(
                    element.value, str
                ):
                    continue
                uri = element.value.strip()
                if not uri:
                    continue
                (s3_uris if uri.startswith("s3://") else other).append(uri)
    return sorted(set(s3_uris)), sorted(set(other))


def conversion_platform_inputs(source_agent: Any) -> tuple[str, str, str]:
    """`(method, model_source, protocol)` the converted spec will carry.

    The caller needs these *before* the spec exists, to look up the platform
    requirement list to resolve pins against. Shared with `build_conversion_spec`
    below so the two cannot derive a different `model_source` — a disagreement
    there would resolve pins against a platform list the deploy never uses, which
    is the whole failure this indirection exists to prevent.
    """
    source_spec = source_agent.spec or {}
    return (
        "zip_runtime",  # conversion always targets the zip runtime
        source_spec.get("model_source")
        or AgentSpec.model_fields["model_source"].default,
        "http",  # conversion never emits an A2A runtime
    )


def build_conversion_spec(
    source_agent: Any, files: dict[str, str], platform: list[str],
    new_name: str, workspace: WorkspaceContext,
    harness: dict[str, Any] | None = None,
) -> AgentSpec:
    grafted = dict(files)
    source_spec = source_agent.spec or {}
    # Gateway attachments must survive the conversion or the runtime reports READY
    # and then reaches no tools: agent_iam gates the AgentCore Identity statements
    # on a gateway/mcp ToolRef being present, and the invoke chain gates
    # `runtimeUserId` — without which the Runtime injects no workload token — on the
    # same field. Same failure shape as the dropped `spec.skills` (see the note
    # below): deploy succeeds, invoke is silently tool-less.
    gateway_tools = [
        ToolRef(**ref)
        for ref in (source_spec.get("tools") or [])
        if isinstance(ref, dict) and ref.get("type") in ("gateway", "mcp")
    ]
    kb_refs = [
        KnowledgeBaseRef(**ref)
        for ref in (source_spec.get("knowledge_bases") or [])
    ]
    kbs = mounted_kb_refs(kb_refs)
    source_prompt = source_spec.get("system_prompt")
    prompt_default = source_prompt
    source_tool_defaults = dict(source_spec.get("tool_description_overrides") or {})
    tool_defaults = source_tool_defaults
    if kbs:
        prompt_default = str(source_prompt or "") + kb_prompt_section(kbs)
        tool_defaults = {
            KB_TOOL_NAME: kb_tool_description(kbs),
            KB_DEEP_TOOL_NAME: kb_deep_tool_description(kbs),
            **source_tool_defaults,
        }
        grafted["launchpad_kb_tools.py"] = render_direct_kb_source(kbs)
        grafted["main.py"] = graft_direct_kb_tools(files["main.py"])
    natives = [n for n in NATIVE_HARNESS_TOOLS if n in selected_native_tools(source_spec)]
    if natives:
        dropped = [n for n in natives if not re.search(rf"^def {n}\(", grafted["main.py"], re.M)]
        if dropped:
            if not NATIVE_TOOL_TEMPLATE.is_file():
                raise ConversionError(
                    f"native tool graft needs the agentcore CLI template ({NATIVE_TOOL_TEMPLATE})"
                )
            grafted["main.py"] = graft_native_tools(
                grafted["main.py"], dropped, NATIVE_TOOL_TEMPLATE.read_text(encoding="utf-8")
            )
    grafted["main.py"] = graft_config_bundle(
        grafted["main.py"],
        default_system_prompt=prompt_default,
        tool_description_overrides=tool_defaults,
    )
    native_input = True
    if conversion_platform_inputs(source_agent)[1] == "mantle":
        # Old/incomplete bundles cannot prove their model's native file format.
        # Leave these unmarked; a fresh CLI export supplies model/load.py.
        if "model/load.py" not in grafted:
            native_input = False
        else:
            grafted["model/load.py"] = graft_mantle_attachment_model(grafted["model/load.py"])
    if native_input:
        grafted["main.py"] = graft_runtime_attachments(grafted["main.py"])
    if harness is not None and gateway_tools:
        kb_gw_arn = workspace.resources.get("kb_gateway_arn")
        grafted = graft_missing_gateway_clients(
            grafted, list(harness.get("tools") or []), harness.get("allowedTools"),
            skip_gateway_arns=frozenset([kb_gw_arn]) if kbs and kb_gw_arn else frozenset(),
        )
    # Remote MCP servers come from the spec (the URL is all the Harness carries), so
    # no live Harness read is needed for them.
    grafted = graft_missing_remote_mcp_clients(
        grafted, gateway_tools, source_spec.get("allowed_tools"),
    )
    if (harness is None and any(t.type == "gateway" for t in gateway_tools)
            and "get_all_gateway_mcp_clients" not in grafted["main.py"]):
        # Only the live Harness can rebuild Gateway clients a narrowed export drops;
        # without it the twin would deploy and silently reach none of them.
        raise ConversionError(
            "the export carries no Gateway MCP client for the source's Gateway tools "
            "and the live Harness was not read to rebuild them"
        )
    client_py = grafted.get("mcp_client/client.py")
    mcp_calls = bool(_GW_CLIENTS_CALL_RE.search(grafted["main.py"]))
    if client_py is not None and ("MCPClient(" in client_py or mcp_calls):
        # A tool-free (or fully narrowed-away) export carries an unused client.py
        # scaffold returning no clients; only that inert case skips the grafts.
        # Actual client construction must still pass both graft guards.
        grafted["mcp_client/client.py"] = graft_lazy_gateway_token(
            grafted["mcp_client/client.py"]
        )
        grafted["main.py"] = graft_gateway_softfail(grafted["main.py"])
    env_contract = discover_env(grafted, workspace)
    wired = {k: v for k, v in env_contract.items() if v is not None}
    notes = {"system_prompt": "wired (config-bundle override grafted)",
             "inline_tools": "carried verbatim"}
    notes["attachments"] = (
        "wired (native image/PDF bytes and v1 acknowledgement)"
        if native_input else "unsupported (export lacks the Mantle model adapter)"
    )
    if natives:
        notes["native_tools"] = f"wired ({', '.join(natives)} from the agentcore CLI template)"
    if kbs:
        notes["knowledge_bases"] = (
            "wired (direct kb_search + kb_deep_search; Harness KB Gateway replaced)"
        )
    # Skill bundles must land in spec.skills or the exec role is never granted S3
    # read for them (agent_iam gates that statement on spec.skills), and the
    # exported code — which fetches the prefixes it baked in at request time —
    # fails with AccessDenied at INVOKE while the deploy itself reports success.
    code_s3_skills, code_other_skills = discover_skills(grafted)
    skills = sorted({*(source_spec.get("skills") or []), *code_s3_skills})
    if skills:
        notes["skills"] = (
            f"wired ({len(skills)} bundle(s) fetched from S3 at request time; "
            "exec role granted read on those prefixes)"
        )
    if code_other_skills:
        # Non-S3 sources (e.g. git) need no S3 grant, but the runtime must be able
        # to reach them — say so rather than implying the whole capability is wired.
        notes["skills_non_s3"] = (
            f"not verified — exported code fetches {len(code_other_skills)} "
            "non-S3 skill source(s); network egress for those is unverified"
        )
    if gateway_tools and not _GW_CLIENTS_CALL_RE.search(grafted["main.py"]):
        notes["gateway_tools"] = (
            f"not wired ({len(gateway_tools)} attachment(s) carried, but the Harness "
            "allowedTools selects none of them, so the runtime mounts no MCP client)"
        )
    elif gateway_tools:
        notes["gateway_tools"] = (
            f"wired ({len(gateway_tools)} attachment(s) carried; exec role keeps its "
            "AgentCore Identity grants and invoke sends runtimeUserId so the "
            "exported MCP client can mint its outbound token)"
        )
    for key, value in env_contract.items():
        # A GATEWAY_* key belongs to the shared Gateway (now wired) or to the KB
        # gateway (deliberately replaced by grafted direct-retrieval tools); the
        # resolved value is what distinguishes them.
        label = "memory" if key.startswith("MEMORY_") else (
            ("gateway" if value is not None else "kb_gateway")
            if key.startswith("GATEWAY_") else key.lower()
        )
        notes[label] = (
            f"wired ({key})" if value is not None
            else f"not wired — {key} unset; exported code degrades gracefully"
        )
    memory = memory_ownership.without_default_memory(memory_ownership.with_stored_long_term(
        {"method": "harness", "memory": source_spec.get("memory") or {}}))["memory"]
    if "memory" in notes and not (memory.get("short_term", True) or memory.get("long_term")):
        notes["memory"] = "off — the Harness has long-term memory off and no memory of its own"
    ranges = flatten_requirements(grafted, platform)
    return AgentSpec(
        name=new_name,
        method="zip_runtime",
        model_id=source_spec.get("model_id") or agent_default_model_id(),
        model_source=conversion_platform_inputs(source_agent)[1],
        system_prompt=prompt_default or "(baked into exported code)",
        tool_description_overrides=tool_defaults,
        tools=gateway_tools,
        skills=skills,
        # The source Harness declares ranges in its own pyproject.toml. A spec
        # must name immutable artifacts (app/schemas/requirements.py), so resolve
        # them here rather than either refusing the conversion or storing a spec
        # that installs something different on every rebuild. `platform` is what
        # keeps the resolved pins lockable by the package stage — see resolve_pins.
        requirements=resolve_pins(ranges, platform),
        # The ranges themselves are kept too: pyproject.toml is dropped from the
        # bundle below, and when the platform's lists later move past these pins,
        # the package stage re-resolves them from the Harness's own floors
        # (zip_runtime.build_agent_zip, #300). Only plain index requirements, up to
        # the field's cap, are recorded: a URL/VCS entry is already a pin that a
        # re-resolve passes through, and any other pin without a recorded range
        # falls back to its bare name, exactly like a pre-#300 twin.
        requirement_ranges=[r for r in ranges if is_plain_range(r)][:MAX_RANGE_ENTRIES]
        or None,
        code_bundle={k: v for k, v in grafted.items() if k != "pyproject.toml"},
        source_harness={
            "agent_id": source_agent.id,
            "agent_name": source_agent.name,
            "harness_arn": source_agent.arn or "",
        },
        conversion_notes=notes,
        env=wired,
        memory=MemoryConfig(**memory),
        knowledge_bases=kb_refs,
    )
