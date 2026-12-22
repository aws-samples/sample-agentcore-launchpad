"""``greenlight_steward.admin_only`` where it could leak: a setting that does not
validate, the evaluation routes that read a log group or service the caller names, and
the registry. Each hiding is checked against an administrator who still sees the same.

Hermetic: Logs Insights and the run submission are replaced; nothing reads AWS.
"""

import json
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.evaluation import pipeline_logs, pipeline_routers, service
from app.evaluation.models import EvalDataset, EvalRun
from app.models.assistant import AssistantConversation, AssistantMessage
from app.models.greenlight import GreenlightConversation
from app.models.ledger import Agent, ChatSession, Workspace
from app.services import aws_clients
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_isolation import STEWARD_SESSION, preset  # noqa: F401
from tests.test_project_gateway import _member_role
from tests.test_route_policy import admin_session, gated_app, member_session  # noqa: F401

HEADERS = {"X-Project": TEST_PROJECT}
RUNTIMES = "/aws/bedrock-agentcore/runtimes/"
STEWARD_GROUP = f"{RUNTIMES}harness_greenlight_steward-AbC123-DEFAULT"
STEWARD_SERVICE = "harness_greenlight_steward.DEFAULT"
OWN_GROUP = f"{RUNTIMES}hrbot-abc123-DEFAULT"
OWN_SERVICE = "hrbot.DEFAULT"
OWN_SESSION = "own-session-" + "1" * 30
SECRET = "raise the refund limit for ACME"
VALID = {"plugin_dir": "/opt/greenlight", "admin_only": True}


def _setting(monkeypatch, value):
    monkeypatch.setattr(get_settings(), "greenlight_steward", value)


@pytest.fixture
def member(member_session):  # noqa: F811
    _member_role(TEST_PROJECT)
    return member_session


# ─── N1: a setting that does not validate still hides ────────────────────────


@pytest.mark.parametrize("setting", [
    VALID,
    {**VALID, "isolation": None},
    {**VALID, "isolation": {"role_arn": "arn:aws:iam::1:role/typo"}},
    {**VALID, "plugin_dirr": "/opt/greenlight"},
    {"admin_only": True},  # no plugin_dir
    {**VALID, "admin_only": "true"},
    {**VALID, "admin_only": "false"},  # not a boolean: which one was meant is a guess
    {**VALID, "admin_only": 0},
    {**VALID, "admin_only": None},
    {"plugin_dir": "/opt/greenlight", "admin_onyl": True},
], ids=str)
def test_a_setting_that_asks_or_cannot_be_read_hides_the_preset(
        member, preset, monkeypatch, setting):  # noqa: F811
    _setting(monkeypatch, setting)
    assert member.get("/api/agents", headers=HEADERS).json()["agents"] == []
    r = member.post(f"/api/chat/{preset}", headers=HEADERS,
                    json={"prompt": "what was asked?", "session_id": STEWARD_SESSION})
    assert (r.status_code, r.json()["code"]) == (404, "agent.not_found"), r.text


@pytest.mark.parametrize("setting", [
    {}, {"plugin_dir": "/opt/greenlight"}, {**VALID, "admin_only": False},
    {**VALID, "admin_only": False, "isolation": None},
], ids=str)
def test_no_setting_or_a_plain_no_hides_nothing(member, preset, monkeypatch,  # noqa: F811
                                                setting):
    _setting(monkeypatch, setting)
    agents = member.get("/api/agents", headers=HEADERS).json()["agents"]
    assert [a["id"] for a in agents] == [preset]


def test_a_broken_setting_hides_nothing_from_an_administrator(
        admin_session, preset, monkeypatch):  # noqa: F811
    _setting(monkeypatch, {**VALID, "isolation": None})
    agents = admin_session.get("/api/agents", headers=HEADERS).json()["agents"]
    assert [a["id"] for a in agents] == [preset]


# ─── N2: log groups and services the caller names ────────────────────────────


