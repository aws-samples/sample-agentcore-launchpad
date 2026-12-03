"""Trace delivery for agent runtimes and memories (services/resource_traces)."""

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from app.services import resource_traces as rtr

# Bound at import, before the conftest autouse fixture replaces the module attributes.
ENSURE_AGENT = rtr.ensure_agent_traces
REMOVE_AGENT = rtr.remove_agent_traces

RT_ARN = "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/hr_bot-AbCdEfGhIj"


def _err(code: str, op: str = "Op") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, op)


class FakeLogs:
    """A stateful CloudWatch Logs vended-delivery API, enough for the module."""

    def __init__(self):
        self.sources: dict[str, dict] = {}
        self.destinations: dict[str, dict] = {}
        self.deliveries: dict[str, dict] = {}
        self.calls: list[str] = []
        self.fail: dict[str, str] = {}

    def _maybe_fail(self, op):
        self.calls.append(op)
        if op in self.fail:
            raise _err(self.fail[op], op)

    def describe_delivery_sources(self, **_k):
        self._maybe_fail("describe_delivery_sources")
        return {"deliverySources": list(self.sources.values())}

    def put_delivery_source(self, name, logType, resourceArn):
        self._maybe_fail("put_delivery_source")
        self.sources[name] = {"name": name, "logType": logType, "resourceArns": [resourceArn]}
        return {"deliverySource": self.sources[name]}

    def get_delivery_destination(self, name):
        self._maybe_fail("get_delivery_destination")
        if name not in self.destinations:
            raise _err("ResourceNotFoundException")
        return {"deliveryDestination": self.destinations[name]}

    def put_delivery_destination(self, name, deliveryDestinationType):
        self._maybe_fail("put_delivery_destination")
        self.destinations[name] = {"name": name, "arn": f"arn:dest:{name}",
                                   "deliveryDestinationType": deliveryDestinationType}
        return {"deliveryDestination": self.destinations[name]}

    def describe_deliveries(self, **_k):
        self._maybe_fail("describe_deliveries")
        return {"deliveries": list(self.deliveries.values())}

    def create_delivery(self, deliverySourceName, deliveryDestinationArn):
        self._maybe_fail("create_delivery")
        did = f"d{len(self.deliveries) + 1}"
        self.deliveries[did] = {"id": did, "deliverySourceName": deliverySourceName,
                                "deliveryDestinationArn": deliveryDestinationArn,
                                "deliveryDestinationType": "XRAY"}
        return {"delivery": self.deliveries[did]}

    def delete_delivery(self, id):
        self._maybe_fail("delete_delivery")
        if self.deliveries.pop(id, None) is None:
            raise _err("ResourceNotFoundException")

    def delete_delivery_source(self, name):
        self._maybe_fail("delete_delivery_source")
        if self.sources.pop(name, None) is None:
            raise _err("ResourceNotFoundException")

    def delete_delivery_destination(self, name):
        self._maybe_fail("delete_delivery_destination")
        if self.destinations.pop(name, None) is None:
            raise _err("ResourceNotFoundException")


# ─── ensure / remove ────────────────────────────────────────────────────────


def test_without_transaction_search_nothing_is_touched():
    logs = FakeLogs()
    out = rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=False)
    assert out["status"] == "skipped" and out["reason"] == "transaction_search_disabled"
    assert logs.calls == []


def test_opens_source_destination_and_delivery_with_the_cli_names():
    logs = FakeLogs()
    out = rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    assert out["status"] == "created" and out["changed"] is True
    assert set(logs.sources) == {"hr_bot-AbCdEfGhIj-traces-source"}
    assert logs.sources["hr_bot-AbCdEfGhIj-traces-source"]["logType"] == "TRACES"
    assert logs.destinations["hr_bot-AbCdEfGhIj-traces-destination"][
        "deliveryDestinationType"] == "XRAY"
    (delivery,) = logs.deliveries.values()
    assert delivery["deliverySourceName"] == "hr_bot-AbCdEfGhIj-traces-source"


