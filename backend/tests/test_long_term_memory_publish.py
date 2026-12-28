"""``memory.long_term: false`` on the publishes that do not go through the forms: gated
releases, canaries, promotions, stored specs from before the flag, and a client that sends
back what it read (`memory_ownership`, `dlc.releases.memory_specs_in_use`)."""

import json
import types
from datetime import UTC, datetime, timedelta

import pytest

import app.routers.agents as agents_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer.pipeline import create_deployment
from app.dlc import releases
from app.models.dlc import ReleaseRecord
from app.models.ledger import Agent, SpecSnapshot
from app.optimization import canary_infra, canary_routers, canary_service
from app.schemas.agent import AgentSpec
from app.services import agent_iam, memory_ownership, prompt_drift
from app.services import harness_convert as hc
from app.services.snapshots import record_snapshot
from app.services.workspace import context_for_workspace
from tests.conftest import set_default_resources, ws_ctx
from tests.test_harness_convert import FIXTURES, PYPROJECT, _source_agent
from tests.test_long_term_memory_off import OFF, ON, PINNED, SHARED, _body, _row
from tests.test_promotion_execution import (  # noqa: F401 — fixtures
    admin,
    clock,
    execute,
    gated_app,
    promotion_row,
    seed_bundle,
    seed_promotion,
    target_agent,
    world,
)
from tests.test_runtime_config import seed_runtime
from tests.test_runtime_config_deployers import RESOURCES
from tests.test_runtime_config_recovery import (
    VersionedControl,
    stub_canary_setup,
    stub_mint_build,
)

NONE = {"short_term": False, "long_term": False, "memory_id": None}


@pytest.fixture
def ledger(client, monkeypatch):
    set_default_resources({"memory_id": SHARED, "memory_arn": f"arn:aws:x:::memory/{SHARED}"})
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    return client


# ── a client that sends back what it read ──────────────────────────────────────


def test_a_harness_spec_read_back_can_be_sent_again(ledger):
    created = ledger.post("/api/agents", json=_body("rt-none", OFF)).json()["agent"]
    assert created["spec"]["memory"] == NONE  # exactly these three fields
    _finish(created["id"], "1")
    again = ledger.post(f"/api/agents/{created['id']}/redeploy", json=created["spec"])
    assert again.status_code == 202, again.text
    assert again.json()["agent"]["spec"]["memory"] == NONE
    fresh = ledger.post("/api/agents", json={**created["spec"], "name": "rt-none-2"})
    assert fresh.status_code == 202 and fresh.json()["agent"]["spec"]["memory"] == NONE


def test_a_harness_with_long_term_memory_and_its_own_memory_is_stored_as_sent(
    ledger, monkeypatch
):
    _pin(monkeypatch, strategies=[{"strategyId": "s"}])
    sent = {**ON, "memory_id": PINNED}
    created = ledger.post("/api/agents", json=_body("rt-on", sent)).json()["agent"]
    assert created["spec"]["memory"] == sent


def _pin(monkeypatch, strategies) -> None:
    """``PINNED`` is managed everywhere, ACTIVE, and has these strategies."""
    monkeypatch.setattr(memory_ownership, "is_managed", lambda *a, **k: True)
    control = types.SimpleNamespace(
        get_memory=lambda memoryId: {"memory": {"status": "ACTIVE", "strategies": strategies}})
    monkeypatch.setattr(memory_ownership, "control_client", lambda ws: control)


def _finish(agent_id: str, version: str) -> None:
    """The newest snapshot's deploy succeeded as this version."""
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    agent.version, agent.status, agent.resource_id = version, "active", "h-1"
    snap = db.query(SpecSnapshot).filter_by(agent_id=agent_id).order_by(
        SpecSnapshot.seq.desc()).first()
    snap.aws_version = version
    db.commit()
    db.close()


# ── the execution role is one for every version ────────────────────────────────


class FakeIam:
    def __init__(self):
        self.policies: dict[str, dict] = {}

    def create_role(self, **kw):
        return {"Role": {"Arn": f"arn:aws:iam::1:role/{kw['RoleName']}", "RoleId": "R"}}

    def put_role_policy(self, *, RoleName, PolicyName, PolicyDocument):  # noqa: N803
        self.policies[PolicyName] = json.loads(PolicyDocument)

    def __getattr__(self, name):
        return lambda **kw: {}


