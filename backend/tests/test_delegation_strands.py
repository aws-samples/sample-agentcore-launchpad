"""Delegation in the Strands template: discovery filter, routing, trace, defaults."""

import json

from app.schemas.agent import AgentSpec
from app.templates.delegation_support import DELEGATION_PROMPT_SECTION
from app.templates.strands_agent import render_main_py
from tests.test_strands_builder_sb2 import SSE, FakeRuntime, ToolModel, _drain, _load

RT = "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/faq_ab12cd-XyZ0123456"
URL = ("https://bedrock-agentcore.us-east-1.amazonaws.com/runtimes/"
       "arn%3Aaws%3Abedrock-agentcore%3Aus-east-1%3A111122223333%3Aruntime%2Ffaq_ab12cd-XyZ0123456"
       "/invocations/")
HARNESS = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/hr_ab12cd-XyZ0123456"


def _spec(**over):
    return AgentSpec(**{"name": "router", "method": "zip_runtime", "system_prompt": "Route.",
                        "model_id": "m", "delegation": {}, **over})


def _record(name, *, agent_id="faq1", status="APPROVED", project=None, inbound="iam",
            transport="agentcore-http", method="zip_runtime", url=URL):
    meta = {"launchpad.method": method, "launchpad.transport": transport,
            "launchpad.inbound": inbound}
    if agent_id:
        meta["launchpad.agent_id"] = agent_id
    if project:
        meta["launchpad.project"] = project
    card = {"name": name, "description": f"{name} desk", "url": url,
            "skills": [{"name": "faq", "description": "refunds", "tags": ["support"]}],
            "metadata": meta}
    return {"name": name, "recordType": "AGENT", "status": status,
            "descriptors": {"a2aAgentCard": {"data": json.dumps(card)}}}


class FakeRegistry:
    def __init__(self, records):
        self.records, self.calls = records, []

    def search_discoverable_registry_records(self, **params):
        self.calls.append(params)
        return {"registryRecords": self.records}


def _module(tmp_path, monkeypatch, spec=None, stem="deleg", registry_id="reg123456789"):
    monkeypatch.setenv("LAUNCHPAD_AGENT_ID", "self1")
    monkeypatch.setenv("LAUNCHPAD_REGISTRY_ID", registry_id)
    monkeypatch.setenv("LAUNCHPAD_DELEGATION_PROJECT", "")
    return _load(spec or _spec(), tmp_path, monkeypatch, stem)


def test_offer_filter_fails_closed_and_scopes(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch)
    offered = [m.launchpad_parse_card(r) for r in [
        _record("faq"),
        _record("legacy", agent_id=None),             # no agent_id → never offered
        _record("me", agent_id="self1"),              # self
        _record("other-proj", project="p9"),          # another project
        _record("jwt-only", inbound="jwt"),           # cannot be signed for
        _record("draft", status="DRAFT"),
        {**_record("mcp"), "recordType": "MCP"},
        _record("no-arn", url="https://example.com/agent"),
        {**_record("broken"), "descriptors": {"a2aAgentCard": {"data": "{not json"}}},
    ]]
    names = [c["name"] for c in offered if c and m.launchpad_card_offered(c)]
    assert names == ["faq"]


