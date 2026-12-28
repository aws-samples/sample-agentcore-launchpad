"""``memory.long_term: false`` means no long-term records, for every way an agent runs.

The generated runtimes are rendered, imported and driven with the real Strands /
``bedrock-agentcore`` SDK against a local Memory service, so the assertions are on the
requests AWS would get: with the flag off every event carries ``extractionMode=SKIP`` and
nothing long-term is read, while the conversation is still stored and restored.
"""

import importlib.util
import json
import sys
import types
from datetime import datetime

import pytest
import strands.multiagent as strands_multiagent
from botocore.exceptions import ClientError
from fastapi import FastAPI
from strands.models import Model

import app.routers.agents as agents_router
import app.services.chat as chat_service
import app.services.memory as memory_service
import app.services.observability as obs
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer import harness as harness_deployer
from app.deployer.environment import runtime_environment
from app.deployer.pipeline import create_deployment, execute_deploy_job, register_method
from app.deployer.zip_runtime import _generate_code
from app.evaluation.models import EvalRun
from app.greenlight_steward import memory as steward_memory
from app.models.ledger import Agent, Job, ManagedMemory
from app.schemas.agent import AgentSpec
from app.services import agent_iam, memory_ownership
from app.services.chat_ledger import save_message, track_session
from app.services.snapshots import record_snapshot
from app.services.workspace import context_for_workspace
from app.system_agents import presets
from tests.conftest import set_default_resources
from tests.fake_memory_service import serve
from tests.test_claude_sdk_template import _import_rendered

SHARED = "launchpad_memory-abcdefghij"
PINNED = "anyretail_session_only-abcdefghij"
ACTOR, SESSION = "agent__river", "session-one-0123456789"


class EchoModel(Model):
    """Answers every turn and keeps the messages it was given."""

    def __init__(self):
        self.seen: list[list[dict]] = []

    def get_config(self):
        return {}

    def update_config(self, **kwargs):
        pass

    def structured_output(self, *args, **kwargs):
        raise NotImplementedError

    async def stream(self, messages, *args, **kwargs):
        self.seen.append(json.loads(json.dumps(messages)))
        yield {"messageStart": {"role": "assistant"}}
        yield {"contentBlockDelta": {"delta": {"text": "noted"}}}
        yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "end_turn"}}


@pytest.fixture
def memory(monkeypatch):
    with serve(monkeypatch) as service:
        yield service


def _spec(long_term: bool, method: str = "zip_runtime", **kw) -> AgentSpec:
    return AgentSpec(
        name="mem-check", method=method, system_prompt="Be brief.",
        memory={"short_term": True, "long_term": long_term}, **kw)