def _granted(agent_id: str) -> list[str]:
    """The memories the role may use after the provision stage of the stored spec."""
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    iam = FakeIam()
    agent_iam.provision_execution_role(
        agent, AgentSpec(**agent.spec), types.SimpleNamespace(per_agent_execution_roles=True),
        context_for_workspace(DEFAULT_WORKSPACE_ID), iam=iam)
    db.close()
    policy = iam.policies[agent_iam.capability_policy_name(agent.name)]
    found = [s["Resource"] for s in policy["Statement"] if s["Sid"] == "AgentCoreMemory"]
    arns = found[0] if found and isinstance(found[0], list) else found
    return [arn.rsplit("/", 1)[1] for arn in arns]


def _publish(agent_id: str, memory: dict, version: str, *, gated: bool = True) -> list[str]:
    """One publish: snapshot, provision, and (gated) a pending release. Returns the grant."""
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    live = releases.live_version(db, agent)
    agent.spec = {**agent.spec, "memory": memory}
    create_deployment(db, agent, mode="update")
    db.close()
    granted = _granted(agent_id)
    _finish(agent_id, version)
    if gated:
        db = SessionLocal()
        db.add(ReleaseRecord(
            workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, candidate_version=version,
            candidate_endpoint="candidate", previous_live_version=live, decision="pending"))
        db.commit()
        db.close()
    return granted


def _sign(agent_id: str) -> None:
    db = SessionLocal()
    record = releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id)
    record.decision, record.decided_at = "released", datetime.now(UTC)
    db.commit()
    db.close()


@pytest.fixture
def gated(ledger):
    """A Harness on `live`, version 1, writing to the shared memory."""
    agent_id = _row("gated", ON, endpoint_mode="live", version="1")
    db = SessionLocal()
    record_snapshot(db, db.get(Agent, agent_id)).aws_version = "1"
    db.commit()
    db.close()
    return agent_id


def _serving(client, agent_id: str) -> dict | None:
    return client.get(f"/api/agents/{agent_id}").json()["serving_memory"]


def test_the_live_and_the_rollback_version_keep_their_memory_grant(ledger, gated):
    on = {"short_term": True, "long_term": True}
    off = {"short_term": False, "long_term": False}
    assert _serving(ledger, gated) == on

    # version 2 turns memory off and waits for its release: `live` is still version 1
    assert _publish(gated, OFF, "2") == [SHARED]
    assert _serving(ledger, gated) == on
    # signed: version 2 serves, a rollback would still go back to version 1
    _sign(gated)
    assert _serving(ledger, gated) == off
    assert _publish(gated, OFF, "3") == [SHARED]
    # version 3 signed: a rollback goes to version 2 now, so the next publish drops it
    _sign(gated)
    assert _publish(gated, OFF, "4") == []


def test_a_rolled_back_release_serves_with_its_memory_again(ledger, gated, monkeypatch):
    _publish(gated, OFF, "2")
    _sign(gated)
    monkeypatch.setattr(releases, "endpoint_version", lambda *a: "2")
    monkeypatch.setattr(releases, "point_endpoint", lambda *a, **k: {})
    db = SessionLocal()
    releases.rollback(db, db.get(Agent, gated), None, actor="ops")
    db.commit()
    assert releases.live_version(db, db.get(Agent, gated)) == "1"
    db.close()
    assert _serving(ledger, gated) == {"short_term": True, "long_term": True}
    assert _publish(gated, OFF, "3") == [SHARED]


def test_a_direct_publish_after_a_gated_one_is_what_live_serves(ledger, gated):
    _publish(gated, OFF, "2")
    db = SessionLocal()
    db.query(ReleaseRecord).update(
        {"created_at": datetime.now(UTC) - timedelta(minutes=1), "decision": "superseded"})
    db.commit()
    db.close()
    _publish(gated, OFF, "3", gated=False)
    db = SessionLocal()
    assert releases.live_version(db, db.get(Agent, gated)) == "3"
    db.close()


def test_the_version_being_replaced_keeps_its_grant_until_the_next_publish(ledger):
    """Without a gate too: it answers until the new version is ready, open sessions stay
    on it, and it goes on serving when the publish fails."""
    agent_id = _row("plain", ON, version="1")
    db = SessionLocal()
    record_snapshot(db, db.get(Agent, agent_id)).aws_version = "1"
    db.commit()
    db.close()
    assert _publish(agent_id, OFF, "2", gated=False) == [SHARED]
    assert _publish(agent_id, OFF, "3", gated=False) == []
    assert _serving(ledger, agent_id) is None


