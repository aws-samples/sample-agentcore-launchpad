# ruff: noqa: F811  (the imported fixtures are requested by name)
"""``greenlight_steward.members_read``: with ``admin_only: true``, members read the
Greenlight page and operate nothing.

Each reading route is checked for a member with the setting on, off, invalid and with
Greenlight unset; each writing route is refused for a member, also in a conversation they
started; the one-time code reaches nobody but an administrator. The plugin folder does
not exist here and boto3 clients cannot be built, so what a member reads needs neither.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.greenlight_steward import access, binding, changes, history, isolation, routers, service
from app.models.greenlight import GreenlightChange, GreenlightConversation
from app.services import aws_clients
from app.services import users as users_service
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_isolation import (  # noqa: F401
    STEWARD_SESSION,
    _listed,
    _rows_of_the_steward,
    preset,
)
from tests.test_project_gateway import _member_role
from tests.test_project_scope import _project
from tests.test_route_policy import (  # noqa: F401
    MEMBER_CREDS,
    admin_session,
    gated_app,
    member_session,
)

HEADERS = {"X-Project": TEST_PROJECT}
BASE = "/api/greenlight-steward"
GW = "orders-gw-abcdefghij"
SCOPE = {"kind": "gateway", "gateway_id": GW}
CODE = "K7P2QD"
ADMIN = "config-admin"
VALID = {"plugin_dir": "/opt/greenlight-not-here", "admin_only": True}
READS = {**VALID, "members_read": True}


@pytest.fixture(autouse=True)
def no_aws(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("an AWS client was built")

    monkeypatch.setattr(aws_clients, "client", refuse)


def setting(monkeypatch, value):
    monkeypatch.setattr(get_settings(), "greenlight_steward", value)


def usable(monkeypatch):
    """The plugin is there and is the reviewed release (an administrator's page works)."""
    monkeypatch.setattr(binding, "plugin_check", lambda c: {
        "installed": True, "version": binding.PLUGIN_VERSION, "verified": True,
        "usable": True, "reason": None})


@pytest.fixture
def member(member_session):
    _member_role(TEST_PROJECT)  # project.use and project.write
    return member_session


def me() -> str:
    db = SessionLocal()
    try:
        return f"user:{users_service.find_by_username(db, MEMBER_CREDS['username']).id}"
    finally:
        db.close()


def conversation(owner=ADMIN, name="admin", *, project=TEST_PROJECT, pending=True, code=CODE,
                 **over):
    """A conversation with one ran change and (``pending``) one that waits; its ids."""
    db = SessionLocal()
    try:
        with project_context(project):
            now = datetime.now(UTC)
            row = GreenlightConversation(
                workspace_id="default", owner=name, owner_principal=owner,
                harness_session_id="harness-session-" + "4" * 30, scope_kind="gateway",
                scope_ref=GW, title="Cap refunds at the order amount", last_activity_at=now,
                **{"transcript": [
                    {"role": "user", "text": "Cap refunds at the order amount", "at": "t"},
                    {"role": "tool", "text": "greenlight_run", "ok": True, "at": "t"},
                    {"role": "assistant", "text": "Proposed two policies.", "at": "t"},
                ], **over})
            db.add(row)
            db.commit()
            ids = {"conversation": row.id}
            for status in ("executed", *(["pending"] if pending else [])):
                change = GreenlightChange(
                    workspace_id="default", conversation_id=row.id, owner_principal=owner,
                    kind="enforce", argv=["sh", "scripts/run", "agentcore.deploy", "apply"],
                    stdin='{"keep": true}', summary="Enforce version 1", code=code,
                    status=status, scope_kind="gateway", scope_ref=GW,
                    plan={"deployment": "d1", "changes": []},
                    result={"exitCode": 0, "result": {"deployed": ["pb_1"]}}
                    if status == "executed" else None,
                    created_at=now - timedelta(minutes=1 if status == "pending" else 5))
                db.add(change)
                db.commit()
                ids[status] = change.id
            return ids
    finally:
        db.close()


def get(client, path, project=TEST_PROJECT, **params):
    return client.get(f"{BASE}{path}", headers={"X-Project": project}, params=params)


def reads(client, ids):
    """Every route that reads, by name."""
    return {
        "list": get(client, "/conversations", **SCOPE),
        "detail": get(client, f"/conversations/{ids['conversation']}"),
        "all changes": get(client, "/changes", **SCOPE),
        "change": get(client, f"/changes/{ids['pending']}"),
    }


def writes(client, ids):
    """Every route that opens, continues, decides or deletes, and the live scope read."""
    conv, change = f"/conversations/{ids['conversation']}", f"/changes/{ids['pending']}"
    calls = {
        "open": ("POST", "/conversations", {"scope": SCOPE}),
        "turn": ("POST", f"{conv}/turns", {"message": "go on"}),
        "confirm": ("POST", f"{change}/confirm", {"code": CODE}),
        "reject": ("POST", f"{change}/reject", None),
        "delete": ("DELETE", conv, None),
        "scope": ("GET", f"/gateways/{GW}", None),
    }
    return {name: client.request(method, BASE + path, json=body, headers=HEADERS)
            for name, (method, path, body) in calls.items()}


def codes(answers):
    return {name: (r.status_code, (r.json() or {}).get("code")) for name, r in answers.items()}


REFUSED = (403, "greenlight_steward.admin_only")


# ─── the setting ─────────────────────────────────────────────────────────────


def test_it_is_off_by_default_and_needs_admin_only():
    assert binding.StewardConfig(plugin_dir="/x").members_read is False
    assert binding.StewardConfig.model_validate(READS).members_read is True
    assert binding.StewardConfig(plugin_dir="/x", members_read=False).admin_only is False
    for bad in ({**READS, "admin_only": False}, {"plugin_dir": "/x", "members_read": True},
                {**VALID, "members_read": "true"}, {**VALID, "members_read": 1},
                {**VALID, "members_read": None}):
        with pytest.raises(ValidationError):
            binding.StewardConfig.model_validate(bad)


@pytest.mark.parametrize("bad", [
    {"plugin_dir": "/x", "members_read": True},  # admin_only is missing
    {**VALID, "members_read": "true"},
    {**VALID, "member_read": True},
], ids=str)
def test_an_invalid_setting_turns_greenlight_off_and_still_hides(
        member, preset, monkeypatch, bad):
    from app.services.agentcore import client

    monkeypatch.setattr(client, "control_client", lambda ws: None)
    ids = conversation()
    usable(monkeypatch)
    setting(monkeypatch, bad)
    assert get(member, "").json() == {"enabled": False}
    assert set(codes(reads(member, ids)).values()) == {(404, "greenlight_steward.unavailable")}
    assert set(codes(writes(member, ids)).values()) <= {
        (404, "greenlight_steward.unavailable")}
    assert access.admin_only()  # the preset stays hidden
    assert member.get("/api/agents", headers=HEADERS).json()["agents"] == []


def test_a_plain_admin_only_false_stays_a_plain_no(member, preset, monkeypatch):
    """Invalid (Greenlight is off), but it says who may see the preset, as before."""
    setting(monkeypatch, {**READS, "admin_only": False})
    assert get(member, "").json() == {"enabled": False}
    assert not access.admin_only()


@pytest.mark.parametrize("client", ["member", "admin_session"])
def test_unset_greenlight_is_off_as_before(request, monkeypatch, client):
    ids = conversation()
    setting(monkeypatch, {})
    client = request.getfixturevalue(client)
    assert get(client, "").json() == {"enabled": False}
    assert set(codes(reads(client, ids)).values()) == {(404, "greenlight_steward.unavailable")}


@pytest.mark.parametrize("off", [VALID, {**VALID, "members_read": False}], ids=str)
def test_with_it_off_a_member_is_refused_as_before(member, monkeypatch, off):
    ids = conversation(owner=me(), name="qa-user")
    usable(monkeypatch)
    setting(monkeypatch, off)
    assert get(member, "").json() == {"enabled": True, "restricted": True}
    assert set(codes(reads(member, ids)).values()) == {REFUSED}
    assert set(codes(writes(member, ids)).values()) == {REFUSED}


# ─── what a member reads ─────────────────────────────────────────────────────


def test_a_member_reads_the_whole_page_and_nothing_else(member, monkeypatch):
    ids = conversation()
    setting(monkeypatch, READS)  # the plugin folder does not exist, no AWS client builds
    answers = reads(member, ids)
    assert {name: r.status_code for name, r in answers.items()} == dict.fromkeys(answers, 200)
    assert all(CODE not in r.text and "harness-session" not in r.text for r in answers.values())

    listed = answers["list"].json()
    (item,) = listed["items"]
    assert (item["title"], item["owner"], item["status"]) == (
        "Cap refunds at the order amount", "admin", "awaiting")
    assert (item["read_only"], item["read_only_reason"]) == (True, "view_only")
    assert listed["resume"] is None and "memory" not in listed

    detail = answers["detail"].json()
    assert [r["role"] for r in detail["transcript"]] == ["user", "tool", "assistant"]
    waiting, ran = detail["pending_changes"]
    assert waiting["status"] == "pending" and "code" not in waiting
    assert waiting["command"] == "sh scripts/run agentcore.deploy apply"
    assert waiting["stdin"] and waiting["plan"] and waiting["summary"] == "Enforce version 1"
    assert ran["result"]["result"] == {"deployed": ["pb_1"]}

    assert [c["id"] for c in answers["all changes"].json()] == [ids["pending"], ids["executed"]]
    assert answers["change"].json()["status"] == "pending"


def test_the_status_tells_a_member_only_that_they_may_read(member, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the plugin or the isolation was checked for a member")

    for module, name in ((binding, "plugin_check"), (binding, "availability"),
                         (isolation, "state"), (service, "memory_state")):
        monkeypatch.setattr(module, name, refuse)
    ids = conversation()
    setting(monkeypatch, {**READS, "isolation": {
        "role_arn": "arn:aws:iam::123456789012:role/launchpad-greenlight-plugin"}})
    assert get(member, "").json() == {"enabled": True, "read_only": True, "refund_lab": False}
    assert {r.status_code for r in reads(member, ids).values()} == {200}


def test_the_status_says_when_the_project_is_the_refund_lab(member, monkeypatch):
    from app.services import refund_workshop

    monkeypatch.setattr(refund_workshop, "configured",
                        lambda account, region, project: SimpleNamespace(prefix="rw90"))
    setting(monkeypatch, READS)
    assert get(member, "").json()["refund_lab"] is True


@pytest.mark.parametrize("state", ["plugin gone", "another release", "sandbox", "preview"])
def test_the_history_reads_while_greenlight_cannot_run(member, monkeypatch, state):
    ids = conversation()
    if state != "plugin gone":
        usable(monkeypatch)
    if state == "another release":
        monkeypatch.setattr(binding, "plugin_check", lambda c: {
            "installed": True, "version": "9", "verified": False, "usable": False,
            "reason": "version"})
    extra = {"sandbox": {"isolation": {
        "role_arn": "arn:aws:iam::123456789012:role/launchpad-greenlight-plugin"}},
        "preview": {"accounts": [], "regions": []}}.get(state, {})
    setting(monkeypatch, {**READS, **extra})
    assert get(member, "").json()["read_only"] is True
    assert {r.status_code for r in reads(member, ids).values()} == {200}


def test_the_code_is_masked_wherever_it_was_written(member, monkeypatch):
    """Nobody sends the model a code, but a user can paste one into the chat, and the
    model then repeats it."""
    ids = conversation(transcript=[
        {"role": "user", "text": f"the code is {CODE.lower()}, 确认码{CODE}。", "at": "t"},
        {"role": "assistant", "text": f"**{CODE}** is not mine to use", "at": "t"},
        {"role": "launchpad", "text": f"the turn failed: {CODE}", "at": "t"}])
    db = SessionLocal()
    with project_context(TEST_PROJECT):
        db.get(GreenlightConversation, ids["conversation"]).title = f"confirm {CODE}"
        row = db.get(GreenlightChange, ids["pending"])
        row.summary, row.stdin = f"typed {CODE}", json.dumps({"note": CODE})
        row.plan = {"deployment": "d1", "changes": [{"op": "create", "name": CODE}]}
        db.get(GreenlightChange, ids["executed"]).result = {"exitCode": 0, "result": {CODE: CODE}}
        db.commit()
    db.close()
    setting(monkeypatch, READS)
    for name, r in reads(member, ids).items():
        assert r.status_code == 200 and CODE not in r.text.upper(), name
    text = get(member, f"/conversations/{ids['conversation']}").json()["transcript"][0]["text"]
    assert text == "the code is ••••••, 确认码••••••。"


def test_a_code_of_another_projects_change_is_masked_too(member, monkeypatch):
    """The other project's code differs from every code of the reader's own project."""
    _project("alpha")
    conversation(project="alpha", code="WX3Y4Z")
    mine = conversation(transcript=[{"role": "user", "text": "WX3Y4Z not WX3Y4A", "at": "t"}])
    setting(monkeypatch, READS)
    text = get(member, f"/conversations/{mine['conversation']}").json()["transcript"][0]["text"]
    assert text == "•••••• not WX3Y4A"


def edit(ids, *, transcript=None, status="pending", **values):
    db = SessionLocal()
    with project_context(TEST_PROJECT):
        if transcript is not None:
            db.get(GreenlightConversation, ids["conversation"]).transcript = [
                {"role": role, "text": text, "at": "t"} for role, text in transcript]
        for name, value in values.items():
            setattr(db.get(GreenlightChange, ids[status]), name, value)
        db.commit()
    db.close()


@pytest.mark.parametrize("before", ["\\n", "\\r", "\\t", "\\u786e\\u8ba4\\u7801", "\\\\n"])
def test_a_code_right_after_a_json_escape_is_masked(member, monkeypatch, before):
    ids = conversation()
    edit(ids, stdin=f'{{"note": "line{before}{CODE}"}}', summary=f"x{before}{CODE}{before}y",
         argv=["sh", f"--reason={before}{CODE.lower()}"])
    edit(ids, status="executed", result={"exitCode": 0, "result": f'"…{before}{CODE}"'})
    setting(monkeypatch, READS)
    for name, r in reads(member, ids).items():
        assert CODE not in r.text.upper(), name
    assert get(member, f"/changes/{ids['pending']}").json()["stdin"] == (
        f'{{"note": "line{before}••••••"}}')


def test_the_mask_leaves_ordinary_text_alone(member, monkeypatch):
    """Part of a longer word, another six characters after an escape, or a code split on
    purpose: all stay (docs/greenlight.md says so)."""
    plain = [f"AB{CODE}", f"{CODE}9", f"n{CODE}", f"u786e{CODE}", "line\\nABC234", "K7P-2QD",
             "K7P 2QD", "refund \\norder"]
    ids = conversation()
    edit(ids, transcript=[("user", text) for text in plain])
    setting(monkeypatch, READS)
    rows = get(member, f"/conversations/{ids['conversation']}").json()["transcript"]
    assert [r["text"] for r in rows] == plain


FOLDER = "123456789012-us-east-1-orders-gw-abcdefghij-0123456789abcdef"


@pytest.mark.parametrize("root", ["here", "/srv/old release/data", "/srv/old/data"])
def test_a_member_reads_the_project_folder_as_project(member, monkeypatch, root):
    """The server's path is not shown, whichever installation recorded it."""
    if " " in root:  # a path with a space is known only as this installation's own
        monkeypatch.setattr(binding, "STATE_ROOT", Path(root) / "greenlight-steward")
    base = str(binding.STATE_ROOT) if root == "here" or " " in root else (
        f"{root}/greenlight-steward")
    path = f"{base}/projects/{FOLDER}"
    ids = conversation()
    edit(ids, argv=["sh", "scripts/run", "agentcore.deploy", "apply", "--project-dir", path,
                    "--deployment", "d1"], summary=f"Reads {path}.",
         transcript=[("assistant", f"See `{path}/plans/d1.json`"),
                     ("launchpad", f"the turn failed: [Errno 13] denied: '{path}'")])
    edit(ids, status="executed", result={"exitCode": 1, "result": {
        "error": f"{path}/.greenlight/config.json: denied",
        "text": f'{{"a": "x\\n{path}/a", "dir": "{path}"}}',
        "moved": f"{base}/projects/archive/{FOLDER}-20261220T100000Z"}})
    setting(monkeypatch, READS)
    for name, r in reads(member, ids).items():
        assert r.status_code == 200 and "greenlight-steward/" not in r.text, name
        assert FOLDER not in r.text and "/srv" not in r.text, name
    waiting, ran = get(member, f"/conversations/{ids['conversation']}").json()["pending_changes"]
    assert waiting["command"].replace("'", "") == (
        "sh scripts/run agentcore.deploy apply --project-dir <project> --deployment d1")
    assert waiting["summary"] == "Reads <project>."
    assert ran["result"]["result"] == {
        "error": "<project>/.greenlight/config.json: denied",
        "text": '{"a": "x\\n<project>/a", "dir": "<project>"}', "moved": "<project>"}
    rows = get(member, f"/conversations/{ids['conversation']}").json()["transcript"]
    assert [r["text"] for r in rows] == [
        "See `<project>/plans/d1.json`", "the turn failed: [Errno 13] denied: '<project>'"]


def test_the_project_folder_is_hidden_when_no_code_is_on_record(monkeypatch):
    db = SessionLocal()
    try:
        path = binding.STATE_ROOT / "projects" / FOLDER
        assert history.for_viewer(db, "default", {"text": f"in {path}"}) == {
            "text": "in <project>"}
    finally:
        db.close()


def test_an_administrator_still_reads_the_real_folder(admin_session, monkeypatch):
    path = f"{binding.STATE_ROOT}/projects/{FOLDER}"
    ids = conversation()
    edit(ids, argv=["sh", "--project-dir", path])
    usable(monkeypatch)
    setting(monkeypatch, READS)
    assert path in get(admin_session, f"/changes/{ids['pending']}").json()["command"]


# ─── what a member cannot do ─────────────────────────────────────────────────


@pytest.fixture
def nothing_runs(monkeypatch):
    """Every write a route could reach, recorded."""
    done = []
    for module, name in ((service, "open_conversation"), (service, "run_turn"),
                         (changes, "confirm"), (changes, "reject"),
                         (history, "delete_conversation"), (binding, "resolve_gateway")):
        monkeypatch.setattr(module, name, lambda *a, _n=name, **k: done.append(_n))
    return done


@pytest.mark.parametrize("owns", [False, True])
def test_every_write_is_refused_for_a_member(member, monkeypatch, nothing_runs, owns):
    ids = conversation(owner=me(), name="qa-user") if owns else conversation()
    usable(monkeypatch)
    setting(monkeypatch, READS)
    assert set(codes(writes(member, ids)).values()) == {REFUSED}
    assert nothing_runs == []
    db = SessionLocal()
    with project_context(TEST_PROJECT):
        assert db.get(GreenlightChange, ids["pending"]).status == "pending"
        assert db.get(GreenlightConversation, ids["conversation"]) is not None
    db.close()


def test_every_route_is_a_read_or_refused(member, monkeypatch):
    """A route added later has to pick a side."""
    usable(monkeypatch)
    setting(monkeypatch, READS)
    open_ = set()
    for route in routers.router.routes:
        for method in route.methods:
            path = route.path.replace("{gateway_id}", GW).replace(
                "{conversation_id}", "c1").replace("{change_id}", "x1")
            body = {"message": "hi", "code": CODE}
            body = {k: v for k, v in body.items()
                    if path.endswith({"message": "turns", "code": "confirm"}[k])} or None
            r = member.request(method, path, json=body, headers=HEADERS, params=SCOPE)
            if (r.status_code, r.json().get("code") if isinstance(r.json(), dict) else None
                    ) != REFUSED:
                open_.add((method, route.path.removeprefix(BASE)))
    assert open_ == {("GET", ""), ("GET", "/conversations"), ("GET", "/changes"),
                     ("GET", "/conversations/{conversation_id}"), ("GET", "/changes/{change_id}")}


@pytest.mark.parametrize("reset", [False, True])
def test_a_member_only_views_the_conversation_they_started(member, monkeypatch, reset):
    ids = conversation(owner=me(), name="qa-user",
                       reset_at=datetime.now(UTC) if reset else None)
    setting(monkeypatch, READS)
    answers = reads(member, ids)
    assert all(CODE not in r.text for r in answers.values())
    listed, detail = answers["list"].json(), answers["detail"].json()
    assert listed["resume"] is None
    for row in (listed["items"][0], detail):
        assert row["owned"] and row["read_only"] and row["read_only_reason"] == "view_only"
        assert row["started_over"] is reset


def test_another_projects_conversations_are_not_readable(member, monkeypatch):
    _project("alpha")
    theirs = conversation(project="alpha")
    setting(monkeypatch, READS)
    answers = reads(member, theirs)
    assert answers["list"].json()["items"] == [] and answers["all changes"].json() == []
    assert answers["detail"].status_code == answers["change"].status_code == 404
    # the page tells a missing conversation by this code (useGreenlightSession)
    assert answers["detail"].json()["code"] == "greenlight conversation"
    for path in ("", "/conversations", "/changes", f"/conversations/{theirs['conversation']}",
                 f"/changes/{theirs['pending']}"):
        r = get(member, path, project="alpha", **SCOPE)
        assert r.status_code == 404 and CODE not in r.text  # not a member there
        assert r.json()["code"] == "project.not_found"
        # and with no project named, the member's own is the one that is read
        bare = member.get(f"{BASE}{path}", params=SCOPE)
        assert "Cap refunds" not in bare.text and "Enforce version 1" not in bare.text


# ─── an administrator, and one demoted while a turn runs ─────────────────────


def test_an_administrator_works_as_before(admin_session, monkeypatch):
    ids = conversation()
    usable(monkeypatch)
    monkeypatch.setattr(service, "memory_state", lambda db, ws: {
        "wanted": False, "configured": False, "ready": False})
    for value in (VALID, READS):
        setting(monkeypatch, value)
        status = get(admin_session, "").json()
        assert status["admin_only"] is True and "plugin" in status and "preview" in status
        assert status["members_read"] is value.get("members_read", False)
        answers = reads(admin_session, ids)
        listed, detail = answers["list"].json(), answers["detail"].json()
        assert listed["resume"] == ids["conversation"] and "memory" in listed
        assert detail["read_only"] is False and detail["pending_changes"][0]["code"] == CODE
        assert answers["change"].json()["code"] == CODE
        assert answers["all changes"].json()[0]["code"] == CODE
    assert admin_session.post(f"{BASE}/changes/{ids['pending']}/reject",
                              headers=HEADERS).status_code == 200


def set_role(role):
    db = SessionLocal()
    try:
        users_service.find_by_username(db, MEMBER_CREDS["username"]).role = role
        db.commit()
    finally:
        db.close()


@pytest.mark.parametrize("demoted", [False, True])
def test_the_live_stream_holds_no_code_once_the_caller_is_no_administrator(
        member, monkeypatch, demoted):
    ids = conversation(owner=me(), name="qa-user")
    usable(monkeypatch)
    setting(monkeypatch, READS)
    set_role("admin")
    monkeypatch.setattr(service, "conversation_steward",
                        lambda ws, project, row: SimpleNamespace(config=None, region="r"))
    monkeypatch.setattr(isolation, "require_ready", lambda cfg, region: None)
    monkeypatch.setattr(service, "installed_agent", lambda db, ws_id: None)

    def run_turn(db, ws, steward, row, text):
        yield {"event": "delta", "data": {"text": "Proposed."}}
        if demoted:
            set_role("member")
        change = db.get(GreenlightChange, ids["pending"])
        yield {"event": "change", "data": changes.projection(change, with_code=True)}
        yield {"event": "done", "data": {"conversation_id": row.id}}

    monkeypatch.setattr(service, "run_turn", run_turn)
    r = member.post(f"{BASE}/conversations/{ids['conversation']}/turns", headers=HEADERS,
                    json={"message": "go on"})
    assert r.status_code == 200 and "Enforce version 1" in r.text and "done" in r.text
    assert (CODE in r.text) is not demoted


# ─── everywhere else the preset stays hidden ─────────────────────────────────


def test_the_rest_of_the_console_hides_the_preset_exactly_as_before(
        member, preset, monkeypatch):
    _rows_of_the_steward(monkeypatch)
    setting(monkeypatch, READS)
    assert _listed(member) == ([], [], [])
    assert access.withheld_system_keys(is_admin=False) == {"greenlight-steward"}
    r = member.post(f"/api/chat/{preset}", headers=HEADERS,
                    json={"prompt": "what was asked?", "session_id": STEWARD_SESSION})
    assert (r.status_code, r.json()["code"]) == (404, "agent.not_found")
