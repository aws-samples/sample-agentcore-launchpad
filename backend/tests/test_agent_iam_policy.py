"""Per-agent execution-role derivation (T3).

The policy document is a pure function, so the contract is asserted in both
directions: a statement appears when the spec calls for it, and — the half that
actually delivers the isolation — is **absent** when it does not.

Nothing here proves a policy is sufficient. Only a live invoke does. See
implement.md's final section.
"""

import dataclasses

import pytest

from app.schemas.agent import AgentSpec
from app.services import agent_iam
from app.services.agent_iam import RoleContext

CTX = RoleContext(
    account_id="123456789012",
    region="us-west-2",
    artifacts_bucket="launchpad-artifacts-123456789012-us-west-2",
    ecr_repo_arn="arn:aws:ecr:us-west-2:123456789012:repository/launchpad-agents",
    memory_id="launchpad_memory-abc123",
)


def _spec(**over) -> AgentSpec:
    base = {"name": "probe", "method": "zip_runtime", "system_prompt": "p"}
    return AgentSpec(**{**base, **over})


def _sids(spec: AgentSpec) -> set[str]:
    return {s["Sid"] for s in agent_iam.policy_document(spec, CTX)["Statement"]}


def _statement(spec: AgentSpec, sid: str) -> dict:
    for statement in agent_iam.policy_document(spec, CTX)["Statement"]:
        if statement["Sid"] == sid:
            return statement
    raise AssertionError(f"{sid} not emitted for this spec: {sorted(_sids(spec))}")


# ─── naming ──────────────────────────────────────────────────────────────────

class TestRoleName:
    def test_ordinary_name(self):
        name = agent_iam.role_name_for("support-bot", "abcdef1234567890")
        assert name == "launchpad-agent-support-bot-abcdef12"

    def test_stays_within_the_iam_limit(self):
        name = agent_iam.role_name_for("x" * 300, "abcdef1234567890")
        assert len(name) <= 64

    def test_names_sharing_a_long_prefix_do_not_collide(self):
        """Truncating the name alone would map both of these to one role — the id
        suffix is what makes truncation safe."""
        stem = "a-very-long-agent-name-that-will-certainly-be-truncated"
        first = agent_iam.role_name_for(stem + "-one", "1111111111")
        second = agent_iam.role_name_for(stem + "-two", "2222222222")
        assert first != second

    def test_the_agent_id_is_visible_in_the_name(self):
        """So an operator reading the IAM console can map a role to a ledger row."""
        assert "deadbeef" in agent_iam.role_name_for("bot", "deadbeefcafe")

    def test_unsafe_characters_are_sanitised(self):
        name = agent_iam.role_name_for("my agent/v2!", "abcdef12")
        assert name == "launchpad-agent-my-agent-v2-abcdef12"

    def test_an_empty_name_still_yields_a_valid_role(self):
        assert agent_iam.role_name_for("", "abcdef12").startswith("launchpad-agent-")


# ─── model scoping ───────────────────────────────────────────────────────────

class TestModelResources:
    def test_a_profile_id_authorizes_both_the_profile_and_the_model(self):
        """Invoking a profile authorizes against the profile ARN *and* the
        foundation models it fronts; scoping to one fails at first invoke."""
        resources = agent_iam.model_resources("global.anthropic.claude-sonnet-5", CTX)
        assert "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5" in resources
        assert any("inference-profile/global.anthropic.claude-sonnet-5" in r for r in resources)

    @pytest.mark.parametrize("prefix", ["us.", "eu.", "apac."])
    def test_every_known_profile_prefix(self, prefix):
        resources = agent_iam.model_resources(f"{prefix}amazon.nova-2-lite-v1:0", CTX)
        assert any("inference-profile/" in r for r in resources)
        assert any(r.endswith("foundation-model/amazon.nova-2-lite-v1:0") for r in resources)

    def test_a_bare_foundation_model_id(self):
        assert agent_iam.model_resources("amazon.nova-2-lite-v1:0", CTX) == [
            "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0"
        ]

    def test_an_unrecognised_id_falls_back_rather_than_guessing(self):
        """Custom model ids are a first-class feature and the valid id space cannot
        be enumerated — narrowing a shape we do not understand would break the agent
        instead of protecting it."""
        assert agent_iam.model_resources("my-private-endpoint", CTX) == [
            "arn:aws:bedrock:*::foundation-model/*"
        ]

    def test_an_empty_id_does_not_produce_a_broken_arn(self):
        assert agent_iam.model_resources("", CTX) == ["*"]


