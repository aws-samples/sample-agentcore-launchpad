"""Delegation (GLOSSARY.md) — where the spec field may sit."""

from typing import get_args

import pytest
from pydantic import ValidationError

from app.schemas.agent import AgentSpec, Toolkit
from app.schemas.delegation import DELEGATION_TOOL_NAMES
from app.schemas.strands_builder import _RESERVED_TOOL_NAMES, STRANDS_TOOLS, SandboxTool
from app.templates.toolkits import toolkit_tool_names

BASE = {"name": "router", "system_prompt": "Route.", "model_id": "m"}


def _spec(**over) -> AgentSpec:
    return AgentSpec(**{**BASE, **over})


def test_absent_by_default_and_never_dumped():
    spec = _spec(method="zip_runtime")
    assert spec.delegation is None
    assert "delegation" not in spec.model_dump()


@pytest.mark.parametrize("method", ["zip_runtime", "container"])
def test_zip_runtime_and_container_may_delegate(method):
    spec = _spec(method=method, delegation={"allow": [{"agent_id": "a1"}]})
    assert [a.agent_id for a in spec.delegation.allow] == ["a1"]
    assert spec.delegation.allow[0].arn is None  # server-owned, filled on resolution


@pytest.mark.parametrize("method", ["harness", "byoc", "studio"])
def test_other_methods_refuse(method):
    with pytest.raises(ValidationError, match="Delegation"):
        _spec(method=method, delegation={})


def test_a_delegator_serves_http_only():
    with pytest.raises(ValidationError, match="protocol=http"):
        _spec(method="zip_runtime", protocol="a2a", delegation={})


def test_not_with_own_code():
    with pytest.raises(ValidationError, match="code"):
        _spec(method="zip_runtime", code_bundle={"main.py": "x"}, delegation={})


def test_allow_ids_unique_and_bounded():
    with pytest.raises(ValidationError, match="unique"):
        _spec(method="zip_runtime", delegation={"allow": [{"agent_id": "a"}, {"agent_id": "a"}]})
    with pytest.raises(ValidationError):
        _spec(
            method="zip_runtime",
            delegation={"allow": [{"agent_id": f"a{i}"} for i in range(21)]},
        )


# ── the two delegation tools' names are taken ────────────────────────────────────

ARN = "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/helper_ab12cd-XyZ0123456"
WORD_COUNT = '''@tool
def call_agent(text: str) -> int:
    """Count words.

    Args:
        text: The text.
    """
    return len(text.split())
'''


@pytest.mark.parametrize("name", DELEGATION_TOOL_NAMES)
def test_an_agent_tool_cannot_take_a_delegation_tool_name(name):
    tool = {"agent_id": "a1", "tool_name": name, "description": "Ask.", "runtime_arn": ARN}
    with pytest.raises(ValidationError, match=f"agent tool name '{name}'.*delegation"):
        _spec(method="zip_runtime", agent_tools=[tool], delegation={})
    assert _spec(method="zip_runtime", agent_tools=[tool]).agent_tools[0].tool_name == name


def test_a_custom_tool_cannot_take_a_delegation_tool_name():
    tool = {"name": "call_agent", "description": "Count words.", "code": WORD_COUNT}
    with pytest.raises(ValidationError, match="custom tool name 'call_agent'.*delegation"):
        _spec(method="zip_runtime", custom_tools=[tool], delegation={})
    assert _spec(method="zip_runtime", custom_tools=[tool]).custom_tools[0].name == "call_agent"


@pytest.mark.parametrize("name", ["call_agent", "discover-agents"])
def test_a_rest_tool_cannot_take_a_delegation_tool_name(name):
    tool = {"type": "rest", "name": name, "config": {"url": "https://crm.example"}}
    with pytest.raises(ValidationError, match="delegation"):
        _spec(method="zip_runtime", tools=[tool], delegation={})
    assert _spec(method="zip_runtime", tools=[tool]).tools[0].name == name


def test_fixed_tool_sets_never_carry_a_delegation_tool_name():
    """strands_tools, sandbox_tools and the toolkits are closed sets: none can clash."""
    fixed = {*STRANDS_TOOLS, *get_args(SandboxTool), *_RESERVED_TOOL_NAMES}
    fixed |= set(toolkit_tool_names(list(get_args(Toolkit))))
    assert not fixed & set(DELEGATION_TOOL_NAMES)
