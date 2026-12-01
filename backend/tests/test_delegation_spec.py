"""Delegation (GLOSSARY.md) — where the spec field may sit."""

import pytest
from pydantic import ValidationError

from app.schemas.agent import AgentSpec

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