def test_a_second_run_is_a_no_op():
    logs = FakeLogs()
    rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    logs.calls.clear()
    out = rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    assert out == {**out, "status": "present", "changed": False}
    assert not [c for c in logs.calls if c.startswith(("put_", "create_"))]
    assert len(logs.deliveries) == 1


def test_a_console_source_is_adopted_not_duplicated():
    """The console's Enable tracing names its source WdDeliverySource-<n>; a second
    TRACES source for the same resource would be refused (and is never wanted)."""
    logs = FakeLogs()
    logs.sources["WdDeliverySource-288"] = {"name": "WdDeliverySource-288", "logType": "TRACES",
                                            "resourceArns": [RT_ARN]}
    out = rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    assert out["status"] == "created" and out["source"] == "WdDeliverySource-288"
    assert set(logs.sources) == {"WdDeliverySource-288"}
    (delivery,) = logs.deliveries.values()
    assert delivery["deliverySourceName"] == "WdDeliverySource-288"


def test_a_source_of_another_log_type_does_not_count():
    logs = FakeLogs()
    logs.sources["usage"] = {"name": "usage", "logType": "USAGE_LOGS", "resourceArns": [RT_ARN]}
    out = rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    assert out["status"] == "created" and "hr_bot-AbCdEfGhIj-traces-source" in logs.sources


@pytest.mark.parametrize("code,status", [
    ("ConflictException", "present"),   # a concurrent run won the race
    ("AccessDeniedException", "failed"),  # a spoke role on an older template
])
def test_aws_refusals_are_reported_never_raised(code, status):
    logs = FakeLogs()
    logs.fail["put_delivery_source"] = code
    out = rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    assert out["status"] == status
    if status == "failed":
        assert out["reason"] == code


def test_remove_drops_delivery_source_and_destination():
    logs = FakeLogs()
    rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    out = rtr.remove_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj")
    assert out["status"] == "removed"
    assert logs.sources == {} and logs.deliveries == {} and logs.destinations == {}


def test_remove_also_drops_an_adopted_console_source():
    logs = FakeLogs()
    logs.sources["WdDeliverySource-288"] = {"name": "WdDeliverySource-288", "logType": "TRACES",
                                            "resourceArns": [RT_ARN]}
    rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    assert rtr.remove_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj")["status"] == "removed"
    assert logs.sources == {} and logs.deliveries == {}


def test_remove_with_nothing_there_is_absent_and_other_resources_stay():
    logs = FakeLogs()
    other = RT_ARN.replace("hr_bot-AbCdEfGhIj", "other-0123456789")
    rtr.ensure_traces(logs, other, "other-0123456789", transaction_search_enabled=True)
    out = rtr.remove_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj")
    assert out["status"] == "absent"
    assert set(logs.sources) == {"other-0123456789-traces-source"}
    assert len(logs.deliveries) == 1


def test_remove_reports_an_access_denied():
    logs = FakeLogs()
    rtr.ensure_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj", transaction_search_enabled=True)
    logs.fail["delete_delivery"] = "AccessDeniedException"
    out = rtr.remove_traces(logs, RT_ARN, "hr_bot-AbCdEfGhIj")
    assert out["status"] == "failed" and out["reason"] == "AccessDeniedException"


def test_transaction_search_is_read_not_turned_on():
    class Xray:
        def __init__(self, state):
            self.state = state

        def get_trace_segment_destination(self):
            return self.state

    assert rtr.transaction_search_active(Xray({"Destination": "CloudWatchLogs",
                                              "Status": "ACTIVE"}))
    assert not rtr.transaction_search_active(Xray({"Destination": "XRay", "Status": "ACTIVE"}))
    assert not rtr.transaction_search_active(Xray({"Destination": "CloudWatchLogs",
                                                  "Status": "PENDING"}))


# ─── agents ─────────────────────────────────────────────────────────────────


