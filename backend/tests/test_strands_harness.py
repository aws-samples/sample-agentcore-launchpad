"""HTTP ZIP harness opt-in. No credentials or inference required."""

import types

import pytest
from pydantic import ValidationError

from app.deployer.zip_runtime import _method_requirements
from app.schemas.agent import AgentSpec
from app.templates.strands_agent import render_main_py

BASE = {
    "name": "harness-check",
    "method": "zip_runtime",
    "model_id": "global.amazon.nova-2-lite-v1:0",
    "system_prompt": "Use the selected tools.",
}


def test_opt_in_selects_real_factory_and_pinned_dependency():
    default = AgentSpec(**BASE)
    assert "strands_harness" not in default.model_dump()
    assert "strands_harness" not in render_main_py(default)
    assert not any(r.startswith("strands-harness") for r in _method_requirements(default))
    opt_in = AgentSpec(**BASE, strands_harness=True)
    assert "strands-harness==0.8.0" in _method_requirements(opt_in)
    code = render_main_py(opt_in)
    compile(code, "main.py", "exec")
    assert "from strands_harness import create_harness" in code
    assert "return Agent(**kwargs)" not in code
    assert "or [calculator, current_utc_time]" not in code


@pytest.mark.parametrize(
    "overrides", [{"method": "harness"}, {"protocol": "a2a"}, {"code": "print(1)"}]
)
def test_no_fallback_to_a_different_agent(overrides):
    with pytest.raises(ValidationError):
        AgentSpec(**(BASE | overrides), strands_harness=True)


@pytest.mark.parametrize("tools", [[], ["current_time"], ["calculator", "current_time"]])
def test_installed_harness_adds_no_implicit_tools(monkeypatch, tools):
    pytest.importorskip("strands_harness")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("LAUNCHPAD_MEMORY_ID", raising=False)
    module = types.ModuleType("workshop_agent")
    module.__file__ = "main.py"
    spec = AgentSpec(**BASE, strands_harness=True, strands_tools=tools)
    exec(render_main_py(spec), module.__dict__)
    assert set(module.build_agent("tester", "test-session").tool_names) == set(tools)


@pytest.mark.parametrize(
    "value", ["    return Agent(**kwargs)", " or [calculator, current_utc_time]"]
)
def test_template_literals_survive_harness_render(value):
    spec = AgentSpec(**BASE, strands_harness=True, prompt_variables={"message": value})
    source = render_main_py(spec)
    compile(source, "main.py", "exec")
    assert repr(value) in source


def test_portable_selection():
    from app.services.marketplace import publishable_spec

    assert publishable_spec(AgentSpec(**BASE, strands_harness=True).model_dump())["strands_harness"]