class TestAllowedModelResources:
    """byoc `allowed_models`: the BedrockModels statement covers the UNION of the
    per-model resources — each entry still scoped to its exact id, no wildcard."""

    def _byoc(self, models, **over):
        return _spec(
            method="byoc", system_prompt="",
            byoc={"artifact_kind": "code_zip", "upload_id": "u1",
                  "allowed_models": models},
            **over,
        )

    def test_union_over_every_entry(self):
        spec = self._byoc(["global.anthropic.claude-sonnet-5",
                           "amazon.nova-2-lite-v1:0"])
        resources = agent_iam.allowed_model_resources(spec, CTX)
        assert resources == [
            "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5",
            "arn:aws:bedrock:us-west-2:123456789012:inference-profile/"
            "global.anthropic.claude-sonnet-5",
            "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0",
        ]

    def test_overlapping_entries_dedupe(self):
        # a profile and the bare model it fronts share a foundation-model ARN
        spec = self._byoc(["global.anthropic.claude-sonnet-5",
                           "anthropic.claude-sonnet-5"])
        resources = agent_iam.allowed_model_resources(spec, CTX)
        assert len(resources) == len(set(resources)) == 2

    def test_policy_statement_carries_the_union(self):
        spec = self._byoc(["global.anthropic.claude-sonnet-5",
                           "amazon.nova-2-lite-v1:0"])
        statement = _statement(spec, "BedrockModels")
        assert "arn:aws:bedrock:*::foundation-model/amazon.nova-2-lite-v1:0" in (
            statement["Resource"])
        assert "arn:aws:bedrock:*::foundation-model/anthropic.claude-sonnet-5" in (
            statement["Resource"])
        assert "arn:aws:bedrock:*::foundation-model/*" not in statement["Resource"]

    def test_single_model_specs_are_unchanged(self):
        assert agent_iam.allowed_model_resources(_spec(), CTX) == (
            agent_iam.model_resources(_spec().model_id, CTX))

    def test_foundation_model_arn_is_scoped_exactly(self):
        model = "arn:aws:bedrock:us-west-2::foundation-model/amazon.nova-pro-v1:0"
        assert _statement(self._byoc([model]), "BedrockModels")["Resource"] == [model]

    def test_profile_arn_includes_only_its_foundation_model(self):
        profile = (
            "arn:aws:bedrock:us-east-1:123456789012:"
            "inference-profile/us.amazon.nova-pro-v1:0"
        )
        assert _statement(self._byoc([profile]), "BedrockModels")["Resource"] == [
            "arn:aws:bedrock:*::foundation-model/amazon.nova-pro-v1:0", profile,
        ]

    def test_custom_id_stays_literal_instead_of_using_the_legacy_fallback(self):
        spec = self._byoc(["my-private-endpoint"])
        assert _statement(spec, "BedrockModels")["Resource"] == [
            "arn:aws:bedrock:*::foundation-model/my-private-endpoint",
        ]

    def test_omitted_allowlist_keeps_the_primary_arn_scoped(self):
        model = "arn:aws:bedrock:us-west-2::foundation-model/amazon.nova-pro-v1:0"
        spec = _spec(
            method="byoc", model_id=model,
            byoc={"artifact_kind": "code_zip", "upload_id": "u1"},
        )
        assert _statement(spec, "BedrockModels")["Resource"] == [model]

    def test_republish_updates_the_role_policy_with_the_new_union(self):
        """`ensure_role` put_role_policy's the capability policy on every provision
        run — a changed allowed_models list lands on re-publish, not only create."""
        import json
        from types import SimpleNamespace

        put_docs = []

        class StubIam:
            def create_role(self, **kw):
                return {"Role": {"Arn": "arn:aws:iam::123456789012:role/x"}}

            def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
                put_docs.append(json.loads(PolicyDocument))

            def delete_role_policy(self, **kw):
                pass

        agent = SimpleNamespace(id="abcdef1234567890", name="probe", system_key=None)
        for models in (["us.model.one"], ["us.model.one", "us.model.two"]):
            agent_iam.ensure_role(StubIam(), agent, self._byoc(models), CTX)
        first, second = (
            next(s for s in doc["Statement"] if s["Sid"] == "BedrockModels")
            for doc in put_docs
        )
        assert first["Resource"] == [
            "arn:aws:bedrock:*::foundation-model/model.one",
            "arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.model.one",
        ]
        assert second["Resource"] == first["Resource"] + [
            "arn:aws:bedrock:*::foundation-model/model.two",
            "arn:aws:bedrock:us-west-2:123456789012:inference-profile/us.model.two",
        ]


