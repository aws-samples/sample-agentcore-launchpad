# ruff: noqa: F811  (the imported fixtures are requested by name)
"""``GET /api/greenlight-steward/conversations?kind=project``: the current project's
conversations on every gateway, which the Greenlight page lists before one is named.

Who may read it, that nothing of another project or workspace is in it (for a member and
for an administrator), the masking a member's reads get, the order, the cap and what is
left out; and that the same route answers every other call as it did. Every project and
workspace has its OWN one-time code here, so that a mask or a filter that only knows the
reader's cannot pass. boto3 clients cannot be built: the list reads the ledger alone.
"""

import random
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from app.core.db import SessionLocal, engine
from app.core.project_scope import project_context
from app.greenlight_steward import binding, history, routers, service
from app.models.greenlight import GreenlightChange, GreenlightConversation
from app.models.ledger import UserWorkspace, Workspace
from app.services import users as users_service
from tests.conftest import TEST_PROJECT
from tests.test_environments import bind_test_project
from tests.test_greenlight_members_read import (  # noqa: F401
    ADMIN,
    BASE,
    FOLDER,
    READS,
    REFUSED,
    VALID,
    codes,
    me,
    member,
    no_aws,
    set_role,
    setting,
    usable,
)
from tests.test_project_gateway import _member_role
from tests.test_project_scope import _project
from tests.test_route_policy import (  # noqa: F401
    MEMBER_CREDS,
    admin_session,
    gated_app,
    member_session,
)

GW1, GW2, GONE = "orders-gw-abcdefghij", "claims-gw-klmnopqrst", "gone-gw-uvwxyzabcd"
MINE, ALPHA, LAB = "K7P2QD", "WX3Y4Z", "H8J9KM"  # a code per project / workspace
OPERATED = {"plugin_dir": "/opt/greenlight-not-here"}
NOW = datetime.now(UTC).replace(microsecond=0)
MEMORY = {"wanted": True, "configured": True, "ready": True}


def talk(title="Cap refunds", *, gateway=GW1, project=TEST_PROJECT, ws="default", code=MINE,
         age=0, owner=ADMIN, name="admin", status="pending", **over):
    """One conversation, last active ``age`` minutes ago, with one change; its id."""
    at = NOW - timedelta(minutes=age)
    values = {"last_activity_at": at, "scope_kind": "gateway", "scope_ref": gateway, **over}
    db = SessionLocal()
    try:
        with project_context(project):
            row = GreenlightConversation(
                workspace_id=ws, owner=name, owner_principal=owner, title=title,
                harness_session_id="harness-session-" + "4" * 30, created_at=at, updated_at=at,
                **values)
            db.add(row)
            db.commit()
            db.add(GreenlightChange(
                workspace_id=ws, conversation_id=row.id, owner_principal=owner, kind="enforce",
                argv=["sh"], summary="Enforce", code=code, status=status, created_at=at,
                scope_kind=row.scope_kind, scope_ref=row.scope_ref))
            db.commit()
            return row.id
    finally:
        db.close()


def listing(client, project=TEST_PROJECT, ws="default", **params):
    return client.get(f"{BASE}/conversations", params={"kind": "project", **params},
                      headers={"X-Project": project, "X-Workspace": ws})


def ids(answer):
    assert answer.status_code == 200, answer.text
    return [item["id"] for item in answer.json()["items"]]


@pytest.fixture
def lab():
    """A second workspace the same project is bound to, which the member may enter too."""
    db = SessionLocal()
    try:
        db.add(Workspace(id="lab", name="lab", account_id="222233334444", region="us-east-2",
                         bootstrap_status="ready", resources={}))
        db.flush()
        bind_test_project(db, "lab")
        user = users_service.find_by_username(db, MEMBER_CREDS["username"])
        if user is not None:
            db.add(UserWorkspace(user_id=user.id, workspace_id="lab"))
        db.commit()
    finally:
        db.close()
    return "lab"