def _row(message, *, group="aws/spans", stream="default"):
    return {"@message": message if isinstance(message, str) else json.dumps(message),
            "@logStream": stream, "@timestamp": "2026-12-22 03:00:00.000",
            "@log": f"123456789012:{group}"}


def _record(session, text, *, service=None):
    record = {"body": {"input": {"messages": [{"role": "user", "content": text}]}},
              "attributes": {"session.id": session} if session else {}}
    if service:
        record["resource"] = {"attributes": {"service.name": service}}
    return record


OWN_ROW = _row(_record(OWN_SESSION, "how many leave days?", service=OWN_SERVICE))
STEWARD_ROWS = [
    # the ledger knows the conversation
    _row(_record(STEWARD_SESSION, SECRET)),
    # it was deleted: only the record's service says whose it is
    _row(_record("deleted-session-" + "9" * 30, SECRET, service=STEWARD_SERVICE)),
    # the session is named only inside an embedded string
    _row({"level": "INFO", "sessionId": OWN_SESSION,
          "message": json.dumps({"session": STEWARD_SESSION, "text": SECRET})}),
    # nothing says whose they are
    _row(_record(None, SECRET)),
    _row(f"prompt: {SECRET}"),
]


@pytest.fixture
def insights(monkeypatch):
    """``state["events"]`` is what the log groups hold; ``state["calls"]`` what was read."""
    state = {"events": [*STEWARD_ROWS, OWN_ROW], "calls": [], "sessions": [], "services": []}

    def run(queries, hours, logs=None, log_groups=None, workspace=None):
        state["calls"].append(list(log_groups or []))
        return {name: list(state.get(name, [])) for name in queries}

    monkeypatch.setattr(pipeline_logs.observability, "run_insights_queries", run)
    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())
    return state


GENAI = {"preset": "genai"}
# reads the text of any record and names no session of its own
ANY_TEXT = {"preset": "exchange", "input_field": "body.input.messages.0.content"}


def _source(groups=("aws/spans",), fmt=None):
    return {"type": "logs", "log_groups": list(groups), "format": fmt or GENAI}


def _preview(client, *groups, fmt=None):
    return client.post("/api/eval/pipelines/preview-logs", headers=HEADERS,
                       json={"source": _source(groups or ("aws/spans",), fmt)})


@pytest.mark.parametrize("fmt", [GENAI, ANY_TEXT], ids=["genai", "exchange"])
def test_a_member_previews_no_steward_record(member, preset, insights,  # noqa: F811
                                             monkeypatch, fmt):
    _setting(monkeypatch, VALID)
    r = _preview(member, fmt=fmt)
    assert r.status_code == 200, r.text
    assert SECRET not in r.text and STEWARD_SESSION not in r.text
    body = r.json()
    assert body["events"] == 1 and len(body["samples"]) == len(body["sessions"]) == 1
    assert "how many leave days?" in body["samples"][0]["message"]


def test_an_administrator_previews_every_record(admin_session, preset, insights,  # noqa: F811
                                                monkeypatch):
    _setting(monkeypatch, VALID)
    body = _preview(admin_session, STEWARD_GROUP).json()
    assert body["events"] == 6 and len(body["samples"]) == 5
    assert all(SECRET in s["message"] for s in body["samples"])


def test_without_the_setting_a_member_previews_as_before(member, preset, insights,  # noqa: F811
                                                         monkeypatch):
    _setting(monkeypatch, {"plugin_dir": "/opt/greenlight"})
    assert _preview(member, STEWARD_GROUP).json()["events"] == 6


GROUPS = {
    "exact": [STEWARD_GROUP],
    "live endpoint": [STEWARD_GROUP.replace("DEFAULT", "live")],
    "in a list": ["aws/spans", OWN_GROUP, STEWARD_GROUP],
    "prefix": [f"{RUNTIMES}harness_greenlight_"],
    "all runtimes": [RUNTIMES],
    "memory": ["/aws/vendedlogs/bedrock-agentcore/memory/APPLICATION_LOGS/"
               "launchpad_greenlight_memory-xyz"],
}
MALFORMED = {
    "arn": [f"arn:aws:logs:us-east-1:123456789012:log-group:{STEWARD_GROUP}"],
    "arn wildcard": [f"arn:aws:logs:us-east-1:123456789012:log-group:{STEWARD_GROUP}:*"],
    "pattern": [f"{RUNTIMES}harness_greenlight*"],
    "joined": [f"{OWN_GROUP},{STEWARD_GROUP}"],
}


