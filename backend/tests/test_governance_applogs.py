"""Per-call decisions read from a Gateway's APPLICATION_LOGS (no trace delivery).

The event shapes are the real ones, recorded 2026-12-21 from a Gateway with a policy
engine (account, engine, principal and ids replaced): a ``Started processing request``
event with a Java-map ``requestBody``, then ``Policy evaluation completed`` (ALLOW) or
``Policy evaluation denied request`` (DENY, with a ``reason``) sharing one top-level
``request_id``, then ``Tool Execution Denied`` on a DENY.
"""

import json
from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.services import governance_applogs as al
from app.services import governance_evidence as ge
from app.services.observability import reset_cache

GW = "shopgw-abc1234567"
ARN = f"arn:aws:bedrock-agentcore:us-west-2:111122223333:gateway/{GW}"
ENGINE = "arn:aws:bedrock-agentcore:us-west-2:111122223333:policy-engine/shop_engine-x1"
GROUP = f"{al.VENDED_GATEWAY_LOGS}shopgw"  # named after the lab, not the Gateway id
ROLE = "arn:aws:sts::111122223333:assumed-role/r"
T0 = 1_797_000_000_000


def _event(ts: int, request_id: str, body: dict[str, Any], **extra: Any) -> dict[str, Any]:
    message = {
        "resource_arn": ARN,
        "event_timestamp": ts,
        "body": body,
        "account_id": "111122223333",
        "request_id": request_id,
        "trace_id": "6b17a0c75caea5f0384e98a65a542f52",
        "span_id": "fd5b4060cbc05884",
        **extra,
    }
    return {"timestamp": ts, "message": json.dumps(message)}


def started(ts: int, rid: str, tool: str, amount: int = 100) -> dict[str, Any]:
    body = {
        "isError": False,
        "log": "Started processing request",
        "requestBody": (
            f"{{id=4, method=tools/call, params={{name={tool}, _meta={{progressToken=4}}, "
            f"arguments={{order_id=QJ-1, amount_fen={amount}}}}}, jsonrpc=2.0}}"
        ),
        "id": "4",
    }
    return _event(ts, rid, body)


def allow(ts: int, rid: str, policy: str = "allow_refund-1", **policy_extra: Any) -> dict[str, Any]:
    return _event(ts, rid, {
        "isError": False,
        "log": "Policy evaluation completed",
        "id": rid,  # an ALLOW event carries the request id here, not the JSON-RPC id
        "policy": {
            "decision": "ALLOW",
            "policyEngineArn": ENGINE,
            "determiningPolicies": [policy],
            "principal": {"entityType": "AgentCore::IamEntity", "entityId": ROLE},
            "latencyMs": 61,
            **policy_extra,
        },
    })


def deny(ts: int, rid: str, policy: str = "deny_over_limit-2") -> dict[str, Any]:
    return _event(ts, rid, {
        "isError": True,
        "log": "Policy evaluation denied request",
        "id": "5",
        "policy": {
            "decision": "DENY",
            "reason": f"Policy evaluation denied due to {policy}",
            "policyEngineArn": ENGINE,
            "determiningPolicies": [policy],
            "principal": {"entityType": "AgentCore::IamEntity", "entityId": ROLE},
        },
    })


def denied_tail(ts: int, rid: str) -> dict[str, Any]:
    return _event(ts, rid, {
        "isError": True,
        "log": "Tool Execution Denied: Tool call not allowed due to policy enforcement "
               "[Policy evaluation denied due to deny_over_limit-2]",
        "id": "5",
    })


LAB = [
    started(T0, "r1", "shop___refund"), allow(T0 + 500, "r1"),
    started(T0 + 1000, "r2", "shop___refund"), allow(T0 + 1500, "r2"),
    started(T0 + 2000, "r3", "shop___refund", 50001),
    deny(T0 + 2300, "r3"), denied_tail(T0 + 2300, "r3"),
]


def client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "x"}}, "FilterLogEvents")


