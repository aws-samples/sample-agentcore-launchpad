"""Platform-owned runtime environment injection (memory + shared Gateway)."""

from app.deployer.environment import runtime_environment
from app.schemas.agent import AgentSpec, MemoryConfig, ToolRef
from app.services.gateway_bootstrap import GATEWAY_SCOPE
from app.templates.gateway_support import provider_name

RESOURCES = {
    "memory_id": "launchpad_memory-abc123",
    "gateway_url": "https://launchpad-gw-x.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp",
    "oauth_provider_arn": (
        "arn:aws:bedrock-agentcore:us-west-2:111122223333:token-vault/default/"
        "oauth2credentialprovider/launchpad-gw-m2m"
    ),
}

PLAIN = AgentSpec(name="env-plain", method="zip_runtime", system_prompt="hi")
GATEWAY = PLAIN.model_copy(
    update={"tools": [ToolRef(type="gateway", name="launchpad-gw")]}
)


def test_plain_spec_gets_only_the_memory_id():
    """Regression for every existing agent: no gateway ToolRef ⇒ no new keys."""
    assert runtime_environment(PLAIN, RESOURCES) == {
        "LAUNCHPAD_MEMORY_ID": "launchpad_memory-abc123"
    }


def test_memory_disabled_spec_gets_nothing():
    spec = PLAIN.model_copy(
        update={"memory": MemoryConfig(short_term=False, long_term=False)}
    )
    assert runtime_environment(spec, RESOURCES) == {}


def test_a_spec_pinned_memory_overrides_the_workspace_default():
    spec = PLAIN.model_copy(
        update={"memory": MemoryConfig(short_term=True, memory_id="team_notes-XYZ789")}
    )
    assert runtime_environment(spec, RESOURCES) == {
        "LAUNCHPAD_MEMORY_ID": "team_notes-XYZ789"
    }
    # the pin also works before bootstrap has recorded a workspace memory
    assert runtime_environment(spec, {}) == {"LAUNCHPAD_MEMORY_ID": "team_notes-XYZ789"}


def test_gateway_spec_gets_url_provider_and_scope():
    env = runtime_environment(GATEWAY, RESOURCES)
    assert env["LAUNCHPAD_GATEWAY_URL"] == RESOURCES["gateway_url"]
    # the token exchange takes the provider NAME; it is derived from the ARN so
    # the two can never disagree
    assert env["LAUNCHPAD_GATEWAY_PROVIDER"] == "launchpad-gw-m2m"
    assert env["LAUNCHPAD_GATEWAY_SCOPE"] == GATEWAY_SCOPE
    assert "LAUNCHPAD_WORKLOAD_NAME" not in env  # unknown until the runtime exists


def test_workload_name_is_injected_when_known():
    env = runtime_environment(GATEWAY, RESOURCES, workload_name="wl-runtime-abc")
    assert env["LAUNCHPAD_WORKLOAD_NAME"] == "wl-runtime-abc"


def test_unbootstrapped_resources_leave_the_agent_gateway_less():
    """Half-set env would look configured and fail auth confusingly; absent env
    makes the generated client skip the gateway and keep its own tools."""
    assert runtime_environment(GATEWAY, {}) == {}
    assert runtime_environment(GATEWAY, {"gateway_url": "https://gw/mcp"}) == {}
    assert runtime_environment(GATEWAY, {"oauth_provider_arn": "x/prov"}) == {}


def test_user_env_is_preserved_and_platform_keys_win():
    spec = GATEWAY.model_copy(update={"env": {"MY_FLAG": "1"}})
    env = runtime_environment(spec, RESOURCES)
    assert env["MY_FLAG"] == "1"
    assert env["LAUNCHPAD_GATEWAY_PROVIDER"] == "launchpad-gw-m2m"


def test_mcp_and_kb_specs_do_not_get_gateway_env():
    """The shared-Gateway client is narrower than agent_iam._uses_gateway(): a
    remote MCP server is a different transport, and harness KBs ride the KB
    gateway, so neither should be handed launchpad-gw credentials."""
    remote = PLAIN.model_copy(
        update={"tools": [ToolRef(type="mcp", name="deepwiki",
                                 config={"url": "https://mcp.deepwiki.com/mcp"})]}
    )
    assert "LAUNCHPAD_GATEWAY_URL" not in runtime_environment(remote, RESOURCES)


def test_provider_name_handles_a_missing_arn():
    assert provider_name({}) == ""
    assert provider_name({"oauth_provider_arn": ""}) == ""


# --- runtimeUserId gating ---------------------------------------------------


def test_runtime_user_id_only_for_gateway_specs():
    """Supplying runtimeUserId is what makes the Runtime inject a workload token.
    Every other agent's invoke call must stay byte-identical to today's."""
    from app.templates.gateway_support import runtime_user_id

    assert runtime_user_id(PLAIN.model_dump(), "river") is None
    assert runtime_user_id({"tools": []}, "river") is None
    assert runtime_user_id(None, "river") is None
    assert runtime_user_id(GATEWAY.model_dump(), "river") == "river"
    # a remote MCP server is a different transport — no workload token needed
    assert runtime_user_id({"tools": [{"type": "mcp", "name": "deepwiki"}]}) is None
    # a foreign/discovered spec that would not validate as an AgentSpec is fine
    assert runtime_user_id({"tools": "not-a-list", "junk": 1}) is None
    # bounded and never empty (the API requires 1-1024 chars)
    assert runtime_user_id(GATEWAY.model_dump(), "") == "default"
    assert len(runtime_user_id(GATEWAY.model_dump(), "u" * 2000)) == 1024