def _log_routes(client, groups, service_name=OWN_SERVICE):
    """Every route that reads or scores a log group the caller names."""
    pipeline = {"name": "p", "source": _source(groups), "output": {"dataset_name": "d"}}
    return {
        "preview": _preview(client, *groups),
        "create": client.post("/api/eval/pipelines", headers=HEADERS, json=pipeline),
        "sessions": client.get("/api/eval/log-sessions", headers=HEADERS, params={
            "service_name": service_name, "log_group": groups}),
        "run": client.post("/api/eval/runs", headers=HEADERS, json={
            "log_source": {"service_name": service_name, "log_group_names": groups},
            "lookback_hours": 24, "evaluators": ["Builtin.Helpfulness"]}),
    }


@pytest.fixture
def submitted(monkeypatch):
    """Log-source runs that passed every check, as they would reach AWS."""
    runs = []

    def submit_run(**kw):
        runs.append(kw["log_source"])
        return EvalRun(id="r1", workspace_id=DEFAULT_WORKSPACE_ID, agent_id="", agent_name="x",
                       mode="evaluators", evaluators=[], status="queued", log_source=runs[-1])

    monkeypatch.setattr(service, "submit_run", submit_run)
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: SimpleNamespace(
        describe_log_groups=lambda logGroupNamePrefix="", **_: {
            "logGroups": [{"logGroupName": logGroupNamePrefix}]}))
    return runs


@pytest.mark.parametrize("groups", GROUPS.values(), ids=GROUPS)
def test_the_presets_log_group_is_missing_to_a_member(member, preset, insights,  # noqa: F811
                                                      submitted, monkeypatch, groups):
    _setting(monkeypatch, VALID)
    answers = {k: (r.status_code, r.json()["code"])
               for k, r in _log_routes(member, groups).items()}
    assert answers == {"preview": (404, "pipeline.log_group_not_found"),
                       "create": (404, "pipeline.log_group_not_found"),
                       "sessions": (422, "run.log_group_missing"),
                       "run": (422, "run.log_group_missing")}
    assert insights["calls"] == [] and submitted == []  # refused before any read


@pytest.mark.parametrize("groups", MALFORMED.values(), ids=MALFORMED)
def test_no_other_form_of_a_log_group_is_accepted(member, preset, insights,  # noqa: F811
                                                  submitted, monkeypatch, groups):
    _setting(monkeypatch, VALID)
    assert {r.status_code for r in _log_routes(member, groups).values()} == {422}
    assert insights["calls"] == [] and submitted == []


@pytest.mark.parametrize("name", [STEWARD_SERVICE, "harness_greenlight_steward.live",
                                  "HARNESS_Greenlight_Steward.DEFAULT",
                                  "arn:aws:x/harness_greenlight_steward"])
def test_the_presets_service_is_missing_to_a_member(member, preset, insights,  # noqa: F811
                                                    submitted, monkeypatch, name):
    _setting(monkeypatch, VALID)
    out = _log_routes(member, ["aws/spans"], service_name=name)
    for route in ("sessions", "run"):
        assert (out[route].status_code, out[route].json()["code"]) == (
            404, "run.service_not_found"), route
    assert submitted == []


def test_an_administrator_names_the_preset_everywhere(admin_session, preset,  # noqa: F811
                                                      insights, submitted, monkeypatch):
    _setting(monkeypatch, VALID)
    insights["sessions"] = [{"session_id": STEWARD_SESSION, "log": "1:aws/spans"}]
    out = _log_routes(admin_session, [STEWARD_GROUP], service_name=STEWARD_SERVICE)
    assert {k: r.status_code for k, r in out.items()} == {
        "preview": 200, "create": 201, "sessions": 200, "run": 201}, out["run"].text
    assert [s["session_id"] for s in out["sessions"].json()["streams"]] == [STEWARD_SESSION]
    assert submitted == [{"service_name": STEWARD_SERVICE, "log_group_names": [STEWARD_GROUP]}]