@pytest.fixture(params=["reader", "operator", "administrator"])
def caller(request, monkeypatch):
    """Everyone the page opens for: a member under ``members_read``, a member who may
    operate (``admin_only`` off), an administrator."""
    def refuse(*a, **k):
        raise AssertionError("the Memory was read for the project's list")

    monkeypatch.setattr(service, "memory_state", refuse)
    usable(monkeypatch)
    client = request.getfixturevalue(
        "admin_session" if request.param == "administrator" else "member")
    setting(monkeypatch, OPERATED if request.param == "operator" else READS)
    client.kind = request.param
    return client


# ─── what it holds ───────────────────────────────────────────────────────────


def test_it_lists_every_gateways_conversations_most_recently_active_first(caller):
    old = talk("Cap refunds", gateway=GW1, age=50)
    gone = talk("Deny exports", gateway=GONE, age=5, name="lee", owner="user:lee",
                status="rejected", reset_at=NOW)
    new = talk("Approve claims", gateway=GW2, age=1)
    answer = listing(caller)
    assert ids(answer) == [new, gone, old]
    body = answer.json()
    # nothing to reopen and no Memory state, for an administrator too: no AWS call at all
    assert set(body) == {"items", "resume", "capped"}
    assert (body["resume"], body["capped"]) == (None, False)
    first, second, _ = body["items"]
    assert first["scope"] == {"kind": "gateway", "gateway_id": GW2}
    assert (first["title"], first["owner"], first["status"], first["started_over"]) == (
        "Approve claims", "admin", "awaiting", False)
    assert first["created_at"] and first["last_activity_at"]
    # the gateway need not exist any more: the ledger does not know, its history still reads
    assert second["scope"]["gateway_id"] == GONE
    assert (second["owner"], second["status"], second["started_over"]) == (
        "lee", "in_progress", True)
    assert MINE not in answer.text and "harness-session" not in answer.text
    if caller.kind == "reader":
        assert {i["read_only_reason"] for i in body["items"]} == {"view_only"}


def test_an_entry_says_the_same_as_on_its_gateways_own_list(caller, monkeypatch):
    talk("Cap refunds", gateway=GW1, age=3)
    monkeypatch.setattr(service, "memory_state", lambda db, ws: MEMORY)
    own = caller.get(f"{BASE}/conversations", params={"kind": "gateway", "gateway_id": GW1},
                     headers={"X-Project": TEST_PROJECT}).json()
    assert listing(caller).json()["items"] == own["items"]


def test_it_leaves_out_what_is_being_deleted_and_the_refund_labs(caller):
    talk("being deleted", deleting_at=NOW)
    talk("the lab's", scope_kind="refund_lab", scope_ref="")
    kept = talk("kept", age=9)
    assert ids(listing(caller)) == [kept]


def test_a_project_without_conversations_is_empty(caller):
    assert listing(caller).json() == {"items": [], "resume": None, "capped": False}


def test_nothing_is_reopened_from_it(member, monkeypatch):
    """An own unfinished conversation is what a gateway's page reopens; this list is read."""
    usable(monkeypatch)
    setting(monkeypatch, OPERATED)
    mine = talk(owner=me(), name="qa-user")
    monkeypatch.setattr(service, "memory_state", lambda db, ws: MEMORY)
    own = member.get(f"{BASE}/conversations", params={"kind": "gateway", "gateway_id": GW1},
                     headers={"X-Project": TEST_PROJECT}).json()
    assert own["resume"] == mine
    listed = listing(member).json()
    assert listed["resume"] is None and listed["items"][0]["owned"] is True


# ─── another project, another workspace ──────────────────────────────────────


def test_another_projects_conversations_are_never_in_it(caller):
    _project("alpha")
    mine = talk("mine", age=9)
    theirs = talk("theirs", project="alpha", code=ALPHA)
    # the same gateway: it is the workspace's, its conversations are each project's
    answer = listing(caller)
    assert ids(answer) == [mine] and "theirs" not in answer.text
    other = listing(caller, project="alpha")
    if caller.kind == "administrator":
        assert ids(other) == [theirs] and "mine" not in other.text
    else:
        assert (other.status_code, other.json()["code"]) == (404, "project.not_found")
        assert "theirs" not in other.text
        _member_role("alpha")  # once a member there, that project's and only that one's
        assert ids(listing(caller, project="alpha")) == [theirs]
        assert ids(listing(caller)) == [mine]


