"""Overview endpoint: live tiles + service health from resources and ledger."""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import app.routers.overview as overview_mod
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation.models import EvalRun
from app.models.ledger import Agent, ChatSession
from app.services import governance
from app.services.workspace import WorkspaceContext
from tests.conftest import set_default_resources, ws_ctx


def _seed():
    db = SessionLocal()
    agent = Agent(
        workspace_id=DEFAULT_WORKSPACE_ID,
        name="ov-agent", method="harness", status="active", spec={})
    db.add(agent)
    db.flush()
    db.add(ChatSession(
        workspace_id=DEFAULT_WORKSPACE_ID,
        agent_id=agent.id, session_id="s1", turns=2))
    stale = ChatSession(
        workspace_id=DEFAULT_WORKSPACE_ID,
        agent_id=agent.id, session_id="s2", turns=1)
    stale.last_at = datetime.now(UTC) - timedelta(days=3)
    db.add(stale)
    db.add(
        EvalRun(
            workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
            agent_name=agent.name,
            status="completed",
            scores=[{"evaluatorId": "Builtin.Helpfulness", "score": 1.0},
                    {"evaluatorId": "Builtin.Correctness", "score": 0.5}],
        )
    )
    db.commit()
    db.close()


def test_overview_tiles_and_health(client, monkeypatch):
    _seed()
    records = [
        {"recordId": "r1", "descriptorType": "A2A", "status": "APPROVED"},
        {"recordId": "r2", "descriptorType": "MCP", "status": "DRAFT"},
        {"recordId": "r3", "descriptorType": "AGENT_SKILLS", "status": "APPROVED"},
        {"recordId": "r4", "descriptorType": "A2A", "status": "DEPRECATED"},
    ]
    monkeypatch.setattr(overview_mod, "console_list", lambda _ws: records)
    monkeypatch.setattr(overview_mod, "_traces_active", lambda _ws: True)
    monkeypatch.setattr(
        overview_mod, "read_policy_engine_id", lambda _c, _ws: "pe-live"
    )
    overview_mod._cache.clear()

    res = client.get("/api/overview")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["registry_assets"] == {"agents": 1, "tools": 1, "skills": 1, "total": 3}
    assert body["active_sessions"] == 1  # 3-day-old session excluded
    score = body["eval_score"]
    assert (score["mean"], score["scores"], score["runs"]) == (0.75, 2, 1)
    assert score["from"] == score["to"] and score["from"]
    assert body["eval_runs"] == 1
    assert body["services"]["observability"] is True
    assert body["services"]["policy"] is True
    assert body["service_detail"]["policy"] == "pe-live"
    assert set(body["services"]) == {
        "gateway", "memory", "registry", "policy", "evaluation", "observability",
    }


def _quiet(monkeypatch, *, traces=False, engine=""):
    monkeypatch.setattr(overview_mod, "console_list", lambda _ws: [])
    monkeypatch.setattr(overview_mod, "_traces_active", lambda _ws: traces)
    monkeypatch.setattr(overview_mod, "read_policy_engine_id", lambda _c, _ws: engine)
    overview_mod._cache.clear()


def _refuse(self, name, **_):
    raise RuntimeError(f"no {name}")


def _run(scores, created, status="completed"):
    with SessionLocal() as db:
        db.add(EvalRun(workspace_id=DEFAULT_WORKSPACE_ID, agent_id="a", agent_name="a",
                       status=status, scores=scores, created_at=created))
        db.commit()


def test_the_average_score_turns_lower_is_better_around_and_says_its_period(
    client, monkeypatch
):
    _quiet(monkeypatch)
    july, october = datetime(2026, 7, 9, tzinfo=UTC), datetime(2026, 10, 27, tzinfo=UTC)
    _run([{"evaluatorId": "Builtin.Correctness", "score": 0.9},
          # a refusal rate: 0.1 is a good result, so it counts as 0.9
          {"evaluatorId": "Builtin.Refusal", "score": 0.1}], july)
    _run([{"evaluatorId": "arn:aws:bedrock-agentcore:::evaluator/Builtin.Refusal",
           "score": 0.0},
          {"evaluatorId": "Builtin.Correctness", "score": None}], october)
    # neither a run without a score nor one that did not complete stretches the period
    _run([], datetime(2026, 12, 1, tzinfo=UTC))
    _run([{"evaluatorId": "Builtin.Correctness", "score": 0.0}],
         datetime(2026, 12, 2, tzinfo=UTC), status="failed")
    body = client.get("/api/overview").json()
    assert body["eval_score"] == {
        "mean": 0.933, "scores": 3, "runs": 2,
        "from": july.replace(tzinfo=None).isoformat(),
        "to": october.replace(tzinfo=None).isoformat(),
    }
    assert body["eval_runs"] == 3
    assert "eval_pass_rate" not in body


def test_no_score_is_no_average(client, monkeypatch):
    _quiet(monkeypatch)
    assert client.get("/api/overview").json()["eval_score"] == {
        "mean": None, "scores": 0, "runs": 0, "from": None, "to": None}


def test_a_service_nobody_checked_is_configured_and_not_verified(client, monkeypatch):
    _seed()
    _quiet(monkeypatch, traces=True, engine="pe-live")
    set_default_resources({"gateway_id": "gw-1", "memory_id": "mem-1", "registry_id": ""})
    body = client.get("/api/overview").json()
    assert body["service_state"] == {
        "gateway": "configured", "memory": "configured", "registry": "missing",
        "policy": "verified", "evaluation": "configured", "observability": "verified",
    }
    # the boolean keeps its meaning: there is one
    assert body["services"]["gateway"] is True