class FakeLogs:
    """CloudWatch Logs stub: one delivery to GROUP, FilterLogEvents served from `events`."""

    def __init__(self, events=None, groups=(GROUP,), delivered=(GROUP,), error=None, pages=None):
        self.events = events or []
        self.groups = set(groups)
        self.delivered = delivered
        self.error = error
        self.pages = pages
        self.filter_calls: list[dict[str, Any]] = []

    def describe_delivery_sources(self, **kw):
        return {"deliverySources": [
            {"name": "other", "logType": "APPLICATION_LOGS", "resourceArns": ["arn:other"]},
            {"name": "shop-src", "logType": "APPLICATION_LOGS", "resourceArns": [ARN]},
            {"name": "shop-traces", "logType": "TRACES", "resourceArns": [ARN]},
        ] if self.delivered else []}

    def describe_deliveries(self, **kw):
        return {"deliveries": [
            {"deliverySourceName": "shop-src", "deliveryDestinationArn":
             "arn:aws:logs:us-west-2:111122223333:delivery-destination:shop-dst"},
            {"deliverySourceName": "other", "deliveryDestinationArn":
             "arn:aws:logs:us-west-2:111122223333:delivery-destination:other-dst"},
        ]}

    def get_delivery_destination(self, name):
        assert name == "shop-dst"
        group = self.delivered[0]
        return {"deliveryDestination": {"deliveryDestinationConfiguration": {
            "destinationResourceArn": f"arn:aws:logs:us-west-2:111122223333:log-group:{group}:*"}}}

    def filter_log_events(self, **kw):
        self.filter_calls.append(kw)
        if self.error:
            raise self.error
        if kw["logGroupName"] not in self.groups:
            raise client_error("ResourceNotFoundException")
        if self.pages is not None:
            index = int(kw.get("nextToken") or 0)
            page = {"events": self.pages[index]}
            if index + 1 < len(self.pages):
                page["nextToken"] = str(index + 1)
            return page
        return {"events": self.events}


@pytest.fixture(autouse=True)
def _fresh_delivery_cache():
    al.reset_cache()


def rows_for(logs, policy_id=None, range_key="1h"):
    return al.gateway_decision_rows(logs, GW, ARN, range_key, policy_id, engine_mode="ENFORCE")


# ── parsing ─────────────────────────────────────────────────────────────────


def test_two_allowed_calls_and_one_denied_call():
    rows = al.parse_events(LAB, gateway_id=GW, gateway_arn=ARN, engine_mode="ENFORCE")

    assert [(r["outcome"], r["action"], r["policy_id"]) for r in rows] == [
        ("DENY", "shop___refund", "deny_over_limit-2"),  # newest first
        ("ALLOW", "shop___refund", "allow_refund-1"),
        ("ALLOW", "shop___refund", "allow_refund-1"),
    ]
    assert len(rows) == 3  # the trailing "Tool Execution Denied" is not a decision
    denied = rows[0]
    assert denied["reason"] == "Policy evaluation denied due to deny_over_limit-2"
    assert denied["determining_policies"] == ["deny_over_limit-2"]
    assert denied["engine_id"] == "shop_engine-x1"
    assert denied["engine_mode"] == "ENFORCE"
    assert denied["principal"] == ROLE
    assert denied["trace_id"] == "6b17a0c75caea5f0384e98a65a542f52"
    assert denied["at"].startswith("2026-")
    assert denied["evaluation"] == "invocation" and denied["gateway_id"] == GW
    assert rows[1]["reason"] is None  # a reason is on DENY only


def test_the_call_arguments_are_never_copied_out_of_the_log():
    rows = al.parse_events(LAB)
    assert "amount_fen" not in json.dumps(rows) and "QJ-1" not in json.dumps(rows)


