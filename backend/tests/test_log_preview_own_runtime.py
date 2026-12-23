"""A restricted caller's log preview of their own agent's runtime log group.

``log_access`` drops, for a restricted caller (``greenlight_steward.admin_only``, or a
member of an isolated workspace), a record nothing ties to a session. The runtime log
group of an agent they see is such a tie: its records are read again whatever the format
rule names. What is still left out is counted in ``withheld``.

Hermetic: Logs Insights is replaced; nothing reads AWS.
"""

import pytest
from sqlalchemy import text

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.evaluation.models import EvalDataset
from app.models.assistant import AssistantConversation, AssistantMessage
from app.models.ledger import Agent, ChatSession, Workspace
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_admin_only import (  # noqa: F401
    HEADERS,
    OWN_GROUP,
    RUNTIMES,
    SECRET,
    STEWARD_GROUP,
    VALID,
    _preview,
    _row,
    _setting,
    _source,
    insights,
    member,
)
from tests.test_greenlight_isolation import STEWARD_SESSION, preset  # noqa: F401
from tests.test_route_policy import (  # noqa: F401
    MEMBER_CREDS,
    admin_session,
    gated_app,
    member_session,
)

HARNESS_GROUP = f"{RUNTIMES}harness_helpdesk-Ba9k-DEFAULT"
HIDDEN_SESSION = "hidden-session-" + "6" * 30
PRIVATE_SESSION = "assistant-session-" + "3" * 30
# a session field of the application's own, and no session field at all
CUSTOM = {"preset": "exchange", "input_field": "q", "output_field": "a",
          "session_field": "conversation"}
NO_SESSION = {"preset": "exchange", "input_field": "q", "output_field": "a"}
FORMATS = pytest.mark.parametrize("fmt", [CUSTOM, NO_SESSION], ids=["custom field", "none"])
ISOLATION = pytest.mark.parametrize("mode", ["admin_only", "isolated"])


def _member_id(db):
    return db.execute(text("SELECT id FROM users WHERE username_key = :u"),
                      {"u": MEMBER_CREDS["username"]}).scalar_one()


def _agent(db, name, *, resource_id, method="zip_runtime", **fields):
    agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=name, method=method,
                  status=fields.pop("status", "active"), spec={}, resource_id=resource_id,
                  **fields)
    db.add(agent)
    db.flush()
    return agent


@pytest.fixture
def agents(member):  # noqa: F811
    """The member's own runtime and harness agents, and one hidden from them when the
    workspace is isolated, which has a chat session."""
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            uid = _member_id(db)
            _agent(db, "hrbot", resource_id="hrbot-abc123", created_by=uid)
            _agent(db, "helpdesk", resource_id="helpdesk-Qw12", method="harness",
                   created_by=uid)
            hidden = _agent(db, "ada-bot", resource_id="adabot-zz9", created_by="ada")
            db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=hidden.id,
                               session_id=HIDDEN_SESSION, actor_id="a"))
            db.commit()
    finally:
        db.close()


def _restrict(monkeypatch, mode):
    """``admin_only`` in a shared workspace, or an isolated one with Greenlight unset."""
    if mode == "admin_only":
        _setting(monkeypatch, VALID)
        return
    _setting(monkeypatch, None)
    db = SessionLocal()
    try:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).settings = {"resource_visibility": "isolated"}
        db.commit()
    finally:
        db.close()


def _turn(question, *, group=OWN_GROUP, stream="otel-rt-logs", **extra):
    return _row({"q": question, "a": "ok", **extra}, group=group, stream=stream)


def _asked(body):
    return sorted(s["turns"][0]["text"] for s in body["sessions"])


OWN_ROWS = [_turn("leave days?", conversation="c1"), _turn("sick days?")]