def test_self_exclusion_is_by_agent_id_not_name(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_self")
    # a card named like this agent but with another id is a different agent
    assert m.launchpad_card_offered(m.launchpad_parse_card(_record("router")))
    assert not m.launchpad_card_offered(
        m.launchpad_parse_card(_record("renamed", agent_id="self1")))


def test_card_parsing_routes_harness_and_a2a(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_parse")
    card = m.launchpad_parse_card(_record("faq"))
    assert card["arn"] == RT and card["kind"] == "runtime" and card["protocol"] == "http"
    hr = m.launchpad_parse_card(_record("hr", agent_id="hr1", method="harness", url=HARNESS))
    assert hr["arn"] == HARNESS and hr["kind"] == "harness"
    a2a = m.launchpad_parse_card(_record("peer", transport="a2a-jsonrpc"))
    assert a2a["protocol"] == "a2a"


def test_project_scope_inside_an_isolated_project(tmp_path, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AGENT_ID", "self1")
    monkeypatch.setenv("LAUNCHPAD_REGISTRY_ID", "reg123456789")
    monkeypatch.setenv("LAUNCHPAD_DELEGATION_PROJECT", "p9")
    m = _load(_spec(), tmp_path, monkeypatch, "deleg_proj")
    assert m.launchpad_card_offered(m.launchpad_parse_card(_record("x", project="p9")))
    assert not m.launchpad_card_offered(m.launchpad_parse_card(_record("y")))
    assert not m.launchpad_card_offered(m.launchpad_parse_card(_record("z", project="p1")))


def test_allow_list_narrows(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, _spec(delegation={"allow": [{"agent_id": "hr1"}]}),
                stem="deleg_allow")
    assert not m.launchpad_card_offered(m.launchpad_parse_card(_record("faq")))
    assert m.launchpad_card_offered(m.launchpad_parse_card(_record("hr", agent_id="hr1")))


def test_only_delegation_tools_when_nothing_else(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_tools")
    m.launchpad_turn_state({"actor_id": "self1__river"}, "s1")
    agent = m.build_agent("self1__river", "s1")
    assert sorted(agent.tool_registry.registry) == ["call_agent", "discover_agents"]
    hybrid = _module(tmp_path, monkeypatch, _spec(toolkits=["hr_assistant"]), stem="deleg_hy")
    hybrid.launchpad_turn_state({}, "s")
    tools = set(hybrid.build_agent("u", "s").tool_registry.registry)
    assert {"call_agent", "discover_agents"} < tools
    assert "calculator" not in tools
    builder = _module(tmp_path, monkeypatch, _spec(strands_tools=["think"]), stem="deleg_st")
    builder.launchpad_turn_state({}, "s")
    assert sorted(builder.build_agent("u", "s").tool_registry.registry) == [
        "call_agent", "discover_agents", "think"]


def test_discover_then_call_traces_both_stages(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_route")
    registry = FakeRegistry([_record("faq")])
    runtime = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: runtime)
    state = m.launchpad_new_delegation_state()
    hits = json.loads(m.launchpad_discover(state, "refunds"))
    assert [h["name"] for h in hits] == ["faq"] and "arn" not in hits[0]
    assert registry.calls == [
        {"registryIds": ["reg123456789"], "searchQuery": "refunds", "maxResults": 20}]
    turn = {"session_id": "s1", "actor_id": "self1__river", "depth": 0}
    reply = m.launchpad_delegate(state, turn, "faq", "refund policy?", "faq card matches")
    assert reply == "Paris is sunny."
    call = runtime.calls[0]
    assert call["agentRuntimeArn"] == RT
    assert json.loads(call["payload"])["actor_id"] == "faq1__river"
    assert [e["stage"] for e in state["trace"]] == ["discover", "invoke"]
    assert state["trace"][1]["target"] == "faq" and state["trace"][1]["reason"]
    assert m.launchpad_delegate(state, turn, "nobody", "x", "y").startswith("unknown agent")


def test_call_agent_never_calls_a_model_supplied_target(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_arn")
    runtime = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([
        _record("faq"), _record("hidden", agent_id="h1", project="p9")]))
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: runtime)
    state = m.launchpad_new_delegation_state()
    turn = {"session_id": "s1", "actor_id": "self1__river", "depth": 0}
    # before any discovery nothing is callable, not even a real card's name
    assert m.launchpad_delegate(state, turn, "faq", "x", "y").startswith("unknown agent")
    m.launchpad_discover(state, "q")
    for name in (RT, "faq1", "hidden", "FAQ", " faq"):
        assert m.launchpad_delegate(state, turn, name, "x", "y").startswith("unknown agent")
    assert runtime.calls == []
    assert [e["stage"] for e in state["trace"]] == ["discover"]


def test_discover_fails_soft_without_a_registry(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_noreg", registry_id="")

    def boom():
        raise AssertionError("no AWS call without a registry")

    monkeypatch.setattr(m, "_launchpad_registry_client", boom)
    state = m.launchpad_new_delegation_state()
    out = m.launchpad_discover(state, "refunds")
    assert out.startswith("error:") and "registry" in out
    assert state["trace"] == [
        {"stage": "discover", "query": "refunds", "hits": [], "error": "no registry"}]


def test_discover_reports_a_failing_search(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_fail")

    class Down:
        def search_discoverable_registry_records(self, **_):
            raise RuntimeError("throttled")

    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: Down())
    state = m.launchpad_new_delegation_state()
    assert m.launchpad_discover(state, "q").startswith("error:")
    assert state["trace"][0]["error"] == "RuntimeError" and state["hits"] == {}


def test_discover_query_fits_the_api(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_q")
    registry = FakeRegistry([])
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    m.launchpad_discover(m.launchpad_new_delegation_state(), "x" * 1000)
    m.launchpad_discover(m.launchpad_new_delegation_state(), "")
    assert len(registry.calls[0]["searchQuery"]) == 256  # SearchQuery max length
    assert registry.calls[1]["searchQuery"] == "specialist"


def test_trace_rides_the_complete_event(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_turn")
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([_record("faq")]))
    monkeypatch.setattr(m, "build_model", lambda: ToolModel("discover_agents", {"query": "q"}))
    out = _drain(m.invoke({"prompt": "refunds?", "actor_id": "self1__river"}))
    assert out[-1]["event"] == "complete"
    assert out[-1]["delegation_trace"][0]["stage"] == "discover"
    assert out[-1]["delegation_trace"][0]["hits"][0]["name"] == "faq"
    # a turn that never delegates carries no trace key
    monkeypatch.setattr(m, "build_model", lambda: ToolModel())
    out = _drain(m.invoke({"prompt": "hi", "actor_id": "self1__river"}))
    assert out[-1]["event"] == "complete" and "delegation_trace" not in out[-1]


def test_prompt_section_and_plain_specs_unchanged():
    assert "discover_agents" in render_main_py(_spec())
    assert repr("Route." + DELEGATION_PROMPT_SECTION) in render_main_py(_spec())
    plain = AgentSpec(name="plain-agent", method="zip_runtime", system_prompt="r", model_id="m")
    assert "discover_agents" not in render_main_py(plain)
    assert "delegation" not in render_main_py(plain).lower()


def test_container_spec_with_delegation_is_not_refused_as_a_builder_field():
    spec = AgentSpec(name="claude-router", method="container", system_prompt="r", model_id="m",
                     delegation={})
    assert spec.delegation is not None