def test_log_only_matches_are_kept_and_a_default_deny_has_no_policy():
    rows = al.parse_events([
        started(T0, "a", "shop___refund"),
        allow(T0 + 1, "a", logOnlyMatchedPolicies=["candidate-9"]),
        started(T0 + 10, "b", "shop___refund"),
        _event(T0 + 11, "b", {"log": "Policy evaluation denied request", "id": "6", "policy": {
            "decision": "DENY", "reason": "No policy applies to the request (denied by default).",
            "determiningPolicies": []}}),
    ])
    by_id = {r["request_id"]: r for r in rows}
    assert by_id["a"]["log_only_matched_policies"] == ["candidate-9"]
    assert by_id["b"]["outcome"] == "DENY" and by_id["b"]["policy_id"] is None
    assert by_id["b"]["principal"] is None
    assert "denied by default" in by_id["b"]["reason"]


def test_request_and_response_evaluations_of_one_call_merge_and_deny_wins():
    rows = al.parse_events([
        started(T0, "m", "shop___refund"),
        allow(T0 + 1, "m", "allow_refund-1"),
        deny(T0 + 5, "m", "mask_output-3"),
    ])
    assert len(rows) == 1
    assert rows[0]["outcome"] == "DENY"
    assert rows[0]["determining_policies"] == ["allow_refund-1", "mask_output-3"]


def test_a_decision_without_its_started_event_still_lists_with_no_tool():
    rows = al.parse_events([allow(T0, "lonely")])
    assert rows[0]["action"] is None and rows[0]["outcome"] == "ALLOW"


@pytest.mark.parametrize("junk", [{"timestamp": 1, "message": "not json"},
                                  {"timestamp": 1, "message": "[1, 2]"},
                                  {"timestamp": 1, "message": json.dumps({"body": "x"})},
                                  {"timestamp": 1, "message": json.dumps({"body": {"log": "x"}})},
                                  {"timestamp": 1}])
def test_unreadable_events_are_skipped_not_raised(junk):
    assert al.parse_events([junk, allow(T0, "ok")])[0]["request_id"] == "ok"


# ── reading ─────────────────────────────────────────────────────────────────


def test_reads_the_delivered_log_group_with_the_filter_and_window():
    logs = FakeLogs(LAB)
    got = rows_for(logs)

    assert got["unavailable_reason"] is None and len(got["decisions"]) == 3
    assert got["log_groups"] == [GROUP]
    call = logs.filter_calls[0]
    assert call["logGroupName"] == GROUP
    assert call["filterPattern"] == al.FILTER_PATTERN
    assert 3_599_000 <= call["endTime"] - call["startTime"] <= 3_601_000  # 1h


def test_policy_filter_keeps_only_that_policys_calls():
    got = rows_for(FakeLogs(LAB), policy_id="deny_over_limit-2")
    assert [r["outcome"] for r in got["decisions"]] == ["DENY"]


def test_without_a_delivery_the_conventional_group_is_read():
    logs = FakeLogs(LAB, groups=(al.conventional_log_group(GW),), delivered=())
    got = rows_for(logs)
    assert got["log_groups"] == [al.conventional_log_group(GW)]
    assert len(got["decisions"]) == 3


def test_an_unreadable_delivery_falls_back_to_the_conventional_group():
    class Broken(FakeLogs):
        def describe_delivery_sources(self, **kw):
            raise client_error("AccessDeniedException")

    logs = Broken(LAB, groups=(al.conventional_log_group(GW),))
    assert len(rows_for(logs)["decisions"]) == 3


def test_an_empty_log_group_is_an_empty_list_not_an_error():
    got = rows_for(FakeLogs([]))
    assert got["decisions"] == [] and got["unavailable_reason"] is None


def test_a_missing_log_group_is_a_reason():
    got = rows_for(FakeLogs(LAB, groups=()))
    assert got["decisions"] == [] and got["unavailable_reason"] == "log_group_missing"


@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException"])
def test_a_missing_permission_or_aws_error_comes_back_as_its_code(code):
    got = rows_for(FakeLogs(LAB, error=client_error(code)))
    assert got == {"decisions": [], "unavailable_reason": code, "truncated": False,
                   "log_groups": [GROUP]}


def test_paging_is_bounded_and_reported_as_truncated():
    pages = [[allow(T0 + i, f"p{i}")] for i in range(al.MAX_PAGES + 5)]
    got = rows_for(FakeLogs(pages=pages))
    assert got["truncated"] is True
    assert len(got["decisions"]) == al.MAX_PAGES