def test_the_same_projects_conversations_in_another_workspace_are_not_in_it(caller, lab):
    here = talk("this side", age=9)
    there = talk("other side", ws=lab, code=LAB)
    answer, other = listing(caller), listing(caller, ws=lab)
    assert ids(answer) == [here] and "other side" not in answer.text
    assert ids(other) == [there] and "this side" not in other.text


def test_without_a_current_project_it_refuses_and_reads_nothing(caller, monkeypatch):
    """The session's filter lets the whole workspace through then, so the route and the
    query each ask for the project themselves."""
    _project("alpha")
    talk("mine")
    talk("theirs", project="alpha", code=ALPHA)
    db = SessionLocal()
    try:
        with project_context(None):
            only = history.list_project_conversations(db, "default", "alpha", ADMIN)
        assert [i["title"] for i in only["items"]] == ["theirs"]
    finally:
        db.close()
    monkeypatch.setattr(routers, "current_project", lambda: None)
    r = listing(caller)
    assert (r.status_code, r.json()["code"]) == (422, "greenlight_steward.bad_scope")


# ─── who is refused ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("value, refused", [
    (VALID, REFUSED),
    ({**VALID, "members_read": False}, REFUSED),
    ({}, (404, "greenlight_steward.unavailable")),
    ({**READS, "admin_only": False}, (404, "greenlight_steward.unavailable")),  # invalid
], ids=["restricted", "restricted explicitly", "off", "invalid"])
def test_it_refuses_a_member_as_the_other_reads_do(member, monkeypatch, value, refused):
    talk()
    usable(monkeypatch)
    setting(monkeypatch, value)
    r = listing(member)
    assert codes({"list": r}) == {"list": refused} and "Cap refunds" not in r.text


@pytest.mark.parametrize("value", [READS, OPERATED], ids=["members_read", "admin_only off"])
def test_a_project_viewer_is_refused(member, monkeypatch, value):
    talk()
    usable(monkeypatch)
    setting(monkeypatch, value)
    _member_role(TEST_PROJECT, "viewer")
    r = listing(member)
    assert codes({"list": r}) == {"list": (403, "auth.permission_required")}
    assert "Cap refunds" not in r.text


def test_an_administrator_needs_it_on_and_loses_it_with_the_role(member, monkeypatch):
    talk()
    setting(monkeypatch, {})
    set_role("admin")
    assert codes({"list": listing(member)}) == {
        "list": (404, "greenlight_steward.unavailable")}
    usable(monkeypatch)
    setting(monkeypatch, VALID)
    assert len(ids(listing(member))) == 1
    set_role("member")
    assert codes({"list": listing(member)}) == {"list": REFUSED}


def test_an_unreviewed_plugin_stops_who_operates_and_not_who_reads(
        member, admin_session, monkeypatch):
    talk()
    setting(monkeypatch, READS)  # the plugin folder does not exist
    assert len(ids(listing(member))) == 1
    assert listing(admin_session).status_code == 404


# ─── masking ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", [MINE, ALPHA], ids=["own project's", "another project's"])
@pytest.mark.parametrize("field", ["title", "transcript", "owner", "gateway"])
def test_a_member_reads_no_code_in_any_field(member, monkeypatch, field, code):
    _project("alpha")
    talk("theirs", project="alpha", code=ALPHA)
    over = {
        "title": {"title": f"confirm {code.lower()} now"},
        "transcript": {"title": None, "transcript": [
            {"role": "user", "text": f"confirm {code} now", "at": "t"}]},
        "owner": {"name": f"admin {code}"},
        "gateway": {"gateway": f"gw-{code}-abcdefghij"},
    }[field]
    talk(**over)
    setting(monkeypatch, READS)
    r = listing(member)
    assert len(ids(r)) == 1 and code not in r.text.upper()
    (item,) = r.json()["items"]
    masked = {"title": item["title"], "transcript": item["title"], "owner": item["owner"],
              "gateway": item["scope"]["gateway_id"]}[field]
    assert "••••••" in masked


