"""A turn refused by an AWS Agent Registry quarantine is named (`agent.quarantined`).

The invoke failure carries no stable code for a quarantine, so only a failed turn reads
`GetAgentRuntime.quarantineStatus` back; the happy path never calls it."""

import pytest
from botocore.exceptions import ClientError

from app.core.errors import AppError
from app.models.ledger import Agent
from app.services import invoke, project_quotas


def _agent(method: str = "zip_runtime", resource_id: str | None = "rt_demo-abcdefghij") -> Agent:
    return Agent(id="agent-q", name="demo", method=method, resource_id=resource_id, spec={})


def _refused() -> ClientError:
    return ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "refused"}}, "InvokeAgentRuntime"
    )


@pytest.fixture
def turn(monkeypatch):
    """invoke_agent_text with the dispatch failing and the readback recorded."""
    calls: list[str] = []
    monkeypatch.setattr(project_quotas, "assert_agent_budget", lambda agent: None)
    monkeypatch.setattr(invoke, "_agent_workspace", lambda agent, workspace: object())

    def readback(status):
        def status_of(agent, workspace):
            calls.append(agent.resource_id)
            if isinstance(status, Exception):
                raise status
            return status
        monkeypatch.setattr(invoke, "runtime_quarantine_status", status_of)

    return calls, readback


def _fail(*_a, **_k):
    raise _refused()


@pytest.mark.parametrize("status", ["QUARANTINED", "QUARANTINING", "UNQUARANTINING"])
def test_a_failed_turn_on_a_quarantined_runtime_is_named(monkeypatch, turn, status):
    calls, readback = turn
    readback(status)
    monkeypatch.setattr(invoke, "_dispatch_invoke", _fail)
    with pytest.raises(AppError) as exc:
        invoke.invoke_agent_text(_agent(), "hi")
    assert exc.value.code == invoke.QUARANTINED
    assert exc.value.status_code == 409
    assert exc.value.detail == {"quarantine_status": status}
    assert isinstance(exc.value.__cause__, ClientError)
    assert calls == ["rt_demo-abcdefghij"]


def test_a_failed_turn_on_a_free_runtime_keeps_its_own_error(monkeypatch, turn):
    _calls, readback = turn
    readback(None)
    monkeypatch.setattr(invoke, "_dispatch_invoke", _fail)
    with pytest.raises(ClientError):
        invoke.invoke_agent_text(_agent(), "hi")


def test_a_failed_readback_never_masks_the_turn_error(monkeypatch, turn):
    _calls, readback = turn
    readback(RuntimeError("GetAgentRuntime unavailable"))
    monkeypatch.setattr(invoke, "_dispatch_invoke", _fail)
    with pytest.raises(ClientError):
        invoke.invoke_agent_text(_agent(), "hi")


def test_a_successful_turn_never_reads_quarantine_back(monkeypatch, turn):
    calls, readback = turn
    readback("QUARANTINED")
    monkeypatch.setattr(invoke, "_dispatch_invoke", lambda *a, **k: {"text": "ok"})
    assert invoke.invoke_agent_text(_agent(), "hi")["text"] == "ok"
    assert calls == []


def test_a_platform_error_is_not_probed(monkeypatch, turn):
    calls, readback = turn
    readback("QUARANTINED")

    def refuse(*_a, **_k):
        raise AppError("agent.not_ready", "not ready", status_code=409)

    monkeypatch.setattr(invoke, "_dispatch_invoke", refuse)
    with pytest.raises(AppError) as exc:
        invoke.invoke_agent_text(_agent(), "hi")
    assert exc.value.code == "agent.not_ready"
    assert calls == []


@pytest.mark.parametrize("agent", [
    _agent(method="harness"),
    _agent(resource_id=None),
])
def test_harness_and_undeployed_agents_have_no_quarantine(turn, agent):
    calls, readback = turn
    readback("QUARANTINED")
    assert invoke.quarantine_refusal(agent, object()) is None
    assert calls == []


def test_a_stream_refused_before_its_first_event_is_named(monkeypatch, turn):
    _calls, readback = turn
    readback("QUARANTINED")

    def events(*_a, **_k):
        raise _refused()
        yield  # pragma: no cover - makes this a generator

    monkeypatch.setattr(invoke, "_invoke_agent_events", events)
    with pytest.raises(AppError) as exc:
        list(invoke.invoke_agent_events(_agent(), "hi"))
    assert exc.value.code == invoke.QUARANTINED


def test_a_stream_that_already_delivered_keeps_its_own_error(monkeypatch, turn):
    calls, readback = turn
    readback("QUARANTINED")

    def events(*_a, **_k):
        yield {"event": "delta", "data": {"text": "partial"}}
        raise _refused()

    monkeypatch.setattr(invoke, "_invoke_agent_events", events)
    seen = []
    with pytest.raises(ClientError):
        for event in invoke.invoke_agent_events(_agent(), "hi"):
            seen.append(event)
    assert seen == [{"event": "delta", "data": {"text": "partial"}}]
    assert calls == []


# Bound at import, before the conftest autouse fixture replaces the module attribute.
_REAL_STATUS = invoke.runtime_quarantine_status


@pytest.mark.parametrize("detail,expected", [
    ({"status": "READY", "quarantineStatus": "QUARANTINED"}, "QUARANTINED"),
    ({"status": "READY"}, None),  # the field is absent unless a quarantine applies
])
def test_the_readback_reads_get_agent_runtime(monkeypatch, detail, expected):
    seen = {}

    def get_runtime(client, runtime_id, **_k):
        seen["args"] = (client, runtime_id)
        return detail

    monkeypatch.setattr(invoke, "control_client", lambda workspace: "control")
    monkeypatch.setattr(invoke.rt, "get_runtime", get_runtime)
    assert _REAL_STATUS(_agent(), object()) == expected
    assert seen["args"] == ("control", "rt_demo-abcdefghij")
