"""Gateway Cedar-denial recognition on the Chat path (text the Harness returns)."""

import pytest

from app.services import policy_denials
from app.services.agentcore import harness as hc
from app.services.chat import _policy_denied, spec_gateway_id
from app.services.policy_denials import parse_tool_denial
from tests.conftest import ws_ctx

# captured live from InvokeHarness on dev, 2026-10-07
DEFAULT_DENY = (
    "Tool execution failed: Tool Execution Denied: Tool call not allowed due to policy "
    "enforcement [No policy applies to the request (denied by default).]"
)
POLICY_DENY = (
    "Tool Execution Denied: Tool call not allowed due to policy enforcement "
    "[Policy evaluation denied due to launchpad_payout_admin_only-qtv_30w04g]"
)


def test_default_deny_has_reason_and_no_policy():
    assert parse_tool_denial(DEFAULT_DENY) == {
        "reason": "No policy applies to the request (denied by default).",
        "policy_id": None,
        "stage": "input",
    }


def test_determining_policy_is_extracted():
    assert parse_tool_denial(POLICY_DENY) == {
        "reason": "Policy evaluation denied due to launchpad_payout_admin_only-qtv_30w04g",
        "policy_id": "launchpad_payout_admin_only-qtv_30w04g",
        "stage": "input",
    }


@pytest.mark.parametrize("text", [
    '{"payout_id": "PAY-1", "status": "created"}',
    "Tool execution failed: Lambda timed out",
    "the policy says vacation requests need approval",
    "",
    None,
])
def test_anything_else_is_not_a_denial(text):
    assert parse_tool_denial(text) is None


def _result(status, text, tool_id="t-1"):
    return {"id": tool_id, "status": status, "chunks": [text]}


def test_user_gateway_tool_is_named_and_linked():
    names = {"t-1": f"{hc.USER_GATEWAY_ALIAS}_hr-database___create_payout"}
    workspace = ws_ctx({"gateway_id": "launchpad-gw-abc"})
    out = _policy_denied(_result("error", DEFAULT_DENY), names, workspace)
    assert out == {
        "tool": "hr-database___create_payout",
        "tool_use_id": "t-1",
        "reason": "No policy applies to the request (denied by default).",
        "policy_id": None,
        "stage": "input",
        "gateway_id": "launchpad-gw-abc",
    }


def test_other_alias_keeps_its_name_unlinked():
    workspace = ws_ctx({"gateway_id": "launchpad-gw-abc"})
    out = _policy_denied(_result("error", POLICY_DENY), {"t-1": "launchpad_gw_x___y"}, workspace)
    assert out["tool"] == "launchpad_gw_x___y" and out["gateway_id"] is None


def test_other_alias_links_to_the_one_gateway_the_agent_attaches():
    workspace = ws_ctx({"gateway_id": "launchpad-gw-abc"})
    spec = {"tools": [{"type": "gateway", "name": "shop", "config": {"gateway_id": "shopgw-1"}}]}
    out = _policy_denied(
        _result("error", POLICY_DENY), {"t-1": "shop_shop___refund"}, workspace,
        fallback_gateway_id=spec_gateway_id(spec, workspace),
    )
    assert out["tool"] == "shop_shop___refund" and out["gateway_id"] == "shopgw-1"


def test_spec_gateway_id_needs_exactly_one_gateway():
    workspace = ws_ctx({"gateway_id": "launchpad-gw-abc"})
    shared = {"type": "gateway", "name": "hr"}  # no gateway_id: the workspace's Gateway
    own = {"type": "gateway", "name": "shop", "config": {"gateway_id": "shopgw-1"}}
    assert spec_gateway_id({"tools": [shared]}, workspace) == "launchpad-gw-abc"
    assert spec_gateway_id({"tools": [own, own]}, workspace) == "shopgw-1"
    assert spec_gateway_id({"tools": [shared, own]}, workspace) is None  # two: ambiguous
    assert spec_gateway_id({"tools": [{"type": "mcp", "name": "x"}]}, workspace) is None
    assert spec_gateway_id({}, workspace) is None and spec_gateway_id(None, workspace) is None


def test_the_user_alias_still_wins_over_the_spec_gateway():
    workspace = ws_ctx({"gateway_id": "launchpad-gw-abc"})
    names = {"t-1": f"{hc.USER_GATEWAY_ALIAS}_hr-database___create_payout"}
    out = _policy_denied(_result("error", POLICY_DENY), names, workspace,
                         fallback_gateway_id="shopgw-1")
    assert out["gateway_id"] == "launchpad-gw-abc"


@pytest.mark.parametrize("result", [
    None,
    _result("success", DEFAULT_DENY),
    _result("error", "Tool execution failed: upstream 500"),
])
def test_non_denials_yield_nothing(result):
    assert _policy_denied(result, {"t-1": "x"}, ws_ctx()) is None


# A guardrail that blocks a tool *result* (interruptOutput / suppressOutput), captured
# live 2026-12-02: HTTP 403, JSON-RPC -32002, and this message.
OUTPUT_BLOCKED = "Output blocked by policy: Policy evaluation denied due to g_interrupt-_u4z0d_68n"


def test_an_output_block_is_a_denial_in_the_output_stage():
    harness_text = f"Tool execution failed: {OUTPUT_BLOCKED}"
    assert policy_denials.parse_tool_denial(harness_text) == {
        "reason": "Policy evaluation denied due to g_interrupt-_u4z0d_68n",
        "policy_id": "g_interrupt-_u4z0d_68n",
        "stage": "output",
    }
    as_json = '{"jsonrpc":"2.0","id":1,"error":{"code":-32002,"message":"' + OUTPUT_BLOCKED + '"}}'
    assert policy_denials.parse_output_block(as_json)["policy_id"] == "g_interrupt-_u4z0d_68n"


def test_a_request_denial_keeps_the_input_stage():
    denial = policy_denials.parse_tool_denial(
        "Tool Execution Denied: Tool call not allowed due to policy enforcement "
        "[Policy evaluation denied due to forbid_payouts-abc]"
    )
    assert denial["stage"] == "input" and denial["policy_id"] == "forbid_payouts-abc"


def test_redaction_labels_are_read_from_a_masked_result():
    masked = '"hello there, contact {EMAIL} today"'  # live redactOutput result text
    assert policy_denials.redaction_labels(masked) == ["EMAIL"]
    assert policy_denials.redaction_labels(masked, {"PHONE"}) == []
    assert policy_denials.redaction_labels("a {lower} {X}") == []
