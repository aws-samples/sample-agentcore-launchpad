"""Delegation in the Claude Agent SDK (container) template: render, turn, tools, trace."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.agent import AgentSpec
from app.templates.claude_sdk_agent import render_main_py
from app.templates.delegation_support import DELEGATION_PROMPT_SECTION
from tests import claude_sdk_snapshots as snap
from tests.test_claude_sdk_template import _import_rendered, collect_async
from tests.test_delegation_strands import RT, FakeRegistry, _record
from tests.test_strands_builder_sb2 import SSE, FakeRuntime


def _spec(**over):
    return AgentSpec(**{"name": "router", "method": "container", "system_prompt": "Route.",
                        "delegation": {}, **over})


def _load(spec, tmp_path: Path, monkeypatch, stem: str):
    monkeypatch.setenv("LAUNCHPAD_AGENT_ID", "self1")
    monkeypatch.setenv("LAUNCHPAD_REGISTRY_ID", "reg123456789")
    monkeypatch.setenv("LAUNCHPAD_DELEGATION_PROJECT", "")
    return _import_rendered(spec, tmp_path, monkeypatch, stem)


@pytest.fixture
def rendered_delegation_module(tmp_path: Path, monkeypatch):
    return _load(_spec(), tmp_path, monkeypatch, "rendered_claude_delegation_main")


# ── render ───────────────────────────────────────────────────────────────────────


def test_render_allows_and_includes_the_delegation_server():
    src = render_main_py(_spec())
    assert "ALLOWED_TOOLS: list[str] = ['Task', 'mcp__launchpad_delegation']" in src
    assert "def launchpad_discover" in src and "def _delegation_mcp_servers" in src
    assert "def launchpad_invoke_agent" in src  # the call core rides along
    assert "__LAUNCHPAD_" not in src
    assert repr("Route." + DELEGATION_PROMPT_SECTION) in src
    compile(src, "main.py", "exec")


def test_render_with_delegation_and_everything_else_compiles():
    spec = _spec(
        skills=["s3://bkt/skills/web-analyzer/"],
        knowledge_bases=[{"kb_id": "KB111", "name": "fund-docs", "description": "PDFs"}],
        tools=[{"type": "mcp", "name": "deepwiki",
                "config": {"url": "https://mcp.deepwiki.com/mcp"}}],
    )
    src = render_main_py(spec)
    assert ("ALLOWED_TOOLS: list[str] = ['Task', 'Skill', 'mcp__deepwiki', "
            "'mcp__launchpad_kb', 'mcp__launchpad_delegation']") in src
    compile(src, "main.py", "exec")


def test_plain_container_renders_without_it():
    src = render_main_py(AgentSpec(name="plain-agent", method="container", system_prompt="r"))
    assert "launchpad_delegation" not in src and "launchpad_invoke_agent" not in src
    assert "delegation" not in src.lower()
    compile(src, "main.py", "exec")


@pytest.mark.parametrize("key", sorted(snap.CONTAINER_SPECS))
def test_container_specs_without_delegation_render_byte_identical(key):
    spec = snap.CONTAINER_SPECS[key]
    assert render_main_py(spec) == snap.fixture_path(key).read_text(encoding="utf-8")


# ── the turn ─────────────────────────────────────────────────────────────────────


def test_turn_servers_and_trace(rendered_delegation_module):
    m = rendered_delegation_module
    turn = m._new_turn({"actor_id": "self1__river", "agent_tool_depth": 1}, "s1")
    assert turn == {"session_id": "s1", "actor_id": "self1__river", "depth": 1, "user": ""}
    # the platform-authenticated user, when the platform sent one
    assert m._new_turn({"launchpad_user": " river "}, "s1")["user"] == "river"
    assert m._new_turn({"launchpad_user": 7}, "s1")["user"] == ""
    servers = m._turn_mcp_servers(turn)
    assert list(servers) == ["launchpad_delegation"]
    assert servers["launchpad_delegation"]["type"] == "sdk"
    assert m._turn_complete_extras(turn) == {}  # nothing delegated yet
    turn["delegation"]["trace"].append({"stage": "discover", "query": "q", "hits": []})
    assert m._turn_complete_extras(turn) == {"delegation_trace": turn["delegation"]["trace"]}
    assert m._turn_mcp_servers(None) == {} and m._turn_complete_extras(None) == {}


@pytest.mark.parametrize("depth,expected", [
    (None, 0), (0, 0), (2, 2), ("2", 2), (-3, 0), ("x", 0), ([1], 0),
])
def test_new_turn_parses_the_depth(rendered_delegation_module, depth, expected):
    payload = {"actor_id": " river "} if depth is None else {"agent_tool_depth": depth}
    turn = rendered_delegation_module._new_turn(payload, "s")
    assert turn["depth"] == expected
    assert turn["actor_id"] == ("river" if depth is None else "")


def test_the_specialist_runtime_user_is_the_platform_user(rendered_delegation_module,
                                                          monkeypatch):
    m = rendered_delegation_module
    runtime = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: runtime)
    target = {"name": "faq", "agent_id": "faq1", "kind": "runtime", "arn": RT,
              "protocol": "http", "runtime_user": True}
    for payload in ({"actor_id": "self1__alice", "launchpad_user": "bob"},
                    {"actor_id": "self1__alice"}):
        m.launchpad_invoke_agent(target, "x", m._new_turn(payload, "s1"))
    assert [c["runtimeUserId"] for c in runtime.calls] == ["bob", "self1__alice"]
    assert [json.loads(c["payload"])["actor_id"] for c in runtime.calls] == [
        "faq1__alice", "faq1__alice"]


def test_build_options_mounts_the_server_only_inside_a_turn(rendered_delegation_module):
    m = rendered_delegation_module
    assert "launchpad_delegation" not in (m.build_options().mcp_servers or {})
    turn = m._new_turn({}, "s")
    m._LAUNCHPAD_DELEGATION_TURN.set(turn)
    try:
        options = m.build_options()
    finally:
        m._LAUNCHPAD_DELEGATION_TURN.set(None)
    assert list(options.mcp_servers) == ["launchpad_delegation"]
    assert "mcp__launchpad_delegation" in options.allowed_tools
    assert "delegation" in turn


def test_a_plain_container_mounts_no_delegation_server(tmp_path, monkeypatch):
    m = _import_rendered(AgentSpec(name="plain-agent", method="container", system_prompt="r"),
                         tmp_path, monkeypatch, "rendered_claude_plain_main")
    assert not hasattr(m, "_turn_mcp_servers")
    assert m.build_options().mcp_servers in ({}, None)
    assert m.ALLOWED_TOOLS == ["Task"]


# ── the tools ────────────────────────────────────────────────────────────────────


def test_discover_then_call_through_the_sdk_tool_handlers(rendered_delegation_module,
                                                          monkeypatch):
    m = rendered_delegation_module
    registry = FakeRegistry([_record("faq")])
    runtime = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: registry)
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: runtime)
    turn = m._new_turn({"actor_id": "self1__river", "agent_tool_depth": 1,
                        "launchpad_user": "river"}, "s1")
    state = m.launchpad_new_delegation_state()
    tools = {t.name: t for t in m._delegation_tools(state, turn)}
    assert sorted(tools) == ["call_agent", "discover_agents"]
    assert tools["discover_agents"].description == m.DISCOVER_AGENTS_DOC
    assert tools["call_agent"].description == m.CALL_AGENT_DOC

    found = asyncio.run(tools["discover_agents"].handler({"query": "refunds"}))
    hits = json.loads(found["content"][0]["text"])
    assert [h["name"] for h in hits] == ["faq"] and "arn" not in hits[0]
    reply = asyncio.run(tools["call_agent"].handler(
        {"agent_name": "faq", "message": "refund policy?", "reason": "faq card matches"}))
    assert reply == {"content": [{"type": "text", "text": "Paris is sunny."}]}

    call = runtime.calls[0]
    assert call["agentRuntimeArn"] == RT
    payload = json.loads(call["payload"])
    assert payload["actor_id"] == "faq1__river"  # the Specialist's own memory scope
    assert payload["agent_tool_depth"] == 2  # the hop counter travels on
    assert payload["launchpad_user"] == "river"  # and so does the platform's user
    assert [e["stage"] for e in state["trace"]] == ["discover", "invoke"]
    turn["delegation"] = state
    assert m._turn_complete_extras(turn) == {"delegation_trace": state["trace"]}
    # a name the model invents is never called
    unknown = asyncio.run(tools["call_agent"].handler(
        {"agent_name": RT, "message": "x", "reason": "y"}))
    assert unknown["content"][0]["text"].startswith("unknown agent")
    assert len(runtime.calls) == 1


def test_the_trace_rides_the_complete_event(rendered_delegation_module, monkeypatch):
    m = rendered_delegation_module
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([_record("faq")]))
    seen: dict = {}

    async def fake_query_events(prompt, memory, outcome, session_id):
        options = m.build_options(memory)
        seen["servers"] = list(options.mcp_servers)
        turn = m._LAUNCHPAD_DELEGATION_TURN.get()
        seen["turn"] = {k: turn[k] for k in ("session_id", "actor_id", "depth")}
        if "refund" in prompt:  # what the model calling discover_agents leaves behind
            m.launchpad_discover(turn["delegation"], "refunds")
        outcome.result = "done"
        yield {"event": "delta", "text": "done"}

    monkeypatch.setattr(m, "_query_events", fake_query_events)
    out = asyncio.run(collect_async(m.invoke(
        {"prompt": "refunds?", "actor_id": "self1__river", "agent_tool_depth": 1},
        SimpleNamespace(session_id="session-one"))))
    assert seen["servers"] == ["launchpad_delegation"]
    assert seen["turn"] == {"session_id": "session-one", "actor_id": "self1__river", "depth": 1}
    assert out[-1]["event"] == "complete" and out[-1]["result"] == "done"
    assert out[-1]["delegation_trace"][0]["stage"] == "discover"
    assert out[-1]["delegation_trace"][0]["hits"][0]["name"] == "faq"
    # a turn that never delegates carries no trace key
    out = asyncio.run(collect_async(m.invoke({"prompt": "hi"}, SimpleNamespace(session_id="s2"))))
    assert out[-1] == {"event": "complete", "result": "done", "usage": {}}


def test_call_agent_refuses_past_the_depth_limit(rendered_delegation_module, monkeypatch):
    m = rendered_delegation_module
    runtime = FakeRuntime("text/event-stream", SSE)
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([_record("faq")]))
    monkeypatch.setattr(m, "_launchpad_runtime_client", lambda: runtime)
    turn = m._new_turn({"actor_id": "self1__river", "agent_tool_depth": 2}, "s1")
    state = m.launchpad_new_delegation_state()
    tools = {t.name: t for t in m._delegation_tools(state, turn)}
    asyncio.run(tools["discover_agents"].handler({"query": "refunds"}))
    reply = asyncio.run(tools["call_agent"].handler(
        {"agent_name": "faq", "message": "refund policy?", "reason": "faq card matches"}))
    text = reply["content"][0]["text"]
    assert text.startswith("refused: agents calling agents stops at depth 3")
    assert runtime.calls == []
    invoke = state["trace"][-1]
    assert invoke["stage"] == "invoke" and invoke["target"] == "faq"
    assert invoke["error"] is True


def test_concurrent_invokes_keep_their_own_turn_and_trace(rendered_delegation_module,
                                                         monkeypatch):
    """Two turns in flight at once on one runtime: the ContextVar is per producer task,
    so neither sees the other's depth, state or trace."""
    m = rendered_delegation_module
    monkeypatch.setattr(m, "_launchpad_registry_client", lambda: FakeRegistry([_record("faq")]))
    real_heartbeat = m._events_with_heartbeat
    monkeypatch.setattr(m, "_events_with_heartbeat",
                        lambda events: real_heartbeat(events, interval_s=0.01))
    seen: dict[str, dict] = {}

    async def fake_query_events(prompt, memory, outcome, session_id):
        m.build_options(memory)  # mounts this turn's server and state
        turn = m._LAUNCHPAD_DELEGATION_TURN.get()
        await asyncio.sleep(0.05)  # both turns are now in flight; heartbeats fire
        m.launchpad_discover(turn["delegation"], f"q-{prompt}")
        await asyncio.sleep(0.03)
        assert m._LAUNCHPAD_DELEGATION_TURN.get() is turn
        seen[prompt] = {"session_id": turn["session_id"], "depth": turn["depth"]}
        outcome.result = prompt
        yield {"event": "delta", "text": prompt}

    monkeypatch.setattr(m, "_query_events", fake_query_events)

    async def both():
        return await asyncio.gather(
            collect_async(m.invoke({"prompt": "one", "agent_tool_depth": 0},
                                   SimpleNamespace(session_id="s-one"))),
            collect_async(m.invoke({"prompt": "two", "agent_tool_depth": 1},
                                   SimpleNamespace(session_id="s-two"))),
        )

    one, two = asyncio.run(both())
    assert seen == {"one": {"session_id": "s-one", "depth": 0},
                    "two": {"session_id": "s-two", "depth": 1}}
    assert any(e["event"] == "heartbeat" for e in one + two)
    for prompt, out in (("one", one), ("two", two)):
        complete = out[-1]
        assert complete["event"] == "complete" and complete["result"] == prompt
        assert [e["query"] for e in complete["delegation_trace"]] == [f"q-{prompt}"]


# ── the reserved server name ─────────────────────────────────────────────────────


def test_a_delegating_container_refuses_the_reserved_server_name():
    with pytest.raises(ValueError, match="launchpad_delegation"):
        _spec(tools=[{"type": "mcp", "name": "launchpad_delegation",
                      "config": {"url": "https://x.example/mcp"}}])
    with pytest.raises(ValueError, match="launchpad_delegation"):
        _spec(env={"LAUNCHPAD_MCP_SERVERS": '{"launchpad_delegation": {"command": "x"}}'})
    # without Delegation the name is nobody's, and bad JSON is still tolerated
    AgentSpec(name="plain-agent", method="container", system_prompt="r",
              env={"LAUNCHPAD_MCP_SERVERS": '{"launchpad_delegation": {"command": "x"}}'})
    _spec(env={"LAUNCHPAD_MCP_SERVERS": "{not json"})
