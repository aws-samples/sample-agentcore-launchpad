"""Delegation IAM (ADR-0002): the per-agent grants and the isolated-project ceilings."""

import fnmatch
from typing import Any

from app.schemas.agent import AgentSpec
from app.services import agent_iam, project_iam

ACCT, REGION = "111122223333", "us-east-1"
# Task 0: SearchDiscoverableRegistryRecords authorizes on the registry, in the
# `agent-registry` service namespace
REG = f"arn:aws:agent-registry:{REGION}:{ACCT}:registry/reg123456789"
AC = f"arn:aws:bedrock-agentcore:{REGION}:{ACCT}"
RT = f"{AC}:runtime/spec_ab12cd-XyZ0123456"
HA = f"{AC}:harness/hr_ab12cd-Qwe0123456"


def _ctx(**over):
    return agent_iam.RoleContext(account_id=ACCT, region=REGION, artifacts_bucket="b",
                                 ecr_repo_arn="arn:aws:ecr:x", registry_arn=REG, **over)


def _spec(allow=()):
    return AgentSpec(name="router", method="zip_runtime", system_prompt="r", model_id="m",
                     delegation={"allow": list(allow)})


def _sids(spec, ctx=None):
    return {s["Sid"]: s for s in agent_iam.policy_document(spec, ctx or _ctx())["Statement"]
            if s.get("Sid", "").startswith("Delegation")}


def test_empty_allow_list_grants_the_account_families():
    s = _sids(_spec())
    assert s["DelegationDiscover"]["Action"] == ["agent-registry:SearchDiscoverableRegistryRecords"]
    assert s["DelegationDiscover"]["Resource"] == [REG]
    assert s["DelegationInvokeRuntimes"]["Resource"] == [f"{AC}:runtime/*"]
    assert "bedrock-agentcore:InvokeAgentRuntimeForUser" in s["DelegationInvokeRuntimes"]["Action"]
    assert s["DelegationInvokeHarnesses"]["Resource"] == [f"{AC}:harness/*"]


def test_allow_list_grants_exact_arns_of_this_account_only():
    s = _sids(_spec([{"agent_id": "a", "kind": "runtime", "arn": RT},
                     {"agent_id": "b", "kind": "harness", "arn": HA},
                     {"agent_id": "c", "kind": "runtime",
                      "arn": "arn:aws:bedrock-agentcore:us-east-1:999988887777:runtime/x"},
                     {"agent_id": "d"}]))  # unresolved: grants nothing
    assert s["DelegationInvokeRuntimes"]["Resource"] == [RT, f"{RT}/runtime-endpoint/*"]
    assert s["DelegationInvokeHarnesses"]["Resource"] == [HA, f"{HA}/harness-endpoint/*"]
    # InvokeHarness's dependent action (Service Authorization Reference, Task 0)
    assert s["DelegationInvokeHarnesses"]["Action"] == [
        "bedrock-agentcore:InvokeHarness", "bedrock-agentcore:InvokeAgentRuntime",
        "bedrock-agentcore:InvokeAgentRuntimeForUser"]


def test_an_allow_list_of_only_runtimes_grants_no_harness():
    s = _sids(_spec([{"agent_id": "a", "kind": "runtime", "arn": RT}]))
    assert "DelegationInvokeHarnesses" not in s
    assert s["DelegationInvokeRuntimes"]["Resource"] == [RT, f"{RT}/runtime-endpoint/*"]


def test_an_allow_list_nothing_resolved_in_this_account_grants_no_invoke():
    s = _sids(_spec([{"agent_id": "c", "kind": "runtime",
                      "arn": "arn:aws:bedrock-agentcore:us-east-1:999988887777:runtime/x"}]))
    assert set(s) == {"DelegationDiscover"}


def test_no_discover_statement_without_a_registry():
    s = _sids(_spec(), agent_iam.RoleContext(account_id=ACCT, region=REGION,
                                             artifacts_bucket="b", ecr_repo_arn="arn:aws:ecr:x"))
    assert "DelegationDiscover" not in s
    assert "DelegationInvokeRuntimes" in s


def test_no_statements_without_delegation():
    plain = AgentSpec(name="plain", method="zip_runtime", system_prompt="r", model_id="m")
    assert _sids(plain) == {}


def test_role_context_carries_the_workspace_registry():
    from tests.conftest import ws_ctx

    ctx = agent_iam.role_context(ws_ctx(account_id=ACCT, region=REGION,
                                        resources={"registry_arn": REG}))
    assert ctx.registry_arn == REG
    assert agent_iam.role_context(ws_ctx(resources={})).registry_arn == ""


# ── the isolated-project boundary ───────────────────────────────────────────────


def _boundary(**over):
    base = dict(project_id="p1", account_id=ACCT, region=REGION)
    return project_iam.boundary_policy_document(project_iam.BoundaryInputs(**{**base, **over}))


def test_boundary_adds_discover_and_tagged_harness_only_for_a_delegating_project():
    doc = _boundary(registry_arn=REG, delegation=True)
    sids = {s.get("Sid"): s for s in doc["Statement"]}
    assert {"DelegationDiscover", "DelegationHarnessTagged"} <= set(sids)
    assert sids["DelegationDiscover"]["Resource"] == [REG]
    assert sids["DelegationHarnessTagged"]["Condition"] == {
        "StringEquals": {"aws:ResourceTag/launchpad:project": "p1"}}
    off = _boundary(registry_arn=REG)
    assert not {s.get("Sid") for s in off["Statement"]} & {"DelegationDiscover",
                                                         "DelegationHarnessTagged"}


def test_boundary_without_a_registry_still_caps_harnesses():
    sids = {s.get("Sid") for s in _boundary(delegation=True)["Statement"]}
    assert "DelegationHarnessTagged" in sids
    assert "DelegationDiscover" not in sids


def test_needs_flag_a_delegating_spec():
    needs = project_iam._Needs()
    needs.add_spec(AgentSpec(name="plain", method="zip_runtime", system_prompt="r", model_id="m"))
    assert needs.delegation is False
    needs.add_spec(_spec())
    assert needs.delegation is True


def _allowed(policy: dict[str, Any], action: str, resource: str,
             context: dict[str, str]) -> bool:
    for st in policy["Statement"]:
        actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
        resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
        if not any(fnmatch.fnmatchcase(action, a) for a in actions):
            continue
        if not any(fnmatch.fnmatchcase(resource, r) for r in resources):
            continue
        cond = st.get("Condition") or {}
        if all(context.get(k) in (v if isinstance(v, list) else [v])
               for op, kv in cond.items() for k, v in kv.items()):
            return True
    return False


def test_every_delegation_grant_survives_the_boundary_for_own_tagged_targets():
    boundary = _boundary(registry_arn=REG, delegation=True)
    own = {"aws:ResourceTag/launchpad:project": "p1"}
    other = {"aws:ResourceTag/launchpad:project": "p2"}
    for spec in (_spec(), _spec([{"agent_id": "a", "kind": "runtime", "arn": RT},
                                 {"agent_id": "b", "kind": "harness", "arn": HA}])):
        for st in _sids(spec).values():
            for action in st["Action"]:
                for resource in st["Resource"]:
                    concrete = resource.replace("*", "x1")
                    assert _allowed(boundary, action, concrete, own), (action, concrete)
                    if st["Sid"] != "DelegationDiscover":
                        # another project's Specialist stays out of reach
                        assert not _allowed(boundary, action, concrete, other), (action,
                                                                                concrete)
