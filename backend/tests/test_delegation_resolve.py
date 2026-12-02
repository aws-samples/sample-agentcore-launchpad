"""Delegation allow-list resolution and the shared-role refusal."""

import pytest
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import project_context
from app.deployer import container
from app.models.ledger import Agent
from app.routers import agents as agents_router
from app.schemas.agent import AgentSpec
from app.services import aws_clients, delegation
from app.templates import context_layer_support
from tests.coa_fakes import NAMESPACE
from tests.conftest import TEST_PROJECT
from tests.test_project_scope import _project

RT = "arn:aws:bedrock-agentcore:us-east-1:111122223333:runtime/spec_ab12cd-XyZ0123456"
HA = "arn:aws:bedrock-agentcore:us-east-1:111122223333:harness/hr_ab12cd-Qwe0123456"


def _row(name, *, project=TEST_PROJECT, **fields) -> str:
    base = {"workspace_id": DEFAULT_WORKSPACE_ID, "name": name, "method": "zip_runtime",
            "status": "active", "arn": RT, "spec": {"protocol": "http"},
            "inbound_auth_mode": "iam"}
    db = SessionLocal()
    try:
        with project_context(project):
            row = Agent(**{**base, **fields})
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def _spec(*ids, method="zip_runtime") -> AgentSpec:
    return AgentSpec(name="router", method=method, system_prompt="r", model_id="m",
                     delegation={"allow": [{"agent_id": i} for i in ids]})


def _resolve(spec, *, agent_id=None, drop=False, log=None):
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            return delegation.resolve_allow(db, spec, agent_id=agent_id,
                                            workspace_id=DEFAULT_WORKSPACE_ID,
                                            drop_ineligible=drop, log=log)
    finally:
        db.close()


def test_resolution_fills_kind_and_arn_and_replaces_forged_ones():
    rt = _row("spec-rt")
    ha = _row("spec-ha", method="harness", arn=HA)
    spec = AgentSpec(**{**_spec(rt, ha).model_dump(),
                        "delegation": {"allow": [{"agent_id": rt, "arn": HA}, {"agent_id": ha}]}})
    assert _resolve(spec) == [{"agent_id": rt, "kind": "runtime", "arn": RT},
                              {"agent_id": ha, "kind": "harness", "arn": HA}]


def test_no_delegation_resolves_to_nothing_and_keeps_the_spec():
    plain = AgentSpec(name="plain", method="zip_runtime", system_prompt="r", model_id="m")
    assert _resolve(plain) == []
    db = SessionLocal()
    try:
        assert delegation.resolved_spec(db, plain, agent_id=None,
                                        workspace_id=DEFAULT_WORKSPACE_ID) is plain
    finally:
        db.close()


@pytest.mark.parametrize("fields,reason,kept", [
    ({"status": "draft", "arn": None}, "not_deployed", False),  # no ARN: nothing to keep
    ({"status": "deploying"}, "not_deployed", True),  # a deploy in flight: transient
    ({"status": "failed"}, "not_deployed", True),
    ({"spec": {"protocol": "mcp"}}, "protocol", True),
    ({"inbound_auth_mode": "jwt", "inbound_auth_config": {"mode": "jwt"}}, "jwt_inbound", True),
    ({"method": "other"}, "not_agent", False),
])
def test_ineligible_is_422_when_strict_and_dropped_only_when_gone_when_lenient(
        fields, reason, kept):
    ok = _row(f"ok-{reason}-{kept}")
    target = _row(f"x-{reason}-{kept}", **fields)
    with pytest.raises(AppError) as err:
        _resolve(_spec(target))
    assert err.value.code == f"delegation.{reason}" and err.value.status_code == 422
    lines: list[str] = []
    got = _resolve(_spec(ok, target), drop=True, log=lines.append)
    assert [a["agent_id"] for a in got] == ([ok, target] if kept else [ok])
    if kept:  # the ledger's facts, not the client's
        assert got[1] == {"agent_id": target, "kind": "runtime", "arn": RT}
    assert reason in lines[0] and ("kept" if kept else "dropped") in lines[0]


def test_self_foreign_project_and_missing():
    own = _row("own")
    with pytest.raises(AppError, match="itself"):
        _resolve(_spec(own), agent_id=own)
    _project("alpha")
    theirs = _row("theirs", project="alpha")
    with pytest.raises(NotFoundError):
        _resolve(_spec(theirs))
    with pytest.raises(NotFoundError):
        _resolve(_spec("missing"))
    lines: list[str] = []
    assert _resolve(_spec(own, "missing"), drop=True, log=lines.append) == [
        {"agent_id": own, "kind": "runtime", "arn": RT}]
    assert "missing" in lines[0]