# ── merged into the Decisions response ──────────────────────────────────────



@pytest.fixture(autouse=True)
def _env(monkeypatch):
    reset_cache()
    al.reset_cache()
    monkeypatch.setattr(
        "app.services.governance._require_gateway",
        lambda control, gateway_id: {
            "gatewayId": gateway_id, "gatewayArn": ARN,
            "policyEngineConfiguration": {"arn": ENGINE, "mode": "ENFORCE"},
        },
    )


def _decisions(monkeypatch, logs, gateway=None, channel="missing"):
    from app.services import governance_spans, policy_bootstrap

    monkeypatch.setattr(
        policy_bootstrap, "gateway_trace_delivery_status",
        lambda logs, arn, gid: {"status": channel, "reason": "delivery_source_missing"
                                if channel == "missing" else None},
    )
    spans_called: list[int] = []
    monkeypatch.setattr(governance_spans, "gateway_decision_rows",
                        lambda *a, **k: spans_called.append(1) or
                        {"decisions": [], "unavailable_reason": None, "truncated": False})
    monkeypatch.setattr(ge, "_query", lambda *a, **k: ge._unavailable("24h", "x") | {
        "available": True, "unavailable_reason": None})
    if gateway is not None:
        monkeypatch.setattr("app.services.governance._require_gateway", lambda c, g: gateway)
    result = ge.gateway_decisions(object(), object(), GW, "1h", "default", logs=logs)
    return result, spans_called


def test_no_trace_delivery_lists_each_call_from_the_application_logs(monkeypatch):
    result, spans_called = _decisions(monkeypatch, FakeLogs(LAB))

    assert result["decisions_source"] == "application_logs"
    assert result["span_channel_status"] == "missing"  # still true, and still reported
    assert result["source"] == "metrics+logs"
    assert result["count"] == 3 == len(result["decisions"])
    assert result["app_logs_unavailable_reason"] is None
    assert spans_called == []  # nothing to ask aws/spans


def test_trace_delivery_keeps_the_span_view(monkeypatch):
    logs = FakeLogs(LAB)
    result, spans_called = _decisions(monkeypatch, logs, channel="ready")

    assert result["decisions_source"] == "traces"
    assert result["decisions"] == [] and spans_called == [1]
    assert logs.filter_calls == []  # the application logs are not read


def test_a_gateway_without_a_policy_engine_says_so(monkeypatch):
    logs = FakeLogs(LAB)
    result, _ = _decisions(monkeypatch, logs, gateway={"gatewayId": GW, "gatewayArn": ARN})

    assert result["decisions_source"] == "application_logs"
    assert result["decisions"] == []
    assert result["app_logs_unavailable_reason"] == "no_policy_engine"
    assert logs.filter_calls == []


def test_a_denied_read_is_a_notice_and_the_counts_survive(monkeypatch):
    result, _ = _decisions(monkeypatch, FakeLogs(LAB, error=client_error("AccessDeniedException")))

    assert result["decisions"] == [] and result["available"] is True
    assert result["app_logs_unavailable_reason"] == "AccessDeniedException"
    assert result["source"] == "metrics"


def test_the_filtered_range_reaches_the_log_read(monkeypatch):
    logs = FakeLogs(LAB)
    _decisions(monkeypatch, logs)
    call = logs.filter_calls[0]
    assert 3_599_000 <= call["endTime"] - call["startTime"] <= 3_601_000


def test_the_delivery_read_is_kept_briefly_so_a_page_reload_does_not_repeat_it():
    class Counting(FakeLogs):
        reads = 0

        def describe_delivery_sources(self, **kw):
            Counting.reads += 1
            return super().describe_delivery_sources(**kw)

    logs = Counting(LAB)
    rows_for(logs)
    rows_for(logs)
    assert Counting.reads == 1
    al.reset_cache()
    rows_for(logs)
    assert Counting.reads == 2
