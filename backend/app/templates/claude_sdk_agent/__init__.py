"""Claude Agent SDK container template renderer + build-context assembly."""

import json
import shutil
from pathlib import Path
from typing import Any

from app.schemas.agent import AgentSpec
from app.schemas.delegation import DELEGATION_MCP_SERVER
from app.templates import agent_context_support
from app.templates.attachment_support import render_attachment_source
from app.templates.delegation_support import (
    delegation_prompt_section,
    render_delegation_support,
    uses_delegation,
)
from app.templates.feature_lines import _feature_line
from app.templates.kb_support import (
    KB_DEEP_ITERATIONS_MULTI,
    KB_DEEP_ITERATIONS_SINGLE,
    KB_MCP_SERVER,
    KB_RESULTS,
    kb_deep_tool_description,
    kb_prompt_section,
    kb_tool_description,
    mounted_kbs,
)

TEMPLATE_DIR = Path(__file__).parent
# Delegation's feature lines (feature_lines._feature_line): the support block + the
# container glue, the per-turn server in build_options, and the turn around invoke's
# events. A spec without Delegation renders none of them.
DELEGATION_GLUE = TEMPLATE_DIR / "delegation_glue.py.tmpl"
DELEGATION_SOURCE = "__LAUNCHPAD_DELEGATION_SOURCE__"
DELEGATION_TURN_SERVERS = "__LAUNCHPAD_DELEGATION_TURN_SERVERS__"
DELEGATION_TURN_EVENTS = "__LAUNCHPAD_DELEGATION_TURN_EVENTS__"
# The bound Agent Context's feature lines: the stdio MCP server builder, and the
# server's place in build_options.
AGENT_CONTEXT_SOURCE = "__LAUNCHPAD_AGENT_CONTEXT_SOURCE__"
AGENT_CONTEXT_SERVERS = "__LAUNCHPAD_AGENT_CONTEXT_SERVERS__"

# Claude Code's own tools an agent gets: the complete list (``ClaudeAgentOptions.tools``).
# ``allowed_tools`` only approves calls, it takes no tool away. No agent gets a command
# line: ``Task`` dispatches subagents, which have the same tools.
DEFAULT_BUILTIN_TOOLS = ["Task"]
SKILL_TOOLS = ["Skill", "Read"]  # the Skill, and the files it refers to
MOUNT_TOOLS = ["Read", "Glob"]
MOUNT_WRITE_TOOLS = ["Write", "Edit"]
# What the packaged entrypoint promises about its tools, read back from the source that
# was packaged (``deployer/input_contract.py``). A change that gives an agent more than
# the list above needs a new name.
TOOL_CONTRACT = "no-commands-v1"


def file_mounts(spec: AgentSpec) -> dict[str, str]:
    """The directories the creator mounted, path → "ro" | "rw". Managed session storage is
    not one of them. A mount that covers the code or the Skills, or lies in them, gives
    no file access."""
    from app.deployer.mounts import mount_manifest

    app_dir = "/app"
    return {
        entry["path"]: entry["mode"]
        for entry in mount_manifest(spec)
        if not f"{entry['path']}/".startswith(f"{app_dir}/")
        and not f"{app_dir}/".startswith(f"{entry['path'].rstrip('/')}/")
    }


def skill_name_from_path(path: str) -> str:
    """s3://…/skills/web-analyzer/ → web-analyzer (registry and custom prefixes)."""
    return path.rstrip("/").rsplit("/", 1)[-1]


def _mcp_servers(spec: AgentSpec) -> dict[str, Any]:
    """Free-text LAUNCHPAD_MCP_SERVERS JSON ∪ registry-selected remote servers.

    Registry chips are explicit UI selections — they win on key collision."""
    raw = spec.env.get("LAUNCHPAD_MCP_SERVERS", "")
    try:
        free = json.loads(raw) if raw else {}
    except ValueError:
        free = {}
    if not isinstance(free, dict):
        free = {}
    registry = {
        t.name: {"type": "http", "url": t.config["url"]}
        for t in spec.tools
        if t.type == "mcp" and t.config.get("url")
    }
    return {**free, **registry}


def _delegation_source(spec: AgentSpec) -> str:
    """The shared support block with the call core (the container has no SB-2 to
    render it), then the container glue."""
    glue = DELEGATION_GLUE.read_text(encoding="utf-8").replace(
        "__LAUNCHPAD_DELEGATION_MCP_SERVER__", DELEGATION_MCP_SERVER
    )
    return (
        render_delegation_support(spec, with_call_core=True)
        + "\n\n\n"
        + glue.rstrip("\n")
        + "\n\n"
    )


def _apply_delegation(source: str, spec: AgentSpec) -> str:
    on = uses_delegation(spec)
    source = _feature_line(source, DELEGATION_SOURCE, _delegation_source(spec) if on else "")
    source = _feature_line(
        source,
        DELEGATION_TURN_SERVERS,
        "mcp_servers.update(_turn_mcp_servers(_LAUNCHPAD_DELEGATION_TURN.get()))" if on else "",
    )
    return _feature_line(
        source,
        DELEGATION_TURN_EVENTS,
        "events = _launchpad_delegation_events(events, payload, session_id)" if on else "",
    )


def tool_contract(source: str) -> str | None:
    """The ``TOOL_CONTRACT`` a packaged entrypoint carries; None for one from before it."""
    line = f'LAUNCHPAD_TOOL_CONTRACT = "{TOOL_CONTRACT}"'
    return TOOL_CONTRACT if line in source.splitlines() else None