def test_a_member_reads_no_server_path_and_plain_text_stays(member, monkeypatch):
    path = f"{binding.STATE_ROOT}/projects/{FOLDER}"
    talk(f"Look in {path} for ABC234")
    setting(monkeypatch, READS)
    assert listing(member).json()["items"][0]["title"] == "Look in <project> for ABC234"


# ─── order and cap ───────────────────────────────────────────────────────────


def test_the_database_orders_as_the_gateways_list_does(monkeypatch):
    """By last activity, else last update; ties by id. Mixed rows, compared with
    ``history.activity``."""
    rng = random.Random(7)
    for n in range(40):
        at = NOW - timedelta(minutes=rng.randrange(12), microseconds=rng.choice([0, 5, 500000]))
        talk(f"c{n}", age=rng.randrange(12), last_activity_at=rng.choice([None, at]))
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            rows = db.query(GreenlightConversation).all()
            want = sorted(rows, key=lambda r: (history.activity(r), r.id), reverse=True)
            for limit in (7, 40):
                got = history.list_project_conversations(
                    db, "default", TEST_PROJECT, ADMIN, limit=limit)
                assert [i["id"] for i in got["items"]] == [r.id for r in want[:limit]]
                assert got["capped"] is (limit < 40)
    finally:
        db.close()


def test_the_hundred_most_recent_are_listed_and_it_says_when_older_ones_are_not(caller):
    made = [talk(f"c{n}", age=n, gateway=(GW1, GW2)[n % 2]) for n in range(100)]
    body = listing(caller).json()
    assert [i["id"] for i in body["items"]] == made and body["capped"] is False
    talk("the oldest", age=1000)
    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        if "FROM greenlight_conversations" in statement:
            statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", record)
    try:
        answer = listing(caller)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert ids(answer) == made and answer.json()["capped"] is True
    assert "the oldest" not in answer.text
    # cut in the database: one row more than shown is read, not every conversation
    (statement, parameters), = statements
    assert "ORDER BY coalesce(" in statement and "LIMIT" in statement
    assert 101 in tuple(parameters)


# ─── the calls that were there before ────────────────────────────────────────


@pytest.mark.parametrize("client", ["member", "admin_session"])
def test_every_other_call_answers_as_before(request, monkeypatch, client):
    client_ = request.getfixturevalue(client)  # first: signing in reads the settings anew
    usable(monkeypatch)
    setting(monkeypatch, READS)
    monkeypatch.setattr(service, "memory_state", lambda db, ws: MEMORY)
    on_gateway = talk("on the gateway")
    in_lab = talk("in the lab", scope_kind="refund_lab", scope_ref="", age=1)
    talk("elsewhere", gateway=GW2)
    keys = {"items", "resume"} | ({"memory"} if client == "admin_session" else set())

    def call(path="/conversations", **params):
        return client_.get(f"{BASE}{path}", params=params, headers={"X-Project": TEST_PROJECT})

    for params, want in (({}, [in_lab]), ({"kind": "refund_lab"}, [in_lab]),
                         ({"gateway_id": GW1}, [in_lab]),
                         ({"kind": "gateway", "gateway_id": GW1}, [on_gateway])):
        answer = call(**params)
        assert ids(answer) == want and set(answer.json()) == keys
    r = call(kind="gateway")
    assert (r.status_code, r.json()["code"]) == (422, "greenlight_steward.bad_scope")
    # the project-wide scope is this list's alone: no change list, and nothing opens on it
    assert call("/changes", kind="project").status_code == 422
    assert client_.post(f"{BASE}/conversations", json={"scope": {"kind": "project"}},
                        headers={"X-Project": TEST_PROJECT}).status_code in (403, 422)
