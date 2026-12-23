# ruff: noqa: F811  (the imported fixtures are requested by name)
"""A conversation whose gateway Greenlight can no longer act on: deleted, no longer
managed, its policy engine detached, or (isolated) shared with another gateway.

The page then reads the conversation from the ledger and offers no operation
(``GatewayScope`` in both consoles). What it relies on, through the routes: each case
answers its own definite code, which an AWS failure never does; the reads and the owner's
delete need no gateway; and a turn or a confirmation is refused by the server whatever the
page shows.
"""

from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.greenlight_steward import changes, service
from app.models.greenlight import GreenlightChange
from app.models.ledger import Workspace
from app.services.agentcore import client as agentcore_client
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_members_read import (  # noqa: F401
    ADMIN,
    BASE,
    CODE,
    GW,
    HEADERS,
    SCOPE,
    conversation,
    me,
    member,
    no_aws,
    reads,
    setting,
    usable,
)
from tests.test_route_policy import admin_session, gated_app, member_session  # noqa: F401

MANAGED = {"agentcore-launchpad:managed": "true",
           "agentcore-launchpad:managed-by": "agentcore-launchpad"}
OPERATED = {"plugin_dir": "/opt/greenlight-not-here"}
ISOLATED = {**OPERATED, "isolation": {
    "role_arn": "arn:aws:iam::111122223333:role/launchpad-greenlight-plugin"}}
OTHER = "other-gw-0123456789"


class NotFound(Exception):
    pass


class Control:
    """The gateway as AgentCore describes it; ``error`` is what GetGateway raises."""

    exceptions = SimpleNamespace(ResourceNotFoundException=NotFound)

    def __init__(self, *, tags=MANAGED, engine=True, shared=False, error=None):
        db = SessionLocal()
        ws = db.get(Workspace, "default")
        arn = f"arn:aws:bedrock-agentcore:{ws.region}:{ws.account_id}"
        db.close()
        self.arn, self.tags, self.engine, self.error = arn, tags, engine, error
        self.shared = shared

    def get_gateway(self, gatewayIdentifier):
        if self.error is not None:
            raise self.error
        engine = {"policyEngineConfiguration": {"arn": f"{self.arn}:policy-engine/orders"}}
        if gatewayIdentifier != GW:
            return engine if self.shared else {}
        return {"gatewayId": GW, "gatewayArn": f"{self.arn}:gateway/{GW}", "protocolType": "MCP",
                **(engine if self.engine else {})}

    def list_gateways(self, **kw):
        return {"items": [{"gatewayId": GW}, {"gatewayId": OTHER}]}

    def list_tags_for_resource(self, resourceArn):
        return {"tags": self.tags}

    def list_gateway_targets(self, **kw):
        return {"items": []}


def aws_error(code):
    return ClientError({"Error": {"Code": code, "Message": "no"}}, "GetGateway")


GONE = {
    "deleted": (lambda: Control(error=NotFound()), OPERATED, "gateway_not_found", 404),
    "not managed": (lambda: Control(tags={}), OPERATED, "gateway_not_managed", 409),
    "engine detached": (lambda: Control(engine=False), OPERATED, "no_policy_engine", 409),
    "engine shared, isolated": (lambda: Control(shared=True), ISOLATED, "engine_shared", 409),
}


@pytest.fixture(params=["operator", "administrator"])
def caller(request):
    client = request.getfixturevalue(
        "admin_session" if request.param == "administrator" else "member")
    client.me = (ADMIN, "admin") if request.param == "administrator" else (me(), "qa-user")
    return client


@pytest.fixture
def nothing_runs(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("it ran")

    monkeypatch.setattr(service, "run_turn", refuse)
    monkeypatch.setattr(changes, "confirm", refuse)
    monkeypatch.setattr(service, "memory_state", lambda db, ws: {
        "wanted": False, "configured": False, "ready": False})


@pytest.mark.parametrize("case", GONE)
def test_a_lost_gateway_says_which_and_leaves_reading_and_the_owners_delete(
        caller, nothing_runs, monkeypatch, case):
    control, value, code, status = GONE[case]
    control = control()
    monkeypatch.setattr(agentcore_client, "control_client", lambda ws: control)
    usable(monkeypatch)
    setting(monkeypatch, value)
    owner, name = caller.me
    mine, theirs = conversation(owner=owner, name=name), conversation(owner="user:lee", name="lee")
    refused = (status, f"greenlight_steward.{code}")

    r = caller.get(f"{BASE}/gateways/{GW}", headers=HEADERS)
    assert (r.status_code, r.json()["code"]) == refused

    # the ledger's history, the conversation and its changes read all the same
    answers = reads(caller, mine)
    assert {r.status_code for r in answers.values()} == {200}
    assert {i["id"] for i in answers["list"].json()["items"]} == {
        mine["conversation"], theirs["conversation"]}
    assert len(answers["detail"].json()["pending_changes"]) == 2

    # the server still refuses to act, whatever a page offers
    path = f"{BASE}/conversations/{mine['conversation']}"
    turn = caller.post(f"{path}/turns", headers=HEADERS, json={"message": "go on"})
    assert (turn.status_code, turn.json()["code"]) == refused
    confirm = caller.post(f"{BASE}/changes/{mine['pending']}/confirm", headers=HEADERS,
                          json={"code": CODE})
    assert (confirm.status_code, confirm.json()["code"]) == refused
    db = SessionLocal()
    with project_context(TEST_PROJECT):
        assert db.get(GreenlightChange, mine["pending"]).status == "pending"
    db.close()

    # and only who started a conversation deletes it
    other = caller.delete(f"{BASE}/conversations/{theirs['conversation']}", headers=HEADERS)
    assert other.status_code == 404
    assert caller.delete(path, headers=HEADERS).status_code == 200
    left = caller.get(f"{BASE}/conversations", params=SCOPE, headers=HEADERS).json()["items"]
    assert [i["id"] for i in left] == [theirs["conversation"]]


@pytest.mark.parametrize("aws, status, code", [
    ("ThrottlingException", 429, "aws.throttled"),
    ("AccessDeniedException", 403, "aws.access_denied"),
    ("InternalServerException", 500, None), ("ServiceUnavailableException", 500, None),
])
def test_an_aws_failure_is_never_one_of_those_answers(caller, monkeypatch, aws, status, code):
    caller._transport.raise_server_exceptions = False  # as a browser gets it
    monkeypatch.setattr(agentcore_client, "control_client",
                        lambda ws: Control(error=aws_error(aws)))
    usable(monkeypatch)
    setting(monkeypatch, OPERATED)
    r = caller.get(f"{BASE}/gateways/{GW}", headers=HEADERS)
    assert r.status_code == status and "greenlight_steward." not in r.text
    if code is not None:
        assert r.json()["code"] == code


def test_an_engine_shared_with_another_gateway_is_fine_without_isolation(
        admin_session, monkeypatch):
    monkeypatch.setattr(agentcore_client, "control_client", lambda ws: Control(shared=True))
    usable(monkeypatch)
    setting(monkeypatch, OPERATED)
    r = admin_session.get(f"{BASE}/gateways/{GW}", headers=HEADERS)
    assert r.status_code == 200 and r.json()["facts"]["gateway_id"] == GW