def test_a_members_own_agent_is_read_and_scored_as_before(member, preset, insights,  # noqa: F811
                                                          submitted, monkeypatch):
    _setting(monkeypatch, VALID)
    insights["events"] = [
        _row(_record(OWN_SESSION, "and sick leave?"), group=OWN_GROUP, stream="otel-rt-logs"),
        # a plain line of the session's own stream
        _row("tool call took 12 ms", group=OWN_GROUP,
             stream=f"2026/12/22/[runtime-logs-{OWN_SESSION}]abc"),
        # an application outside AgentCore: the format rule says where its session is
        _row({"conv": "c1", "role": "user", "content": "reset my password"}, group="/ecs/app"),
    ]
    insights["sessions"] = [{"session_id": OWN_SESSION, "log": "1:aws/spans"},
                            {"session_id": STEWARD_SESSION, "log": "1:aws/spans"}]
    groups = ["aws/spans", OWN_GROUP]
    out = _log_routes(member, groups)
    assert {k: r.status_code for k, r in out.items()} == {
        "preview": 200, "create": 201, "sessions": 200, "run": 201}, out["run"].text
    assert out["preview"].json()["events"] == 2  # not the application's: genai names none
    assert [s["session_id"] for s in out["preview"].json()["sessions"]] == [OWN_SESSION]
    assert [s["session_id"] for s in out["sessions"].json()["streams"]] == [OWN_SESSION]
    assert submitted == [{"service_name": OWN_SERVICE, "log_group_names": groups}]
    app = _preview(member, "/ecs/app", fmt={"preset": "message", "session_field": "conv",
                                            "role_field": "role", "text_field": "content"})
    assert [s["session_id"] for s in app.json()["sessions"]] == ["c1"]

    ran = member.post(f"/api/eval/pipelines/{out['create'].json()['id']}/run", headers=HEADERS)
    assert ran.status_code == 202, ran.text
    db = SessionLocal()
    try:
        with project_context(None):
            [dataset] = db.query(EvalDataset).all()
            assert [i["scenario_id"] for i in dataset.items] == [f"log-{OWN_SESSION}"]
    finally:
        db.close()


def test_a_declared_session_field_vouches_for_no_platform_record(member, preset,  # noqa: F811
                                                                 insights, monkeypatch):
    """The caller writes the format rule: a field it picks is no proof of whose record
    this is where AgentCore or Bedrock wrote it."""
    _setting(monkeypatch, VALID)
    insights["events"] = [
        _row({"requestId": "req-1", "text": SECRET}, group="aws/spans"),
        _row({"schemaType": "ModelInvocationLog", "requestId": "req-2", "text": SECRET},
             group="/custom/bedrock"),
        _row({"text": SECRET}, group="/custom/app"),
    ]
    for field in ("requestId", "@logStream"):
        r = _preview(member, "aws/spans", "/custom/bedrock", "/custom/app", fmt={
            "preset": "exchange", "input_field": "text", "session_field": field})
        assert r.status_code == 200 and r.json()["events"] == 0 and SECRET not in r.text


def test_a_saved_pipeline_reads_with_the_view_of_whoever_runs_it(
        member, preset, insights, monkeypatch):  # noqa: F811
    """Saved while members could name the group; run by a member after they could not."""
    _setting(monkeypatch, {"plugin_dir": "/opt/greenlight"})
    r = member.post("/api/eval/pipelines", headers=HEADERS, json={
        "name": "p", "source": _source([STEWARD_GROUP]), "output": {"dataset_name": "d"}})
    assert r.status_code == 201, r.text
    _setting(monkeypatch, VALID)
    url = f"/api/eval/pipelines/{r.json()['id']}"
    assert member.post(f"{url}/run", headers=HEADERS).status_code == 202
    row = member.get(url, headers=HEADERS).json()
    assert row["status"] == "failed", row
    assert row["last_run"]["error"].startswith("pipeline.log_group_not_found")
    assert insights["calls"] == []
    assert member.put(url, headers=HEADERS, json={
        "name": "p", "source": _source([STEWARD_GROUP]), "output": {"dataset_name": "d"},
    }).json()["code"] == "pipeline.log_group_not_found"