# ─── what a plain agent gets, and what it does not ───────────────────────────

class TestBaselineAgent:
    def test_gets_only_model_telemetry_and_config_bundle_reads(self):
        # ConfigurationBundleRead is unconditional for a generated agent: its code
        # always reads get_config_bundle(), so the role always needs to resolve one.
        assert _sids(_spec(memory={"short_term": False, "long_term": False})) == {
            "BedrockModels",
            "ConfigurationBundleRead",
            "Telemetry",
            "TelemetryTracing",
        }

    def test_short_term_memory_is_on_by_default_so_memory_is_emitted(self):
        assert "AgentCoreMemory" in _sids(_spec())

    @pytest.mark.parametrize("absent", [
        "BedrockMantleInference",
        "MarketplaceOperationsFromBedrockMantleFor3pModels",
        "EcrPull",
        "EcrAuth",
        "SkillBundleObjects",
        "ManagedKbRetrieval",
        "ManagedKbAgenticRetrieval",
        "AgentCoreCodeInterpreter",
        "AgentCoreBrowser",
        "IdentityVaultSecrets",
        "A2AInvokePeerRuntimes",
    ])
    def test_unused_capabilities_are_not_granted(self, absent):
        """This is the isolation: an agent cannot reach a capability it never asked
        for, which is what the shared role handed to everyone."""
        assert absent not in _sids(_spec())

    def test_the_ab_test_orchestration_grant_is_gone(self):
        """16 actions including CreateGatewayRule / UpdateGateway / InvokeAgentRuntime
        were on every agent. That is what the platform does, from its own
        credentials — a compromised agent could rewrite gateway routing."""
        for spec in (_spec(), _spec(method="container"), _spec(method="harness")):
            assert "ABTestOrchestration" not in _sids(spec)


# ─── per-capability derivation ───────────────────────────────────────────────

class TestMantle:
    def test_mantle_adds_its_three_statements(self):
        sids = _sids(_spec(model_source="mantle"))
        assert "BedrockMantleInference" in sids
        assert "BedrockMantleCallWithBearerToken" in sids
        assert "MarketplaceOperationsFromBedrockMantleFor3pModels" in sids

    def test_the_marketplace_wildcard_keeps_its_guard_condition(self):
        """The CalledViaLast condition is what makes that wildcard acceptable."""
        statement = _statement(
            _spec(model_source="mantle"),
            "MarketplaceOperationsFromBedrockMantleFor3pModels",
        )
        assert statement["Condition"]["StringEquals"]["aws:CalledViaLast"] == (
            "bedrock-mantle.amazonaws.com"
        )


def _studio(*nodes: dict) -> AgentSpec:
    """A studio spec whose code shows no model use, so its nodes are all there is."""
    flow = {"nodes": list(nodes), "edges": [], "graphMode": False}
    return _spec(method="studio", code="print(1)", studio_flow=flow)