def test_an_allow_list_that_dropping_empties_fails_closed():
    """An empty allow-list means every discoverable card: emptying must refuse."""
    gone = _row("x-emptied", status="deleted")
    with pytest.raises(AppError) as err:
        _resolve(_spec("missing", gone), drop=True)
    assert err.value.code == "delegation.allow_emptied" and err.value.status_code == 422
    # an explicitly empty list is the member's choice, not an emptied one
    assert _resolve(_spec()) == []


def test_shared_role_mode_refuses(monkeypatch):
    monkeypatch.setattr(get_settings(), "per_agent_execution_roles", False)
    with pytest.raises(AppError) as err:
        delegation.refuse_shared_role(_spec())
    assert err.value.code == "delegation.shared_role" and err.value.status_code == 422
    delegation.refuse_shared_role(AgentSpec(name="plain", method="zip_runtime",
                                            system_prompt="r", model_id="m"))  # no-op


# ── the deploy's generate stage ──────────────────────────────────────────────────


def _deploy_resolve(caller_id: str, lines: list[str]) -> tuple[AgentSpec, dict]:
    """``delegation.resolve_for_deploy`` the way a deploy worker runs it: no
    project is current on the worker thread."""
    db = SessionLocal()
    try:
        row = db.get(Agent, caller_id)
        spec = delegation.resolve_for_deploy(row, AgentSpec(**row.spec), lines.append)
        return spec, row.spec
    finally:
        db.close()


def test_generate_stage_writes_resolved_allow_list_back():
    specialist = _row("spec-gen")
    gone = _row("spec-gone", status="deleted")
    _project("beta")
    foreign = _row("spec-foreign", project="beta")
    stored = _spec(specialist, gone, foreign).model_dump()
    stored["delegation"]["allow"][0]["arn"] = HA  # forged
    caller = _row("router-gen", spec=stored)
    lines: list[str] = []
    spec, row_spec = _deploy_resolve(caller, lines)
    want = [{"agent_id": specialist, "kind": "runtime", "arn": RT}]
    assert [a.model_dump() for a in spec.delegation.allow] == want
    assert row_spec["delegation"] == {"allow": want}
    # the deleted and the other project's agent are dropped, each with a log line
    assert len(lines) == 2 and gone in lines[0] and foreign in lines[1]


def test_generate_stage_keeps_a_specialist_mid_deploy():
    busy = _row("spec-busy", status="deploying")
    caller = _row("router-busy", spec=_spec(busy).model_dump())
    lines: list[str] = []
    spec, row_spec = _deploy_resolve(caller, lines)
    want = {"allow": [{"agent_id": busy, "kind": "runtime", "arn": RT}]}
    assert spec.delegation.model_dump() == want and row_spec["delegation"] == want
    assert "kept (not_deployed)" in lines[0]


def test_generate_stage_fails_an_emptied_allow_list_and_writes_nothing_back():
    gone = _row("spec-all-gone", status="deleted")
    stored = _spec(gone).model_dump()
    caller = _row("router-emptied", spec=stored)
    with pytest.raises(RuntimeError, match="empty list would mean any agent"):
        _deploy_resolve(caller, [])
    db = SessionLocal()
    try:
        assert db.get(Agent, caller).spec["delegation"] == stored["delegation"]
    finally:
        db.close()


def _unproject(agent_id: str) -> None:
    db = SessionLocal()
    try:
        db.execute(text("UPDATE agents SET project_id = NULL WHERE id = :i"), {"i": agent_id})
        db.commit()
    finally:
        db.close()


def test_a_legacy_unprojected_delegator_cannot_reach_another_projects_agent():
    """Deployed under project_context(None) the session filters nothing: the explicit
    project check still drops another project's agent."""
    shared = _row("spec-unprojected")
    _unproject(shared)
    _project("gamma")
    foreign = _row("spec-gamma", project="gamma")
    caller = _row("router-legacy", spec=_spec(shared, foreign).model_dump())
    _unproject(caller)
    lines: list[str] = []
    spec, _ = _deploy_resolve(caller, lines)
    assert [a.agent_id for a in spec.delegation.allow] == [shared]
    assert foreign in lines[0] and "missing" in lines[0]


def test_resolution_keeps_private_attributes():
    """The zip deploy spec carries ``ContextLayerRef._gateway_url`` (gateway-mode COA,
    ``context_layer.expanded_spec``); a rebuild through model_dump would drop it."""
    specialist = _row("spec-coa")
    stored = AgentSpec(**{**_spec(specialist).model_dump(),
                          "context_layer": {"namespace_id": NAMESPACE, "via": "gateway"}})
    caller = _row("router-coa", spec=stored.model_dump())
    url = "https://gw.example/mcp"
    expanded = stored.model_copy(update={
        "context_layer": context_layer_support.bind_gateway_url(stored.context_layer, url)})
    assert context_layer_support.bound_gateway_url(expanded) == url
    db = SessionLocal()
    try:
        resolved = delegation.resolve_for_deploy(db.get(Agent, caller), expanded, print)
    finally:
        db.close()
    assert context_layer_support.bound_gateway_url(resolved) == url
    assert resolved.delegation.allow[0].arn == RT