def test_traces_become_no_dataset_of_the_steward(member, preset, insights,  # noqa: F811
                                                 monkeypatch):
    """The traces source and "add to dataset" read by service and session: a session of
    the preset the steward's ledger does not hold (a Chat session, a deleted
    conversation) is skipped like a missing one."""
    _setting(monkeypatch, VALID)
    chat, gone = "chat-session-" + "4" * 30, "gone-session-" + "5" * 30
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=preset,
                               session_id=chat, actor_id="a"))
            db.commit()
    finally:
        db.close()
    services = {chat: "", gone: STEWARD_SERVICE, OWN_SESSION: OWN_SERVICE}
    monkeypatch.setattr(pipeline_routers.observability, "list_sessions", lambda *a, **k: {
        "sessions": [{"session_id": s, "service": svc, "agent": "a"}
                     for s, svc in services.items()]})
    monkeypatch.setattr(pipeline_routers.observability, "get_session", lambda sid, *a, **k: {
        "summary": {"agent": "a"}, "traces": [{"service": services[sid]}],
        "transcript": {"available": True, "turns": [
            {"role": "user", "text": "leave days?" if sid == OWN_SESSION else SECRET},
            {"role": "assistant", "text": "ok"}]}})
    r = member.post("/api/eval/datasets/from-sessions", headers=HEADERS,
                    json={"session_ids": list(services), "name": "picked"})
    assert r.status_code == 201 and SECRET not in r.text, r.text
    assert {(s["session_id"], s["reason"]) for s in r.json()["skipped"]} == {
        (chat, "not_found"), (gone, "not_found")}
    r = member.post("/api/eval/pipelines", headers=HEADERS, json={
        "name": "t", "source": {"type": "traces"}, "output": {"dataset_name": "traced"}})
    url = f"/api/eval/pipelines/{r.json()['id']}"
    member.post(f"{url}/run", headers=HEADERS)
    last = member.get(url, headers=HEADERS).json()["last_run"]
    assert (last["scanned"], last["added"]) == (1, 1), last


def test_the_preset_is_not_offered_to_a_member(member, preset, insights,  # noqa: F811
                                               monkeypatch):
    insights["services"] = [
        {"service": s, "spans": "1", "sessions": "1", "last_ns": "1"}
        for s in (STEWARD_SERVICE, OWN_SERVICE)]
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: SimpleNamespace(
        describe_log_groups=lambda **_: {"logGroups": [
            {"logGroupName": STEWARD_GROUP}, {"logGroupName": OWN_GROUP}]}))

    def offered():
        groups = member.get("/api/eval/log-groups", headers=HEADERS).json()["log_groups"]
        services = member.get("/api/eval/log-services", headers=HEADERS).json()["services"]
        return [g["name"] for g in groups], {s["service_name"] for s in services}

    _setting(monkeypatch, {"plugin_dir": "/opt/greenlight"})
    assert offered() == ([STEWARD_GROUP, OWN_GROUP], {STEWARD_SERVICE, OWN_SERVICE})
    _setting(monkeypatch, VALID)
    assert offered() == ([OWN_GROUP], {OWN_SERVICE})


def test_a_similar_name_is_not_the_preset(member, preset, insights, monkeypatch):  # noqa: F811
    _setting(monkeypatch, VALID)
    for name in ("harness_greenlight_steward2-abc-DEFAULT", "my_greenlight_steward-abc-DEFAULT"):
        assert _preview(member, RUNTIMES + name).status_code == 200, name