def render_main_py(spec: AgentSpec) -> str:
    mcp_config = _mcp_servers(spec)
    kbs = mounted_kbs(spec)
    mounts = file_mounts(spec)
    builtin = list(DEFAULT_BUILTIN_TOOLS)
    if spec.skills:
        builtin += SKILL_TOOLS
    if mounts:
        builtin += MOUNT_TOOLS
    if "rw" in mounts.values():
        builtin += MOUNT_WRITE_TOOLS
    builtin = list(dict.fromkeys(builtin))
    # the file tools are approved per directory (``_file_rules`` in the template)
    allowed = ["Task", *(["Skill"] if spec.skills else [])]
    allowed += [f"mcp__{name}" for name in mcp_config]
    if kbs:
        # server-level allow, same convention as the registry MCP chips above —
        # the in-process KB server is assembled at runtime, not in mcp_config.
        # Server-level means every tool it carries (kb_search, kb_deep_search) is
        # covered by this one entry.
        allowed.append(f"mcp__{KB_MCP_SERVER}")
    if uses_delegation(spec):
        # server-level too: the per-turn in-process server (discover_agents, call_agent)
        allowed.append(f"mcp__{DELEGATION_MCP_SERVER}")
    # tool-level, unlike the others: the AWS Context server also serves write tools
    # the agent must never call
    allowed += agent_context_support.claude_allowed_tools(spec)
    # feature lines first, before any spec text (the system prompt) is in the source
    source = _apply_delegation(
        (TEMPLATE_DIR / "main.py.tmpl").read_text(encoding="utf-8"), spec
    )
    agent_context = agent_context_support.render_claude_source(spec)
    source = _feature_line(source, AGENT_CONTEXT_SOURCE, agent_context)
    source = _feature_line(
        source, AGENT_CONTEXT_SERVERS,
        "mcp_servers.update(_agent_context_mcp_servers())" if agent_context else "",
    )
    return (
        source.replace("__LAUNCHPAD_ATTACHMENT_SOURCE__", render_attachment_source())
        .replace("__LAUNCHPAD_AGENT_NAME__", spec.name)
        .replace("__LAUNCHPAD_MODEL_ID__", spec.model_id)
        .replace(
            "__LAUNCHPAD_SYSTEM_PROMPT__",
            repr(
                spec.system_prompt + kb_prompt_section(kbs) + delegation_prompt_section(spec)
                + agent_context_support.prompt_addendum(spec, "container")
            ),
        )
        .replace("__LAUNCHPAD_MOUNTED_KBS__", repr(kbs))
        .replace("__LAUNCHPAD_KB_MCP_SERVER__", KB_MCP_SERVER)
        .replace(
            "__LAUNCHPAD_KB_DEEP_TOOL_DESCRIPTION__",
            repr(kb_deep_tool_description(kbs)),
        )
        .replace("__LAUNCHPAD_KB_TOOL_DESCRIPTION__", repr(kb_tool_description(kbs)))
        .replace("__LAUNCHPAD_KB_RESULTS__", repr(KB_RESULTS))
        .replace(
            "__LAUNCHPAD_KB_DEEP_ITERATIONS_SINGLE__", repr(KB_DEEP_ITERATIONS_SINGLE)
        )
        .replace(
            "__LAUNCHPAD_KB_DEEP_ITERATIONS_MULTI__", repr(KB_DEEP_ITERATIONS_MULTI)
        )
        .replace("__LAUNCHPAD_MAX_TURNS__", str(spec.max_iterations))
        .replace("__LAUNCHPAD_BUILTIN_TOOLS__", repr(builtin))
        .replace("__LAUNCHPAD_ALLOWED_TOOLS__", repr(allowed))
        .replace("__LAUNCHPAD_TOOL_CONTRACT__", TOOL_CONTRACT)
        .replace("__LAUNCHPAD_FILE_MOUNTS__", repr(mounts))
        .replace("__LAUNCHPAD_MCP_SERVERS__", repr(mcp_config))
        .replace("__LAUNCHPAD_MEMORY_SHORT_TERM__", repr(spec.memory.short_term))
        .replace("__LAUNCHPAD_MEMORY_LONG_TERM__", repr(spec.memory.long_term))
    )


def assemble_build_context(spec: AgentSpec, target_dir: Path) -> Path:
    """Copy the static template files + rendered main.py into target_dir.

    Pure filesystem work — spec.skills S3 download happens in the deployer
    (bundle_spec_skills_into) so this stays testable without AWS."""
    if target_dir.exists():
        shutil.rmtree(target_dir)
    target_dir.mkdir(parents=True)
    for name in ("Dockerfile", "requirements.txt", "buildspec.yml", "README.md"):
        shutil.copy2(TEMPLATE_DIR / name, target_dir / name)
    if agent_context_support.agent_context_id(spec):
        # the pinned AWS Context stdio proxy, before the app layers (cached across builds)
        dockerfile = (target_dir / "Dockerfile").read_text(encoding="utf-8")
        marker = "WORKDIR /app\n"
        if marker not in dockerfile:
            raise ValueError("the Claude SDK Dockerfile lost its WORKDIR anchor")
        (target_dir / "Dockerfile").write_text(
            dockerfile.replace(marker, agent_context_support.dockerfile_lines() + "\n" + marker, 1),
            encoding="utf-8",
        )
    # .claude scaffold ships empty since the fact-checker sample was dropped —
    # git can't track empty dirs, so copy only if a future scaffold reappears;
    # the skill bundler creates .claude/skills/ on demand.
    scaffold = TEMPLATE_DIR / ".claude"
    if scaffold.exists():
        shutil.copytree(scaffold, target_dir / ".claude")
    (target_dir / "main.py").write_text(render_main_py(spec), encoding="utf-8")
    return target_dir