@ISOLATION
@FORMATS
@pytest.mark.parametrize("group", [OWN_GROUP, HARNESS_GROUP], ids=["runtime", "harness"])
def test_a_member_previews_their_own_runtime_log(
        member, agents, insights, monkeypatch, mode, fmt, group):  # noqa: F811
    _restrict(monkeypatch, mode)
    insights["events"] = [{**row, "@log": f"123456789012:{group}"} for row in OWN_ROWS]
    body = _preview(member, group, fmt=fmt).json()
    assert (body["events"], len(body["samples"]), body["withheld"]) == (2, 2, 0), body
    expected = ["leave days?"] if fmt is CUSTOM else ["leave days?", "sick days?"]
    assert _asked(body) == expected  # CUSTOM: the second record names no session


def test_an_administrator_previews_the_same(admin_session, agents, insights,  # noqa: F811
                                            monkeypatch):
    _restrict(monkeypatch, "isolated")
    insights["events"] = [*OWN_ROWS, _turn(SECRET, group="aws/spans"),
                          _turn(SECRET, conversation=HIDDEN_SESSION)]
    body = _preview(admin_session, OWN_GROUP, fmt=NO_SESSION).json()
    assert (body["events"], body["withheld"]) == (4, 0), body


@ISOLATION
@FORMATS
def test_what_stays_left_out_is_counted(member, agents, preset, insights,  # noqa: F811
                                        monkeypatch, mode, fmt):
    """Another's private session, a hidden agent's, a model invocation log, ``aws/spans``,
    a system preset's runtime group, a group that is no agent's, and the preset."""
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            row = AssistantConversation(workspace_id=DEFAULT_WORKSPACE_ID, owner="ada",
                                        owner_principal="user:ada")
            db.add(row)
            db.flush()
            db.add(AssistantMessage(workspace_id=DEFAULT_WORKSPACE_ID, conversation_id=row.id,
                                    turn=1, role="assistant", text="t",
                                    runtime_session_id=PRIVATE_SESSION))
            _agent(db, "architect", resource_id="architect-Sy1", system_key="ai-architect")
            db.commit()
    finally:
        db.close()
    _restrict(monkeypatch, mode)
    left_out = [
        _turn(SECRET, conversation=PRIVATE_SESSION),
        _turn(SECRET, stream=f"2026/12/22/[runtime-logs-{PRIVATE_SESSION}]a"),
        _turn(SECRET, schemaType="ModelInvocationLog", conversation="c9"),
        _turn(SECRET, group="aws/spans", conversation="c2"),
        _turn(SECRET, group=f"{RUNTIMES}architect-Sy1-DEFAULT"),
        _turn(SECRET, group=f"{RUNTIMES}nobody-x1-DEFAULT"),
        _turn(SECRET, group=f"{RUNTIMES}hrbot-abc1234-DEFAULT"),  # a longer id
        _turn(SECRET, group=f"{RUNTIMES}harness_helpdesk_2-Ba9k-DEFAULT"),
    ]
    if mode == "isolated":  # admin_only hides the preset, not another member's agent
        left_out += [_turn(SECRET, conversation=HIDDEN_SESSION),
                     _turn(SECRET, group=f"{RUNTIMES}adabot-zz9-DEFAULT")]
    else:
        left_out += [_turn(SECRET, conversation=STEWARD_SESSION),
                     _turn(SECRET, group=STEWARD_GROUP)]
    insights["events"] = [*left_out, *OWN_ROWS]
    body = _preview(member, OWN_GROUP, fmt=fmt).json()
    assert (body["events"], body["withheld"]) == (2, len(left_out)), body
    assert SECRET not in str(body)


def test_a_name_a_hidden_harness_had_vouches_for_nothing(member, agents, insights,  # noqa: F811
                                                         monkeypatch):
    """The backing runtime is joined by name: a deleted harness of another member by the
    same name may have written the group."""
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            _agent(db, "helpdesk-old", resource_id="helpdesk-Old1", method="harness",
                   created_by="ada", status="deleted")
            db.commit()
    finally:
        db.close()
    _restrict(monkeypatch, "isolated")
    insights["events"] = [_turn(SECRET, group=HARNESS_GROUP)]
    body = _preview(member, HARNESS_GROUP, fmt=NO_SESSION).json()
    assert (body["events"], body["withheld"]) == (0, 1), body