def test_invoke_params_omit_runtime_user_id_unless_given():
    from app.services.agentcore.runtime import _runtime_invoke_params

    without = _runtime_invoke_params("arn:a", "hi", "s" * 33, "river", None)
    assert "runtimeUserId" not in without
    with_user = _runtime_invoke_params("arn:a", "hi", "s" * 33, "river", None, "river")
    assert with_user["runtimeUserId"] == "river"
    # everything else is unchanged, so a non-gateway agent's call is identical
    assert {k: v for k, v in with_user.items() if k != "runtimeUserId"} == without


def test_invoke_payload_carries_gateway_user_token_only_when_given():
    import json

    from app.services.agentcore.runtime import _runtime_invoke_params

    base = _runtime_invoke_params("arn:a", "hi", "s" * 33, "agent__demo", None)
    assert json.loads(base["payload"]) == {
        "prompt": "hi",
        "actor_id": "agent__demo",
    }
    authenticated = _runtime_invoke_params(
        "arn:a",
        "hi",
        "s" * 33,
        "agent__demo",
        None,
        "demo",
        "user-jwt",
    )
    assert authenticated["runtimeUserId"] == "demo"
    assert json.loads(authenticated["payload"]) == {
        "prompt": "hi",
        "actor_id": "agent__demo",
        "gateway_access_token": "user-jwt",
    }


def test_gateway_tool_filter_is_target_scoped_per_record():
    spec = PLAIN.model_copy(update={"tools": [
        ToolRef(type="gateway", name="hr-database",
                config={"record_id": "r1", "gateway_id": "g",
                        "tools": ["hr-database___get_employee"]}),
        ToolRef(type="gateway", name="office-facts", config={"record_id": "r2", "gateway_id": "g"}),
    ]})
    env = runtime_environment(spec, RESOURCES)
    assert env["LAUNCHPAD_GATEWAY_TOOLS"] == "hr-database___get_employee,office-facts___*"


# --- Delegation / agent tools (ADR-0001, ADR-0002) ---------------------------

DELEGATION_KEYS = {"LAUNCHPAD_AGENT_ID", "LAUNCHPAD_REGISTRY_ID", "LAUNCHPAD_DELEGATION_PROJECT"}


def _sb_spec(**over) -> AgentSpec:
    return AgentSpec(**{"name": "router", "method": "zip_runtime", "system_prompt": "r",
                        "model_id": "global.anthropic.claude-sonnet-4-5-v1:0", **over})


def test_delegation_env():
    env = runtime_environment(_sb_spec(delegation={}), {"registry_id": "reg123456789"},
                              agent_id="ag1")
    assert env["LAUNCHPAD_AGENT_ID"] == "ag1"
    assert env["LAUNCHPAD_REGISTRY_ID"] == "reg123456789"
    assert env["LAUNCHPAD_DELEGATION_PROJECT"] == ""


def test_plain_spec_gets_none_of_the_delegation_keys():
    env = runtime_environment(_sb_spec(), {"registry_id": "reg123456789"}, agent_id="ag1")
    assert not DELEGATION_KEYS & set(env)


def test_agent_tools_spec_gets_only_the_agent_id():
    spec = _sb_spec(agent_tools=[{"agent_id": "a1", "tool_name": "ask_helper",
                                  "description": "Ask the helper agent."}])
    env = runtime_environment(spec, {"registry_id": "reg123456789"}, agent_id="ag1")
    assert env["LAUNCHPAD_AGENT_ID"] == "ag1"
    assert not {"LAUNCHPAD_REGISTRY_ID", "LAUNCHPAD_DELEGATION_PROJECT"} & set(env)


def test_delegation_without_a_known_agent_id_omits_it():
    """A canary candidate builds its env without an agent id (canary_infra)."""
    env = runtime_environment(_sb_spec(delegation={}), {})
    assert "LAUNCHPAD_AGENT_ID" not in env
    # an unbootstrapped / registry-denied workspace: discovery sees an empty id
    assert env["LAUNCHPAD_REGISTRY_ID"] == ""


def test_delegation_project_is_set_for_an_isolated_project(monkeypatch):
    from app.core.project_scope import project_context
    from app.services import project_telemetry

    monkeypatch.setattr(project_telemetry, "attributed", lambda pid: pid == "p1")
    with project_context("p1"):
        env = runtime_environment(_sb_spec(delegation={}), {"registry_id": "reg1"},
                                  agent_id="ag1")
    assert env["LAUNCHPAD_DELEGATION_PROJECT"] == "p1"


def test_delegation_project_is_empty_for_a_shared_project(monkeypatch):
    from app.core.project_scope import project_context
    from app.services import project_telemetry

    monkeypatch.setattr(project_telemetry, "attributed", lambda pid: False)
    with project_context("p1"):
        env = runtime_environment(_sb_spec(delegation={}), {"registry_id": "reg1"},
                                  agent_id="ag1")
    assert env["LAUNCHPAD_DELEGATION_PROJECT"] == ""