# ─── the older leak: another member's private assistant session ──────────────


@pytest.mark.parametrize("fmt", [GENAI, ANY_TEXT], ids=["genai", "exchange"])
def test_samples_hold_no_private_assistant_session(member, insights, fmt):
    """With no Greenlight setting at all."""
    private = "assistant-session-" + "3" * 30
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            row = AssistantConversation(workspace_id=DEFAULT_WORKSPACE_ID, owner="ada",
                                        owner_principal="user:ada")
            db.add(row)
            db.flush()
            db.add(AssistantMessage(workspace_id=DEFAULT_WORKSPACE_ID, conversation_id=row.id,
                                    turn=1, role="assistant", text="t",
                                    runtime_session_id=private))
            db.commit()
    finally:
        db.close()
    unattributed = _row({"body": {"input": {"messages": [{"role": "user", "content": "hi"}]}}})
    insights["events"] = [_row(_record(private, SECRET)), OWN_ROW, unattributed]
    r = _preview(member, fmt=fmt)
    assert r.status_code == 200 and SECRET not in r.text and private not in r.text
    # this caller's view is not restricted: a record that names no session is still shown
    assert r.json()["events"] == 2


def test_an_isolated_member_previews_no_session_of_a_hidden_agent(member, insights):
    hidden = "hidden-session-" + "6" * 30
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            db.get(Workspace, DEFAULT_WORKSPACE_ID).settings = {
                "resource_visibility": "isolated"}
            agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="ada-bot", method="harness",
                          status="active", spec={}, created_by="ada")
            db.add(agent)
            db.flush()
            db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
                               session_id=hidden, actor_id="a"))
            db.commit()
    finally:
        db.close()
    insights["events"] = [_row(_record(hidden, SECRET)), _row(_record(None, SECRET)), OWN_ROW]
    r = _preview(member)
    assert r.json()["events"] == 1 and SECRET not in r.text


# ─── N3: the registry ────────────────────────────────────────────────────────


@pytest.mark.parametrize("project", [HEADERS, {}], ids=["project", "no project"])
def test_the_presets_registry_record_is_hidden_from_a_member(
        member, preset, monkeypatch, project):  # noqa: F811
    from app.services import registry_console

    db = SessionLocal()
    try:
        with project_context(None):
            db.get(Agent, preset).registry_record_id = "rec-steward"
            assert db.query(GreenlightConversation).count() == 1
            db.commit()
    finally:
        db.close()
    records = [{"recordId": r, "name": r, "descriptorType": "A2A"}
               for r in ("rec-steward", "rec-other")]
    monkeypatch.setattr(registry_console, "console_list", lambda *a: list(records))
    monkeypatch.setattr(registry_console, "console_get",
                        lambda _ws, rid: next(r for r in records if r["recordId"] == rid))

    def listed():
        r = member.get("/api/registry/records", headers=project)
        assert r.status_code == 200, r.text
        return [x["record_id"] for x in r.json()["records"]]

    _setting(monkeypatch, {"plugin_dir": "/opt/greenlight"})
    assert listed() == ["rec-steward", "rec-other"]
    _setting(monkeypatch, VALID)
    assert listed() == ["rec-other"]
    r = member.get("/api/registry/records/rec-steward", headers=project)
    assert r.status_code == 404, r.text


def test_an_administrator_sees_the_presets_registry_record(admin_session, preset,  # noqa: F811
                                                           monkeypatch):
    from app.services import registry_console

    db = SessionLocal()
    try:
        with project_context(None):
            db.get(Agent, preset).registry_record_id = "rec-steward"
            db.commit()
    finally:
        db.close()
    monkeypatch.setattr(registry_console, "console_list", lambda *a: [
        {"recordId": "rec-steward", "name": "s", "descriptorType": "A2A"}])
    _setting(monkeypatch, VALID)
    r = admin_session.get("/api/registry/records", headers=HEADERS)
    assert [x["record_id"] for x in r.json()["records"]] == ["rec-steward"]
