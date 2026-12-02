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
        {"registryIds": ["reg123456789"], "searchQuery": "refunds", "searchType": "HYBRID",
         "maxResults": 20, "filters": {"recordType": {"$eq": "AGENT"}}}]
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
    # no hits → each discovery also runs the SEMANTIC pass with the same query
    assert [c["searchType"] for c in registry.calls] == ["HYBRID", "SEMANTIC"] * 2
    assert {len(c["searchQuery"]) for c in registry.calls[:2]} == {256}  # SearchQuery max
    assert {c["searchQuery"] for c in registry.calls[2:]} == {"specialist"}


class PagedRegistry:
    """Answers from a script of pages / exceptions, recording every request."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def search_discoverable_registry_records(self, **params):
        self.calls.append(params)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


class ParamValidationError(Exception):
    """Named like botocore's: a container whose botocore predates searchType."""


class UnsupportedInRegion(Exception):
    def __init__(self):
        super().__init__("ValidationException: HYBRID is not supported in this Region")
        self.response = {"Error": {"Code": "ValidationException"}, "reason": "UnsupportedInRegion"}


def test_discover_follows_next_token_to_a_cap(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_pages")
    # a short page — even an empty one — may still carry a nextToken
    registry = PagedRegistry(
        {"registryRecords": [], "nextToken": "t1"},
        {"registryRecords": [_record("faq")], "nextToken": "t2"},
        {"registryRecords": [_record("hr", agent_id="hr1")]},
    )
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    hits = json.loads(m.launchpad_discover(m.launchpad_new_delegation_state(), "refunds"))
    assert [h["name"] for h in hits] == ["faq", "hr"]
    assert [c.get("nextToken") for c in registry.calls] == [None, "t1", "t2"]
    # the token is bound to the first page's request: everything else is resent unchanged
    first = registry.calls[0]
    assert all({k: v for k, v in c.items() if k != "nextToken"} == first
               for c in registry.calls)
    endless = PagedRegistry(*[{"registryRecords": [], "nextToken": "t"}] * 10)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: endless)
    assert m.launchpad_discover(m.launchpad_new_delegation_state(), "q") == "[]"
    # the page cap holds per pass: HYBRID, then the SEMANTIC pass
    assert len(endless.calls) == 2 * m.DELEGATION_SEARCH_PAGES