def _node(node_type: str = "agent", **data) -> dict:
    return {"id": node_type, "type": node_type, "data": data}


class TestStudioFlowModels:
    """``spec.model_id`` says nothing about a studio agent: the role follows its stored
    code (tests/test_studio_agents.py), and its nodes when the code shows no model."""

    def test_authorizes_every_bedrock_model_its_nodes_use(self):
        resources = _statement(
            _studio(
                _node(modelProvider="AWS Bedrock", modelId="global.openai.gpt-6-sol"),
                _node("orchestrator-agent", modelProvider="AWS Bedrock",
                      modelId="global.anthropic.claude-opus-5"),
            ),
            "BedrockModels",
        )["Resource"]
        assert resources == [
            "arn:aws:bedrock:*::foundation-model/openai.gpt-6-sol",
            "arn:aws:bedrock:us-west-2:123456789012:inference-profile/global.openai.gpt-6-sol",
            "arn:aws:bedrock:*::foundation-model/anthropic.claude-opus-5",
            "arn:aws:bedrock:us-west-2:123456789012:inference-profile/global.anthropic.claude-opus-5",
        ]

    def test_a_node_without_a_model_id_is_never_guessed(self):
        assert "BedrockModels" not in _sids(_studio(_node()))

    def test_a_mantle_node_adds_the_mantle_statements(self):
        spec = _studio(_node(modelProvider="Amazon Bedrock (Mantle)",
                             modelId="openai.gpt-5.6-terra", modelName="openai.gpt-5.6-terra"))
        assert "BedrockMantleInference" in _sids(spec)
        # no Bedrock node: nothing to invoke there, so nothing is granted
        assert "BedrockModels" not in _sids(spec)

    def test_bedrock_only_flows_get_no_mantle_grant(self):
        spec = _studio(_node(modelProvider="AWS Bedrock", modelId="global.openai.gpt-6-sol"))
        assert "BedrockMantleInference" not in _sids(spec)

    def test_non_model_nodes_and_other_methods_are_ignored(self):
        spec = _studio(_node("tool", modelId="global.openai.gpt-6-luna"),
                       _node(modelProvider="AWS Bedrock", modelId="global.openai.gpt-6-sol"))
        assert all("gpt-6-luna" not in r for r in _statement(spec, "BedrockModels")["Resource"])
        zip_spec = _spec(studio_flow={"nodes": [_node(modelId="global.openai.gpt-6-sol")]})
        assert _statement(zip_spec, "BedrockModels")["Resource"] == agent_iam.model_resources(
            zip_spec.model_id, CTX
        )


class TestMemory:
    def test_scoped_to_the_configured_memory(self):
        statement = _statement(_spec(), "AgentCoreMemory")
        assert statement["Resource"].endswith("memory/launchpad_memory-abc123")

    def test_falls_back_to_wildcard_when_the_memory_id_is_unknown(self):
        ctx = RoleContext(
            account_id=CTX.account_id, region=CTX.region,
            artifacts_bucket=CTX.artifacts_bucket, ecr_repo_arn=CTX.ecr_repo_arn,
        )
        doc = agent_iam.policy_document(_spec(), ctx)
        memory = next(s for s in doc["Statement"] if s["Sid"] == "AgentCoreMemory")
        assert memory["Resource"] == "*"

    def test_a_spec_pinned_memory_overrides_the_workspace_default(self):
        spec = _spec(memory={"short_term": True, "memory_id": "team_notes-XYZ789"})
        statement = _statement(spec, "AgentCoreMemory")
        assert statement["Resource"].endswith("memory/team_notes-XYZ789")

    def test_disabling_memory_drops_the_statement(self):
        spec = _spec(memory={"short_term": False, "long_term": False})
        assert "AgentCoreMemory" not in _sids(spec)


