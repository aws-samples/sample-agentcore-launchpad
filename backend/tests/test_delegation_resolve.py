"""Delegation allow-list resolution and the shared-role refusal."""

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import project_context
from app.deployer import container, zip_runtime
from app.models.ledger import Agent
from app.routers import agents as agents_router
from app.schemas.agent import AgentSpec
from app.services import aws_clients, delegation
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


@pytest.mark.parametrize("fields,reason", [
    ({"status": "draft", "arn": None}, "not_deployed"),
    ({"spec": {"protocol": "mcp"}}, "protocol"),
    ({"inbound_auth_mode": "jwt", "inbound_auth_config": {"mode": "jwt"}}, "jwt_inbound"),
    ({"method": "other"}, "not_agent"),
])
def test_ineligible_is_422_on_save_and_dropped_on_deploy(fields, reason):
    target = _row(f"x-{reason}", **fields)
    with pytest.raises(AppError) as err:
        _resolve(_spec(target))
    assert err.value.code == f"delegation.{reason}" and err.value.status_code == 422
    lines: list[str] = []
    assert _resolve(_spec(target), drop=True, log=lines.append) == []
    assert reason in lines[0]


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
    assert _resolve(_spec("missing"), drop=True, log=lines.append) == []


def test_shared_role_mode_refuses(monkeypatch):
    monkeypatch.setattr(get_settings(), "per_agent_execution_roles", False)
    with pytest.raises(AppError) as err:
        delegation.refuse_shared_role(_spec())
    assert err.value.code == "delegation.shared_role" and err.value.status_code == 422
    delegation.refuse_shared_role(AgentSpec(name="plain", method="zip_runtime",
                                            system_prompt="r", model_id="m"))  # no-op


# ── the deploy's generate stage ──────────────────────────────────────────────────


def _deploy_resolve(caller_id: str, lines: list[str]) -> tuple[AgentSpec, dict]:
    """``zip_runtime.resolve_delegation`` the way a deploy worker runs it: no
    project is current on the worker thread."""
    db = SessionLocal()
    try:
        row = db.get(Agent, caller_id)
        spec = zip_runtime.resolve_delegation(row, AgentSpec(**row.spec), lines.append)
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
        workspace = None
        scratch: dict = {}
        lines: list[str] = []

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
