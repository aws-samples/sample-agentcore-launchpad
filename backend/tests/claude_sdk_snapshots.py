"""Container specs whose generated ``main.py`` must stay byte-identical after Delegation.

The fixtures under ``tests/fixtures/claude_sdk_delegation/`` were rendered from these
specs on the commit before Delegation reached the Claude Agent SDK template;
``test_delegation_container.py`` re-renders them and compares byte for byte. Regenerate
only for a deliberate template change:

    uv run python -m tests.claude_sdk_snapshots
"""

from pathlib import Path

from app.schemas.agent import AgentSpec
from app.templates.claude_sdk_agent import render_main_py

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "claude_sdk_delegation"

_BASE = {"method": "container", "system_prompt": "You are a container agent."}

CONTAINER_SPECS: dict[str, AgentSpec] = {
    "plain": AgentSpec(name="snap-plain", **_BASE),
    "skills": AgentSpec(
        name="snap-skills", skills=["s3://bkt/skills/web-analyzer/"], max_iterations=9, **_BASE
    ),
    "kbs": AgentSpec(
        name="snap-kbs",
        knowledge_bases=[
            {"kb_id": "KB111", "name": "fund-docs", "description": "fund product PDFs"},
            {"kb_id": "KB222", "name": "hr-docs", "description": "HR policies"},
        ],
        **_BASE,
    ),
    "mcp": AgentSpec(
        name="snap-mcp",
        tools=[{"type": "mcp", "name": "deepwiki",
                "config": {"url": "https://mcp.deepwiki.com/mcp"}}],
        env={"LAUNCHPAD_MCP_SERVERS": '{"docs": {"command": "uvx", "args": ["x"]}}'},
        memory={"short_term": True, "long_term": True},
        **_BASE,
    ),
}


def fixture_path(key: str) -> Path:
    return FIXTURE_DIR / f"{key}_main.py.txt"


if __name__ == "__main__":
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    for key, spec in CONTAINER_SPECS.items():
        fixture_path(key).write_text(render_main_py(spec), encoding="utf-8")
        print(f"wrote {fixture_path(key)}")