def test_a_new_harness_without_memory_gets_no_grant(ledger):
    created = ledger.post("/api/agents", json=_body("fresh", OFF)).json()["agent"]
    assert _granted(created["id"]) == []


# ── canary ─────────────────────────────────────────────────────────────────────

EXPORTED = "MEMORY_MEMORY_LAUNCHPAD_MEMORY_ABC_ID"


def test_a_canary_of_an_old_converted_agent_follows_the_same_rule(
    ledger, monkeypatch, tmp_path
):
    set_default_resources({**RESOURCES, "memory_id": SHARED})
    agent_id = seed_runtime(None)
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    agent.spec = {**agent.spec, "memory": {**OFF, "memory_id": None},
                  "code_bundle": {"main.py": "x"}, "env": {EXPORTED: SHARED}}
    db.commit()
    db.refresh(agent)
    control = VersionedControl()
    monkeypatch.setattr(canary_service, "control_client", lambda _ws: control)
    row = canary_service.start_canary(agent, AgentSpec(**agent.spec), ws_ctx(RESOURCES))
    db.close()
    minted = {}
    stub_mint_build(monkeypatch, tmp_path)
    stub_canary_setup(monkeypatch)
    real = canary_infra.runtime_environment
    monkeypatch.setattr(canary_infra, "runtime_environment",
                        lambda *a, **k: minted.setdefault("env", real(*a, **k)))
    canary_service.act_setup(row.id, lambda _m: None)
    assert EXPORTED not in minted["env"] and "LAUNCHPAD_MEMORY_ID" not in minted["env"]
    canary_service.act_complete(row.id, lambda _m: None, allow_non_significant=False)
    db = SessionLocal()
    assert db.get(Agent, agent_id).spec["memory"] == NONE
    db.close()


def test_a_canary_candidate_may_not_name_a_memory_that_extracts(ledger, monkeypatch):
    _pin(monkeypatch, strategies=[{"strategyId": "s"}])
    agent_id = _row("canary-pin", OFF, method="zip_runtime", version="1", spec={
        **_body("canary-pin", {**OFF, "memory_id": PINNED}, "zip_runtime"),
        "code_bundle": {"main.py": "x"}})
    monkeypatch.setattr(canary_routers, "_eligible_agent",
                        lambda db, ws, aid, viewer: db.get(Agent, aid))
    res = ledger.post("/api/runtime-canaries", json={
        "agent_id": agent_id, "candidate": {"system_prompt": "New."}})
    assert (res.status_code, res.json()["code"]) == (422, "agent.memory_extracts_long_term")


# ── promotion ──────────────────────────────────────────────────────────────────


def _bundle(monkeypatch, prompt: str, memory: dict) -> str:
    from tests import test_promotion_execution as base

    plain = base.spec
    with monkeypatch.context() as patch:
        patch.setattr(base, "spec", lambda *a: {**plain(*a), "memory": dict(memory)})
        return seed_bundle(prompt)


def test_a_promotion_rollback_restores_the_memory_the_target_had(
    admin, world, monkeypatch  # noqa: F811
):
    first = seed_promotion(_bundle(monkeypatch, "v1", OFF))
    execute(admin, first)
    assert target_agent().spec["memory"]["short_term"] is False  # a publish: the rule holds
    second = seed_promotion(_bundle(monkeypatch, "v2", ON))
    execute(admin, second)
    assert admin.post(f"/api/promotions/{second}/rollback").status_code == 202
    assert promotion_row(second).status == "rolled_back"
    assert target_agent().spec["memory"] == OFF  # the previous bundle, as it was


def test_a_failed_promotion_puts_the_previous_memory_back(
    admin, world, monkeypatch  # noqa: F811
):
    execute(admin, seed_promotion(_bundle(monkeypatch, "v1", ON)))
    db = SessionLocal()
    agent = db.get(Agent, target_agent().id)
    agent.spec = {**agent.spec, "memory": dict(OFF)}  # deployed before the rule
    db.commit()
    db.close()
    world["answer"] = ""  # the smoke test fails after the publish
    execute(admin, seed_promotion(_bundle(monkeypatch, "v2", ON)))
    assert target_agent().spec["system_prompt"] == "v1"
    assert target_agent().spec["memory"] == OFF


