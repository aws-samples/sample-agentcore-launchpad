"""A console submit / approve of an agent's A2A record regenerates a stale card first.

Cards written before Delegation (ADR-0002) lack ``launchpad.agent_id``, and discovery
fails closed on them. Approving such a record used to publish the old card, so the
agent stayed undiscoverable until a redeploy or ``refresh_a2a_cards.py``. Now
``console_action`` rewrites the card from the ledger when it differs, then acts.

The Registry is the in-memory ``FakeRegistry`` of the card-backfill tests;
``register_agent_record`` runs for real."""

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.models.ledger import Agent, Workspace
from app.services import registry_console as console
from app.services.agentcore import registry as reg
from app.services.workspace import workspace_context
from tests.test_refresh_agent_cards import FakeRegistry, _agent


class ActionRegistry(FakeRegistry):
    def add(self, registry_id: str, name: str, status: str, record_id: str,
            descriptor_type: str = "A2A", key: str | None = None) -> None:
        self.records[(registry_id, key or name)] = {
            "recordId": record_id, "name": name, "status": status,
            "descriptorType": descriptor_type, "descriptors": {}}


@pytest.fixture
def fake(monkeypatch) -> ActionRegistry:
    registry = ActionRegistry()
    registry.install(monkeypatch)
    db = SessionLocal()
    try:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).resources = {"registry_id": "reg-a"}
        db.commit()
    finally:
        db.close()
    return registry


def _ws():
    db = SessionLocal()
    try:
        return workspace_context(db.get(Workspace, DEFAULT_WORKSPACE_ID))
    finally:
        db.close()


def _act(record_id: str, action: str) -> dict:
    return console.console_action(_ws(), record_id, action)


def _current_card(fake: ActionRegistry, agent_id: str, name: str) -> None:
    """Store exactly the card the agent should have on its record."""
    db = SessionLocal()
    try:
        with project_context(None):
            agent = db.get(Agent, agent_id)
            card = console.agent_card(agent, _ws())
    finally:
        db.close()
    fake.records[("reg-a", name)]["descriptors"] = reg.build_a2a_descriptors(card)


def test_approving_a_stale_pending_card_rewrites_it_then_republishes(fake):
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "PENDING_APPROVAL", "rec-hr")

    _act("rec-hr", "approve")

    assert fake.card("reg-a", "hr")["metadata"]["launchpad.agent_id"] == agent_id
    assert fake.writes() == [("upsert", "reg-a", "hr"), ("submit", "reg-a", "rec-hr"),
                             ("approve", "reg-a", "rec-hr")]
    assert fake.status("reg-a", "hr") == "APPROVED"


@pytest.mark.parametrize("action", ["approve", "publish"])
def test_approving_a_current_card_is_a_direct_approve(fake, action):
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "PENDING_APPROVAL", "rec-hr")
    _current_card(fake, agent_id, "hr")

    _act("rec-hr", action)

    assert fake.writes() == [("approve", "reg-a", "rec-hr")]
    assert fake.status("reg-a", "hr") == "APPROVED"


def test_a_record_without_a_ledger_agent_behaves_as_before(fake):
    fake.add("reg-a", "weather", "PENDING_APPROVAL", "rec-mcp", descriptor_type="MCP")

    _act("rec-mcp", "approve")

    assert fake.calls == [("approve", "reg-a", "rec-mcp")]


def test_submitting_a_stale_card_refreshes_then_submits_never_approves(fake):
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "DRAFT", "rec-hr")

    _act("rec-hr", "submit")

    assert fake.card("reg-a", "hr")["metadata"]["launchpad.agent_id"] == agent_id
    assert fake.writes() == [("upsert", "reg-a", "hr"), ("submit", "reg-a", "rec-hr")]
    assert fake.status("reg-a", "hr") == "PENDING_APPROVAL"


def test_republishing_a_stale_card_refreshes_then_republishes(fake):
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "DRAFT", "rec-hr")

    _act("rec-hr", "republish")

    assert fake.card("reg-a", "hr")["metadata"]["launchpad.agent_id"] == agent_id
    assert fake.writes() == [("upsert", "reg-a", "hr"), ("submit", "reg-a", "rec-hr"),
                             ("approve", "reg-a", "rec-hr")]


def test_a_deleted_agents_record_is_not_refreshed(fake):
    _agent("gone", record_id="rec-gone", status="deleted")
    fake.add("reg-a", "gone", "PENDING_APPROVAL", "rec-gone")

    _act("rec-gone", "approve")

    assert fake.calls == [("approve", "reg-a", "rec-gone")]
    assert fake.card("reg-a", "gone") == {}


def test_a_card_refresh_that_would_land_on_another_record_is_refused(fake):
    _agent("hr", record_id="rec-old")
    fake.add("reg-a", "hr", "PENDING_APPROVAL", "rec-old", key="hr#old")
    fake.add("reg-a", "hr", "DRAFT", "rec-new")  # the upsert finds this one by name

    with pytest.raises(AppError) as exc:
        _act("rec-old", "approve")

    assert exc.value.code == "registry.card_refresh_moved"
    assert exc.value.status_code == 409
    assert fake.writes() == []
    assert fake.status("reg-a", "hr#old") == "PENDING_APPROVAL"


def test_the_protected_skill_guard_runs_before_any_aws_client(fake, monkeypatch):
    from app.system_agents import skill_registry

    def refuse(*_a, **_kw):
        raise AppError("registry.system_skill_protected", "protected", status_code=403)

    def no_client(_ws):
        raise AssertionError("no AWS client before the guard")

    monkeypatch.setattr(skill_registry, "refuse_protected_mutation", refuse)
    monkeypatch.setattr(console, "registry_control_client", no_client)

    with pytest.raises(AppError) as exc:
        _act("rec-skill", "approve")
    assert exc.value.code == "registry.system_skill_protected"