class TestKnowledgeBases:
    def test_retrieval_is_scoped_to_the_attached_kbs(self):
        spec = _spec(knowledge_bases=[{"kb_id": "KBONE"}, {"kb_id": "KBTWO"}])
        statement = _statement(spec, "ManagedKbRetrieval")
        assert statement["Resource"] == [
            "arn:aws:bedrock:us-west-2:123456789012:knowledge-base/KBONE",
            "arn:aws:bedrock:us-west-2:123456789012:knowledge-base/KBTWO",
        ]

    def test_agentic_retrieval_stays_wildcard_and_that_is_recorded(self):
        """AgenticRetrieveStream does not support resource scoping. Unchanged from
        the shared role, and documented rather than quietly narrowed."""
        spec = _spec(knowledge_bases=[{"kb_id": "KBONE"}])
        assert _statement(spec, "ManagedKbAgenticRetrieval")["Resource"] == "*"

    def test_kbs_imply_a_workload_token(self):
        spec = _spec(knowledge_bases=[{"kb_id": "KBONE"}])
        assert "AgentCoreWorkloadIdentity" in _sids(spec)


class TestSkills:
    def test_object_access_is_scoped_to_this_agents_skills(self):
        """The shared role granted skills/* — every agent could read every agent's
        bundles."""
        spec = _spec(skills=["skills/meeting-summarizer/", "skills/pdf-filler/"])
        statement = _statement(spec, "SkillBundleObjects")
        assert statement["Resource"] == [
            f"arn:aws:s3:::{CTX.artifacts_bucket}/skills/meeting-summarizer/*",
            f"arn:aws:s3:::{CTX.artifacts_bucket}/skills/pdf-filler/*",
        ]

    def test_an_s3_uri_is_normalised_to_a_prefix(self):
        spec = _spec(skills=[f"s3://{CTX.artifacts_bucket}/skills/alpha/"])
        statement = _statement(spec, "SkillBundleObjects")
        assert statement["Resource"] == [
            f"arn:aws:s3:::{CTX.artifacts_bucket}/skills/alpha/*"
        ]

    def test_the_list_condition_is_scoped_too(self):
        spec = _spec(skills=["skills/alpha/"])
        statement = _statement(spec, "SkillBundleList")
        assert statement["Condition"]["StringLike"]["s3:prefix"] == ["skills/alpha/*"]