@pytest.mark.parametrize("strategies", [[{"strategyId": "s"}], []])
def test_a_promotion_may_not_map_to_a_memory_that_extracts(
    admin, world, monkeypatch, strategies  # noqa: F811
):
    from app.services import resource_mapping

    _pin(monkeypatch, strategies)
    real = resource_mapping.resolve_spec

    def mapped(*args, **kwargs):
        out = real(*args, **kwargs)
        out.spec["memory"] = {**OFF, "memory_id": PINNED}
        return out

    monkeypatch.setattr(resource_mapping, "resolve_spec", mapped)
    promotion_id = seed_promotion(_bundle(monkeypatch, "v1", ON))
    execute(admin, promotion_id)
    row = promotion_row(promotion_id)
    if strategies:
        assert row.status == "failed" and "agent.memory_extracts_long_term" in row.error
        assert target_agent() is None
    else:
        assert row.status == "succeeded", row.error


# ── stored specs from before the flag ──────────────────────────────────────────

LEGACY = {"name": "legacy", "method": "harness", "model_id": "m", "system_prompt": "Hi."}


def test_an_adopted_aws_prompt_keeps_a_legacy_agents_memory(monkeypatch):
    monkeypatch.setattr(prompt_drift, "read", lambda c, a: {
        "status": "drifted", "aws_version": "2", "aws_prompt": "New."})
    spec, _ = prompt_drift.adopt_spec(None, types.SimpleNamespace(spec=dict(LEGACY)), "2")
    assert (spec.system_prompt, spec.memory.long_term) == ("New.", True)


def test_an_accepted_recommendation_keeps_a_legacy_agents_memory(ledger, monkeypatch):
    from app.evaluation import recommendations
    from app.evaluation import routers as eval_routers

    agent_id = _row("legacy", OFF, spec=dict(LEGACY), version="1")
    monkeypatch.setattr(eval_routers, "_run_in",
                        lambda *a, **k: types.SimpleNamespace(agent_id=agent_id))
    monkeypatch.setattr(recommendations, "acceptance_target",
                        lambda db, run, rec: (object(), db.get(Agent, agent_id), "Better."))
    monkeypatch.setattr(recommendations, "edited_prompt", lambda row: None)
    monkeypatch.setattr(recommendations, "record_acceptance", lambda *a, **k: None)
    monkeypatch.setattr(recommendations, "out", lambda row: {})
    res = ledger.post("/api/eval/runs/r1/recommendations/rec1/accept", json={})
    assert res.status_code < 300, res.text
    db = SessionLocal()
    assert db.get(Agent, agent_id).spec["memory"]["long_term"] is True
    db.close()


def test_a_rollback_to_a_legacy_snapshot_keeps_its_memory(ledger):
    agent_id = _row("legacy", OFF, method="zip_runtime", spec={
        **LEGACY, "method": "zip_runtime"})
    db = SessionLocal()
    seq = record_snapshot(db, db.get(Agent, agent_id)).seq
    db.get(Agent, agent_id).spec = AgentSpec(**_body("legacy", OFF, "zip_runtime")).model_dump()
    db.commit()
    db.close()
    res = ledger.post(f"/api/agents/{agent_id}/snapshots/{seq}/rollback")
    assert res.status_code == 202, res.text
    assert res.json()["agent"]["spec"]["memory"] == {**ON, "memory_id": None}


@pytest.mark.parametrize(("stored", "kept"), [
    ({}, ON), ({"memory": dict(OFF)}, {"short_term": False, "long_term": False}),
    ({"memory": {**OFF, "memory_id": PINNED}}, OFF),
])
def test_a_converted_agent_gets_the_memory_its_harness_means(monkeypatch, stored, kept):
    monkeypatch.setattr(hc, "resolve_pins", lambda *a, **k: [])
    source = _source_agent()
    source.spec = {**LEGACY, **stored}
    files = {
        "main.py": (FIXTURES / "harness_export_nomemory_main.py").read_text(),
        "pyproject.toml": PYPROJECT,
    }
    spec = hc.build_conversion_spec(
        source, files, ["bedrock-agentcore==1.17.*"], "legacy-rt", ws_ctx({}))
    assert {k: getattr(spec.memory, k) for k in ("short_term", "long_term")} == kept


