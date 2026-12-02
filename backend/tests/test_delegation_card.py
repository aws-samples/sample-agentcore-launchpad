"""Delegation card metadata (ADR-0002): a delegating runtime reads
``launchpad.agent_id`` (required — discovery fails closed without it),
``launchpad.inbound`` and ``launchpad.runtime_user`` (hints) off Registry hits."""

from app.core.db import DEFAULT_WORKSPACE_ID
from app.models.ledger import Agent
from app.services import registry_console as console
from app.services.agentcore import registry as reg
from tests.conftest import ws_ctx


def test_card_carries_the_delegation_metadata():
    card = reg.build_a2a_card(name="hr", description="d", arn="arn:x", method="harness",
                              agent_id="a1b2", inbound="iam", runtime_user=True)
    meta = card["metadata"]
    assert meta["launchpad.agent_id"] == "a1b2"
    assert meta["launchpad.inbound"] == "iam"
    assert meta["launchpad.runtime_user"] == "true"


def test_runtime_user_false_is_published_as_a_string():
    meta = reg.build_a2a_card(name="hr", description="d", arn="arn:x", method="harness",
                              agent_id="a1b2", runtime_user=False)["metadata"]
    assert meta["launchpad.runtime_user"] == "false"


def test_older_callers_keep_their_metadata_shape():
    meta = reg.build_a2a_card(name="x", description="d", arn="a", method="zip_runtime")["metadata"]
    assert set(meta) == {"launchpad.method", "launchpad.transport", "launchpad.invoke"}


def _register(agent: Agent, monkeypatch) -> dict:
    seen: dict = {}

    def fake_upsert(_client, _registry_id, **kwargs):
        seen.update(kwargs)
        return {"recordId": "rec-1"}, False

    monkeypatch.setattr(console, "registry_control_client", lambda _ws: object())
    monkeypatch.setattr(console, "_registry_id", lambda _ws: "reg-1")
    monkeypatch.setattr(console.reg, "upsert_record", fake_upsert)
    console.register_agent_record(agent, ws_ctx(), auto_submit=False)
    return reg.stored_a2a_card({"descriptors": seen["descriptors"]})


def test_register_agent_record_publishes_the_delegation_metadata(monkeypatch):
    agent = Agent(
        id="agent-123", workspace_id=DEFAULT_WORKSPACE_ID, name="hr-helper",
        method="zip_runtime", status="active", inbound_auth_mode="jwt",
        arn="arn:aws:bedrock-agentcore:us-west-2:1:runtime/hr-1",
        spec={"name": "hr-helper", "method": "zip_runtime",
              "tools": [{"type": "gateway", "name": "crm"}]},
    )
    meta = _register(agent, monkeypatch)["metadata"]
    assert meta["launchpad.agent_id"] == "agent-123"
    assert meta["launchpad.inbound"] == "jwt"
    assert meta["launchpad.runtime_user"] == "true"


def test_register_agent_record_plain_agent_is_iam_without_runtime_user(monkeypatch):
    agent = Agent(
        id="agent-456", workspace_id=DEFAULT_WORKSPACE_ID, name="plain",
        method="zip_runtime", status="active",
        arn="arn:aws:bedrock-agentcore:us-west-2:1:runtime/plain-1",
        spec={"name": "plain", "method": "zip_runtime"},
    )
    meta = _register(agent, monkeypatch)["metadata"]
    assert meta["launchpad.agent_id"] == "agent-456"
    assert meta["launchpad.inbound"] == "iam"
    assert meta["launchpad.runtime_user"] == "false"


# ─── a delegating agent's card skills ─────────────────────────────────────────
ROUTING = {"id": "delegate", "name": "Delegate to specialists",
           "description": "Finds published specialist agents and hands questions to the "
                          "best match", "tags": ["routing"]}


def test_routing_agent_card_advertises_routing_not_the_template_tools():
    """A delegation-only zip agent has no calculator / clock (the Strands glue drops
    the template fallback), so its card must not offer them."""
    spec = {"name": "front-desk", "method": "zip_runtime", "delegation": {"allow": []}}
    assert reg.derive_card_skills(spec) == [ROUTING]


def test_hybrid_delegating_agent_keeps_its_skills_plus_routing():
    spec = {"name": "hr", "method": "zip_runtime", "delegation": {"allow": []},
            "tools": [{"type": "gateway", "name": "crm"}],
            "knowledge_bases": [{"kb_id": "KB1", "name": "handbook",
                                 "description": "HR handbook"}]}
    assert [s["id"] for s in reg.derive_card_skills(spec)] == ["crm", "handbook", "delegate"]
    assert reg.derive_card_skills(spec)[-1] == ROUTING


def test_container_delegator_gets_the_routing_skill():
    spec = {"name": "desk", "method": "container", "delegation": {}}
    assert reg.derive_card_skills(spec) == [ROUTING]


def test_non_delegating_cards_are_unchanged():
    assert [s["id"] for s in reg.derive_card_skills({"method": "zip_runtime"})] == [
        "calculator", "current-time",
    ]
    assert reg.derive_card_skills({"method": "container", "delegation": None}) == []