class TestBuiltinTools:
    def test_code_interpreter_only_when_requested(self):
        spec = _spec(tools=[{"type": "builtin", "name": "code-interpreter"}])
        sids = _sids(spec)
        assert "AgentCoreCodeInterpreter" in sids
        assert "AgentCoreBrowser" not in sids

    def test_browser_only_when_requested(self):
        spec = _spec(tools=[{"type": "builtin", "name": "browser"}])
        sids = _sids(spec)
        assert "AgentCoreBrowser" in sids
        assert "AgentCoreCodeInterpreter" not in sids

    def test_byoc_builtin_declaration_grants_the_session_actions(self):
        spec = _spec(method="byoc", system_prompt="",
                     byoc={"artifact_kind": "code_zip", "upload_id": "u1"},
                     tools=[{"type": "builtin", "name": "browser"}])
        sids = _sids(spec)
        assert "AgentCoreBrowser" in sids
        assert "AgentCoreCodeInterpreter" not in sids
        assert "bedrock-agentcore:StartBrowserSession" in (
            _statement(spec, "AgentCoreBrowser")["Action"])

    def test_builtin_grants_are_the_full_session_sets_without_resource_management(self):
        spec = _spec(tools=[{"type": "builtin", "name": "browser"},
                            {"type": "builtin", "name": "code-interpreter"}])
        assert sorted(_statement(spec, "AgentCoreBrowser")["Action"]) == sorted(
            f"bedrock-agentcore:{a}" for a in (
                "StartBrowserSession", "StopBrowserSession", "GetBrowserSession",
                "ListBrowserSessions", "UpdateBrowserStream",
                "ConnectBrowserAutomationStream", "ConnectBrowserLiveViewStream",
                "GetBrowser", "ListBrowsers",
            ))
        assert sorted(_statement(spec, "AgentCoreCodeInterpreter")["Action"]) == sorted(
            f"bedrock-agentcore:{a}" for a in (
                "InvokeCodeInterpreter", "StartCodeInterpreterSession",
                "StopCodeInterpreterSession", "GetCodeInterpreterSession",
                "ListCodeInterpreterSessions", "GetCodeInterpreter", "ListCodeInterpreters",
            ))

    def test_a_gateway_tool_grants_a_workload_token_not_a_sandbox(self):
        spec = _spec(tools=[{"type": "gateway", "name": "hr_lookup"}])
        sids = _sids(spec)
        assert "AgentCoreWorkloadIdentity" in sids
        assert "IdentityVaultSecrets" in sids
        assert "AgentCoreCodeInterpreter" not in sids

    def test_a_registry_gateway_ref_grants_invoke_on_exactly_that_gateway(self):
        """Measured live: a Harness mounting an AWS_IAM Gateway signs with this
        role, and without InvokeGateway the Gateway answers 401. The region stays
        wildcarded — the Registry record may name a Gateway in another region."""
        spec = _spec(method="harness", tools=[
            {"type": "gateway", "name": "web-search",
             "config": {"record_id": "rec", "gateway_id": "web-search-smlhlkheht"}},
            {"type": "gateway", "name": "copy",
             "config": {"record_id": "rec2", "gateway_id": "web-search-smlhlkheht"}},
        ])
        statement = _statement(spec, "AgentCoreGatewayInvoke")
        assert statement["Action"] == ["bedrock-agentcore:InvokeGateway"]
        assert statement["Resource"] == [
            "arn:aws:bedrock-agentcore:*:123456789012:gateway/web-search-smlhlkheht"
        ]

    def test_gateway_invoke_is_absent_without_a_resolvable_gateway_id(self):
        """Legacy config-less refs ride launchpad-gw's OAuth, and a member-supplied
        id that is not a gateway id (a wildcard, an ARN fragment, a trailing
        newline) must never widen the Resource."""
        for gateway_id in (None, "*", "gw/*", "a-*", "web-search-smlhlkheht\n"):
            config = {"record_id": "rec", "gateway_id": gateway_id} if gateway_id else {}
            spec = _spec(tools=[{"type": "gateway", "name": "g", "config": config}])
            assert "AgentCoreGatewayInvoke" not in _sids(spec), gateway_id
        assert "AgentCoreGatewayInvoke" not in _sids(_spec())


class TestContainerMethod:
    def test_gets_ecr_pull_scoped_to_the_repo(self):
        statement = _statement(_spec(method="container"), "EcrPull")
        assert statement["Resource"] == [CTX.ecr_repo_arn]

    def test_zip_agents_do_not_get_ecr(self):
        assert "EcrPull" not in _sids(_spec(method="zip_runtime"))


class TestA2A:
    def test_an_a2a_agent_may_invoke_peer_runtimes(self):
        spec = _spec(protocol="a2a")
        statement = _statement(spec, "A2AInvokePeerRuntimes")
        assert statement["Resource"] == [
            "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/*"
        ]

    def test_an_http_agent_may_not(self):
        assert "A2AInvokePeerRuntimes" not in _sids(_spec(protocol="http"))

    @pytest.mark.parametrize("spec", [
        {"protocol": "a2a"}, {"delegation": {"allow": []}},
    ])
    def test_a_grant_on_all_runtimes_leaves_out_the_platforms(self, spec):
        """A caller that names a running session gets into its sandbox."""
        from app.coding.infra import RUNTIME_NAME
        from app.skill_lab.infra import WORKER_RUNTIME_NAME

        ctx = dataclasses.replace(
            CTX, registry_arn="arn:aws:bedrock-agentcore:us-west-2:123456789012:registry/r")
        document = agent_iam.policy_document(_spec(**spec), ctx)
        denied = next(s for s in document["Statement"] if s["Effect"] == "Deny")
        assert denied["Action"] == ["bedrock-agentcore:InvokeAgentRuntime*"]
        assert denied["Resource"] == [
            f"arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/{name}-*"
            for name in (WORKER_RUNTIME_NAME, RUNTIME_NAME)]
        assert "NoPlatformRuntimes" not in _sids(_spec(protocol="http"))


