"""Runtime platform version V1 is being retired (GLOSSARY.md): a new agent runs on V2
and never chooses V1, no agent moves onto V1, and an agent already on V1 keeps it."""

from types import SimpleNamespace

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.deployer.runtime_config import platform_version_gate
from app.models.ledger import Agent, Job
from app.schemas.agent import AgentSpec
from tests.test_runtime_config import CONSUMPTION, no_deploy, seed_runtime, spec_input  # noqa: F401

V1 = {"platform_version": "V1", "billing_model": "consumption"}


def test_gate_refuses_v1_for_a_new_agent_and_for_a_move_onto_it():
    v1 = AgentSpec(**spec_input(runtime_config=V1))
    with pytest.raises(AppError) as exc:
        platform_version_gate(v1)
    assert exc.value.code == "runtime_config.v1_retired"
    assert exc.value.status_code == 422
    # a V2 agent, and a legacy agent with no platform set, never move onto V1
    for stored in ({"runtime_config": CONSUMPTION}, {"method": "zip_runtime"}):
        with pytest.raises(AppError):
            platform_version_gate(v1, previous_spec=stored)


def test_gate_keeps_an_agent_already_on_v1_and_passes_everything_else():
    platform_version_gate(AgentSpec(**spec_input(runtime_config=V1)),
                          previous_spec={"runtime_config": V1})
    platform_version_gate(AgentSpec(**spec_input(runtime_config=CONSUMPTION)))
    platform_version_gate(AgentSpec(**spec_input()))


def test_create_route_refuses_v1_before_any_row_or_job(client, no_deploy):  # noqa: F811
    response = client.post("/api/agents", json=spec_input(runtime_config=V1))
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "runtime_config.v1_retired"
    assert no_deploy == []
    with SessionLocal() as db:
        assert db.query(Agent).count() == 0
        assert db.query(Job).count() == 0


def test_create_route_defaults_a_new_agent_to_v2(client, no_deploy):  # noqa: F811
    response = client.post("/api/agents", json=spec_input())
    assert response.status_code == 202, response.text
    assert response.json()["agent"]["spec"]["runtime_config"]["platform_version"] == "V2"


@pytest.mark.parametrize("stored", [V1, None])
def test_redeploy_keeps_v1_only_where_it_already_is(client, no_deploy, stored):  # noqa: F811
    agent_id = seed_runtime(stored)
    response = client.post(f"/api/agents/{agent_id}/redeploy",
                           json=spec_input(system_prompt="Edited.", runtime_config=V1))
    if stored is None:
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "runtime_config.v1_retired"
        return
    assert response.status_code == 202, response.text
    assert response.json()["agent"]["spec"]["runtime_config"]["platform_version"] == "V1"


def test_redeploy_of_a_v1_agent_omitting_the_platform_keeps_v1(client, no_deploy):  # noqa: F811
    agent_id = seed_runtime(V1)
    response = client.post(f"/api/agents/{agent_id}/redeploy", json=spec_input())
    assert response.status_code == 202, response.text
    assert response.json()["agent"]["spec"]["runtime_config"]["platform_version"] == "V1"


def test_promotion_never_creates_a_v1_agent_in_the_target(monkeypatch):
    from app.services import promotion

    bundle = SimpleNamespace(method="zip_runtime", agent_name="a1",
                             spec=AgentSpec(**spec_input(runtime_config=V1)).model_dump())
    target = SimpleNamespace(id="ws2", region="us-west-2")
    monkeypatch.setattr(promotion, "target_holder", lambda *a: (None, False))
    with pytest.raises(AppError) as exc:
        promotion.assert_cpu_architecture_fits(None, bundle, target)
    assert exc.value.code == "promotion.v1_retired"
    v2_holder = SimpleNamespace(resource_id="rt-1", spec={"runtime_config": CONSUMPTION})
    monkeypatch.setattr(promotion, "target_holder", lambda *a: (v2_holder, False))
    with pytest.raises(AppError):
        promotion.assert_cpu_architecture_fits(None, bundle, target)
    v1_holder = SimpleNamespace(resource_id="rt-1", spec={"runtime_config": V1})
    monkeypatch.setattr(promotion, "target_holder", lambda *a: (v1_holder, False))
    promotion.assert_cpu_architecture_fits(None, bundle, target)
