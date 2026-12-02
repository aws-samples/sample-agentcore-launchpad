"""Card backfill (ADR-0002): an admin-run, status-preserving refresh of every
active agent's Agent card, per workspace, into that workspace's own Registry.

The Registry is a small in-memory state machine standing in for the ``reg.*``
wrappers; ``register_agent_record`` runs for real, so the card the refresh writes
is the card a deploy would write."""

import importlib.util
from pathlib import Path

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent, Workspace
from app.models.projects import Project
from app.services import registry_console as console
from app.services.agentcore import registry as reg
from app.services.project_isolation import MODE_ISOLATED
from app.services.workspace import workspace_context
from tests.conftest import TEST_PROJECT

OTHER_WS = "ws-b"
WRITES = ("upsert", "submit", "approve")


class FakeRegistry:
    """Records keyed by (registry id, name). An update of an APPROVED or
    PENDING_APPROVAL record sends it back to DRAFT (the AWS lifecycle)."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], dict] = {}
        self.calls: list[tuple[str, str, str]] = []  # (op, registry id, name or id)

    def add(self, registry_id: str, name: str, status: str, record_id: str) -> None:
        self.records[(registry_id, name)] = {
            "recordId": record_id, "name": name, "status": status, "descriptors": {}}

    def _by_id(self, registry_id: str, record_id: str) -> dict:
        for (rid, _), rec in self.records.items():
            if rid == registry_id and rec["recordId"] == record_id:
                return rec
        raise KeyError(record_id)

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(console, "registry_control_client", lambda ws: ("client", ws.id))

        def find_record(_client, registry_id, name, _dtype=None):
            self.calls.append(("find", registry_id, name))
            rec = self.records.get((registry_id, name))
            return dict(rec) if rec else None

        def upsert_record(_client, registry_id, *, name, descriptors, tags=None, **_kw):
            self.calls.append(("upsert", registry_id, name))
            rec = self.records[(registry_id, name)]
            rec["descriptors"], rec["tags"] = descriptors, tags
            if rec["status"] in ("APPROVED", "PENDING_APPROVAL"):
                rec["status"] = "DRAFT"
            return {"recordId": rec["recordId"]}, False

        def get_record(_client, registry_id, record_id):
            return dict(self._by_id(registry_id, record_id))

        def wait_record_settled(_client, registry_id, record_id, **_kw):
            return dict(self._by_id(registry_id, record_id))

        def submit_record(_client, registry_id, record_id):
            self.calls.append(("submit", registry_id, record_id))
            self._by_id(registry_id, record_id)["status"] = "PENDING_APPROVAL"
            return {}

        def approve_record(_client, registry_id, record_id):
            self.calls.append(("approve", registry_id, record_id))
            self._by_id(registry_id, record_id)["status"] = "APPROVED"
            return {}

        for name, fn in {
            "find_record": find_record, "upsert_record": upsert_record,
            "get_record": get_record, "wait_record_settled": wait_record_settled,
            "submit_record": submit_record, "approve_record": approve_record,
        }.items():
            monkeypatch.setattr(reg, name, fn)

    def writes(self) -> list[tuple[str, str, str]]:
        return [c for c in self.calls if c[0] in WRITES]

    def card(self, registry_id: str, name: str) -> dict:
        return reg.stored_a2a_card(self.records[(registry_id, name)])

    def status(self, registry_id: str, name: str) -> str:
        return self.records[(registry_id, name)]["status"]


@pytest.fixture
def fake(monkeypatch) -> FakeRegistry:
    registry = FakeRegistry()
    registry.install(monkeypatch)
    db = SessionLocal()
    try:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).resources = {"registry_id": "reg-a"}
        db.add(Workspace(id=OTHER_WS, name=OTHER_WS, account_id="222233334444",
                         region="us-east-1", resources={"registry_id": "reg-b"}))
        db.commit()
    finally:
        db.close()
    return registry


def _agent(name: str, *, workspace_id: str = DEFAULT_WORKSPACE_ID, record_id: str | None = None,
           project_id: str = TEST_PROJECT, **fields) -> str:
    db = SessionLocal()
    try:
        with project_context(None):
            row = Agent(
                workspace_id=workspace_id, name=name, method="zip_runtime",
                status=fields.pop("status", "active"), project_id=project_id,
                arn=f"arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/{name}-1",
                spec={"name": name, "method": "zip_runtime", "system_prompt": f"{name} help"},
                registry_record_id=record_id, **fields,
            )
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def _refresh(workspace_id: str = DEFAULT_WORKSPACE_ID, *, dry_run: bool = False,
             only_status: frozenset[str] | None = None) -> list[dict]:
    lines: list[str] = []
    db = SessionLocal()
    try:
        ws = workspace_context(db.get(Workspace, workspace_id))
        return console.refresh_agent_cards(db, ws, dry_run=dry_run, log=lines.append,
                                           only_status=only_status)
    finally:
        db.close()


def test_an_approved_record_that_settles_at_draft_is_re_approved(fake):
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "APPROVED", "rec-hr")

    _refresh()

    assert fake.status("reg-a", "hr") == "APPROVED"
    assert ("upsert", "reg-a", "hr") in fake.calls
    assert ("approve", "reg-a", "rec-hr") in fake.calls
    assert fake.card("reg-a", "hr")["metadata"]["launchpad.agent_id"] == agent_id


def test_a_draft_record_is_refreshed_but_never_submitted_or_approved(fake):
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "DRAFT", "rec-hr")

    _refresh()

    assert ("upsert", "reg-a", "hr") in fake.calls
    assert not [c for c in fake.calls if c[0] in ("submit", "approve")]
    assert fake.status("reg-a", "hr") == "DRAFT"
    assert fake.card("reg-a", "hr")["metadata"]["launchpad.agent_id"] == agent_id


def test_a_pending_record_is_refreshed_and_resubmitted_never_approved(fake):
    """The update sends a submitted record back to DRAFT; status-preserving means it
    goes back into the approval queue, not that the refresh approves it."""
    agent_id = _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "PENDING_APPROVAL", "rec-hr")

    results = _refresh()

    assert ("submit", "reg-a", "rec-hr") in fake.calls
    assert not [c for c in fake.calls if c[0] == "approve"]
    assert fake.status("reg-a", "hr") == "PENDING_APPROVAL"
    assert results[0]["action"] == "re-submitted"
    assert fake.card("reg-a", "hr")["metadata"]["launchpad.agent_id"] == agent_id


def test_only_status_limits_the_refresh(fake):
    _agent("hr", record_id="rec-hr")
    _agent("faq", record_id="rec-faq")
    fake.add("reg-a", "hr", "APPROVED", "rec-hr")
    fake.add("reg-a", "faq", "PENDING_APPROVAL", "rec-faq")

    results = {r["name"]: r for r in _refresh(only_status=frozenset({"APPROVED"}))}

    assert results["hr"]["action"] == "re-approved"
    assert results["faq"]["action"] == "skipped"
    assert ("upsert", "reg-a", "faq") not in fake.calls
    assert fake.status("reg-a", "faq") == "PENDING_APPROVAL"


@pytest.mark.parametrize("status", ["REJECTED", "DEPRECATED"])
def test_a_rejected_or_deprecated_record_is_not_touched(fake, status):
    _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", status, "rec-hr")

    results = _refresh()

    assert fake.writes() == []
    assert fake.status("reg-a", "hr") == status
    assert results[0]["action"] == "skipped"


def test_dry_run_writes_nothing(fake):
    _agent("hr", record_id="rec-hr")
    _agent("ops", record_id="rec-ops")
    fake.add("reg-a", "hr", "APPROVED", "rec-hr")
    fake.add("reg-a", "ops", "DRAFT", "rec-ops")

    results = _refresh(dry_run=True)

    assert fake.writes() == []
    assert fake.status("reg-a", "hr") == "APPROVED"
    assert {r["name"] for r in results} == {"hr", "ops"}


def test_another_workspaces_agents_are_not_touched(fake):
    _agent("hr", record_id="rec-hr")
    _agent("b-agent", workspace_id=OTHER_WS, record_id="rec-b")
    fake.add("reg-a", "hr", "APPROVED", "rec-hr")
    fake.add("reg-b", "b-agent", "APPROVED", "rec-b")

    results = _refresh()

    assert [r["name"] for r in results] == ["hr"]
    assert all(c[1] == "reg-a" for c in fake.calls)
    assert fake.card("reg-b", "b-agent") == {}


def test_each_workspace_writes_into_its_own_registry(fake):
    _agent("b-agent", workspace_id=OTHER_WS, record_id="rec-b")
    fake.add("reg-b", "b-agent", "APPROVED", "rec-b")

    _refresh(OTHER_WS)

    assert ("upsert", "reg-b", "b-agent") in fake.calls
    assert fake.status("reg-b", "b-agent") == "APPROVED"


def test_an_isolated_projects_card_keeps_its_project(fake):
    db = SessionLocal()
    try:
        with project_context(None):
            row = db.get(Project, TEST_PROJECT)
            row.settings = {**(row.settings or {}), "isolation": {"mode": MODE_ISOLATED}}
            db.commit()
    finally:
        db.close()
    _agent("hr", record_id="rec-hr")
    fake.add("reg-a", "hr", "APPROVED", "rec-hr")

    _refresh()

    assert fake.card("reg-a", "hr")["metadata"]["launchpad.project"] == TEST_PROJECT
    assert fake.records[("reg-a", "hr")]["tags"]["launchpad:project"] == TEST_PROJECT


def test_a_jwt_agents_card_says_jwt(fake):
    _agent("hr", record_id="rec-hr", inbound_auth_mode="jwt")
    fake.add("reg-a", "hr", "APPROVED", "rec-hr")

    _refresh()

    assert fake.card("reg-a", "hr")["metadata"]["launchpad.inbound"] == "jwt"


def test_only_active_agents_that_registered_are_refreshed(fake):
    _agent("never", record_id=None)
    _agent("gone", status="deleted", record_id="rec-gone")
    _agent("lost", record_id="rec-lost")  # its record was deleted from the Registry
    fake.add("reg-a", "never", "APPROVED", "rec-never")
    fake.add("reg-a", "gone", "APPROVED", "rec-gone")

    results = _refresh()

    assert fake.writes() == []
    assert {r["name"]: r["action"] for r in results} == {"never": "skipped", "lost": "skipped"}


def test_the_ledger_follows_the_record_the_upsert_landed_on(fake):
    agent_id = _agent("hr", record_id="rec-old")
    fake.add("reg-a", "hr", "DRAFT", "rec-new")

    _refresh()

    db = SessionLocal()
    try:
        with project_context(None):
            assert db.get(Agent, agent_id).registry_record_id == "rec-new"
    finally:
        db.close()


def test_one_agents_failure_does_not_stop_the_rest(fake, monkeypatch):
    _agent("bad", record_id="rec-bad")
    _agent("good", record_id="rec-good")
    fake.add("reg-a", "bad", "DRAFT", "rec-bad")
    fake.add("reg-a", "good", "APPROVED", "rec-good")
    real = reg.upsert_record

    def flaky(client, registry_id, *, name, **kw):
        if name == "bad":
            raise RuntimeError("boom")
        return real(client, registry_id, name=name, **kw)

    monkeypatch.setattr(reg, "upsert_record", flaky)

    results = {r["name"]: r for r in _refresh()}

    assert results["bad"]["action"] == "failed"
    assert fake.status("reg-a", "good") == "APPROVED"


# ─── the script: one loop over every workspace with a registry ───────────────
def _script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "refresh_a2a_cards.py"
    spec = importlib.util.spec_from_file_location("refresh_a2a_cards_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _no_registry_workspace() -> None:
    db = SessionLocal()
    try:
        db.add(Workspace(id="ws-c", name="ws-c", account_id="555566667777",
                         region="eu-west-1", resources={}))
        db.commit()
    finally:
        db.close()


def test_the_script_visits_every_workspace_with_a_registry(fake, monkeypatch):
    _no_registry_workspace()
    seen: list[tuple[str, bool]] = []
    monkeypatch.setattr(console, "refresh_agent_cards",
                        lambda db, ws, *, dry_run, log, **_kw: seen.append((ws.id, dry_run)) or [])

    assert _script().main(["--dry-run"]) == 0

    assert sorted(seen) == [(DEFAULT_WORKSPACE_ID, True), (OTHER_WS, True)]


def test_the_script_narrows_to_one_workspace(fake, monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(console, "refresh_agent_cards",
                        lambda db, ws, *, dry_run, log, **_kw: seen.append(ws.id) or [])

    assert _script().main(["--workspace", OTHER_WS]) == 0
    assert seen == [OTHER_WS]
    assert _script().main(["--workspace", "nope"]) == 2


def test_the_script_fails_when_an_agent_failed(fake, monkeypatch):
    monkeypatch.setattr(console, "refresh_agent_cards",
                        lambda db, ws, *, dry_run, log, **_kw: [{"name": "x", "action": "failed"}])

    assert _script().main([]) == 1