@ISOLATION
def test_no_count_is_given_over_a_keyword(member, agents, insights, monkeypatch,  # noqa: F811
                                          mode):
    """A count would say whether a record the caller may not read holds the keyword."""
    _restrict(monkeypatch, mode)
    insights["events"] = [_turn(SECRET, group="aws/spans")]
    source = {**_source([OWN_GROUP], NO_SESSION), "keyword": "refund"}
    body = member.post("/api/eval/pipelines/preview-logs", headers=HEADERS,
                       json={"source": source}).json()
    assert (body["events"], body["withheld"]) == (0, None), body


def test_a_shared_workspace_without_the_setting_leaves_nothing_out(
        member, agents, insights, monkeypatch):  # noqa: F811
    _setting(monkeypatch, None)
    insights["events"] = [*OWN_ROWS, _turn("x", group="aws/spans")]
    for keyword in (None, "days"):
        source = {**_source([OWN_GROUP], NO_SESSION), "keyword": keyword}
        body = member.post("/api/eval/pipelines/preview-logs", headers=HEADERS,
                           json={"source": source}).json()
        assert (body["events"], body["withheld"]) == (3, 0), body


@ISOLATION
def test_a_pipeline_run_extracts_from_the_own_runtime_log(
        member, agents, insights, monkeypatch, mode):  # noqa: F811
    _restrict(monkeypatch, mode)
    insights["events"] = [*OWN_ROWS, _turn(SECRET, group="aws/spans")]
    created = member.post("/api/eval/pipelines", headers=HEADERS, json={
        "name": "p", "source": _source([OWN_GROUP], NO_SESSION),
        "output": {"dataset_name": "own"}})
    assert created.status_code == 201, created.text
    url = f"/api/eval/pipelines/{created.json()['id']}"
    assert member.post(f"{url}/run", headers=HEADERS).status_code == 202
    last = member.get(url, headers=HEADERS).json()["last_run"]
    assert (last["added"], last["log"]["withheld"]) == (2, 1), last
    db = SessionLocal()
    try:
        with project_context(None):
            [dataset] = db.query(EvalDataset).all()
            assert SECRET not in str(dataset.items)
    finally:
        db.close()


# ─── a keyword that matches nothing ──────────────────────────────────────────


def _anothers_private_session():
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            row = AssistantConversation(workspace_id=DEFAULT_WORKSPACE_ID, owner="ada",
                                        owner_principal="user:ada")
            db.add(row)
            db.flush()
            db.add(AssistantMessage(workspace_id=DEFAULT_WORKSPACE_ID, conversation_id=row.id,
                                    turn=1, role="assistant", text="t",
                                    runtime_session_id=PRIVATE_SESSION))
            db.commit()
    finally:
        db.close()


def _keyword_preview(client):
    source = {**_source([OWN_GROUP], NO_SESSION), "keyword": "zebra"}
    body = client.post("/api/eval/pipelines/preview-logs", headers=HEADERS,
                       json={"source": source}).json()
    return body["events"], body["withheld"]


@pytest.mark.parametrize("setting", [VALID, None], ids=["admin_only", "unset"])
@pytest.mark.parametrize("matching", [[], [_turn(SECRET, conversation=PRIVATE_SESSION)]],
                         ids=["matches nothing", "matches a private record"])
def test_an_administrator_gets_the_ordinary_empty_result(
        admin_session, insights, monkeypatch, setting, matching):  # noqa: F811
    """Whether or not an unreadable record matched: the answer does not say."""
    _setting(monkeypatch, setting)
    _anothers_private_session()
    insights["events"] = matching
    assert _keyword_preview(admin_session) == (0, 0)


@pytest.mark.parametrize("matching", [[], [_turn(SECRET, conversation=PRIVATE_SESSION)]],
                         ids=["matches nothing", "matches a private record"])
def test_a_member_is_told_no_number_either_way(member, insights, monkeypatch,  # noqa: F811
                                               matching):
    _setting(monkeypatch, None)
    _anothers_private_session()
    insights["events"] = matching
    assert _keyword_preview(member) == (0, None)