def test_generate_stage_refuses_shared_role_readably(monkeypatch):
    monkeypatch.setattr(get_settings(), "per_agent_execution_roles", False)
    caller = _row("router-shared", spec=_spec().model_dump())
    with pytest.raises(RuntimeError, match="per-agent execution roles"):
        _deploy_resolve(caller, [])


def test_container_generate_stage_resolves_before_the_build_context(monkeypatch):
    specialist = _row("spec-ctr")
    stored = _spec(specialist, "missing", method="container").model_dump()
    caller = _row("router-ctr", method="container", spec=stored)
    seen: list[AgentSpec] = []

    class _Stop(Exception):
        """The build context (template files, S3 skills) is out of scope here."""

    def _build_context(spec, agent, log, workspace):
        seen.append(spec)
        raise _Stop

    monkeypatch.setattr(container, "_build_context", _build_context)

    class _Ctx:
        def __init__(self):
            self.workspace = None
            self.scratch: dict = {}
            self.lines: list[str] = []

        def log(self, line):
            self.lines.append(line)

    db = SessionLocal()
    try:
        row = db.get(Agent, caller)
        ctx = _Ctx()
        with pytest.raises(_Stop):
            container._stage_generate(ctx, row)
        want = [{"agent_id": specialist, "kind": "runtime", "arn": RT}]
        assert [a.model_dump() for a in seen[0].delegation.allow] == want
        # the provision stage reads AgentSpec(**agent.spec): it sees the resolved list
        assert AgentSpec(**row.spec).delegation.model_dump() == {"allow": want}
        assert any("missing" in line for line in ctx.lines)
    finally:
        db.close()


# ── the save path ────────────────────────────────────────────────────────────────


@pytest.fixture
def no_aws(monkeypatch):
    def _refuse(*_a, **_k):
        raise AssertionError("no AWS call may run before the delegation check")

    monkeypatch.setattr(aws_clients, "client", _refuse)
    monkeypatch.setattr(aws_clients, "get_session", _refuse)
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", launched.append)
    return launched


def _body(*ids):
    return {"name": "router-api", "method": "zip_runtime", "system_prompt": "r",
            "model_id": "m", "delegation": {"allow": [{"agent_id": i} for i in ids]}}


def test_create_with_an_unknown_allow_id_is_404_before_aws(client, no_aws):
    res = client.post("/api/agents", json=_body("nope"))
    assert res.status_code == 404, res.text
    assert res.json()["code"] == "delegation.not_found"
    assert no_aws == []


def test_create_with_an_ineligible_allow_id_is_422(client, no_aws):
    target = _row("x-api-mcp", spec={"protocol": "mcp"})
    res = client.post("/api/agents", json=_body(target))
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "delegation.protocol"
    assert no_aws == []


def test_create_in_shared_role_mode_is_422(client, no_aws, monkeypatch):
    monkeypatch.setattr(get_settings(), "per_agent_execution_roles", False)
    res = client.post("/api/agents", json=_body())
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "delegation.shared_role"


def test_create_hidden_allow_id_is_404(client, no_aws, monkeypatch):
    target = _row("x-api-hidden")
    seen: list[str] = []

    def _hidden(db, workspace_id, agent_id, *, viewer, include_deleted=False):
        seen.append(agent_id)
        return None

    monkeypatch.setattr(agents_router.agent_access, "agent_in", _hidden)
    res = client.post("/api/agents", json=_body(target))
    assert res.status_code == 404, res.text
    assert res.json()["code"] == "delegation.not_found" and seen == [target]


# ── redeploy: stored ids are lenient, added ids strict (as check_pins) ──────────


def _activate(agent_id: str) -> None:
    db = SessionLocal()
    try:
        row = db.get(Agent, agent_id)
        row.status, row.resource_id, row.arn = "active", "spec_rt-1", RT
        db.commit()
    finally:
        db.close()


def _set_status(agent_id: str, status: str) -> None:
    db = SessionLocal()
    try:
        db.get(Agent, agent_id).status = status
        db.commit()
    finally:
        db.close()


def _created_router(client, *ids) -> str:
    res = client.post("/api/agents", json=_body(*ids))
    assert res.status_code == 202, res.text
    _activate(res.json()["agent"]["id"])
    return res.json()["agent"]["id"]