def _load(code: str, stem: str, tmp_path, monkeypatch, memory_id: str):
    monkeypatch.setenv("LAUNCHPAD_MEMORY_ID", memory_id)
    target = tmp_path / f"{stem}.py"
    target.write_text(code, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(stem, target)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _strands_http(long_term, tmp_path, monkeypatch, memory_id):
    code, _ = _generate_code(_spec(long_term))
    module = _load(code, "mem_http", tmp_path, monkeypatch, memory_id)
    model = EchoModel()
    monkeypatch.setattr(module, "build_model", lambda: model)

    def turn(prompt: str) -> None:
        module.build_agent(ACTOR, SESSION)(prompt)

    return module, model, turn


def _strands_a2a(long_term, tmp_path, monkeypatch, memory_id):
    package, a2a_types = types.ModuleType("a2a"), types.ModuleType("a2a.types")
    package.__path__ = []
    a2a_types.AgentSkill = lambda **kw: types.SimpleNamespace(**kw)
    server = types.ModuleType("strands.multiagent.a2a")
    server.A2AServer = lambda **kw: types.SimpleNamespace(to_fastapi_app=FastAPI)
    monkeypatch.setitem(sys.modules, "a2a", package)
    monkeypatch.setitem(sys.modules, "a2a.types", a2a_types)
    monkeypatch.setitem(sys.modules, "strands.multiagent.a2a", server)
    monkeypatch.setattr(strands_multiagent, "a2a", server, raising=False)
    code, _ = _generate_code(_spec(long_term, protocol="a2a"))
    module = _load(code, "mem_a2a", tmp_path, monkeypatch, memory_id)
    model = EchoModel()
    monkeypatch.setattr(module, "MODEL_ID", model)
    return module, model, lambda prompt: module.agent_factory(SESSION)(prompt)


STRANDS = {"http": _strands_http, "a2a": _strands_a2a}


def _texts(messages: list[dict]) -> list[str]:
    return [part["text"] for m in messages for part in m["content"] if "text" in part]


@pytest.mark.parametrize("protocol", STRANDS)
@pytest.mark.parametrize("memory_id", [SHARED, PINNED])
def test_strands_long_term_off_skips_extraction_and_keeps_the_conversation(
    protocol, memory_id, memory, tmp_path, monkeypatch
):
    _, model, turn = STRANDS[protocol](False, tmp_path, monkeypatch, memory_id)
    turn("I am on the platform team.")
    # a second request builds the agent again, as after the Runtime session was reclaimed
    turn("Which team am I on?")

    assert "I am on the platform team." in _texts(model.seen[-1])
    assert memory.events
    assert {e["memoryId"] for e in memory.events} == {memory_id}
    assert {e.get("extractionMode") for e in memory.events} == {"SKIP"}
    assert memory.retrievals == []


@pytest.mark.parametrize("protocol", STRANDS)
def test_strands_long_term_on_is_extracted_as_before(protocol, memory, tmp_path, monkeypatch):
    _, model, turn = STRANDS[protocol](True, tmp_path, monkeypatch, SHARED)
    turn("I am on the platform team.")
    turn("Which team am I on?")

    assert "I am on the platform team." in _texts(model.seen[-1])
    assert memory.events
    assert not any("extractionMode" in e for e in memory.events)


@pytest.mark.parametrize("long_term", [True, False])
def test_strands_http_reads_long_term_records_only_when_on(
    long_term, memory, tmp_path, monkeypatch
):
    module, _, _ = _strands_http(long_term, tmp_path, monkeypatch, SHARED)

    known = module.recall_context(ACTOR, "What do I prefer?")

    namespaces = [r["namespace"] for r in memory.retrievals]
    if long_term:
        assert "prefers tables" in known
        assert namespaces == [f"/preferences/{ACTOR}", f"/facts/{ACTOR}"]
    else:
        assert (known, namespaces) == ("", [])


@pytest.mark.parametrize("memory_id", [SHARED, PINNED])
@pytest.mark.parametrize("long_term", [True, False])
def test_claude_sdk_container(long_term, memory_id, memory, tmp_path, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_MEMORY_ID", memory_id)
    module = _import_rendered(
        _spec(long_term, method="container"), tmp_path, monkeypatch, "mem_sdk")

    assert module._create_memory(ACTOR, SESSION).save_turn("I am on the platform team.", "noted")
    context = module._create_memory(ACTOR, SESSION).context_for("Which team am I on?")

    assert "I am on the platform team." in context  # this conversation, restored
    assert [e["memoryId"] for e in memory.events] == [memory_id]
    assert ("prefers tables" in context) is long_term
    assert bool(memory.retrievals) is long_term
    assert memory.events[0].get("extractionMode") == (None if long_term else "SKIP")


# --------------------------------------------------------------------------- #
# Harness: AgentCore writes the turns, so "off" means no memory unless the agent
# names its own (`memory_ownership.without_default_memory`)
# --------------------------------------------------------------------------- #

SHARED_ARN = f"arn:aws:bedrock-agentcore:us-west-2:111122223333:memory/{SHARED}"
OFF = {"short_term": True, "long_term": False}
ON = {"short_term": True, "long_term": True}
DISABLED = {"disabled": {}}


@pytest.fixture
def ledger(client, monkeypatch):
    set_default_resources({"memory_id": SHARED, "memory_arn": SHARED_ARN})
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    return client


def _body(name: str, memory: dict | None, method: str = "harness") -> dict:
    body = {"name": name, "method": method, "system_prompt": "Be brief."}
    return body if memory is None else {**body, "memory": memory}


def _row(name: str, memory: dict, **kw) -> str:
    db = SessionLocal()
    row = Agent(**{"workspace_id": DEFAULT_WORKSPACE_ID, "name": name, "method": "harness",
                   "status": "active", "resource_id": f"{name}-1",
                   "spec": AgentSpec(**_body(name, memory)).model_dump(), **kw})
    db.add(row)
    db.commit()
    agent_id = row.id
    db.close()
    return agent_id


def _deployed(agent_id: str) -> tuple[dict, list[str]]:
    """What the deploy job sends for the stored agent: the harness's memory member and
    the memories its execution role may use."""
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    workspace = context_for_workspace(agent.workspace_id)
    spec = harness_deployer._with_dedicated_memory(agent, AgentSpec(**agent.spec), workspace)
    db.close()
    params = harness_deployer._build_live_params(spec, workspace)
    policy = agent_iam.policy_document(
        spec, agent_iam.role_context(workspace), system_preset=bool(agent.system_key))
    granted = [s["Resource"] for s in policy["Statement"] if s["Sid"] == "AgentCoreMemory"]
    return params["memory"], granted


def _create(client, name: str, memory: dict | None) -> dict:
    res = client.post("/api/agents", json=_body(name, memory))
    assert res.status_code == 202, res.text
    return res.json()["agent"]


@pytest.mark.parametrize("memory", [OFF, None, {"short_term": True}])
def test_a_new_harness_with_long_term_off_gets_no_memory(ledger, memory):
    agent = _create(ledger, "h-off", memory)
    assert agent["spec"]["memory"] == {"short_term": False, "long_term": False, "memory_id": None}
    assert _deployed(agent["id"]) == (DISABLED, [])


def test_a_new_harness_with_long_term_on_keeps_the_shared_memory(ledger):
    agent = _create(ledger, "h-on", ON)
    assert agent["spec"]["memory"] == {**ON, "memory_id": None}
    memory, granted = _deployed(agent["id"])
    assert memory == {"agentCoreMemoryConfiguration": {"arn": SHARED_ARN}}
    assert [arn.rsplit("/", 1)[1] for arn in granted] == [SHARED]


def test_a_new_harness_with_long_term_off_keeps_its_session_only_memory(ledger, monkeypatch):
    db = SessionLocal()
    db.add(ManagedMemory(workspace_id=DEFAULT_WORKSPACE_ID, memory_id=PINNED, origin="created"))
    db.commit()
    db.close()
    control = types.SimpleNamespace(
        get_memory=lambda memoryId: {"memory": {"status": "ACTIVE", "strategies": []}})
    monkeypatch.setattr(memory_ownership, "control_client", lambda ws: control)

    agent = _create(ledger, "h-pinned", {**OFF, "memory_id": PINNED})
    assert agent["spec"]["memory"] == {**OFF, "memory_id": PINNED}
    memory, granted = _deployed(agent["id"])
    assert memory["agentCoreMemoryConfiguration"]["arn"].endswith(f"memory/{PINNED}")
    assert [arn.rsplit("/", 1)[1] for arn in granted] == [PINNED]


def test_the_other_methods_keep_their_session_memory(ledger):
    res = ledger.post("/api/agents", json=_body("z-off", OFF, "zip_runtime"))
    assert res.json()["agent"]["spec"]["memory"] == {**OFF, "memory_id": None}


def test_an_existing_harness_changes_only_when_it_is_redeployed_and_rolls_back(ledger):
    """An agent (and a snapshot) from before this rule stores ``short_term: true``."""
    agent_id = _row("h-old", OFF)
    db = SessionLocal()
    seq = record_snapshot(db, db.get(Agent, agent_id)).seq
    db.commit()
    db.close()
    shared = {"agentCoreMemoryConfiguration": {"arn": SHARED_ARN}}
    assert _deployed(agent_id)[0] == shared

    res = ledger.post(f"/api/agents/{agent_id}/redeploy", json=_body("h-old", OFF))
    assert res.status_code == 202, res.text
    assert _deployed(agent_id) == (DISABLED, [])

    db = SessionLocal()
    db.get(Agent, agent_id).status = "active"
    db.commit()
    db.close()
    res = ledger.post(f"/api/agents/{agent_id}/snapshots/{seq}/rollback")
    assert res.status_code == 202, res.text
    assert _deployed(agent_id)[0] == shared


def test_an_agent_stored_before_the_flag_existed_keeps_its_memory(ledger):
    """The console reads a missing flag as on; a publish that does not name it agrees."""
    base = {"name": "h-legacy", "method": "harness", "model_id": "m", "system_prompt": "Hi."}
    shared = {"agentCoreMemoryConfiguration": {"arn": SHARED_ARN}}
    agent_id = _row("h-legacy", OFF, spec={**base, "memory": {"short_term": True}})
    res = ledger.post(f"/api/agents/{agent_id}/redeploy", json=_body("h-legacy", None))
    assert res.json()["agent"]["spec"]["memory"] == {**ON, "memory_id": None}
    assert _deployed(agent_id)[0] == shared

    # a promotion or a migration publishes the stored spec itself
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    agent.spec = base
    create_deployment(db, agent, mode="update")
    assert agent.spec["memory"] == ON
    db.close()
    assert _deployed(agent_id)[0] == shared


def _deploy_log(agent_id: str, **kw) -> str:
    db = SessionLocal()
    agent = db.get(Agent, agent_id)
    register_method(agent.method, {})
    _, job = create_deployment(db, agent, mode="update", **kw)
    job_id = job.id
    db.close()
    execute_deploy_job(job_id)
    db = SessionLocal()
    log = db.get(Job, job_id).log or ""
    db.close()
    return log


def test_a_rolled_back_harness_says_that_it_still_extracts(ledger):
    said = "long-term records are still extracted"
    agent_id = _row("h-log", OFF, method="fake_harness", spec=_body("h-log", OFF))
    assert said in _deploy_log(agent_id, keep_memory=True)
    assert said not in _deploy_log(agent_id)


def test_the_greenlight_steward_keeps_its_own_memory(ledger):
    """It stores the very flags the rule is about; its memory is added by the deploy job."""
    own = "launchpad_greenlight_memory-abcdefghij"
    arn = f"arn:aws:bedrock-agentcore:us-west-2:111122223333:memory/{own}"
    set_default_resources({"memory_id": SHARED, "memory_arn": SHARED_ARN,
                           steward_memory.ID_KEY: own, steward_memory.ARN_KEY: arn})
    preset = presets.GREENLIGHT_STEWARD
    spec = presets.build_spec(preset, "b", preset.default_options()).model_dump()
    assert spec["memory"] == {**OFF, "memory_id": None}
    agent_id = _row("steward", OFF, system_key=preset.key, spec=spec)

    for mode in ("create", "update"):
        db = SessionLocal()
        create_deployment(db, db.get(Agent, agent_id), mode=mode)
        assert db.get(Agent, agent_id).spec["memory"] == {**OFF, "memory_id": None}
        db.close()
        memory, granted = _deployed(agent_id)
        assert memory["agentCoreMemoryConfiguration"]["arn"].endswith(f"memory/{own}")
        assert [g.rsplit("/", 1)[1] for g in granted] == [own]


def test_the_platforms_own_presets_and_templates():
    from app.services import agent_templates

    architect = presets.build_spec(presets.ARCHITECT, "b", presets.ARCHITECT.default_options())
    assert not (architect.memory.short_term or architect.memory.long_term)
    harness = {
        t.key: t.memory_long_term for t in agent_templates.TEMPLATES if t.method == "harness"}
    assert harness == {"hr-policy-qa": True, "it-service-desk": True, "blank": False}


@pytest.mark.parametrize(("memory", "wired"), [
    ({**OFF, "memory_id": PINNED}, PINNED), (ON, SHARED),
    ({"short_term": False, "long_term": False}, None),
])
def test_a_converted_harness_writes_to_the_agents_memory_or_none(memory, wired):
    """Its exported code reads the memory id from a variable of its own."""
    key = "MEMORY_MEMORY_LAUNCHPAD_MEMORY_ABC_ID"
    spec = AgentSpec(**_body("twin", memory, "zip_runtime"), code_bundle={"main.py": "x"},
                     env={key: SHARED})
    env = runtime_environment(spec, {"memory_id": SHARED})
    assert (env.get(key), env.get("LAUNCHPAD_MEMORY_ID")) == (wired, wired)


# --------------------------------------------------------------------------- #
# What the console reads back from an agent without memory
# --------------------------------------------------------------------------- #

NOT_FOUND = ClientError(
    {"Error": {"Code": "ResourceNotFoundException", "Message": "no such actor"}}, "ListEvents")


def _unknown_actor(*args, **kwargs):
    raise NOT_FOUND


@pytest.fixture
def no_memory_agent(ledger, monkeypatch):
    agent_id = _row("h-none", {"short_term": False, "long_term": False},
                    arn="arn:aws:bedrock-agentcore:us-west-2:111122223333:harness/h_none-1")
    monkeypatch.setattr(memory_service, "list_events", _unknown_actor)
    monkeypatch.setattr(memory_service, "list_records", lambda *a, **k: [])
    return agent_id


def test_chat_history_and_transcript_come_from_the_ledger(ledger, no_memory_agent):
    agent_id, session = no_memory_agent, "c" * 40
    track_session(DEFAULT_WORKSPACE_ID, agent_id, session, "river", "hello")
    for role, text in (("user", "hello"), ("agent", "hi there"), ("user", "and now?"),
                       ("agent", "still here")):
        save_message(DEFAULT_WORKSPACE_ID, agent_id, session, role, text)

    listed = ledger.get(f"/api/chat/{agent_id}/sessions").json()["sessions"]
    assert [s["session_id"] for s in listed] == [session]
    history = ledger.get(f"/api/chat/{agent_id}/history", params={"session_id": session}).json()
    assert [m["text"] for m in history["messages"]] == [
        "hello", "hi there", "and now?", "still here"]
    rail = ledger.get(f"/api/chat/{agent_id}/memory", params={"session_id": session})
    assert rail.status_code == 200, rail.text
    assert (rail.json()["event_count"], rail.json()["records"]) == (0, [])

    db = SessionLocal()
    transcript = obs.session_transcript(db, session, context_for_workspace(DEFAULT_WORKSPACE_ID))
    db.close()
    assert (transcript["available"], transcript["origin"]) == (True, "ledger")
    assert [t["text"] for t in transcript["turns"]] == [
        "hello", "hi there", "and now?", "still here"]


def test_the_memory_rail_still_reports_an_error_for_an_agent_with_memory(ledger, monkeypatch):
    agent_id = _row("h-with", ON)
    monkeypatch.setattr(memory_service, "list_events", _unknown_actor)
    res = ledger.get(f"/api/chat/{agent_id}/memory", params={"session_id": "c" * 40})
    assert res.status_code == 404


def test_an_evaluated_harness_without_memory_reads_back_from_content_logs(
    ledger, no_memory_agent, monkeypatch
):
    session = "e" * 40
    db = SessionLocal()
    db.add(EvalRun(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=no_memory_agent,
                   agent_name="h-none", mode="evaluators", evaluators=[], status="completed",
                   session_ids=[session], created_at=datetime(2026, 12, 1)))
    db.commit()
    read = []

    def content_logs(log_group, session_id, started_at, workspace=None, **kw):
        read.append((log_group, session_id))
        return [{"role": "USER", "text": "q", "at": "1"},
                {"role": "ASSISTANT", "text": "a", "at": "2"}]

    monkeypatch.setattr(obs, "eval_turns_from_content_logs", content_logs)
    monkeypatch.setattr(obs, "_eval_content_log_group", lambda agent, ws: "/aws/harness-DEFAULT")
    transcript = obs.session_transcript(db, session, context_for_workspace(DEFAULT_WORKSPACE_ID))
    db.close()
    assert (transcript["available"], transcript["origin"]) == (True, "logs")
    assert [t["text"] for t in transcript["turns"]] == ["q", "a"]
    assert read == [("/aws/harness-DEFAULT", session)]


def test_every_turn_of_a_conversation_goes_to_the_same_runtime_session(
    ledger, no_memory_agent, monkeypatch
):
    """The Runtime session is what remembers: a follow-up, also one long after the idle
    time (AgentCore then starts a new environment), names the session of the first turn."""
    calls = []

    class Data:
        def invoke_harness(self, **kwargs):
            calls.append(kwargs)
            return {"stream": [
                {"contentBlockDelta": {"contentBlockIndex": 0, "delta": {"text": "ok"}}},
                {"messageStop": {"stopReason": "end_turn"}},
            ]}

    monkeypatch.setattr(chat_service, "data_client", lambda *a, **k: Data())
    first = ledger.post(f"/api/chat/{no_memory_agent}", json={"prompt": "My ticket is 42."})
    session = calls[0]["runtimeSessionId"]
    again = ledger.post(f"/api/chat/{no_memory_agent}",
                        json={"prompt": "Which ticket?", "session_id": session})
    assert (first.status_code, again.status_code) == (200, 200)
    assert "event: error" not in first.text + again.text
    assert [c["runtimeSessionId"] for c in calls] == [session, session]
    assert not any("memory" in c for c in calls)
    history = ledger.get(
        f"/api/chat/{no_memory_agent}/history", params={"session_id": session}).json()
    assert [m["text"] for m in history["messages"]] == [
        "My ticket is 42.", "ok", "Which ticket?", "ok"]