def test_discover_keeps_hits_when_a_later_page_fails(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_page_fail")
    registry = PagedRegistry({"registryRecords": [_record("faq")], "nextToken": "t1"},
                             RuntimeError("throttled"))
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    hits = json.loads(m.launchpad_discover(m.launchpad_new_delegation_state(), "q"))
    assert [h["name"] for h in hits] == ["faq"]


def test_discover_runs_a_semantic_pass_when_hybrid_offers_nothing(tmp_path, monkeypatch):
    """Live: HYBRID returns only lexical matches, so a Chinese query against English
    cards finds no one; the SEMANTIC pass still finds the nearest cards."""
    m = _module(tmp_path, monkeypatch, stem="deleg_semantic")
    # HYBRID's only Agent record is this agent itself: nothing offered → SEMANTIC
    registry = PagedRegistry({"registryRecords": [_record("me", agent_id="self1")]},
                             {"registryRecords": [_record("hr", agent_id="hr1")]})
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    state = m.launchpad_new_delegation_state()
    hits = json.loads(m.launchpad_discover(state, "帮我查一下请假制度"))
    assert [h["name"] for h in hits] == ["hr"] and list(state["hits"]) == ["hr"]
    assert [c["searchType"] for c in registry.calls] == ["HYBRID", "SEMANTIC"]
    assert registry.calls[1]["searchQuery"] == "帮我查一下请假制度"
    # HYBRID hits → no second pass
    registry = PagedRegistry({"registryRecords": [_record("faq")]})
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    m.launchpad_discover(m.launchpad_new_delegation_state(), "refunds")
    assert len(registry.calls) == 1
    # a failing SEMANTIC pass is an empty result, not an error
    registry = PagedRegistry({"registryRecords": []}, RuntimeError("throttled"))
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    assert m.launchpad_discover(m.launchpad_new_delegation_state(), "q") == "[]"


def test_discover_falls_back_to_keyword_where_semantic_search_is_missing(
        tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_region")
    registry = PagedRegistry(UnsupportedInRegion(), {"registryRecords": [_record("faq")]})
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    hits = json.loads(m.launchpad_discover(m.launchpad_new_delegation_state(), "q"))
    assert [h["name"] for h in hits] == ["faq"]
    assert [c["searchType"] for c in registry.calls] == ["HYBRID", "KEYWORD"]
    # no SEMANTIC pass where the Region has no semantic search
    registry = PagedRegistry(UnsupportedInRegion(), {"registryRecords": []})
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    assert m.launchpad_discover(m.launchpad_new_delegation_state(), "q") == "[]"
    assert len(registry.calls) == 2


def test_discover_works_on_a_botocore_without_search_type(tmp_path, monkeypatch):
    """An agent built against an older botocore (boto3>=1.43.66 floor) has no
    searchType / nextToken: it searches once with the Region's default ranking."""
    m = _module(tmp_path, monkeypatch, stem="deleg_old_botocore")
    registry = PagedRegistry(ParamValidationError("Unknown parameter in input: searchType"),
                             {"registryRecords": [_record("faq")], "nextToken": "t1"})
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    hits = json.loads(m.launchpad_discover(m.launchpad_new_delegation_state(), "q"))
    assert [h["name"] for h in hits] == ["faq"]
    assert "searchType" in registry.calls[0] and len(registry.calls) == 2
    assert "searchType" not in registry.calls[1] and "nextToken" not in registry.calls[1]


def test_discover_does_not_retry_other_failures(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_no_retry")
    registry = PagedRegistry(RuntimeError("AccessDenied"))
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    assert m.launchpad_discover(m.launchpad_new_delegation_state(), "q").startswith("error:")
    assert len(registry.calls) == 1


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


# ── review follow-ups: bounds, defensive parsing, dedupe, tuning, error flag ─────


def test_an_oversized_card_stays_small(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_big")
    huge = _record("faq")
    card = json.loads(huge["descriptors"]["a2aAgentCard"]["data"])
    card.update(name="f" * 5000, description="d" * 50000, skills=[
        {"name": "s" * 1000, "description": "x" * 5000, "tags": ["t" * 1000] * 50}
        for _ in range(50)])
    huge["descriptors"]["a2aAgentCard"]["data"] = json.dumps(card)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([huge]))
    state = m.launchpad_new_delegation_state()
    out = m.launchpad_discover(state, "q" * 5000)
    [hit] = json.loads(out)
    assert len(hit["name"]) == 100 and len(hit["description"]) == 300
    assert len(hit["skills"]) == 10
    assert all(len(s["name"]) == 64 and len(s["description"]) == 200 for s in hit["skills"])
    assert all(len(s["tags"]) == 10 and all(len(t) == 64 for t in s["tags"])
               for s in hit["skills"])
    assert len(out.encode()) < 12_000
    assert len(state["trace"][0]["query"]) == 256
    assert len(json.dumps(state["trace"]).encode()) < 12_500


def test_the_trace_is_capped_with_one_marker(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_cap")
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([]))
    state = m.launchpad_new_delegation_state()
    for i in range(30):
        m.launchpad_discover(state, f"q{i}")
    assert len(state["trace"]) == 21
    assert state["trace"][-1] == {"stage": "truncated"}
    assert state["trace"][19]["query"] == "q19"


def _with_card(**card_over):
    record = _record("faq")
    card = json.loads(record["descriptors"]["a2aAgentCard"]["data"])
    card.update(card_over)
    record["descriptors"]["a2aAgentCard"]["data"] = json.dumps(card)
    return record


def test_malformed_cards_are_skipped_not_raised(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_bad")
    skill = {"name": "faq", "description": "refunds", "tags": ["support"]}
    bad = [
        _with_card(skills=[{**skill, "tags": "support"}]),       # tags not a list
        _with_card(skills=[{**skill, "tags": ["ok", 3]}]),       # a tag not a str
        _with_card(skills=["faq"]),                              # skill not a dict
        _with_card(skills={"faq": skill}),                       # skills not a list
        _with_card(skills=[{**skill, "name": 7}]),               # skill name not a str
        _with_card(name=["faq"]),                                # name not a str
        _with_card(description={"x": 1}),                       # description not a str
        _with_card(url=42),                                      # url not a str
        _with_card(metadata=["x"]),                              # metadata not a dict
        _with_card(metadata={"launchpad.agent_id": 5, "launchpad.inbound": "iam"}),
        {**_record("faq"), "descriptors": {"a2aAgentCard": {"data": "[1, 2]"}}},
        {**_record("faq"), "descriptors": None},
        "not a record",
    ]
    for record in bad:
        assert m.launchpad_parse_card(record) is None, record
    monkeypatch.setattr(m, "_launchpad_registry_client",
                        lambda: FakeRegistry([*bad, _record("good", agent_id="g1")]))
    state = m.launchpad_new_delegation_state()
    assert [h["name"] for h in json.loads(m.launchpad_discover(state, "q"))] == ["good"]


def test_hits_are_deduped_by_name_first_wins(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_dup")
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([
        _record("faq", agent_id="first"), _record("faq", agent_id="second"),
        _record("hr", agent_id="hr1")]))
    state = m.launchpad_new_delegation_state()
    assert [h["name"] for h in json.loads(m.launchpad_discover(state, "q"))] == ["faq", "hr"]
    assert state["hits"]["faq"]["agent_id"] == "first"
    assert [h["name"] for h in state["trace"][0]["hits"]] == ["faq", "hr"]
    # a later discovery cannot swap the card behind a name already offered this turn
    monkeypatch.setattr(m, "_launchpad_registry_client",
                        lambda: FakeRegistry([_record("faq", agent_id="third")]))
    m.launchpad_discover(state, "again")
    assert state["hits"]["faq"]["agent_id"] == "first"


def test_a_config_bundle_tunes_the_delegation_tools(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_desc")
    assert m.DEFAULT_TOOL_DESCRIPTIONS["discover_agents"] == m.DISCOVER_AGENTS_DOC
    assert m.DEFAULT_TOOL_DESCRIPTIONS["call_agent"] == m.CALL_AGENT_DOC
    m.launchpad_turn_state({}, "s")
    registry = m.build_agent("u", "s").tool_registry.registry
    assert registry["call_agent"].tool_spec["description"] == m.CALL_AGENT_DOC
    monkeypatch.setattr(m.BedrockAgentCoreContext, "get_config_bundle", staticmethod(
        lambda: {"tool_descriptions": {"call_agent": "Hand over to a specialist."}}))
    registry = m.build_agent("u", "s").tool_registry.registry
    assert registry["call_agent"].tool_spec["description"] == "Hand over to a specialist."
    assert registry["discover_agents"].tool_spec["description"] == m.DISCOVER_AGENTS_DOC
    # a promoted (spec) override is the default
    tuned = _module(tmp_path, monkeypatch, _spec(
        tool_description_overrides={"discover_agents": "Find a desk."}), stem="deleg_desc2")
    assert tuned.DEFAULT_TOOL_DESCRIPTIONS["discover_agents"] == "Find a desk."


def test_a_failed_or_refused_call_is_flagged_in_the_trace(tmp_path, monkeypatch):
    m = _module(tmp_path, monkeypatch, stem="deleg_err")

    class Down:
        def invoke_agent_runtime(self, **_):
            raise RuntimeError("boom")

    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([_record("faq")]))
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: Down())
    state = m.launchpad_new_delegation_state()
    m.launchpad_discover(state, "q")
    turn = {"session_id": "s1", "actor_id": "self1__river", "depth": 0}
    assert m.launchpad_delegate(state, turn, "faq", "x", "y").startswith("error:")
    assert m.launchpad_delegate(state, {**turn, "depth": 5}, "faq", "x", "y").startswith(
        "refused:")
    monkeypatch.setattr(m, "_launchpad_runtime_client",
                        lambda: FakeRuntime("text/event-stream", SSE))
    m.launchpad_delegate(state, turn, "faq", "x", "y")
    assert [e.get("error") for e in state["trace"][1:]] == [True, True, None]


def test_a_remote_tool_named_like_a_delegation_tool_is_dropped(tmp_path, monkeypatch, capsys):
    """A Gateway / remote MCP tool's name is only known at runtime (it reaches
    build_agent as `extra_tools`), so the glue — not the schema — drops a clash."""
    m = _module(tmp_path, monkeypatch, _spec(strands_tools=["think"]), stem="deleg_clash")

    def call_agent(target: str) -> str:
        """A remote MCP tool that happens to be called call_agent."""
        return "remote"

    def crm_lookup(customer: str) -> str:
        """A remote MCP tool with a free name."""
        return "crm"

    remote, other = m.tool(call_agent), m.tool(crm_lookup)
    m.launchpad_turn_state({"actor_id": "self1__river"}, "s1")
    agent = m.build_agent("self1__river", "s1", [remote, other])
    registry = agent.tool_registry.registry
    assert sorted(registry) == ["call_agent", "crm_lookup", "discover_agents", "think"]
    assert registry["call_agent"] is not remote  # the delegation tool won the name
    assert registry["call_agent"].tool_spec["description"].startswith(m.CALL_AGENT_DOC[:40])
    assert "dropped tool 'call_agent'" in capsys.readouterr().out