class TestTelemetry:
    def test_writes_are_scoped_to_the_runtime_log_groups(self):
        statement = _statement(_spec(), "Telemetry")
        assert all("/aws/bedrock-agentcore/runtimes/" in r for r in statement["Resource"])

    @pytest.mark.parametrize("dropped", [
        "logs:StartQuery",
        "logs:GetQueryResults",
        "logs:StopQuery",
        "logs:FilterLogEvents",
        "logs:GetLogEvents",
        "logs:DescribeLogGroups",
    ])
    def test_log_read_actions_are_gone(self, dropped):
        """Those are the console's read paths; they leaked onto the workload role."""
        actions = set()
        for statement in agent_iam.policy_document(_spec(), CTX)["Statement"]:
            action = statement["Action"]
            actions.update(action if isinstance(action, list) else [action])
        assert dropped not in actions


# ─── the mount policy must not be re-derived ─────────────────────────────────

class TestFsPolicyCharacterisation:
    """Byte-for-byte pin on the moved statements.

    The AWS devguide's example policy for this is wrong and incomplete; the shape
    below was established by IAM simulator plus live UpdateAgentRuntime probes. If
    someone "tidies" it, this test is what catches the regression.
    """

    def test_s3_files_shape(self):
        ap = (
            "arn:aws:s3files:us-west-2:123456789012:file-system/fs-abc"
            "/access-point/ap-1"
        )
        spec = _spec(
            method="container",
            filesystem={"s3_files": [{"access_point_arn": ap, "mount_path": "/mnt/a"}]},
            network={"subnets": ["subnet-1"], "security_groups": ["sg-1"]},
        )
        assert agent_iam.fs_policy_document(spec) == {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["s3files:ClientMount", "s3files:ClientWrite"],
                    "Resource": [
                        "arn:aws:s3files:us-west-2:123456789012:file-system/fs-abc"
                    ],
                    "Condition": {"ArnEquals": {"s3files:AccessPointArn": [ap]}},
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3files:GetAccessPoint"],
                    "Resource": [ap],
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3files:ListMountTargets"],
                    "Resource": [
                        "arn:aws:s3files:us-west-2:123456789012:file-system/fs-abc"
                    ],
                },
            ],
        }

    def test_efs_shape_keeps_the_conditioned_wildcard(self):
        ap = "arn:aws:elasticfilesystem:us-west-2:123456789012:access-point/fsap-1"
        spec = _spec(
            method="container",
            filesystem={"efs": [{"access_point_arn": ap, "mount_path": "/mnt/e"}]},
            network={"subnets": ["subnet-1"], "security_groups": ["sg-1"]},
        )
        assert agent_iam.fs_policy_document(spec) == {
            "Version": "2012-10-17",
            "Statement": [{
                "Effect": "Allow",
                "Action": [
                    "elasticfilesystem:ClientMount",
                    "elasticfilesystem:ClientWrite",
                ],
                "Resource": "*",
                "Condition": {
                    "ArnEquals": {"elasticfilesystem:AccessPointArn": [ap]}
                },
            }],
        }

    def test_no_mounts_yields_no_policy(self):
        assert agent_iam.fs_policy_document(_spec()) is None

    def test_the_policy_name_is_unchanged_so_a_migration_can_find_the_old_one(self):
        assert agent_iam.fs_policy_name("my-agent") == "launchpad-fs-my-agent"


