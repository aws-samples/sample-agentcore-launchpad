"""Agents that can run commands do not answer outside callers until an administrator allows
it (`services/external_entry.py`): share links, IM channels, `/v1`, old links, old keys and
running conversations."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.routers.public_api as public_api
import app.routers.share as share_router
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.models.dlc import ReleaseRecord
from app.models.external_entry import ExternalEntryGrant
from app.models.ledger import (
    Agent,
    ApiKey,
    AuditEvent,
    ChatSession,
    Deployment,
    ShareLink,
    SpecSnapshot,
)
from app.services import api_keys as api_keys_service
from app.services import channels, external_entry, share_links
from app.templates.claude_sdk_agent import TOOL_CONTRACT
from tests.conftest import TEST_PROJECT
from tests.test_channels import slack_event, slack_link, slack_post, turns  # noqa: F401
from tests.test_project_scope import (  # noqa: F401
    ADMIN,
    PEER,
    _login,
    _member_of,
    _project,
    _user,
    app,
)
from tests.test_share_links import sse

WS = DEFAULT_WORKSPACE_ID
SHELL = {"native_tools": ["shell"]}
NONE: dict = {"native_tools": []}


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    share_links.limiter.reset()
    channels.reset_seen()
    api_keys_service.reset_rate_limits()
    calls: list[str] = []

    def invoke(agent, prompt, **_kw):
        calls.append(agent.name)
        return {"text": "answer", "session_id": "s" * 40}

    def stream(agent, prompt, session_id=None, **_kw):
        calls.append(agent.name)
        yield {"event": "meta", "data": {"session_id": session_id}}
        yield {"event": "delta", "data": {"text": "answer"}}
        yield {"event": "done", "data": {}}

    monkeypatch.setattr(public_api, "invoke_agent_text", invoke)
    monkeypatch.setattr(public_api, "chat_stream", stream)
    monkeypatch.setattr(share_router, "chat_stream", stream)
    yield calls
    share_links.limiter.reset()
    channels.reset_seen()
    api_keys_service.reset_rate_limits()


def make(name: str, spec: dict, *, method: str = "harness", pid: str = TEST_PROJECT,
         version: str = "1", published: bool = True, **fields) -> str:
    """An active agent; ``published``: with the snapshot of its served version."""
    db = SessionLocal()
    try:
        with project_context(pid):
            kind = "harness" if method == "harness" else "runtime"
            row = Agent(
                workspace_id=WS, name=name, method=method, status="active", version=version,
                arn=f"arn:aws:bedrock-agentcore:us-west-2:111122223333:{kind}/{name}",
                registry_record_id=f"rec-{name}", spec={"name": name, "method": method, **spec},
                **fields,
            )
            db.add(row)
            db.flush()
            if published:
                _publish(db, row, row.spec, version)
            db.commit()
            return row.id
    finally:
        db.close()


def _publish(db, row: Agent, spec: dict, version: str | None, *, deploy: str = "succeeded",
             digest: str | None = None) -> str:
    deployment = Deployment(workspace_id=WS, agent_id=row.id, project_id=row.project_id,
                            status=deploy, image_digest=digest,
                            stages=[{"name": "deploy", "status": deploy}])
    db.add(deployment)
    db.flush()
    seq = len(db.scalars(select(SpecSnapshot).where(SpecSnapshot.agent_id == row.id)).all()) + 1
    db.add(SpecSnapshot(workspace_id=WS, project_id=row.project_id, agent_id=row.id, seq=seq,
                        spec={"name": row.name, "method": row.method, **spec},
                        aws_version=version, deployment_id=deployment.id))
    db.flush()
    return deployment.id


def publish(agent_id: str, spec: dict, version: str, **kw) -> None:
    """A later version that was deployed and is served."""
    change(agent_id, lambda db, row: (
        setattr(row, "spec", {**row.spec, **spec}), setattr(row, "version", version),
        _publish(db, row, {**row.spec, **spec}, version, **kw)))


def change(agent_id: str, edit) -> None:
    db = SessionLocal()
    try:
        with project_context(None):
            edit(db, db.get(Agent, agent_id))
            db.commit()
    finally:
        db.close()


def state(client, agent_id: str, **kw) -> dict:
    res = client.get(f"/api/agents/{agent_id}/external-entry", **kw)
    assert res.status_code == 200, res.text
    return res.json()


def allow(client, agent_id: str) -> dict:
    res = client.post(f"/api/agents/{agent_id}/external-entry/allow",
                      json={"seen": state(client, agent_id)["seen"], "note": "demo"})
    assert res.status_code == 200, res.text
    return res.json()


def key(client, **body) -> dict:
    res = client.post("/api/apikeys", json={"name": "k", **body})
    assert res.status_code == 201, res.text
    return {"X-Api-Key": res.json()["key"]}


def link(client, agent_id: str) -> str:
    res = client.post(f"/api/agents/{agent_id}/share-links", json={})
    assert res.status_code == 201, res.text
    return res.json()["token"]


def audit(action: str) -> list[AuditEvent]:
    db = SessionLocal()
    try:
        with project_context(None):
            return list(db.scalars(select(AuditEvent).where(AuditEvent.action == action)))
    finally:
        db.close()


# ── every entry, every time ────────────────────────────────────────────────────


def test_an_agent_without_commands_answers_everywhere(client, fresh, turns):  # noqa: F811
    agent_id = make("safe", NONE)
    token, headers = link(client, agent_id), key(client)
    slack_link(client, agent_id)
    assert client.get(f"/share/{token}").status_code == 200
    assert "answer" in client.post(f"/share/{token}/chat", json={"prompt": "hi"}).text
    assert client.post(f"/v1/agents/{agent_id}/invoke", json={"prompt": "hi"},
                       headers=headers).json()["text"] == "answer"
    assert [a["id"] for a in client.get("/v1/agents", headers=headers).json()["agents"]] == [
        agent_id]
    assert state(client, agent_id)["state"] == "open"


def test_old_links_keys_and_conversations_stop_when_the_agent_gets_commands(
    client, fresh, turns,  # noqa: F811
):
    agent_id = make("grew", NONE)
    token, headers = link(client, agent_id), key(client, agent_ids=[agent_id])
    hook = slack_link(client, agent_id)
    first = sse(client.post(f"/share/{token}/chat", json={"prompt": "hi"}))
    session = first[0][1]["session_id"]
    assert client.post(f"/v1/agents/{agent_id}/invoke", headers=headers,
                       json={"prompt": "hi", "session_id": "k" * 40}).status_code == 200
    fresh.clear()

    publish(agent_id, SHELL, "2")

    for res in (
        client.get(f"/share/{token}"),
        client.post(f"/share/{token}/chat", json={"prompt": "hi"}),
        client.post(f"/share/{token}/chat", json={"prompt": "hi", "session_id": session}),
    ):
        assert res.status_code == 403 and res.json()["code"] == "share.paused"
    for path, body in (
        ("invoke", {"prompt": "hi"}), ("invoke-stream", {"prompt": "hi"}),
        ("invoke", {"prompt": "hi", "session_id": "k" * 40}),
        ("invoke-stream", {"prompt": "hi", "session_id": "k" * 40}),
    ):
        res = client.post(f"/v1/agents/{agent_id}/{path}", json=body, headers=headers)
        assert res.status_code == 403
        assert res.json()["code"] == "agent.external_entry_paused"
    assert client.get("/v1/agents", headers=headers).json()["agents"] == []
    _say(client, hook, "hello", "E1")
    assert fresh == [] and turns.invoked == []


def _say(client, hook: dict, text: str, event_id: str, channel: str = "C1") -> None:
    res = slack_post(client, hook, slack_event(
        text=f"<@U0BOT> {text}", event_id=event_id, channel=channel, thread_ts="1700000000.0001"))
    assert res.status_code == 200, res.text


def test_an_outside_answer_says_nothing_about_the_agent(client):
    agent_id = make("quiet-agent", NONE)
    token, headers = link(client, agent_id), key(client)
    publish(agent_id, {**SHELL, "display_name": "Hidden Desk"}, "2")
    for res in (client.post(f"/share/{token}/chat", json={"prompt": "hi"}),
                client.post(f"/v1/agents/{agent_id}/invoke", json={"prompt": "hi"},
                            headers=headers)):
        body = res.json()
        assert body["message"] == external_entry.OUTSIDE_MESSAGE and not body.get("detail")
        for word in ("shell", "command", "quiet-agent", "Hidden Desk", "administrator"):
            assert word not in json.dumps(body).lower().replace("hidden desk", "Hidden Desk")


def test_a_channel_gets_one_fixed_answer_per_conversation(client, turns, monkeypatch):  # noqa: F811
    agent_id = make("im-agent", NONE)
    hook = slack_link(client, agent_id)
    publish(agent_id, SHELL, "2")
    for n in range(3):
        _say(client, hook, f"hello {n}", f"E{n}")
    assert [p["payload"]["text"] for p in turns.posted] == [channels.PAUSED_TEXT]
    _say(client, hook, "hello", "E9", channel="C2")  # another conversation
    assert len(turns.posted) == 2
    now = channels.time.monotonic()
    monkeypatch.setattr(channels.time, "monotonic",
                        lambda: now + channels.PAUSED_REPLY_EVERY_S + 1)
    _say(client, hook, "hello again", "E10")
    assert len(turns.posted) == 3 and turns.invoked == []


def test_a_new_link_or_channel_is_refused_and_says_why(client):
    agent_id = make("no-new-links", SHELL)
    for path, body in (("share-links", {}), ("channel-links", {
            "platform": "slack", "credentials": {"signing_secret": "x" * 20,
                                                 "bot_token": "-".join(("xoxb", "a", "b"))}})):
        res = client.post(f"/api/agents/{agent_id}/{path}", json=body)
        assert res.status_code == 409 and res.json()["code"] == "external_entry.paused"
        assert res.json()["detail"] == {"agent_id": agent_id, "reasons": ["shell"]}


def test_the_console_still_uses_a_paused_agent(client, monkeypatch):
    import app.routers.agents as agents_router

    agent_id = make("inside", SHELL)
    monkeypatch.setattr(agents_router, "invoke_agent_text",
                        lambda *a, **k: {"text": "console answer", "session_id": "s" * 40})
    res = client.post(f"/api/agents/{agent_id}/invoke", json={"prompt": "hi"})
    assert res.status_code == 200 and res.json()["text"] == "console answer"


def test_every_caller_of_the_invoke_chain_without_an_account_asks_first():
    """A new public route that runs an agent has to ask as well: this names the ones there are."""
    from app.core.route_policy import PUBLIC, ROUTE_POLICY

    runs_an_agent = {
        ("POST", "/share/{token}/chat"), ("POST", "/share/channels/{platform}/{token}")}
    no_agent = {
        ("GET", "/share/{token}"), ("POST", "/share/{token}/feedback"),
        ("GET", "/share/review/{token}"), ("POST", "/share/review/{token}/rate"),
        ("GET", "/share/annotate/{token}"), ("POST", "/share/annotate/{token}/label")}
    public = {k for k, v in ROUTE_POLICY.items() if v == PUBLIC and k[1].startswith("/share")}
    assert public == runs_an_agent | no_agent
    from app.routers.public_api import router

    assert {r.path for r in router.routes} == {
        "/v1/agents", "/v1/agents/{agent_id}/invoke", "/v1/agents/{agent_id}/invoke-stream"}


# ── the version that is served, not the one on the page ────────────────────────


def test_an_edit_that_was_not_published_changes_nothing(client):
    agent_id = make("edited", NONE)
    change(agent_id, lambda db, row: setattr(row, "spec", {**row.spec, **SHELL}))
    assert state(client, agent_id)["state"] == "open"
    other = make("edited-safe", SHELL)
    change(other, lambda db, row: setattr(row, "spec", {**row.spec, **NONE}))
    assert state(client, other)["state"] == "paused"


def test_an_agent_from_before_specs_were_kept_is_judged_by_its_row(client):
    assert state(client, make("old-safe", NONE, published=False))["state"] == "open"
    old = state(client, make("old-harness", {}, published=False))
    assert old["state"] == "paused" and old["reasons"] == ["harness_tools_unknown"]


def test_behind_a_release_gate_the_live_version_counts(client):
    agent_id = make("gated", NONE, endpoint_mode="live", live_confirmed="1")

    def candidate(db, row):
        row.version, row.spec = "2", {**row.spec, **SHELL}
        _publish(db, row, row.spec, "2")
        db.add(ReleaseRecord(
            workspace_id=WS, project_id=row.project_id, agent_id=row.id, candidate_version="2",
            candidate_endpoint="candidate", previous_live_version="1", decision="pending",
            created_at=datetime.now(UTC) + timedelta(seconds=1)))

    change(agent_id, candidate)
    assert state(client, agent_id)["state"] == "open"  # the candidate serves nobody outside

    def signed(db, row):
        record = db.scalars(select(ReleaseRecord).where(ReleaseRecord.agent_id == row.id)).one()
        record.decision, record.decided_at = "released", datetime.now(UTC) + timedelta(seconds=2)
        row.live_confirmed = "2"

    change(agent_id, signed)
    assert state(client, agent_id)["state"] == "paused"


def test_a_canary_counts_with_both_versions(client):
    from app.optimization.models import RuntimeCanary

    agent_id = make("canary", NONE, method="zip_runtime")
    edited = {"custom_tools": [{"name": "t", "code": "1", "execution": "runtime"}]}
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            db.add(RuntimeCanary(
                workspace_id=WS, name="canary", champion_agent_id=agent_id,
                champion_agent_name="canary", challenger_agent_id="", challenger_agent_name="",
                status="running",
                artifacts={"setup": {"v_current": "1", "v_candidate": "2"},
                           "edited_spec": edited}))
            db.commit()
    finally:
        db.close()
    assert state(client, agent_id)["reasons"] == ["custom_tool"]


def test_a_claude_agent_sdk_agent_answers_after_it_was_published_again(client):
    agent_id = make("sdk", {}, method="container")
    found = state(client, agent_id)
    assert (found["state"], found["reasons"]) == ("paused", ["old_template"])
    assert client.get(f"/api/agents/{agent_id}").json()["old_template"] is True
    publish(agent_id, {}, "2")  # the version alone proves nothing
    assert state(client, agent_id)["state"] == "paused"
    change(agent_id, lambda db, row: setattr(row, "tool_contracts", {"2": TOOL_CONTRACT}))
    assert state(client, agent_id)["state"] == "open"
    assert client.get(f"/api/agents/{agent_id}").json()["old_template"] is False


# ── who a question can be handed to ────────────────────────────────────────────


def _delegate(*allow: str) -> dict:
    return {"delegation": {"allow": [{"agent_id": a} for a in allow]}}


def test_an_agent_that_hands_on_to_one_with_commands_is_paused(client):
    target = make("worker", SHELL)
    for name, spec in (("by-list", _delegate(target)), ("by-search", _delegate()),
                       ("by-tool", {"agent_tools": [{"agent_id": target, "tool_name": "t"}]})):
        found = state(client, make(name, spec, method="zip_runtime"))
        assert (found["state"], found["reasons"]) == ("paused", ["specialist"]), name
        assert [s["name"] for s in found["specialists"]] == ["worker"]


def test_a_list_without_commands_stays_open(client):
    make("worker", SHELL)
    safe = make("helper", NONE)
    assert state(client, make("router", _delegate(safe), method="zip_runtime"))["state"] == "open"


def test_over_more_than_one_hop_and_in_a_circle(client):
    worker = make("worker", SHELL)
    middle = make("middle", _delegate(worker), method="zip_runtime")
    front = make("front", _delegate(middle), method="zip_runtime")
    change(middle, lambda db, row: db.scalars(select(SpecSnapshot).where(
        SpecSnapshot.agent_id == middle)).one().__setattr__(
            "spec", {**row.spec, **_delegate(worker, front)}))
    assert [s["name"] for s in state(client, front)["specialists"]] == ["worker"]


def test_search_stays_inside_the_project_boundary(client):
    _project("alpha")
    db = SessionLocal()
    try:
        from app.models.projects import Project

        db.get(Project, "alpha").settings = {"isolation": {"mode": "isolated"}}
        db.commit()
    finally:
        db.close()
    make("worker", SHELL, pid="alpha")
    assert state(client, make("router", _delegate(), method="zip_runtime"))["state"] == "open"


def test_allowing_the_agent_it_hands_on_to_opens_both(client):
    target = make("worker", SHELL)
    front = make("front", _delegate(target), method="zip_runtime")
    assert state(client, front)["specialists_allowed"] == 0
    allow(client, target)
    found = state(client, front)
    assert (found["state"], found["specialists_allowed"]) == ("open", 1)
    client.post(f"/api/agents/{target}/external-entry/revoke")
    assert state(client, front)["state"] == "paused"


def test_a_name_the_reader_may_not_see_is_only_counted(app):  # noqa: F811
    _project("alpha")
    joan = _user("joan", grant=False)
    _member_of("alpha", joan)
    target = make("secret-worker", SHELL)  # of the other project
    front = make("front", _delegate(target), method="zip_runtime", pid="alpha")
    member = _login(app, "joan")
    found = state(member, front, headers={"X-Project": "alpha"})
    assert found["specialists"] == [] and found["specialists_hidden"] == 1
    assert "secret-worker" not in json.dumps(found) and target not in json.dumps(found)
    assert found["can_allow"] is False
    admin = TestClient(app, client=PEER)
    admin.post("/api/auth/login", json=ADMIN)
    assert [s["name"] for s in state(admin, front, headers={"X-Project": "alpha"})[
        "specialists"]] == ["secret-worker"]


# ── an administrator's decision ────────────────────────────────────────────────


def test_allow_opens_the_same_links_and_revoke_closes_them(client, fresh):
    agent_id = make("decided", NONE)
    token = link(client, agent_id)
    publish(agent_id, SHELL, "2")
    found = allow(client, agent_id)
    assert found["state"] == "allowed" and found["allowed"]["note"] == "demo"
    assert client.post(f"/share/{token}/chat", json={"prompt": "hi"}).status_code == 200
    assert client.post(f"/api/agents/{agent_id}/share-links", json={}).status_code == 201
    res = client.post(f"/api/agents/{agent_id}/external-entry/revoke")
    assert res.json()["state"] == "paused" and res.json()["ended"]["reason"] == "revoked"
    assert client.post(f"/share/{token}/chat", json={"prompt": "hi"}).status_code == 403
    assert [e.target for e in audit("external_entry.allow")] == [agent_id]
    assert [e.target for e in audit("external_entry.revoke")] == [agent_id]
    again = client.post(f"/api/agents/{agent_id}/external-entry/revoke")
    assert again.status_code == 409 and again.json()["code"] == "external_entry.not_allowed"


def test_only_what_was_looked_at_is_allowed(client):
    agent_id = make("moved-on", SHELL)
    seen = state(client, agent_id)["seen"]
    publish(agent_id, {"native_tools": ["shell", "file_operations"]}, "2")
    res = client.post(f"/api/agents/{agent_id}/external-entry/allow", json={"seen": seen})
    assert res.status_code == 409 and res.json()["code"] == "external_entry.changed"
    safe = make("not-needed", NONE)
    res = client.post(f"/api/agents/{safe}/external-entry/allow",
                      json={"seen": state(client, safe)["seen"]})
    assert res.json()["code"] == "external_entry.not_needed"


def test_members_read_the_state_and_decide_nothing(app):  # noqa: F811
    _user("mei")
    agent_id = make("members", SHELL)
    member = _login(app, "mei")
    found = state(member, agent_id)
    assert found["state"] == "paused" and found["can_allow"] is False
    for path in ("allow", "revoke"):
        res = member.post(f"/api/agents/{agent_id}/external-entry/{path}",
                          json={"seen": found["seen"]})
        assert res.status_code == 403
    assert state(member, agent_id)["state"] == "paused"


@pytest.mark.parametrize(("before", "after", "stays"), [
    (SHELL, {**SHELL, "system_prompt": "new", "model_id": "other"}, True),
    (SHELL, {**SHELL, "knowledge_bases": [{"kb_id": "KB1"}]}, True),
    ({"native_tools": ["shell", "file_operations"]}, SHELL, True),
    (SHELL, {"native_tools": ["shell", "file_operations"]}, False),
    (SHELL, {"native_tools": ["shell"], "allowed_tools": ["*"]}, False),
])
def test_a_harness_that_can_do_more_is_paused_again(client, before, after, stays):
    agent_id = make("changes", before)
    allow(client, agent_id)
    publish(agent_id, after, "2")
    found = state(client, agent_id)
    assert found["state"] == ("allowed" if stays else "paused")
    if stays:
        return
    assert found["ended"]["reason"] == "changed"
    assert [e.actor for e in audit("external_entry.end")] == ["system"]
    publish(agent_id, before, "3")  # going back does not bring the decision back
    assert state(client, agent_id)["state"] == "paused"


def test_other_code_needs_another_decision(client):
    def byoc(upload):
        return {"byoc": {"artifact_kind": "code_zip", "upload_id": upload}}

    agent_id = make("own-code", byoc("u1"), method="byoc")
    allow(client, agent_id)
    publish(agent_id, {**byoc("u1"), "system_prompt": "other"}, "2")
    assert state(client, agent_id)["state"] == "allowed"
    publish(agent_id, byoc("u2"), "3")
    assert state(client, agent_id)["state"] == "paused"


def test_a_specialist_that_can_do_more_ends_the_decision_about_who_calls_it(client):
    target = make("worker", SHELL)
    front = make("front", _delegate(target), method="zip_runtime")
    allow(client, front)
    assert state(client, front)["state"] == "allowed"
    publish(target, {"native_tools": ["shell", "file_operations"]}, "2")
    assert state(client, front)["state"] == "paused"


def test_a_new_specialist_with_commands_ends_it_too(client):
    make("worker", SHELL)
    front = make("front", _delegate(), method="zip_runtime")
    allow(client, front)
    make("worker-two", SHELL)
    assert state(client, front)["state"] == "paused"


def test_an_agent_that_moved_to_another_project_needs_a_new_decision(client):
    _project("alpha")
    agent_id = make("moves", SHELL)
    allow(client, agent_id)
    change(agent_id, lambda db, row: setattr(row, "project_id", "alpha"))
    db = SessionLocal()
    try:
        with project_context(None):
            assert external_entry.paused(db, db.get(Agent, agent_id))
    finally:
        db.close()


def test_a_platform_preset_is_allowed_too(client):
    """It belongs to no project, also where the workspace has several."""
    _project("alpha")
    agent_id = make("preset", SHELL)
    change(agent_id, lambda db, row: setattr(row, "project_id", None))
    assert state(client, agent_id)["state"] == "paused"
    assert allow(client, agent_id)["state"] == "allowed"
    assert client.post(f"/api/agents/{agent_id}/external-entry/revoke").json()["state"] == "paused"


# ── kept while publishing ──────────────────────────────────────────────────────


@pytest.fixture
def no_deploy(monkeypatch):
    import app.routers.agents as agents_router

    started: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", started.append)
    return started


def _deployed(agent_id: str, version: str) -> None:
    """What the deploy job writes when the version is up."""
    def finish(db, row):
        snap = db.scalars(select(SpecSnapshot).where(SpecSnapshot.agent_id == row.id).order_by(
            SpecSnapshot.seq.desc())).first()
        snap.aws_version, row.version, row.status = version, version, "active"
        db.get(Deployment, snap.deployment_id).stages = [{"name": "deploy", "status": "succeeded"}]

    change(agent_id, finish)


BODY = {"name": "kept", "method": "harness", "system_prompt": "x",
        "memory": {"short_term": False, "long_term": False}}


def test_an_administrator_keeps_it_allowed_while_publishing(client, no_deploy):
    agent_id = make("kept", {**BODY, **SHELL})
    allow(client, agent_id)
    more = {**BODY, "native_tools": ["shell", "file_operations"]}
    res = client.post(f"/api/agents/{agent_id}/redeploy?keep_external_entry=true", json=more)
    assert res.status_code == 202, res.text
    _deployed(agent_id, "2")
    found = state(client, agent_id)
    assert found["state"] == "allowed" and found["reasons"] == ["shell", "files"]
    assert [e.target for e in audit("external_entry.keep")] == [agent_id]
    publish(agent_id, {"system_prompt": "later"}, "3")  # by somebody else, nothing more
    assert state(client, agent_id)["state"] == "allowed"


def test_without_the_confirmation_the_publish_pauses_it(client, no_deploy):
    agent_id = make("kept", {**BODY, **SHELL})
    allow(client, agent_id)
    more = {**BODY, "native_tools": ["shell", "file_operations"]}
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=more).status_code == 202
    _deployed(agent_id, "2")
    assert state(client, agent_id)["state"] == "paused"


def test_a_publish_opens_no_agent_that_was_paused(client, no_deploy):
    agent_id = make("kept", {**BODY, **SHELL})
    res = client.post(f"/api/agents/{agent_id}/redeploy?keep_external_entry=true",
                      json={**BODY, **SHELL})
    assert res.status_code == 409 and res.json()["code"] == "external_entry.not_allowed"
    assert no_deploy == []


def test_nobody_else_keeps_it_allowed(app, no_deploy):  # noqa: F811
    _user("mei")
    agent_id = make("kept", {**BODY, **SHELL})
    admin = TestClient(app, client=PEER)
    admin.post("/api/auth/login", json=ADMIN)
    allow(admin, agent_id)
    res = _login(app, "mei").post(
        f"/api/agents/{agent_id}/redeploy?keep_external_entry=true", json={**BODY, **SHELL})
    assert res.status_code == 403 and res.json()["code"] == "external_entry.admin_required"
    assert no_deploy == []


# ── what the console lists ─────────────────────────────────────────────────────


def test_the_inbox_names_the_agents_whose_entries_are_paused(client):
    shared = make("shared", NONE)
    link(client, shared)
    publish(shared, SHELL, "2")
    make("nobody-asked", SHELL)  # no link, no channel, no key
    items = {i["key"]: i for i in client.get("/api/inbox").json()["items"]}
    entries = items["external_entry_paused"]["entries"]
    assert [(e["name"], e["reasons"]) for e in entries] == [("shared", ["shell"])]
    assert entries[0]["entries"] == {"share_links": 1, "channels": 0, "api_keys": 0}
    assert client.get("/api/external-entries").json() == {"paused": [shared]}
    allow(client, shared)
    assert "external_entry_paused" not in {i["key"] for i in client.get("/api/inbox").json()[
        "items"]}


def test_the_state_names_secrets_and_never_shows_them(client):
    agent_id = make("with-secret", {**SHELL, "env": {"CRM_API_KEY": "value-4711"}})
    found = state(client, agent_id)
    assert found["secrets"] == ["CRM_API_KEY"] and "value-4711" not in json.dumps(found)
    safe = make("without-commands", {**NONE, "env": {"CRM_API_KEY": "value-4711"}})
    assert state(client, safe)["secrets"] == []


def test_ended_links_and_keys_are_not_counted(client):
    agent_id = make("counted", NONE)
    link(client, agent_id)
    key(client)
    key(client, agent_ids=[agent_id])
    assert state(client, agent_id)["entries"] == {
        "share_links": 1, "channels": 0, "api_keys": 2}

    def end(db, _row):
        db.scalars(select(ShareLink)).one().revoked_at = datetime.now(UTC)
        for row in db.scalars(select(ApiKey)):
            row.enabled = False

    change(agent_id, end)
    assert not any(state(client, agent_id)["entries"].values())


def test_one_open_decision_per_agent(client):
    agent_id = make("history", SHELL)
    allow(client, agent_id)
    allow(client, agent_id)
    db = SessionLocal()
    try:
        with project_context(None):
            rows = db.scalars(select(ExternalEntryGrant).where(
                ExternalEntryGrant.agent_id == agent_id)).all()
            assert sorted(r.end_reason or "" for r in rows) == ["", "replaced"]
            assert db.scalars(select(ChatSession)).all() == []
    finally:
        db.close()