def test_redeploy_drops_a_stored_id_that_became_ineligible(client, no_aws):
    keep, stale = _row("x-rd-keep"), _row("x-rd-stale")
    router_id = _created_router(client, keep, stale)
    _set_status(stale, "deleted")  # gone since the save
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(keep, stale))
    assert res.status_code == 202, res.text
    assert res.json()["agent"]["spec"]["delegation"] == {
        "allow": [{"agent_id": keep, "kind": "runtime", "arn": RT}]}


def test_redeploy_keeps_a_stored_specialist_mid_deploy(client, no_aws):
    busy = _row("x-rd-busy")
    router_id = _created_router(client, busy)
    _set_status(busy, "deploying")  # a transient state must not edit the member's list
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(busy))
    assert res.status_code == 202, res.text
    assert res.json()["agent"]["spec"]["delegation"] == {
        "allow": [{"agent_id": busy, "kind": "runtime", "arn": RT}]}


def test_redeploy_refuses_when_every_stored_id_is_gone(client, no_aws):
    gone = _row("x-rd-gone")
    router_id = _created_router(client, gone)
    _set_status(gone, "deleted")
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(gone))
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "delegation.allow_emptied"


def test_redeploy_removing_delegation_stores_no_key(client, no_aws):
    router_id = _created_router(client, _row("x-rd-removed"))
    body = {k: v for k, v in _body().items() if k != "delegation"}
    res = client.post(f"/api/agents/{router_id}/redeploy", json=body)
    assert res.status_code == 202, res.text
    assert "delegation" not in res.json()["agent"]["spec"]
    db = SessionLocal()
    try:
        assert "delegation" not in db.get(Agent, router_id).spec
    finally:
        db.close()


def test_redeploy_skips_the_visibility_check_for_stored_ids_only(client, no_aws, monkeypatch):
    stored, added = _row("x-rd-stored"), _row("x-rd-added")
    router_id = _created_router(client, stored)
    real = agents_router.agent_access.agent_in
    asked: list[str] = []

    def _hide_specialists(db, workspace_id, agent_id, *, viewer, include_deleted=False):
        if agent_id in (stored, added):
            asked.append(agent_id)
            return None
        return real(db, workspace_id, agent_id, viewer=viewer, include_deleted=include_deleted)

    monkeypatch.setattr(agents_router.agent_access, "agent_in", _hide_specialists)
    # the stored id, now hidden from this editor, keeps re-publishing
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(stored))
    assert res.status_code == 202, res.text
    assert asked == []
    _activate(router_id)
    # an id the redeploy ADDS still has to be visible
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(stored, added))
    assert res.status_code == 404, res.text
    assert res.json()["code"] == "delegation.not_found" and asked == [added]


def test_redeploy_refuses_an_added_ineligible_id_and_self(client, no_aws):
    router_id = _created_router(client)
    target = _row("x-rd-mcp", spec={"protocol": "mcp"})
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(target))
    assert res.status_code == 422 and res.json()["code"] == "delegation.protocol"
    res = client.post(f"/api/agents/{router_id}/redeploy", json=_body(router_id))
    assert res.status_code == 422 and res.json()["code"] == "delegation.self"


def test_stored_ids_are_lenient_but_self_is_always_refused():
    own, ok = _row("x-lenient-self"), _row("x-lenient-ok")
    lines: list[str] = []
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            assert delegation.resolve_allow(
                db, _spec(ok, "missing"), agent_id=None, workspace_id=DEFAULT_WORKSPACE_ID,
                lenient_ids=frozenset({"missing"}), log=lines.append) == [
                    {"agent_id": ok, "kind": "runtime", "arn": RT}]
            with pytest.raises(AppError, match="itself"):
                delegation.resolve_allow(
                    db, _spec(own), agent_id=own, workspace_id=DEFAULT_WORKSPACE_ID,
                    lenient_ids=frozenset({own}))
    finally:
        db.close()
    assert "missing" in lines[0]


def test_the_allow_list_is_refused_before_the_tool_auth_check(client, no_aws, monkeypatch):
    """``_validate_tool_auth`` reads the workspace's identity providers from AWS: the
    ledger-only delegation check answers first."""
    calls: list[str] = []
    monkeypatch.setattr(agents_router.identity_providers, "provider_names",
                        lambda control, kind: calls.append(kind) or set())
    body = {**_body("nope"), "model_id": "claude-sonnet-4-5",
            "model_provider": {"kind": "anthropic", "connection": "anthropic-key"}}
    res = client.post("/api/agents", json=body)
    assert res.status_code == 404, res.text
    assert res.json()["code"] == "delegation.not_found" and calls == []