def test_a_failed_check_is_unknown_and_not_missing(client, monkeypatch):
    monkeypatch.setattr(overview_mod, "console_list", lambda _ws: [])
    overview_mod._cache.clear()
    governance._engine_cache.clear()
    set_default_resources({"gateway_id": "gw-1"})
    broken = MagicMock()
    broken.get_gateway.side_effect = RuntimeError("no access")
    monkeypatch.setattr(overview_mod, "control_client", lambda _ws: broken)
    monkeypatch.setattr(WorkspaceContext, "client", _refuse)
    state = client.get("/api/overview").json()["service_state"]
    assert (state["policy"], state["observability"]) == ("unknown", "unknown")


def test_an_old_answer_is_not_a_check(client, monkeypatch):
    """Read yesterday, refused today: nothing was checked just now."""
    long_ago = time.monotonic() - 24 * 3600
    monkeypatch.setattr(overview_mod, "console_list", lambda _ws: [])
    set_default_resources({"gateway_id": "gw-1"})
    overview_mod._cache.clear()
    overview_mod._slot(DEFAULT_WORKSPACE_ID).update(traces=True, traces_at=long_ago)
    monkeypatch.setitem(governance._engine_cache, DEFAULT_WORKSPACE_ID, (long_ago, "pe-old"))
    broken = MagicMock()
    broken.get_gateway.side_effect = RuntimeError("no access")
    monkeypatch.setattr(overview_mod, "control_client", lambda _ws: broken)
    monkeypatch.setattr(WorkspaceContext, "client", _refuse)
    body = client.get("/api/overview").json()
    assert body["service_state"]["policy"] == body["service_state"]["observability"] == "unknown"
    # what was last known is still what the booleans say
    assert body["services"]["policy"] is body["services"]["observability"] is True
    assert body["service_detail"]["policy"] == "pe-old"


def test_a_check_within_the_cache_window_still_counts(client, monkeypatch):
    monkeypatch.setattr(overview_mod, "console_list", lambda _ws: [])
    set_default_resources({"gateway_id": "gw-1"})
    overview_mod._cache.clear()
    now = time.monotonic()
    overview_mod._slot(DEFAULT_WORKSPACE_ID).update(traces=True, traces_at=now)
    monkeypatch.setitem(governance._engine_cache, DEFAULT_WORKSPACE_ID, (now, "pe-now"))
    monkeypatch.setattr(overview_mod, "control_client", lambda _ws: MagicMock())
    monkeypatch.setattr(WorkspaceContext, "client", _refuse)
    state = client.get("/api/overview").json()["service_state"]
    assert (state["policy"], state["observability"]) == ("verified", "verified")


def test_the_policy_pages_keep_the_last_confirmed_engine(monkeypatch):
    """The other readers of the cache: a failed read must not unconfigure them."""
    workspace = ws_ctx({"gateway_id": "gw-1"})
    monkeypatch.setitem(
        governance._engine_cache, workspace.id, (time.monotonic() - 24 * 3600, "pe-old"))
    broken = MagicMock()
    broken.get_gateway.side_effect = RuntimeError("no access")
    assert governance.attached_policy_engine_id(broken, workspace) == "pe-old"
    assert governance.require_attached_policy_engine_id(broken, workspace) == "pe-old"
    assert governance.read_policy_engine_id(broken, workspace) is None


def test_overview_registry_failure_falls_back_to_cache(client, monkeypatch):
    def boom(_ws):
        raise RuntimeError("registry down")

    monkeypatch.setattr(overview_mod, "console_list", boom)
    monkeypatch.setattr(overview_mod, "_traces_active", lambda _ws: False)
    monkeypatch.setattr(
        overview_mod, "read_policy_engine_id", lambda _c, _ws: ""
    )
    overview_mod._cache["default"] = {
        "assets_at": 0.0, "assets": {"agents": 7, "tools": 0, "skills": 0},
        "traces_at": 0.0, "traces": None,
    }
    res = client.get("/api/overview")
    assert res.status_code == 200
    assert res.json()["registry_assets"]["agents"] == 7


def test_overview_exposes_registry_unavailable_reason(client, monkeypatch):
    set_default_resources({
        "registry_id": "",
        "registry_unavailable_reason": "blocked by account policy",
    })
    monkeypatch.setattr(overview_mod, "_traces_active", lambda _ws: False)
    monkeypatch.setattr(
        overview_mod, "read_policy_engine_id", lambda _c, _ws: ""
    )
    overview_mod._cache.clear()

    response = client.get("/api/overview")

    assert response.status_code == 200
    body = response.json()
    assert body["services"]["registry"] is False
    assert body["service_detail"]["registry"] == "blocked by account policy"


def test_policy_health_reads_live_gateway_attachment(monkeypatch):
    control = MagicMock()
    control.get_gateway.return_value = {
        "policyEngineConfiguration": {
            "arn": (
                "arn:aws:bedrock-agentcore:us-west-2:111:"
                "policy-engine/launchpad_pe-abc"
            )
        }
    }
    workspace = ws_ctx({"gateway_id": "launchpad-gw-1"})
    governance._engine_cache.clear()

    assert governance.attached_policy_engine_id(control, workspace) == "launchpad_pe-abc"
    control.get_gateway.assert_called_once_with(
        gatewayIdentifier="launchpad-gw-1"
    )
