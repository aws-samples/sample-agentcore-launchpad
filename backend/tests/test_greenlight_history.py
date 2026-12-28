# ruff: noqa: F811  (the imported `steward` fixture is requested by name)
"""The Greenlight steward's conversation history: the list on one gateway, the status
derived from its changes, what is read-only, the page's reopen rule, the "all changes"
list, tool rows in the transcript, the dedicated Memory (wiring and its fallbacks),
retention, deleting with the Memory events, and a gateway that started over (the project
folders archived after a full Remove, its earlier conversations read-only).

Hermetic: the plugin is a stand-in, the Harness and Memory are doubles, no AWS.
"""

import dataclasses
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.greenlight_steward import (
    binding,
    changes,
    commands,
    history,
    reset,
    retention,
    runner,
    service,
    state,
)
from app.greenlight_steward import memory as steward_memory
from app.models.greenlight import GreenlightChange, GreenlightConversation
from tests.test_greenlight_runner import (  # noqa: F401
    GW,
    PROJECT,
    SCOPE,
    _apply,
    steward,
    write_plan,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
ME = "user:1"
OTHER = "user:2"


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


def conversation(db, steward, *, owner=ME, name="u1", at=NOW, scope=None, title=None,
                 transcript=None, **over):
    scope = scope or SCOPE
    over.setdefault("last_activity_at", at)
    with project_context(PROJECT):
        row = GreenlightConversation(
            workspace_id="default", owner=name, owner_principal=owner,
            harness_session_id="s" * 40, transcript=transcript if transcript is not None else [],
            scope_kind=scope.kind, scope_ref=scope.gateway_id if scope.kind == "gateway" else "",
            scope_engine=scope.engine_id, title=title, created_at=at, updated_at=at, **over,
        )
        db.add(row)
        db.commit()
        return row


def change(db, conv, status="executed", *, at=NOW, closed=None, owner=None, kind="enforce",
           result=None, **over):
    body = result
    if body is None and closed is not None:
        body = {"exitCode": 0, "result": {}, "run": {"closed": closed}}
    with project_context(PROJECT):
        row = GreenlightChange(
            workspace_id="default", conversation_id=conv.id,
            owner_principal=owner or conv.owner_principal, kind=kind,
            argv=["sh", "scripts/run", "agentcore.deploy", "apply"], code="ABCDEF",
            status=status, created_at=at, decided_at=at, result=body,
            scope_kind=conv.scope_kind, scope_ref=conv.scope_ref, **over,
        )
        db.add(row)
        db.commit()
        return row


# ---------------------------------------------------------------------------
# the list on one gateway, and who sees what
# ---------------------------------------------------------------------------


def test_the_list_holds_only_this_gateways_conversations_each_with_who_started_it(db, steward):
    mine = conversation(db, steward, title="my rule", at=NOW - timedelta(hours=2))
    theirs = conversation(db, steward, owner=OTHER, name="u2", title="their rule",
                          at=NOW - timedelta(hours=1))
    other_scope = dataclasses.replace(SCOPE, gateway_id="other-gw-abcdefghij",
                                      key="other-gw-abcdefghij")
    conversation(db, steward, scope=other_scope, title="another gateway")
    refund = dataclasses.replace(SCOPE, kind="refund_lab")
    conversation(db, steward, scope=refund, title="the lab")
    with project_context(PROJECT):
        listed = history.list_conversations(db, "default", "gateway", GW, ME, moment=NOW)
    assert [i["id"] for i in listed["items"]] == [theirs.id, mine.id]  # newest activity first
    by_id = {i["id"]: i for i in listed["items"]}
    assert (by_id[mine.id]["owned"], by_id[mine.id]["owner"]) == (True, "u1")
    assert (by_id[theirs.id]["owned"], by_id[theirs.id]["owner"]) == (False, "u2")
    assert by_id[theirs.id]["title"] == "their rule"
    assert by_id[mine.id]["scope"] == {"kind": "gateway", "gateway_id": GW}
    with project_context(PROJECT):
        lab = history.list_conversations(db, "default", "refund_lab", "", ME, moment=NOW)
    assert [i["title"] for i in lab["items"]] == ["the lab"]


def test_a_conversation_from_before_the_list_takes_its_title_from_the_transcript(db, steward):
    old = conversation(db, steward, title=None, transcript=[
        {"role": "user", "text": "  a refund never\nexceeds the order  ", "at": ""}])
    assert history.title_of(old) == "a refund never exceeds the order"
    long = history.make_title("x" * 500)
    assert len(long) == history.TITLE_MAX and long.endswith("…")


def test_the_list_is_the_current_projects(db, steward):
    conversation(db, steward, title="here")
    with project_context("another-project"):
        listed = history.list_conversations(db, "default", "gateway", GW, ME, moment=NOW)
    assert listed["items"] == []


# ---------------------------------------------------------------------------
# the derived status
# ---------------------------------------------------------------------------


def rows_of(*statuses_closed):
    out = []
    for i, (status, closed) in enumerate(statuses_closed):
        result = None if closed is None else {"run": {"closed": closed}}
        out.append(GreenlightChange(
            id=f"c{i}", conversation_id="x", owner_principal=ME, kind="enforce", argv=[],
            code="ABCDEF", status=status, result=result,
            created_at=NOW - timedelta(minutes=10 - i), decided_at=NOW - timedelta(minutes=10 - i)))
    return out


def test_a_live_pending_change_means_awaiting_confirmation():
    waiting = rows_of(("pending", None))
    assert history.derive_status(waiting, NOW - timedelta(minutes=9)) == "awaiting"
    # an old pending change is expired, not awaiting
    assert history.derive_status(waiting, NOW + timedelta(hours=1)) == "in_progress"


def test_the_last_change_that_ran_decides_completed():
    closed = ("executed", True)
    open_ = ("executed", False)
    assert history.derive_status(rows_of(open_, closed)) == "completed"
    # a later run that did not close the plugin's run reopens the conversation
    assert history.derive_status(rows_of(closed, open_)) == "in_progress"
    assert history.derive_status(rows_of(("failed", True))) == "in_progress"
    assert history.derive_status(rows_of(("executed", None))) == "in_progress"
    assert history.derive_status([]) == "in_progress"
    assert history.derive_status(rows_of(("running", None))) == "in_progress"


def test_a_pending_change_beats_an_earlier_completed_run():
    assert history.derive_status(rows_of(("executed", True), ("pending", None)),
                                 NOW - timedelta(minutes=9)) == "awaiting"


# ---------------------------------------------------------------------------
# read-only
# ---------------------------------------------------------------------------


def test_read_only_reasons_and_their_order(db, steward):
    mine = conversation(db, steward)
    assert history.read_only_reason(mine, ME) is None
    assert history.read_only_reason(mine, OTHER) == "not_owner"
    mine.reset_at = NOW
    assert history.read_only_reason(mine, ME) == "reset"
    assert history.read_only_reason(mine, OTHER) == "reset"


def test_a_conversation_the_gateway_started_over_or_someone_elses_takes_no_turn(
        db, steward, monkeypatch):
    started_over = conversation(db, steward, title="old", reset_at=NOW)
    agent = SimpleNamespace(id="a1", arn="arn:x", status="active")
    monkeypatch.setattr(service, "installed_agent", lambda db, ws: agent)
    with pytest.raises(AppError) as err:
        list(service.run_turn(db, None, steward, started_over, "hi", client_factory=object))
    assert err.value.code == "greenlight_steward.read_only_reset"
    assert err.value.status_code == 409
    db.refresh(started_over)
    assert not started_over.busy and not started_over.transcript
    with pytest.raises(AppError) as err:
        history.require_writable(conversation(db, steward, owner=OTHER, name="u2"), ME)
    assert err.value.code == "greenlight_steward.read_only_not_owner"


def test_the_lab_sequence_goes_on_in_one_chat_after_an_apply_closes_the_run(
        db, steward, monkeypatch):
    """Lab 5: Approve, a policy-level Enforce and Switch to enforce in ONE conversation. The
    apply closes the plugin's run, so the status reads Completed, but the owner can still
    send turns (and the next change is asked for and confirmed in the same chat)."""
    from tests.test_greenlight_runner import _plan_files, _request_apply

    def fake_run(st, cmd, **kw):
        if cmd.action == "complete":
            return runner.Outcome(0, json.dumps({"run": "r1", "status": "complete"}), "")
        return runner.Outcome(0, "{}", "")

    monkeypatch.setattr(runner, "run", fake_run)
    conv = service.open_conversation(db, "default", steward, "u1", ME)

    def confirm(row):
        done = changes.confirm(db, steward, row.id, ME, "u1", row.code, background=None)
        db.refresh(done)
        assert done.status == "executed", done.result
        return done

    def talk(text):
        events, _ = _turn(db, steward, conv, lambda n: iter([
            {"event": "delta", "data": {"text": "好。"}}]), monkeypatch)
        assert events[-1]["event"] == "done", text
        db.refresh(conv)

    def state():
        with project_context(PROJECT):
            rows = service.change_rows(db, conv.id)
            return (history.derive_status(rows), history.read_only_reason(conv, ME),
                    service.projection(db, conv, ME)["read_only"])

    talk("规则")
    approve = changes.request(
        db, steward, workspace_id="default", conversation_id=conv.id, owner_principal=ME,
        kind="approve", summary="v1", command=commands.parse(
            "sh scripts/run project.approval approve --project-dir <project> --answer a1", None,
            scope=commands.Scope.of(steward), project_dir=str(steward.project_dir),
            profile=binding.PROFILE))[0]
    confirm(approve)
    assert state() == ("in_progress", None, False)  # an approve closes no run

    _plan_files(steward, {"0001-per-policy": {
        "kind": "deploy", "mode": "per-policy", "changes": [{"op": "create", "name": "p1"}]}})
    with project_context(PROJECT):
        policy_level = _request_apply(db, steward, conv, "0001-per-policy",
                                      "deploy_per_policy")[0]
    done = confirm(policy_level)
    assert done.result["run"]["closed"] is True
    assert state() == ("completed", None, False)  # Completed, and still the owner's to continue
    talk("还没结束，继续")  # the owner sends a turn after the run closed

    _plan_files(steward, {"0002-switch": {
        "kind": "engine", "mode": "enforce", "engineAfter": "ENFORCE",
        "changes": [{"op": "engineMode", "from": "LOG_ONLY", "to": "ENFORCE"}]}})
    with project_context(PROJECT):
        switch = _request_apply(db, steward, conv, "0002-switch", "switch_to_enforce")[0]
    assert switch.kind == "switch_to_enforce"
    assert confirm(switch).result["run"]["closed"] is True
    assert state() == ("completed", None, False)
    talk("切换完成了吗")
    assert [r["role"] for r in conv.transcript].count("user") == 3
    # a Completed conversation is not the one the page reopens by itself
    with project_context(PROJECT):
        entry = history.summary(conv, service.change_rows(db, conv.id), ME)
    assert entry["status"] == "completed" and history.resumable([entry]) is None


def test_the_projection_says_whether_the_caller_may_continue_and_hides_others_codes(db, steward):
    theirs = conversation(db, steward, owner=OTHER, name="u2")
    change(db, theirs, "pending", at=datetime.now(UTC))
    with project_context(PROJECT):
        seen = service.projection(db, theirs, ME)
        own = service.projection(db, theirs, OTHER)
    assert seen["read_only"] and seen["read_only_reason"] == "not_owner"
    assert seen["status"] == "awaiting" and "code" not in seen["pending_changes"][0]
    assert not own["read_only"] and own["pending_changes"][0]["code"] == "ABCDEF"


# ---------------------------------------------------------------------------
# the reopen rule
# ---------------------------------------------------------------------------


def item(id, *, owned=True, status="in_progress", read_only=False, hours=1.0):
    return {"id": id, "owned": owned, "status": status, "read_only": read_only,
            "last_activity_at": (NOW - timedelta(hours=hours)).isoformat()}


def test_the_page_reopens_my_most_recent_unfinished_conversation_of_the_last_24_hours():
    items = [
        item("theirs", owned=False, hours=0.1),
        item("done", status="completed", hours=0.2),
        item("started-over", read_only=True, hours=0.3),
        item("awaiting", status="awaiting", hours=2),
        item("older", hours=3),
    ]
    assert history.resumable(items, NOW) == "awaiting"


def test_nothing_reopens_after_24_hours_or_when_nothing_is_unfinished():
    assert history.resumable([item("stale", hours=25)], NOW) is None
    assert history.resumable([item("done", status="completed")], NOW) is None
    assert history.resumable([], NOW) is None


def test_the_list_names_the_conversation_to_reopen(db, steward):
    mine = conversation(db, steward, title="mine", at=NOW - timedelta(minutes=5))
    with project_context(PROJECT):
        for principal, expected in ((ME, mine.id), (OTHER, None)):
            listed = history.list_conversations(db, "default", "gateway", GW, principal, moment=NOW)
            assert listed["resume"] == expected


# ---------------------------------------------------------------------------
# every change on the gateway
# ---------------------------------------------------------------------------


def test_all_changes_lists_every_conversations_changes_newest_first_with_their_conversation(
        db, steward):
    a = conversation(db, steward, title="first chat")
    b = conversation(db, steward, owner=OTHER, name="u2", title="second chat")
    c1 = change(db, a, at=NOW - timedelta(minutes=30), summary="old")
    c2 = change(db, b, at=NOW - timedelta(minutes=10), summary="newer")
    other_scope = dataclasses.replace(SCOPE, gateway_id="other-gw-abcdefghij",
                                      key="other-gw-abcdefghij")
    elsewhere = conversation(db, steward, scope=other_scope)
    change(db, elsewhere, at=NOW)
    with project_context(PROJECT):
        listed = history.scope_changes(db, "default", "gateway", GW, ME)
    assert [c["id"] for c in listed] == [c2.id, c1.id]
    assert listed[0]["conversation"] == {"id": b.id, "exists": True, "title": "second chat",
                                         "owner": "u2"}
    assert listed[1]["conversation"]["id"] == a.id


def test_a_deleted_conversation_leaves_its_cards_in_the_gateway_list(db, steward):
    conv = conversation(db, steward, title="to delete")
    # stamped as an older row would be after the backfill; pending ones expire
    kept = change(db, conv, at=NOW - timedelta(hours=1))
    waiting = change(db, conv, "pending", at=datetime.now(UTC))
    with project_context(PROJECT):
        history.delete_conversation(db, conv)
        listed = history.scope_changes(db, "default", "gateway", GW, ME)
    by_id = {c["id"]: c for c in listed}
    assert set(by_id) == {kept.id, waiting.id}
    assert by_id[kept.id]["conversation"]["exists"] is False
    assert by_id[waiting.id]["status"] == "expired" and "code" not in by_id[waiting.id]


def test_the_all_changes_list_hands_the_code_only_to_the_changes_owner(db, steward):
    conv = conversation(db, steward, owner=OTHER, name="u2")
    change(db, conv, "pending", at=datetime.now(UTC))
    with project_context(PROJECT):
        assert "code" not in history.scope_changes(db, "default", "gateway", GW, ME)[0]
        assert history.scope_changes(db, "default", "gateway", GW, OTHER)[0]["code"] == "ABCDEF"


def test_a_new_change_is_stamped_with_its_scope(db, steward):
    write_plan(steward)
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    row, _ = _apply(db, steward, conv)
    assert (row.scope_kind, row.scope_ref) == ("gateway", GW)


def test_the_startup_backfill_scopes_changes_recorded_before_the_list(db, steward):
    from app.core import db as core_db

    conv = conversation(db, steward)
    old = change(db, conv)
    db.execute(GreenlightChange.__table__.update().where(GreenlightChange.id == old.id)
               .values(scope_kind=None, scope_ref=None))
    db.commit()
    core_db._backfill_greenlight_change_scope(core_db.engine)
    db.expire_all()
    with project_context(PROJECT):
        row = db.get(GreenlightChange, old.id)
        assert (row.scope_kind, row.scope_ref) == ("gateway", GW)


# ---------------------------------------------------------------------------
# turns: tool rows, the title, the Memory
# ---------------------------------------------------------------------------


def _turn(db, steward, conv, stream, monkeypatch, *, workspace=None, agent=None, handler=None):
    from app.services.agentcore import harness as hc

    calls = []

    def fake_events(client, arn, messages, **kw):
        calls.append((messages, kw))
        yield from stream(len(calls))

    monkeypatch.setattr(hc, "invoke_harness_events", fake_events)
    agent = agent or SimpleNamespace(id="a1", arn="arn:aws:bedrock-agentcore:x:harness/h",
                                     status="active")
    monkeypatch.setattr(service, "installed_agent", lambda db, ws: agent)
    events = list(service.run_turn(
        db, workspace, steward, conv, "第一个问题", client_factory=object,
        handler_factory=handler or (lambda session, st, c: service.ToolHandler(
            session, st, c, run=lambda st, cmd: runner.Outcome(0, "{}", ""),
            read=lambda st, path, offset=0: {"path": path, "text": "x"}))))
    return events, calls


def _tool_stream():
    def stream(n):
        if n == 1:
            yield {"event": "delta", "data": {"text": "先读技能。"}}
            yield {"event": "handoff", "data": {"calls": [
                {"id": "t1", "name": commands.READ_TOOL, "input": json.dumps({"path": "SKILL.md"})},
                {"id": "t2", "name": commands.RUN_TOOL, "input": json.dumps({"command": "ls"})}]}}
        else:
            yield {"event": "delta", "data": {"text": "做完了。"}}
    return stream


def test_a_turn_stores_text_and_tool_rows_in_the_order_the_user_saw_them(
        db, steward, monkeypatch):
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    events, _ = _turn(db, steward, conv, _tool_stream(), monkeypatch)
    assert [e["event"] for e in events if e["event"] in ("tool_call", "tool_result", "done")] == [
        "tool_call", "tool_result", "tool_call", "tool_result", "done"]
    results = [e["data"] for e in events if e["event"] == "tool_result"]
    assert results == [{"name": commands.READ_TOOL, "ok": True},
                       {"name": commands.RUN_TOOL, "ok": False}]  # `ls` is not a plugin command
    db.refresh(conv)
    assert [(r["role"], r.get("ok")) for r in conv.transcript] == [
        ("user", None), ("assistant", None), ("tool", True), ("tool", False), ("assistant", None)]
    assert [r["text"] for r in conv.transcript][2:4] == [commands.READ_TOOL, commands.RUN_TOOL]
    # a name and whether it worked; never an output
    assert all(set(r) <= {"role", "text", "at", "ok"} for r in conv.transcript)
    assert "SKILL.md" not in json.dumps(conv.transcript)
    assert conv.title == "第一个问题"
    assert history.activity(conv) > datetime.now(UTC) - timedelta(minutes=1)


def test_the_replayed_thread_looks_like_the_live_one(db, steward, monkeypatch):
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    events, _ = _turn(db, steward, conv, _tool_stream(), monkeypatch)
    db.refresh(conv)
    # the page's rows from the stored transcript = the rows the SSE events built
    live = []
    for e in events:
        if e["event"] == "delta":
            live.append(("assistant", e["data"]["text"]))
        elif e["event"] == "tool_call":
            live.append(("tool", e["data"]["name"]))
    stored = [(r["role"], r["text"]) for r in conv.transcript if r["role"] in ("assistant", "tool")]
    assert [x for x in stored if x[0] == "tool"] == [x for x in live if x[0] == "tool"]
    assert [x[0] for x in stored] == ["assistant", "tool", "tool", "assistant"]


def test_the_first_turn_binds_the_dedicated_memory_and_a_conversation_from_before_does_not(
        db, steward, monkeypatch):
    workspace = SimpleNamespace(id="default", resources={
        steward_memory.ID_KEY: "launchpad_greenlight_memory-abc", steward_memory.ARN_KEY: "arn:m"})
    agent = SimpleNamespace(id="a1", arn="arn:h", status="active",
                            spec={"memory": {"short_term": True}})
    fresh = service.open_conversation(db, "default", steward, "u1", ME)
    _turn(db, steward, fresh, lambda n: iter(()), monkeypatch, workspace=workspace, agent=agent)
    db.refresh(fresh)
    assert fresh.memory_id == "launchpad_greenlight_memory-abc"
    assert fresh.memory_actor == "a1__u1"

    older = conversation(db, steward, transcript=[{"role": "user", "text": "earlier", "at": ""}])
    _turn(db, steward, older, lambda n: iter(()), monkeypatch, workspace=workspace, agent=agent)
    db.refresh(older)
    assert older.memory_id is None  # its earlier turns are not in the Memory


def test_without_a_memory_the_turn_works_and_the_conversation_says_what_it_cannot_recall(
        db, steward, monkeypatch):
    old_agent = SimpleNamespace(id="a1", arn="arn:h", status="active", spec={"memory": {}})
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    events, _ = _turn(db, steward, conv, lambda n: iter([
        {"event": "delta", "data": {"text": "好。"}}]), monkeypatch,
        workspace=SimpleNamespace(id="default", resources={}), agent=old_agent)
    assert events[-1]["event"] == "done"
    db.refresh(conv)
    assert conv.memory_id is None
    soon = NOW.replace(year=2100)  # long after its last turn: the session is reclaimed
    assert history.context_lost(conv, soon) is True
    assert history.context_lost(conv, history.activity(conv) + timedelta(minutes=5)) is False
    # a conversation without turns has nothing to forget
    assert history.context_lost(conversation(db, steward), soon) is False
    backed = conversation(db, steward, memory_id="m-1",
                          transcript=[{"role": "user", "text": "x", "at": ""}])
    assert history.context_lost(backed, soon) is False


# ---------------------------------------------------------------------------
# the dedicated Memory
# ---------------------------------------------------------------------------


class Control:
    def __init__(self, existing=None, fail=None, expiry=steward_memory.EVENT_EXPIRY_DAYS):
        self.created = []
        self.updated = []
        self.existing = existing or []
        self.fail = fail
        self.expiry = expiry

    def list_memories(self, **kw):
        return {"memories": self.existing}

    def create_memory(self, **kw):
        if self.fail:
            raise self.fail
        self.created.append(kw)
        return {"memory": {"id": "launchpad_greenlight_memory-new", "arn": "arn:new"}}

    def get_memory(self, memoryId):
        return {"memory": {"id": memoryId, "status": "ACTIVE", "eventExpiryDuration": self.expiry}}

    def update_memory(self, **kw):
        self.updated.append(kw)


@pytest.fixture
def workspace(monkeypatch):
    ws = SimpleNamespace(id="default", region="us-east-1", account_id="123456789012",
                         partition="aws", resources={})
    merged = []
    monkeypatch.setattr(steward_memory, "merge_workspace_resources",
                        lambda w, v: (merged.append(v), w.resources.update(v)))
    ws.merged = merged
    return ws


def test_the_steward_gets_its_own_short_term_only_memory_kept_90_days(workspace):
    control = Control()
    assert steward_memory.ensure(workspace, control) == (
        "launchpad_greenlight_memory-new", "arn:new")
    (params,) = control.created
    assert params["name"] == "launchpad_greenlight_memory"
    assert params["eventExpiryDuration"] == 90
    assert "memoryStrategies" not in params  # no long-term strategy: nothing is extracted
    assert workspace.resources[steward_memory.ID_KEY] == "launchpad_greenlight_memory-new"
    assert workspace.resources[steward_memory.ARN_KEY] == "arn:new"


def test_an_existing_steward_memory_is_reused_and_its_expiry_converged(workspace):
    existing = [{"id": "launchpad_greenlight_memory-old", "arn": "arn:old"},
                {"id": "launchpad_memory-shared", "arn": "arn:shared"}]
    control = Control(existing=existing, expiry=30)
    found = steward_memory.ensure(workspace, control)
    assert found == ("launchpad_greenlight_memory-old", "arn:old")
    assert control.created == []
    assert control.updated == [{"memoryId": "launchpad_greenlight_memory-old",
                                "eventExpiryDuration": 90}]


def test_a_memory_that_cannot_be_created_is_logged_and_never_raises(workspace):
    logged = []
    control = Control(fail=RuntimeError("AccessDenied"))
    assert steward_memory.ensure(workspace, control, logged.append) is None
    assert workspace.resources == {} and "without memory" in logged[0]


def test_the_harness_gets_the_memory_and_its_role_a_grant_scoped_to_exactly_it(workspace):
    from app.deployer import harness as dh
    from app.models.ledger import Agent
    from app.schemas.agent import AgentSpec
    from app.services import agent_iam
    from app.system_agents import presets as catalogue

    spec = catalogue.build_spec(catalogue.GREENLIGHT_STEWARD, "bucket", catalogue.InstallOptions(
        model_id="global.openai.gpt-6.1-sol", model_source="bedrock"), digest="d" * 64)
    assert spec.memory.short_term and not spec.memory.long_term and spec.memory.memory_id is None
    agent = Agent(name="greenlight-steward", system_key="greenlight-steward", id="a" * 32)

    # no Memory in the workspace: the harness is built with memory explicitly disabled
    bare = dh._with_dedicated_memory(agent, spec, workspace)
    assert not bare.memory.short_term
    params = dh.build_create_params(bare, "arn:role", None)
    assert params["memory"] == {"disabled": {}}

    workspace.resources.update({steward_memory.ID_KEY: "launchpad_greenlight_memory-abc"})
    wired = dh._with_dedicated_memory(agent, spec, workspace)
    arn = ("arn:aws:bedrock-agentcore:us-east-1:123456789012:memory/"
           "launchpad_greenlight_memory-abc")
    assert wired.memory.memory_id == "launchpad_greenlight_memory-abc"
    params = dh.build_create_params(AgentSpec(**wired.model_dump()), "arn:role", arn)
    assert params["memory"] == {"agentCoreMemoryConfiguration": {"arn": arn}}

    ctx = agent_iam.RoleContext(account_id="123456789012", region="us-east-1",
                                artifacts_bucket="bucket", ecr_repo_arn="arn:ecr",
                                memory_id="launchpad_memory-shared")
    policy = agent_iam.policy_document(wired, ctx, system_preset=True)
    (grant,) = [s for s in policy["Statement"] if s["Sid"] == "AgentCoreMemory"]
    assert grant["Resource"] == arn  # never the workspace-shared memory
    assert {"bedrock-agentcore:CreateEvent", "bedrock-agentcore:ListEvents",
            "bedrock-agentcore:GetEvent", "bedrock-agentcore:DeleteEvent"} <= set(grant["Action"])
    # a harness with no memory has no memory grant at all
    off = agent_iam.policy_document(bare, ctx, system_preset=True)
    assert not [s for s in off["Statement"] if s["Sid"] == "AgentCoreMemory"]


def test_the_architect_preset_keeps_memory_disabled():
    from app.system_agents import presets as catalogue

    spec = catalogue.build_spec(catalogue.ARCHITECT, "bucket", catalogue.InstallOptions(
        model_id="global.anthropic.claude-sonnet-4-6", model_source="bedrock"), digest="d" * 64)
    assert not spec.memory.short_term and not catalogue.ARCHITECT.dedicated_memory
    assert catalogue.GREENLIGHT_STEWARD.dedicated_memory


def test_the_memory_status_reads_not_ready_instead_of_failing(workspace):
    steward_memory.forget_status_for_tests()
    assert steward_memory.status(workspace) == {"configured": False, "ready": False}
    workspace.resources[steward_memory.ID_KEY] = "m-1"

    class Denied:
        def get_memory(self, memoryId):
            raise RuntimeError("AccessDenied")

    denied = steward_memory.status(workspace, Denied(), now=0.0)
    assert denied == {"configured": True, "ready": False}
    # cached for a minute, then asked again
    assert steward_memory.status(workspace, Control(), now=30.0)["ready"] is False
    assert steward_memory.status(workspace, Control(), now=120.0)["ready"] is True


# ---------------------------------------------------------------------------
# deleting a conversation, and retention
# ---------------------------------------------------------------------------


class Events:
    """A Memory data-plane double: events per (actor, session)."""

    def __init__(self, fail=None):
        self.events = {("a1__u1", "s" * 40): [{"eventId": f"e{i}"} for i in range(3)]}
        self.deleted = []
        self.fail = fail

    def list_events(self, **kw):
        if self.fail:
            raise self.fail
        return {"events": list(self.events.get((kw["actorId"], kw["sessionId"]), []))}

    def delete_event(self, **kw):
        self.deleted.append(kw["eventId"])


def test_deleting_a_conversation_deletes_its_memory_events_and_keeps_the_cards(db, steward):
    conv = conversation(db, steward, memory_id="m-1", memory_actor="a1__u1")
    card = change(db, conv)
    client = Events()
    with project_context(PROJECT):
        out = history.delete_conversation(db, conv, SimpleNamespace(id="default"),
                                          memory_client=client)
    assert out == {"deleted": conv.id, "memory_events": 3}
    assert client.deleted == ["e0", "e1", "e2"]
    db.expire_all()
    assert db.get(GreenlightConversation, conv.id) is None
    assert db.get(GreenlightChange, card.id) is not None  # the card and the audit stay


def test_a_conversation_whose_events_cannot_be_deleted_is_kept(db, steward):
    conv = conversation(db, steward, memory_id="m-1", memory_actor="a1__u1")
    with project_context(PROJECT), pytest.raises(AppError) as err:
        history.delete_conversation(db, conv, SimpleNamespace(id="default"),
                                    memory_client=Events(fail=RuntimeError("AccessDenied")))
    assert err.value.code == "greenlight_steward.memory_delete_failed"
    db.expire_all()
    assert db.get(GreenlightConversation, conv.id) is not None


def test_a_memory_that_is_gone_does_not_keep_the_conversation(db, steward):
    gone = RuntimeError("gone")
    gone.response = {"Error": {"Code": "ResourceNotFoundException"}}
    conv = conversation(db, steward, memory_id="m-1", memory_actor="a1__u1")
    with project_context(PROJECT):
        history.delete_conversation(db, conv, SimpleNamespace(id="default"),
                                    memory_client=Events(fail=gone))
    db.expire_all()
    assert db.get(GreenlightConversation, conv.id) is None


def test_a_conversation_with_no_memory_events_is_deleted_without_a_memory_call(db, steward):
    conv = conversation(db, steward)
    with project_context(PROJECT):
        assert history.delete_conversation(db, conv)["memory_events"] == 0


def test_a_conversation_is_deleted_90_days_after_its_last_activity(db, steward, monkeypatch):
    stale = conversation(db, steward, at=NOW - timedelta(days=91), title="stale")
    fresh = conversation(db, steward, at=NOW - timedelta(days=89), title="fresh")
    # from before the list: no last_activity_at, its last turn is the clock
    legacy = conversation(db, steward, at=NOW - timedelta(days=120), title="legacy",
                          last_activity_at=None)
    with_memory = conversation(db, steward, at=NOW - timedelta(days=100), memory_id="m-1",
                               memory_actor="a1__u1")
    card = change(db, stale)
    deleted = []
    monkeypatch.setattr(
        steward_memory, "delete_events",
        lambda ws, mid, actor, sess, client=None, **kw: (
            deleted.append((mid, actor, sess)) or (3, True)))
    with project_context(None):
        out = retention.run(db, now=NOW, workspace_of=lambda wid: SimpleNamespace(id=wid))
    assert out["conversations"] == 3 and out["kept"] == 0
    db.expire_all()
    with project_context(None):
        survivors = {c.title for c in db.query(GreenlightConversation).all()}
        assert survivors == {"fresh"}
        assert db.get(GreenlightChange, card.id) is not None
    assert deleted == [("m-1", "a1__u1", "s" * 40)]
    assert {stale.id, legacy.id, with_memory.id}.isdisjoint({fresh.id})


def test_retention_keeps_a_conversation_it_could_not_clean_up_and_goes_on(db, steward, monkeypatch):
    bad = conversation(db, steward, at=NOW - timedelta(days=100), memory_id="m-1",
                       memory_actor="a1__u1", title="bad")
    ok = conversation(db, steward, at=NOW - timedelta(days=100), title="ok")

    def boom(*a, **k):
        raise RuntimeError("AccessDenied")

    monkeypatch.setattr(steward_memory, "delete_events", boom)
    with project_context(None):
        out = retention.run(db, now=NOW, workspace_of=lambda wid: SimpleNamespace(id=wid))
    assert (out["conversations"], out["kept"]) == (1, 1)
    db.expire_all()
    with project_context(None):
        assert db.get(GreenlightConversation, bad.id) is not None
        assert db.get(GreenlightConversation, ok.id) is None


def test_the_retention_job_is_one_of_the_schedulers_tasks():
    from app.dlc.scheduler import TASKS

    assert "greenlight.retention" in [name for name, _task, _every in TASKS]


# ---------------------------------------------------------------------------
# a gateway that started over
# ---------------------------------------------------------------------------


class Dashboards:
    """``reset.delete_dashboard`` double: the dashboard names asked for, in order."""

    def __init__(self, fail=None):
        self.asked = []
        self.fail = fail

    def __call__(self, steward, cloudwatch=None):
        name = steward.scope.dashboard
        self.asked.append(name)
        if self.fail:
            return {"name": name, "deleted": False, "error": self.fail}
        return {"name": name, "deleted": True}


@pytest.fixture(autouse=True)
def dashboards(monkeypatch):
    """No test here reaches CloudWatch: the dashboard delete is a recorder."""
    double = Dashboards()
    monkeypatch.setattr(reset, "delete_dashboard", double)
    return double


def owner_steward(steward, owner):
    return dataclasses.replace(steward, owner=owner)


def make_folder(steward, owner):
    other = owner_steward(steward, owner)
    folder = runner.ensure_project_dir(other)
    (folder / ".greenlight").mkdir()
    (folder / ".greenlight" / "state.json").write_text('{"version": 2}', encoding="utf-8")
    return folder


def test_a_full_remove_archives_every_owners_folder_for_the_gateway_only(steward):
    mine = make_folder(steward, ME)
    theirs = make_folder(steward, OTHER)
    shared = make_folder(steward, "")  # a conversation with no owner hash
    other_gw = dataclasses.replace(SCOPE, gateway_id=GW + "-2", key=GW + "-2")
    elsewhere = make_folder(dataclasses.replace(steward, scope=other_gw), ME)
    at = datetime(2026, 12, 21, 3, 4, 5, tzinfo=UTC)
    moved = reset.archive_gateway(steward.account, steward.region, GW, at=at)
    assert sorted(moved) == sorted(f"{p.name}-20261221T030405Z" for p in (mine, theirs, shared))
    for folder in (mine, theirs, shared):
        assert not folder.exists()
        archived = folder.parent / "archive" / f"{folder.name}-20261221T030405Z"
        assert (archived / ".greenlight" / "state.json").read_text() == '{"version": 2}'
    assert elsewhere.exists()  # a gateway whose key starts with this one's is not matched


def test_archiving_with_nothing_to_archive_is_a_no_op(steward):
    assert reset.archive_gateway(steward.account, steward.region, GW) == []


def full_remove(db, steward, monkeypatch, *, plan_changes=None, outcome=None, kind="remove"):
    plugin_calls = []

    def fake_run(st, cmd, **kw):
        plugin_calls.append(f"{cmd.module} {cmd.action}")
        if cmd.action == "complete":
            return runner.Outcome(0, json.dumps({"run": "r1", "status": "complete"}), "")
        return outcome or runner.Outcome(0, "{}", "")

    monkeypatch.setattr(runner, "run", fake_run)
    write_plan(steward, kind=kind, changes_=plan_changes if plan_changes is not None
               else [{"op": "delete", "name": "p1"}])
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    row, _ = _apply(db, steward, conv, kind="remove")
    done = changes.confirm(db, steward, row.id, ME, "u1", row.code, background=None)
    db.refresh(done)
    return conv, done, plugin_calls


@pytest.mark.parametrize("kind", ["remove", "reset"])
def test_after_a_full_remove_the_folders_move_and_the_gateways_conversations_turn_read_only(
        db, steward, monkeypatch, kind, dashboards):
    mine = make_folder(steward, ME)
    theirs = make_folder(steward, OTHER)
    earlier = conversation(db, steward, owner=OTHER, name="u2", title="before",
                           at=datetime.now(UTC) - timedelta(hours=1))
    other_scope = dataclasses.replace(SCOPE, gateway_id="other-gw-abcdefghij",
                                      key="other-gw-abcdefghij")
    unrelated = conversation(db, steward, scope=other_scope,
                             at=datetime.now(UTC) - timedelta(hours=1))
    conv, done, calls = full_remove(db, steward, monkeypatch, kind=kind)
    assert done.status == "executed" and done.result["run"]["closed"] is True
    assert not mine.exists() and not theirs.exists()
    assert len(list((mine.parent / "archive").iterdir())) == 2
    assert done.result["gateway_reset"]["conversations"] >= 2
    assert len(done.result["gateway_reset"]["archived"]) == 2
    # the one dashboard the plugin made for this gateway goes with it, by exact name
    assert dashboards.asked == [f"PolicyBuilder-{GW}"]
    assert done.result["gateway_reset"]["dashboard"] == {"name": f"PolicyBuilder-{GW}",
                                                         "deleted": True}
    db.expire_all()
    with project_context(PROJECT):
        assert db.get(GreenlightConversation, earlier.id).reset_at is not None
        assert db.get(GreenlightConversation, conv.id).reset_at is not None
        assert db.get(GreenlightConversation, unrelated.id).reset_at is None
        listed = history.list_conversations(db, "default", "gateway", GW, OTHER)
    by_id = {i["id"]: i for i in listed["items"]}
    assert by_id[earlier.id]["read_only_reason"] == "reset"
    assert listed["resume"] is None  # nothing started over is reopened
    # the next conversation starts clean: a fresh, empty project folder
    assert not (runner.ensure_project_dir(steward) / ".greenlight").exists()


def test_a_conversation_started_after_the_reset_is_not_read_only(db, steward, monkeypatch):
    make_folder(steward, ME)
    full_remove(db, steward, monkeypatch)
    after = service.open_conversation(db, "default", steward, "u1", ME)
    with project_context(PROJECT):
        listed = history.list_conversations(db, "default", "gateway", GW, ME)
    entry = next(i for i in listed["items"] if i["id"] == after.id)
    assert entry["read_only"] is False and listed["resume"] == after.id


@pytest.mark.parametrize("label,kwargs", [
    ("a partial removal", {"plan_changes": [{"op": "delete", "name": "p1"},
                                            {"op": "update", "name": "p2"}]}),
    ("a failed apply", {"outcome": runner.Outcome(1, "", json.dumps({"error": "x"}))}),
])
def test_a_partial_removal_or_a_failed_apply_leaves_the_folders_and_conversations_alone(
        db, steward, monkeypatch, label, kwargs, dashboards):
    folder = make_folder(steward, ME)
    earlier = conversation(db, steward, owner=OTHER, name="u2",
                           at=datetime.now(UTC) - timedelta(hours=1))
    conv, done, _ = full_remove(db, steward, monkeypatch, **kwargs)
    assert folder.exists() and not (folder.parent / "archive").exists(), label
    assert "gateway_reset" not in (done.result or {})
    assert dashboards.asked == []  # nor is the gateway's dashboard touched
    db.expire_all()
    with project_context(PROJECT):
        assert db.get(GreenlightConversation, earlier.id).reset_at is None


def test_an_enforce_apply_never_resets_the_gateway(db, steward, monkeypatch, dashboards):
    folder = make_folder(steward, ME)
    monkeypatch.setattr(runner, "run", lambda st, cmd, **kw: runner.Outcome(0, "{}", ""))
    write_plan(steward, kind="deploy", changes_=[{"op": "create", "name": "p1"}])
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    row, _ = _apply(db, steward, conv, kind="enforce")
    done = changes.confirm(db, steward, row.id, ME, "u1", row.code, background=None)
    db.refresh(done)
    assert done.status == "executed" and folder.exists()
    assert "gateway_reset" not in done.result and dashboards.asked == []


def test_a_dashboard_that_cannot_be_deleted_is_recorded_and_the_remove_still_counts(
        db, steward, monkeypatch, dashboards):
    dashboards.fail = "ClientError AccessDenied"
    folder = make_folder(steward, ME)
    conv, done, _ = full_remove(db, steward, monkeypatch)
    assert done.status == "executed" and done.exit_code == 0
    reset_record = done.result["gateway_reset"]
    assert reset_record["dashboard"] == {"name": f"PolicyBuilder-{GW}", "deleted": False,
                                         "error": "ClientError AccessDenied"}
    # the folders still moved and the conversations still turned read-only
    assert not folder.exists() and reset_record["conversations"] >= 1


class FakeCloudWatch:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def delete_dashboards(self, **kw):
        self.calls.append(kw)
        if self.error:
            raise self.error


def aws_error(code):
    err = RuntimeError(code)
    err.response = {"Error": {"Code": code}}
    return err


def test_the_dashboard_delete_names_only_this_gateways_dashboard(steward, monkeypatch):
    monkeypatch.undo()  # the real function, with a CloudWatch double
    cloudwatch = FakeCloudWatch()
    out = reset.delete_dashboard(steward, cloudwatch)
    assert cloudwatch.calls == [{"DashboardNames": [f"PolicyBuilder-{GW}"]}]
    assert out == {"name": f"PolicyBuilder-{GW}", "deleted": True}


def test_a_dashboard_that_is_already_gone_is_not_an_error(steward, monkeypatch):
    monkeypatch.undo()
    out = reset.delete_dashboard(steward, FakeCloudWatch(aws_error("ResourceNotFound")))
    assert out == {"name": f"PolicyBuilder-{GW}", "deleted": False}


def test_a_refused_dashboard_delete_says_what_was_refused_without_raising(steward, monkeypatch):
    monkeypatch.undo()
    out = reset.delete_dashboard(steward, FakeCloudWatch(aws_error("AccessDenied")))
    assert out["deleted"] is False and out["error"] == "RuntimeError AccessDenied"


# Minimal shapes of plugin 0.2.2 plans from a live event (kind, mode, engineAfter and each
# change's op and what Launchpad reads of it): a real Remove is `remove` with one engineMode
# and a delete per policy, an Enforce is `deploy` with creates, Switch to enforce is `engine`
# with one engineMode, and a `reset` plan has no changes. guard / unguard are the plugin's
# temporary blocks and may appear in a Remove.
POLICY_NAMES = ("pb_x_allow", "pb_x_high_needs_regional", "pb_x_mid_blocks_auto",
                "pb_x_needs_positive_amount")
REAL_REMOVE = {
    "kind": "remove", "mode": "remove", "engineAfter": "LOG_ONLY",
    "changes": [{"op": "engineMode", "from": "ENFORCE", "to": "LOG_ONLY"},
                *({"op": "delete", "name": n, "from": {"enforcementMode": "ACTIVE"}}
                  for n in POLICY_NAMES)],
}
REAL_ENFORCE = {
    "kind": "deploy", "mode": "enforce", "engineAfter": "LOG_ONLY", "stopEnforcing": False,
    "changes": [{"op": "create", "name": n} for n in POLICY_NAMES],
}
REAL_SWITCH = {
    "kind": "engine", "mode": "enforce", "engineAfter": "ENFORCE",
    "changes": [{"op": "engineMode", "from": "LOG_ONLY", "to": "ENFORCE"}],
}
RESET_PLAN = {"kind": "reset", "mode": "remove", "changes": []}
REMOVE_WITH_GUARDS = {
    **REAL_REMOVE,
    "changes": [*REAL_REMOVE["changes"], {"op": "guard", "name": "pb_x_allow"},
                {"op": "unguard", "name": "pb_x_allow"}],
}


def applied_plan(db, steward, monkeypatch, plan, claimed):
    """Request, confirm and run an apply whose plan file is ``plan``."""
    monkeypatch.setattr(runner, "run", lambda st, cmd, **kw: (
        runner.Outcome(0, json.dumps({"run": "r1", "status": "complete"}), "")
        if cmd.action == "complete" else runner.Outcome(0, "{}", "")))
    from tests.test_greenlight_runner import _plan_files, _request_apply

    _plan_files(steward, {"0003-plan": plan})
    conv = service.open_conversation(db, "default", steward, "u1", ME)
    with project_context(PROJECT):
        row = _request_apply(db, steward, conv, "0003-plan", claimed)[0]
    done = changes.confirm(db, steward, row.id, ME, "u1", row.code, background=None)
    db.refresh(done)
    assert done.status == "executed", done.result
    return done


@pytest.mark.parametrize("label,plan,claimed,archived", [
    ("a real Remove", REAL_REMOVE, "remove", True),
    ("a reset plan with no changes", RESET_PLAN, "remove", True),
    ("a Remove with guard and unguard ops", REMOVE_WITH_GUARDS, "remove", True),
    ("an Enforce (deploy, creates)", REAL_ENFORCE, "enforce", False),
    ("a Switch to enforce (engine)", REAL_SWITCH, "switch_to_enforce", False),
])
def test_only_a_real_full_remove_archives_the_folders(
        db, steward, monkeypatch, dashboards, label, plan, claimed, archived):
    folder = make_folder(steward, ME)
    done = applied_plan(db, steward, monkeypatch, plan, claimed)
    assert folder.exists() is (not archived), label
    assert ("gateway_reset" in done.result) is archived, label
    assert dashboards.asked == ([f"PolicyBuilder-{GW}"] if archived else []), label
    # what the rule reads is what the ledger recorded of the plan
    assert reset.removes_everything(done.plan) is archived, label


def test_the_rule_reads_the_summary_the_card_stores_not_the_plan_file(steward):
    """`state.plan_summary` keeps `kind` and each change's op (and name / from / to)."""
    from tests.test_greenlight_runner import _plan_files

    _plan_files(steward, {"0003-plan": REAL_REMOVE})
    summary = state.plan_summary(steward.project_dir, "0003-plan")
    assert summary["kind"] == "remove"
    assert [c["op"] for c in summary["changes"]] == ["engineMode", "delete", "delete", "delete",
                                                      "delete"]
    assert reset.removes_everything(summary)
    assert state.plan_kind(steward.project_dir, "0003-plan") == "remove"


def test_a_remove_plan_is_a_full_removal_only_when_nothing_is_created_or_updated():
    assert reset.removes_everything({"kind": "remove", "changes": [{"op": "delete"}]})
    assert reset.removes_everything({"kind": "reset", "changes": [
        {"op": "delete"}, {"op": "engineMode", "to": "LOG_ONLY"}]})
    assert reset.removes_everything({"kind": "remove", "changes": []})
    assert not reset.removes_everything({"kind": "remove", "changes": [{"op": "create"}]})
    assert not reset.removes_everything({"kind": "deploy", "changes": [{"op": "delete"}]})
    assert not reset.removes_everything(None)


def test_archived_folders_are_purged_after_90_days(steward):
    make_folder(steward, ME)
    make_folder(steward, OTHER)
    reset.archive_gateway(steward.account, steward.region, GW,
                          at=datetime(2026, 9, 1, tzinfo=UTC))
    make_folder(steward, ME)
    (fresh,) = reset.archive_gateway(steward.account, steward.region, GW,
                                     at=datetime(2026, 12, 15, tzinfo=UTC))
    root = binding.STATE_ROOT / "projects" / "archive"
    gone = reset.purge_archive(now=datetime(2026, 12, 21, tzinfo=UTC))
    assert len(gone) == 2 and all("20260901" in g for g in gone)
    assert [p.name for p in root.iterdir()] == [fresh]
    assert reset.purge_archive(now=datetime(2026, 12, 21, tzinfo=UTC)) == []


def test_the_retention_job_purges_the_archive_too(db, steward):
    make_folder(steward, ME)
    reset.archive_gateway(steward.account, steward.region, GW, at=datetime(2026, 1, 1, tzinfo=UTC))
    with project_context(None):
        out = retention.run(db, now=NOW, workspace_of=lambda wid: SimpleNamespace(id=wid))
    assert len(out["archive"]) == 1