def test_zip_runtime_gateway_role_matches_the_harness_one_exactly():
    """Requirement B's first acceptance criterion: a zip_runtime agent with a
    gateway ToolRef must get the role it already got — this feature adds transport,
    not authorization. _uses_gateway() never reads spec.method, so the two policies
    must be identical apart from the model statement neither side changes."""
    tools = [{"type": "gateway", "name": "launchpad-gw"}]
    zip_spec = _spec(tools=tools)
    harness_spec = _spec(method="harness", tools=tools)

    def without_bundle_reads(doc):
        # The only legitimate difference: a Harness never resolves a routed bundle
        # with its own role (the service does it), a generated runtime always does.
        return [s for s in doc["Statement"] if s["Sid"] != "ConfigurationBundleRead"]

    zip_doc = agent_iam.policy_document(zip_spec, CTX)
    harness_doc = agent_iam.policy_document(harness_spec, CTX)
    assert without_bundle_reads(zip_doc) == without_bundle_reads(harness_doc)
    assert "AgentCoreWorkloadIdentity" in _sids(zip_spec)
    assert "IdentityVaultSecrets" in _sids(zip_spec)


def test_gateway_workload_statement_covers_both_token_mechanisms():
    """The generated client tries the injected workload token first and mints one
    with the execution role second. Both actions must already be granted, or the
    fallback silently cannot work."""
    statement = _statement(_spec(tools=[{"type": "gateway", "name": "launchpad-gw"}]),
                           "AgentCoreWorkloadIdentity")
    assert "bedrock-agentcore:GetWorkloadAccessToken" in statement["Action"]
    assert "bedrock-agentcore:GetResourceOauth2Token" in statement["Action"]


def test_no_gateway_tool_still_grants_no_workload_identity():
    assert "AgentCoreWorkloadIdentity" not in _sids(_spec())


def test_generated_agents_can_read_a_routed_configuration_bundle():
    """Measured live: without this the SDK's bundle resolution fails with
    AccessDenied *inside* the runtime and the whole invocation 500s. The shared CDK
    role has the grant (base_stack ABTestOrchestration); a per-agent role did not,
    so every config-bundle experiment on a per-agent-role agent was broken."""
    statement = _statement(_spec(), "ConfigurationBundleRead")
    assert statement["Action"] == [
        "bedrock-agentcore:GetConfigurationBundle",
        "bedrock-agentcore:GetConfigurationBundleVersion",
    ]
    # read-only, and scoped to this account+region rather than "*"
    assert statement["Resource"] == [
        "arn:aws:bedrock-agentcore:us-west-2:123456789012:configuration-bundle/*"
    ]
    for method in ("zip_runtime", "studio", "container"):
        assert "ConfigurationBundleRead" in _sids(_spec(method=method))


def test_harness_agents_get_no_configuration_bundle_grant():
    """A Harness never reads a bundle with its own role — the service routes it."""
    assert "ConfigurationBundleRead" not in _sids(_spec(method="harness"))


# ─── VPC-mode harness: managed image pull (BUG-9) ───────────────────────────

class TestHarnessManagedImagePull:
    """A harness in VPC mode pulls its managed container from a private ECR repo
    (`harness-<region>`, AWS-owned) with the execution role; on the public network
    it uses ECR Public and needs no grant."""

    def test_vpc_harness_gets_the_pull_and_token(self):
        spec = _spec(method="harness", network={"profile_id": "np-1"})
        pull = _statement(spec, "HarnessManagedImagePull")
        assert pull["Resource"] == ["arn:aws:ecr:us-west-2:*:repository/harness-*"]
        assert set(pull["Action"]) == {
            "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability",
        }
        token = _statement(spec, "HarnessManagedImageToken")
        assert token["Action"] == ["ecr:GetAuthorizationToken"]

    @pytest.mark.parametrize("spec", [
        _spec(method="harness"),
        _spec(method="zip_runtime", network={"profile_id": "np-1"}),
    ])
    def test_absent_for_a_public_harness_and_other_methods(self, spec):
        assert not {"HarnessManagedImagePull", "HarnessManagedImageToken"} & _sids(spec)