def _agent(method="zip_runtime", resource_id="hr_bot-AbCdEfGhIj", arn=RT_ARN):
    return SimpleNamespace(id="a1", method=method, resource_id=resource_id, arn=arn)


@pytest.mark.parametrize("method", ["zip_runtime", "studio", "container", "byoc"])
def test_a_launchpad_runtime_traces_itself(method):
    assert rtr.agent_trace_target(_agent(method=method), control=None) == (
        RT_ARN, "hr_bot-AbCdEfGhIj")


def test_a_harness_traces_its_backing_runtime(monkeypatch):
    """A Harness ARN is refused as a TRACES source (live 2026-12-03); its backing
    runtime is accepted."""
    from app.services.agentcore import harness as hc
    from app.services.agentcore import runtime as rt

    backing_arn = RT_ARN.replace("hr_bot-AbCdEfGhIj", "harness_hr_bot-ZyXwVuTsRq")
    monkeypatch.setattr(hc, "get_harness", lambda control, hid: {
        "environment": {"agentCoreRuntimeEnvironment": {
            "agentRuntimeId": "harness_hr_bot-ZyXwVuTsRq"}}})
    monkeypatch.setattr(rt, "get_runtime", lambda control, rid: {"agentRuntimeArn": backing_arn})
    agent = _agent(method="harness", resource_id="hr_bot-H1", arn="arn:...:harness/hr_bot-H1")
    assert rtr.agent_trace_target(agent, control=None) == (
        backing_arn, "harness_hr_bot-ZyXwVuTsRq")


@pytest.mark.parametrize("agent", [
    _agent(method="discovered_runtime"),  # imported: not Launchpad's to reconfigure
    _agent(resource_id=None),             # never deployed
    _agent(arn=None),
])
def test_agents_without_a_launchpad_runtime_are_skipped(agent):
    assert rtr.agent_trace_target(agent, control=None) is None


class _Workspace:
    account_id = "123456789012"
    region = "us-west-2"

    def __init__(self, logs, tx_state):
        self._logs = logs
        self._tx = tx_state

    def client(self, service, **_k):
        if service == "logs":
            return self._logs
        if service == "xray":
            return SimpleNamespace(get_trace_segment_destination=lambda: self._tx)
        raise AssertionError(service)


@pytest.fixture
def control(monkeypatch):
    from app.services.agentcore import client as ac_client

    monkeypatch.setattr(ac_client, "control_client", lambda workspace: "control")
    rtr.reset_cache_for_tests()
    yield
    rtr.reset_cache_for_tests()


ACTIVE = {"Destination": "CloudWatchLogs", "Status": "ACTIVE"}


def test_ensure_agent_traces_opens_the_runtime(control):
    logs = FakeLogs()
    out = ENSURE_AGENT(_Workspace(logs, ACTIVE), _agent())
    assert out["status"] == "created"
    assert "hr_bot-AbCdEfGhIj-traces-source" in logs.sources


def test_ensure_agent_traces_skips_without_transaction_search(control):
    logs = FakeLogs()
    out = ENSURE_AGENT(_Workspace(logs, {"Destination": "XRay", "Status": "ACTIVE"}), _agent())
    assert out["status"] == "skipped" and logs.sources == {}


def test_the_off_switch(control, monkeypatch):
    from app.core import config

    monkeypatch.setattr(config.get_settings(), "agent_trace_delivery", False)
    logs = FakeLogs()
    assert ENSURE_AGENT(_Workspace(logs, ACTIVE), _agent())["reason"] == "disabled"
    assert logs.calls == []


def test_an_unexpected_error_fails_softly(control, monkeypatch):
    def boom(agent, control):
        raise RuntimeError("harness has no backing AgentCore Runtime environment")

    monkeypatch.setattr(rtr, "agent_trace_target", boom)
    out = ENSURE_AGENT(_Workspace(FakeLogs(), ACTIVE), _agent())
    assert out == {"status": "failed", "reason": "RuntimeError"}
    assert REMOVE_AGENT(_Workspace(FakeLogs(), ACTIVE), _agent())["status"] == "failed"


