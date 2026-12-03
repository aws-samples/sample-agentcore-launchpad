"""The agent-image SDK pins and the template code that depends on them move together.

strands-agents 1.68 widened its own mcp range to ``<2.4``; resolved for the Runtime
target, the Strands base sets then lock ``mcp==2.3.0`` (measured 2026-12-02), and
mcp 2.x removed ``mcp.client.streamable_http.streamablehttp_client`` — the transport
the gateway / identity / context-layer tool templates import. Unpinned, every agent
with a gateway tool would deploy green and fail at its first tool call."""

import re
from pathlib import Path

import pytest

TEMPLATES = Path(__file__).resolve().parents[1] / "app" / "templates"
STRANDS_REQUIREMENTS = ("strands_agent/requirements.txt", "strands_a2a_agent/requirements.txt")


def _requirement(path: str, project: str) -> str:
    lines = (TEMPLATES / path).read_text(encoding="utf-8").splitlines()
    found = [
        line.strip() for line in lines
        if re.match(rf"{re.escape(project)}(\[|[<>=!~ ]|$)", line.strip())
    ]
    assert found, f"{path} names no {project} requirement"
    return found[0]


def _templates_import_mcp1_transport() -> list[str]:
    return sorted(
        str(p.relative_to(TEMPLATES)) for p in TEMPLATES.rglob("*")
        if p.is_file() and p.suffix in {".tmpl", ".py"}
        and "from mcp.client.streamable_http import streamablehttp_client"
        in p.read_text(encoding="utf-8")
    )


@pytest.mark.parametrize("path", STRANDS_REQUIREMENTS)
def test_strands_base_sets_cap_mcp_below_2_while_templates_use_its_1x_transport(path):
    users = _templates_import_mcp1_transport()
    if not users:  # templates moved to mcp 2's streamable_http_client: cap may go
        pytest.skip("no template imports the mcp 1.x streamablehttp_client any more")
    assert re.search(r"<\s*2(\.0)*(,|$)", _requirement(path, "mcp")), (
        f"{path} must cap mcp<2 while {users} import streamablehttp_client"
    )


@pytest.mark.parametrize("path", [*STRANDS_REQUIREMENTS, "claude_sdk_agent/requirements.txt"])
def test_every_agent_image_carries_the_same_agentcore_sdk(path):
    assert _requirement(path, "bedrock-agentcore") == "bedrock-agentcore==1.30.*"


def test_both_strands_base_sets_pin_the_same_strands():
    versions = {
        _requirement(path, "strands-agents").split("==")[1] for path in STRANDS_REQUIREMENTS
    }
    assert versions == {"1.68.0"}
