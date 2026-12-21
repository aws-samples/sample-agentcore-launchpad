# ruff: noqa: F811  (the imported fixtures are requested by name)
"""The history routes of the Greenlight steward: the gateway's list with who started each
conversation, another member's conversation read-only (no codes, no turns, no
confirmation), deleting one's own, a gateway that started over, and the all-changes list.
Hermetic: the change runs nothing (``changes.confirm`` is stubbed), no AWS."""

from datetime import UTC, datetime

import pytest

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.models.greenlight import GreenlightChange, GreenlightConversation
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_confirm_routes import (  # noqa: F401
    SCOPE as ROUTE_SCOPE,
)
from tests.test_greenlight_confirm_routes import _member_principal, greenlight  # noqa: F401
from tests.test_project_gateway import _member_role
from tests.test_route_policy import gated_app, member_session  # noqa: F401

HEADERS = {"X-Project": TEST_PROJECT}
BASE = "/api/greenlight-steward"


@pytest.fixture(autouse=True)
def member_in_project(greenlight):
    """The caller takes part in the project (``project.use``, ``project.write``)."""
    _member_role(TEST_PROJECT)


def route_conversation(owner, name, **over):
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            row = GreenlightConversation(
                workspace_id="default", owner=name, owner_principal=owner,
                harness_session_id="s" * 40, transcript=over.pop("transcript", []),
                scope_kind="gateway", scope_ref=ROUTE_SCOPE.gateway_id,
                scope_engine=ROUTE_SCOPE.engine_id, **over)
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def route_change(conversation_id, owner, status="pending", **over):
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            row = GreenlightChange(
                workspace_id="default", conversation_id=conversation_id, owner_principal=owner,
                kind="enforce", argv=["sh", "scripts/run", "agentcore.deploy", "apply"],
                code="ABCDEF", status=status, scope_kind="gateway",
                scope_ref=ROUTE_SCOPE.gateway_id, **over)
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def test_the_list_route_shows_the_gateways_conversations_labelled_with_who_started_them(
        greenlight):
    me = _member_principal()
    mine = route_conversation(me, "qa-user", title="my rule")
    theirs = route_conversation("user:someone-else", "ana", title="her rule")
    r = greenlight.client.get(
        f"{BASE}/conversations?kind=gateway&gateway_id={ROUTE_SCOPE.gateway_id}", headers=HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    by_id = {i["id"]: i for i in body["items"]}
    assert set(by_id) == {mine, theirs}
    assert by_id[mine]["owned"] and not by_id[theirs]["owned"]
    assert by_id[theirs]["owner"] == "ana" and by_id[theirs]["read_only_reason"] == "not_owner"
    assert body["resume"] == mine
    assert body["memory"] == {"wanted": False, "configured": False, "ready": False}
    gone = greenlight.client.get(f"{BASE}/conversations?kind=gateway", headers=HEADERS)
    assert gone.status_code == 422


def test_another_members_conversation_opens_read_only_without_its_codes(greenlight):
    theirs = route_conversation("user:someone-else", "ana", title="her rule")
    route_change(theirs, "user:someone-else", created_at=datetime.now(UTC))
    r = greenlight.client.get(f"{BASE}/conversations/{theirs}", headers=HEADERS)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["read_only"] and body["read_only_reason"] == "not_owner" and not body["owned"]
    assert body["status"] == "awaiting" and "code" not in body["pending_changes"][0]
    # nor can their card be confirmed or their conversation continued
    card = body["pending_changes"][0]["id"]
    fetched = greenlight.client.get(f"{BASE}/changes/{card}", headers=HEADERS)
    assert fetched.status_code == 200 and fetched.json().get("code") is None
    assert greenlight.client.post(f"{BASE}/changes/{card}/confirm", json={"code": "ABCDEF"},
                                  headers=HEADERS).status_code == 404
    assert greenlight.client.post(f"{BASE}/conversations/{theirs}/turns", json={"message": "hi"},
                                  headers=HEADERS).status_code == 404
    assert greenlight.confirmed == []


def test_only_the_one_who_started_a_conversation_can_delete_it(greenlight):
    me = _member_principal()
    mine = route_conversation(me, "qa-user", title="mine")
    theirs = route_conversation("user:someone-else", "ana", title="hers")
    not_mine = greenlight.client.delete(f"{BASE}/conversations/{theirs}", headers=HEADERS)
    assert not_mine.status_code == 404
    ok = greenlight.client.delete(f"{BASE}/conversations/{mine}", headers=HEADERS)
    assert ok.status_code == 200 and ok.json()["deleted"] == mine
    gone = greenlight.client.get(f"{BASE}/conversations/{mine}", headers=HEADERS)
    still = greenlight.client.get(f"{BASE}/conversations/{theirs}", headers=HEADERS)
    assert (gone.status_code, still.status_code) == (404, 200)


def test_a_conversation_the_gateway_started_over_refuses_turns_and_confirmations(greenlight):
    me = _member_principal()
    old = route_conversation(me, "qa-user", reset_at=datetime.now(UTC))
    waiting = route_change(old, me, created_at=datetime.now(UTC))
    turn = greenlight.client.post(f"{BASE}/conversations/{old}/turns", json={"message": "hi"},
                                  headers=HEADERS)
    assert turn.status_code == 409 and turn.json()["code"] == "greenlight_steward.read_only_reset"
    confirm = greenlight.client.post(f"{BASE}/changes/{waiting}/confirm", json={"code": "ABCDEF"},
                                     headers=HEADERS)
    assert confirm.status_code == 409
    assert confirm.json()["code"] == "greenlight_steward.read_only_reset"
    assert greenlight.confirmed == []
    # rejecting a card of a conversation that can only be read stays possible
    got = greenlight.client.get(f"{BASE}/conversations/{old}", headers=HEADERS).json()
    assert got["read_only_reason"] == "reset"


def test_the_all_changes_route_lists_the_gateways_changes_with_their_conversations(greenlight):
    me = _member_principal()
    mine = route_conversation(me, "qa-user", title="mine")
    theirs = route_conversation("user:someone-else", "ana", title="hers")
    c1 = route_change(mine, me, "executed", created_at=datetime(2026, 12, 20, tzinfo=UTC))
    c2 = route_change(theirs, "user:someone-else", "executed",
                      created_at=datetime(2026, 12, 21, tzinfo=UTC))
    r = greenlight.client.get(
        f"{BASE}/changes?kind=gateway&gateway_id={ROUTE_SCOPE.gateway_id}", headers=HEADERS)
    assert r.status_code == 200, r.text
    assert [c["id"] for c in r.json()] == [c2, c1]
    assert r.json()[0]["conversation"]["owner"] == "ana"


def test_the_history_routes_are_classified():
    from app.core.route_policy import PERM_PROJECT_USE, ROUTE_POLICY

    for key in (("GET", "/api/greenlight-steward/conversations"),
                ("GET", "/api/greenlight-steward/changes"),
                ("DELETE", "/api/greenlight-steward/conversations/{conversation_id}")):
        assert ROUTE_POLICY[key] == PERM_PROJECT_USE


def test_my_own_completed_conversation_stays_continuable_and_someone_elses_is_read_only(
        greenlight):
    me = _member_principal()
    mine = route_conversation(me, "qa-user", title="mine")
    theirs = route_conversation("user:someone-else", "ana", title="hers")
    closed = {"exitCode": 0, "result": {}, "run": {"closed": True}}
    for conversation_id, owner in ((mine, me), (theirs, "user:someone-else")):
        route_change(conversation_id, owner, "executed", result=closed,
                     created_at=datetime(2026, 12, 20, tzinfo=UTC))
    own = greenlight.client.get(f"{BASE}/conversations/{mine}", headers=HEADERS).json()
    other = greenlight.client.get(f"{BASE}/conversations/{theirs}", headers=HEADERS).json()
    assert own["status"] == "completed" and own["read_only"] is False
    assert other["status"] == "completed" and other["read_only_reason"] == "not_owner"