def test_remove_agent_traces_round_trip(control):
    logs = FakeLogs()
    ws = _Workspace(logs, ACTIVE)
    ENSURE_AGENT(ws, _agent())
    assert REMOVE_AGENT(ws, _agent())["status"] == "removed"
    assert logs.sources == {} and logs.destinations == {}


@pytest.mark.parametrize("result,note", [
    ({"status": "created"}, "tracing created"),
    ({"status": "present"}, "tracing present"),
    ({"status": "skipped", "reason": "transaction_search_disabled"},
     "tracing skipped (transaction_search_disabled)"),
    ({"status": "failed", "reason": "AccessDeniedException"},
     "tracing failed (AccessDeniedException)"),
])
def test_stage_note(result, note):
    assert rtr.stage_note(result) == note


# ─── wiring ─────────────────────────────────────────────────────────────────


def test_the_register_stage_opens_tracing_and_names_it(monkeypatch):
    from app.deployer import registration

    seen = []
    monkeypatch.setattr(rtr, "ensure_agent_traces",
                        lambda workspace, agent: seen.append(agent.id) or {"status": "created"})
    monkeypatch.setattr(registration, "register_agent_record",
                        lambda row, workspace: {"record_id": "rec-1", "created": True})

    class Db:
        def get(self, _model, _id):
            return SimpleNamespace(id="a1", system_key=None, registry_record_id=None)

        def commit(self):
            pass

        def close(self):
            pass

    logs: list[str] = []
    ctx = SimpleNamespace(session=Db, workspace=object(), log=logs.append)
    result = registration.register_stage(ctx, SimpleNamespace(id="a1"))
    assert seen == ["a1"]
    assert result.detail.endswith("· tracing created")
    assert any(line.startswith("tracing created") for line in logs)


def test_agent_deletion_removes_tracing_before_the_runtime(monkeypatch):
    from app.routers import agents as agents_router

    order: list[str] = []
    monkeypatch.setattr(rtr, "remove_agent_traces",
                        lambda workspace, agent: order.append("traces") or {"status": "removed"})
    monkeypatch.setattr(agents_router.zip_method, "delete_agent_resources",
                        lambda agent, workspace: order.append("runtime"))
    agent = SimpleNamespace(id="a1", method="zip_runtime")
    assert agents_router.delete_agent_cloud_resource(agent, workspace=object()) is True
    assert order == ["traces", "runtime"]


def test_a_discovered_runtime_keeps_its_tracing(monkeypatch):
    from app.routers import agents as agents_router

    monkeypatch.setattr(rtr, "remove_agent_traces",
                        lambda workspace, agent: pytest.fail("must not touch an imported runtime"))
    agent = SimpleNamespace(id="a1", method=agents_router.DISCOVERED_METHOD)
    assert agents_router.delete_agent_cloud_resource(agent, workspace=object()) is False


@pytest.mark.parametrize("resource_id", [
    "harness_anycompany_energy_research-wmtdAf2UMU",          # 45: destination overflowed
    "prod_claude_native_final_0816_23128f-3aYDnu62n1",        # 47: both overflowed
    "x" * 100,
])
def test_names_fit_cloudwatchs_60_character_limit(resource_id):
    """Live on prod 2026-12-03: 14 of 56 runtimes got ValidationException because
    `<id>-traces-destination` was over 60 characters."""
    import re

    source, dest = rtr.names(resource_id)
    for name in (source, dest):
        assert len(name) <= 60 and re.fullmatch(r"[\w-]+", name)
    assert source.endswith("-traces-source") and dest.endswith("-traces-destination")
    assert rtr.names(resource_id) == (source, dest)  # deterministic: removal finds it
    assert rtr.names(resource_id + "a") != (source, dest)


def test_a_short_id_keeps_the_console_names():
    assert rtr.names("hr_bot-AbCdEfGhIj") == (
        "hr_bot-AbCdEfGhIj-traces-source", "hr_bot-AbCdEfGhIj-traces-destination")
