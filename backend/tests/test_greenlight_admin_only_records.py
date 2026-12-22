"""``greenlight_steward.admin_only``: the records that quote the preset's conversations.

Feedback, issues, evaluation runs and results, online evaluation and datasets are rows of
their own (``services/withheld``): each reads as missing to a member and unchanged to an
administrator, while the same kinds of record about another agent stay.

Hermetic: every AWS read is replaced.
"""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.evaluation import online, pipeline_routers, recommendations, service
from app.evaluation import routers as eval_routers
from app.evaluation.models import EvalDataset, EvalPipeline, EvalRun, OnlineEvalConfig
from app.models.dlc import AdmissionCandidate, AnnotationTask, CalibrationRecord
from app.models.ledger import Agent, ChatFeedback, ChatMessage, ChatSession
from app.models.selfservice import Issue
from app.services import aws_clients
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_admin_only import (  # noqa: F401
    HEADERS,
    OWN_GROUP,
    OWN_SERVICE,
    OWN_SESSION,
    SECRET,
    STEWARD_GROUP,
    STEWARD_SERVICE,
    VALID,
    _setting,
    member,
)
from tests.test_greenlight_isolation import STEWARD_SESSION, preset  # noqa: F401
from tests.test_route_policy import admin_session, gated_app, member_session  # noqa: F401

CHAT = "chat-session-" + "4" * 30
GONE = "gone-session-" + "5" * 30  # a conversation the ledger no longer knows
HELD_RUNS = ("r-preset", "r-logs", "r-dataset", "r-orphan")
HELD_DATASETS = ("ds-chat", "ds-conversation", "ds-gone", "ds-group", "ds-legacy")


def _item(n, **meta):
    return {"scenario_id": f"s{n}", "turns": [{"input": SECRET}], "metadata": meta}


def _run(run_id, agent_id, **fields):
    return EvalRun(id=run_id, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                   agent_name="a", mode="evaluators", evaluators=["Builtin.Helpfulness"],
                   status="completed", name=run_id, **fields)


@pytest.fixture
def records(member, preset, monkeypatch):  # noqa: F811
    """One of every record, about the preset and about the member's own agent."""
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            own = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="hrbot", method="zip_runtime",
                        status="active", spec={}, resource_id="hrbot-abc123")
            db.add(own)
            db.flush()
            for agent_id, sid, said, issue_id in (
                    (preset, CHAT, SECRET, "iss-preset"),
                    (own.id, OWN_SESSION, "leave days?", "iss-own")):
                db.add(ChatSession(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                                   session_id=sid, actor_id="a"))
                for role in ("user", "agent"):
                    db.add(ChatMessage(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                                       session_id=sid, role=role, text=said))
                    db.flush()
                answer = db.query(ChatMessage).filter_by(session_id=sid, role="agent").one()
                db.add(ChatFeedback(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                                    session_id=sid, message_id=answer.id, verdict="down",
                                    actor="admin", source="console"))
                db.add(Issue(id=issue_id, workspace_id=DEFAULT_WORKSPACE_ID,
                             agent_id=agent_id, kind="manual", session_id=sid,
                             message_id=answer.id + 1000, question=said, answer=said,
                             opened_by="admin"))
                db.add(AdmissionCandidate(
                    id=f"cand-{issue_id}", workspace_id=DEFAULT_WORKSPACE_ID,
                    agent_id=agent_id, source="issue", source_ref=issue_id, session_id=sid,
                    question=said, redaction={"status": "clean"}))
                db.add(AnnotationTask(
                    id=f"task-{issue_id}", workspace_id=DEFAULT_WORKSPACE_ID,
                    agent_id=agent_id, items=[{"ref": "1", "session_id": sid, "input": said}]))
            for ds_id, items, kind in (
                    ("ds-chat", [_item(1, source="trace", session_id=CHAT)], "predefined"),
                    ("ds-conversation",
                     [_item(1, source="trace", session_id=STEWARD_SESSION)], "predefined"),
                    ("ds-gone", [_item(1, session_id=GONE, agent="greenlight-steward")],
                     "predefined"),
                    ("ds-group", [_item(1, source="logs", session_id=GONE,
                                        log_group=STEWARD_GROUP)], "predefined"),
                    ("ds-legacy", [{"prompt": SECRET, "metadata": {"session_id": CHAT}}],
                     "legacy"),
                    ("ds-own", [_item(1, session_id=OWN_SESSION, agent="hrbot")],
                     "predefined")):
                db.add(EvalDataset(id=ds_id, workspace_id=DEFAULT_WORKSPACE_ID, name=ds_id,
                                   locale="en", items=items, kind=kind,
                                   cloud={"dataset_id": f"cloud-{ds_id}"}))
            db.add(_run("r-preset", preset, session_ids=[STEWARD_SESSION]))
            db.add(_run("r-logs", "", log_source={"service_name": STEWARD_SERVICE,
                                                  "log_group_names": [STEWARD_GROUP]}))
            db.add(_run("r-dataset", own.id, dataset_id="ds-chat"))
            # its dataset was deleted; the replay still names the scenario it ran
            db.add(_run("r-orphan", own.id, dataset_id="ds-deleted", scenario_map={
                "x" * 40: {"scenario_id": f"trace-{CHAT}"[:54]}}))
            db.add(_run("r-own", own.id, session_ids=[OWN_SESSION]))
            db.add(_run("r-own-logs", "", log_source={"service_name": OWN_SERVICE,
                                                      "log_group_names": [OWN_GROUP]}))
            db.add(OnlineEvalConfig(
                config_id="cfg-preset", workspace_id=DEFAULT_WORKSPACE_ID, agent_id=preset,
                agent_name="greenlight-steward", name="preset_cfg",
                log_group=STEWARD_GROUP, service_name=STEWARD_SERVICE, config_arn="arn:p"))
            db.add(OnlineEvalConfig(
                config_id="cfg-own", workspace_id=DEFAULT_WORKSPACE_ID, agent_id=own.id,
                agent_name="hrbot", name="own_cfg", log_group=OWN_GROUP,
                service_name=OWN_SERVICE, config_arn="arn:o"))
            db.commit()
            own_id = own.id
    finally:
        db.close()

    def aws_config(_control, *, config_id):
        group, svc = ((OWN_GROUP, OWN_SERVICE) if config_id == "cfg-own"
                      else (STEWARD_GROUP, STEWARD_SERVICE))
        return {"onlineEvaluationConfigId": config_id,
                "onlineEvaluationConfigName": config_id.replace("-", "_"),
                "dataSourceConfig": {"cloudWatchLogs": {"logGroupNames": [group],
                                                        "serviceNames": [svc]}}}

    monkeypatch.setattr(online.ac, "get_online_eval_config", aws_config)
    monkeypatch.setattr(online.ac, "list_online_eval_configs", lambda *a, **k: [
        {"onlineEvaluationConfigId": c, "onlineEvaluationConfigName": c.replace("-", "_")}
        for c in ("cfg-preset", "cfg-external", "cfg-own")])
    monkeypatch.setattr(online, "results", lambda *a, **k: {"recent": [SECRET]})
    monkeypatch.setattr(service, "run_results", lambda run, **k: {"explanation": SECRET})
    monkeypatch.setattr(eval_routers, "batch_findings", lambda *a, **k: {"findings": [SECRET]})
    monkeypatch.setattr(recommendations, "list_for_run", lambda *a: [])
    monkeypatch.setattr(recommendations, "resolve_inputs", lambda *a, **k: {"source": "spec"})
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: SimpleNamespace())
    return SimpleNamespace(preset=preset, own=own_id)


def _get(client, url, **kwargs):
    r = client.get(url, headers=HEADERS, **kwargs)
    assert r.status_code == 200, f"{url}: {r.text}"
    return r.json()


def _status(client, method, url, **kwargs):
    return client.request(method, url, headers=HEADERS, **kwargs).status_code


def _listed(client):
    """What each list and count shows."""
    feedback = _get(client, "/api/feedback")
    issues = _get(client, "/api/issues")
    return {
        "feedback": (feedback["counts"]["down"], sorted(feedback["down_session_ids"])),
        "issues": (issues["summary"]["total"], sorted(i["id"] for i in issues["items"])),
        "runs": sorted(r["id"] for r in _get(client, "/api/eval/runs")["runs"]),
        "total": _get(client, "/api/eval/runs")["total"],
        "datasets": sorted(d["id"] for d in _get(client, "/api/eval/datasets")["datasets"]),
        "online": sorted(c["config_id"] for c in _get(client, "/api/eval/online")["configs"]),
        "candidates": sorted(
            c["id"] for c in _get(client, "/api/admission")["candidates"]),
        "tasks": sorted(t["id"] for t in _get(client, "/api/annotation-tasks")["tasks"]),
    }


OWN_ONLY = {
    "feedback": (1, [OWN_SESSION]),
    "issues": (1, ["iss-own"]),
    "runs": ["r-own", "r-own-logs"],
    "total": 2,
    "datasets": ["ds-own"],
    "online": ["cfg-own"],
    "candidates": ["cand-iss-own"],
    "tasks": ["task-iss-own"],
}
EVERYTHING = {
    "feedback": (2, sorted([CHAT, OWN_SESSION])),
    "issues": (2, ["iss-own", "iss-preset"]),
    "runs": sorted([*HELD_RUNS, "r-own", "r-own-logs"]),
    "total": 6,
    "datasets": sorted([*HELD_DATASETS, "ds-own"]),
    "online": ["cfg-external", "cfg-own", "cfg-preset"],
    "candidates": ["cand-iss-own", "cand-iss-preset"],
    "tasks": ["task-iss-own", "task-iss-preset"],
}


def test_a_member_is_listed_no_record_of_the_preset(member, records,  # noqa: F811
                                                    monkeypatch):
    _setting(monkeypatch, VALID)
    assert _listed(member) == OWN_ONLY


def test_an_administrator_is_listed_every_record(admin_session, records,  # noqa: F811
                                                 monkeypatch):
    _setting(monkeypatch, VALID)
    assert _listed(admin_session) == EVERYTHING


def test_without_admin_only_a_member_is_listed_every_record(member, records,  # noqa: F811
                                                            monkeypatch):
    _setting(monkeypatch, {"plugin_dir": "/opt/greenlight"})
    assert _listed(member) == EVERYTHING


def _by_id(preset_id):
    """Every route that names one of the preset's records."""
    routes = [
        ("GET", "/api/issues/iss-preset", None),
        ("POST", "/api/issues/iss-preset/resolve", {"status": "fixed"}),
        ("POST", "/api/issues/iss-preset/reopen", {}),
        ("POST", "/api/issues/iss-preset/fixes", {"action": "kb"}),
        ("POST", "/api/issues", {"agent_id": preset_id, "session_id": CHAT, "message_id": 2}),
        ("GET", "/api/eval/online/cfg-preset", None),
        ("GET", "/api/eval/online/cfg-preset/results", None),
        ("GET", "/api/eval/online/cfg-preset/reports", None),
        ("GET", "/api/eval/online/cfg-external", None),
        ("GET", "/api/eval/online/cfg-external/results", None),
        ("GET", "/api/admission/cand-iss-preset", None),
        ("GET", "/api/annotation-tasks/task-iss-preset", None),
    ]
    for run_id in HELD_RUNS:
        base = f"/api/eval/runs/{run_id}"
        routes += [("GET", base, None), ("GET", f"{base}/results", None),
                   ("GET", f"{base}/findings", None),
                   ("GET", f"{base}/recommendations", None),
                   ("GET", f"{base}/recommendation-inputs", None),
                   ("POST", f"{base}/recommendations", {"kinds": ["system_prompt"]}),
                   ("POST", f"{base}/rerun", {}),
                   ("GET", f"{base}/criteria", None), ("GET", f"{base}/cost", None),
                   ("GET", f"/api/calibration/run-criteria/{run_id}", None),
                   ("GET", f"/api/eval/runs/compare-pair?a=r-own&b={run_id}", None),
                   ("GET", f"/api/eval/runs/compare?runs=r-own,{run_id}", None)]
    for ds_id in HELD_DATASETS:
        base = f"/api/eval/datasets/{ds_id}"
        routes += [("PUT", base, {"name": "x", "items": [{"prompt": "p"}]}),
                   ("DELETE", base, None), ("POST", f"{base}/sync-to-aws", None),
                   ("GET", f"/api/eval/datasets/cloud/cloud-{ds_id}", None)]
    return routes


def test_a_member_reads_no_record_of_the_preset_by_id(member, records,  # noqa: F811
                                                      monkeypatch):
    _setting(monkeypatch, VALID)
    answers = {}
    for method, url, body in _by_id(records.preset):
        r = member.request(method, url, headers=HEADERS, json=body)
        if r.status_code != 404 or SECRET in r.text:
            answers[f"{method} {url}"] = (r.status_code, r.text[:200])
    assert answers == {}
    assert _get(member, "/api/eval/run-costs", params={"runs": "r-preset,r-dataset"}) in (
        {}, {"costs": {}})


def test_an_administrator_reads_them(admin_session, records, monkeypatch):  # noqa: F811
    _setting(monkeypatch, VALID)
    for url in ("/api/issues/iss-preset", "/api/eval/online/cfg-preset",
                "/api/eval/online/cfg-preset/results", "/api/admission/cand-iss-preset",
                "/api/annotation-tasks/task-iss-preset",
                *[f"/api/eval/runs/{r}" for r in HELD_RUNS],
                *[f"/api/eval/runs/{r}/results" for r in HELD_RUNS]):
        _get(admin_session, url)


def test_a_member_reads_their_own_as_before(member, records, monkeypatch):  # noqa: F811
    _setting(monkeypatch, VALID)
    for url in ("/api/issues/iss-own", "/api/eval/online/cfg-own",
                "/api/eval/online/cfg-own/results", "/api/admission/cand-iss-own",
                "/api/annotation-tasks/task-iss-own", "/api/eval/runs/r-own",
                "/api/eval/runs/r-own/results", "/api/eval/runs/r-own-logs/results",
                "/api/eval/runs/r-own/recommendations"):
        _get(member, url)


@pytest.mark.parametrize("who, opened", [("member", 1), ("admin_session", 2)])
def test_syncing_the_issue_box(request, records, monkeypatch, who, opened):
    _setting(monkeypatch, VALID)
    client = request.getfixturevalue(who)
    db = SessionLocal()
    try:
        with project_context(None):
            db.query(Issue).delete()
            db.commit()
    finally:
        db.close()
    r = client.post("/api/issues/sync", headers=HEADERS)
    assert r.json() == {"opened": opened}, r.text
    assert (SECRET in client.get("/api/issues", headers=HEADERS).text) == (who != "member")


def test_a_member_starts_nothing_from_the_presets_records(member, records,  # noqa: F811
                                                          monkeypatch):
    _setting(monkeypatch, VALID)
    for body in ({"agent_id": records.own, "dataset_id": "ds-chat"},
                 {"agent_id": records.own, "cloud_dataset_id": "cloud-ds-chat"}):
        r = member.post("/api/eval/runs", headers=HEADERS,
                        json={**body, "evaluators": ["Builtin.Helpfulness"]})
        assert r.status_code == 404, r.text
    assert _status(member, "POST", "/api/annotation-tasks",
                   json={"run_id": "r-preset", "criterion_key": "k",
                         "annotators": ["a", "b"]}) == 404


@pytest.mark.parametrize("kind", ["legacy", "predefined"])
@pytest.mark.parametrize("source", ["traces", "logs"])
def test_an_administrators_extraction_from_the_preset_stays_withheld(
        admin_session, member, preset, monkeypatch, kind, source):  # noqa: F811
    """A prompt item keeps no provenance of its own; one taken from the preset records it."""
    _setting(monkeypatch, VALID)
    turns = [{"role": "user", "text": SECRET}, {"role": "assistant", "text": "ok"}]
    monkeypatch.setattr(pipeline_routers.observability, "get_session", lambda *a, **k: {
        "summary": {"agent": "greenlight-steward"}, "traces": [],
        "transcript": {"available": True, "turns": turns}})
    monkeypatch.setattr(pipeline_routers.observability, "list_sessions", lambda *a, **k: {
        "sessions": [{"session_id": GONE, "agent": "greenlight-steward"}]})
    monkeypatch.setattr(pipeline_routers, "_convert_logs", lambda *a: ([], False, {
        "sessions": [{"session_id": GONE, "turns": turns, "log_group": STEWARD_GROUP}],
        "events": 1, "parsed": 1, "failed": {}, "sessions_found": 1, "withheld": 0}))
    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())
    monkeypatch.setattr(aws_clients, "client", lambda *a, **k: SimpleNamespace())
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            db.add(EvalDataset(id="ds-to", workspace_id=DEFAULT_WORKSPACE_ID, name="to",
                               locale="en", items=[], kind=kind))
            db.commit()
    finally:
        db.close()
    created = admin_session.post("/api/eval/pipelines", headers=HEADERS, json={
        "name": "p", "output": {"dataset_id": "ds-to"},
        "source": {"type": source, "log_groups": [STEWARD_GROUP]}})
    assert created.status_code == 201, created.text
    url = f"/api/eval/pipelines/{created.json()['id']}"
    admin_session.post(f"{url}/run", headers=HEADERS)
    last = _get(admin_session, url)["last_run"]
    assert last["added"] == 1, last
    assert [d["id"] for d in _get(admin_session, "/api/eval/datasets")["datasets"]] == ["ds-to"]
    assert _get(member, "/api/eval/datasets")["datasets"] == []
    # nor is the member's own run of the pipeline let into the withheld dataset
    assert _status(member, "POST", f"{url}/run") == 404


# ─── calibration history: it quotes a labelling task's samples ───────────────
UNSET = None
ADMIN_ONLY_OFF = {"plugin_dir": "/opt/greenlight"}


@pytest.fixture
def calibrations(records):
    """A verdict over the preset's samples (its own task, and one of a log-source run
    over it, which has no agent) and one over the member's own agent, newest first."""
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            db.add(AnnotationTask(
                id="task-logs", workspace_id=DEFAULT_WORKSPACE_ID, agent_id=None,
                run_id="r-logs", status="closed",
                items=[{"ref": "1", "session_id": GONE, "input": SECRET}]))
            for n, (task_id, agent_id, said) in enumerate((
                    ("task-iss-preset", records.preset, SECRET),
                    ("task-logs", None, SECRET),
                    ("task-iss-own", records.own, "leave days?"))):
                db.add(CalibrationRecord(
                    id=f"cal-{task_id}", workspace_id=DEFAULT_WORKSPACE_ID,
                    agent_id=agent_id, task_id=task_id, criterion_key="k1", n=20,
                    verdict="not_aligned" if said == SECRET else "aligned",
                    disagreements=[{"ref": "1", "input": said, "answer": said,
                                    "judge_explanation": said}],
                    decided_at=datetime(2026, 12, 20 - n, tzinfo=UTC)))
            db.commit()
    finally:
        db.close()
    return records


ALL_CALIBRATIONS = ["cal-task-iss-preset", "cal-task-logs", "cal-task-iss-own"]


def test_a_member_reads_no_calibration_over_the_preset(member, calibrations,  # noqa: F811
                                                       monkeypatch):
    _setting(monkeypatch, VALID)
    r = member.get("/api/calibration/k1", headers=HEADERS)
    assert r.status_code == 200 and SECRET not in r.text, r.text
    body = r.json()
    assert [x["id"] for x in body["records"]] == ["cal-task-iss-own"]
    assert body["status"]["record_id"] == "cal-task-iss-own"  # not a withheld verdict's
    of_preset = member.get("/api/calibration/k1", headers=HEADERS,
                           params={"agent_id": calibrations.preset}).json()
    assert of_preset["records"] == []
    assert of_preset["status"] == {"calibrated": False, "reason": "never_calibrated"}


@pytest.mark.parametrize("who, setting", [
    ("admin_session", VALID), ("admin_session", UNSET),
    ("member", UNSET), ("member", ADMIN_ONLY_OFF),
])
def test_calibration_history_is_whole_for_everyone_else(request, calibrations, monkeypatch,
                                                        who, setting):
    _setting(monkeypatch, setting)
    body = _get(request.getfixturevalue(who), "/api/calibration/k1")
    assert [x["id"] for x in body["records"]] == ALL_CALIBRATIONS


# ─── a saved pipeline's last run names the sessions it skipped ───────────────


@pytest.fixture
def pipeline(records):
    """An administrator's pipeline whose last run skipped one session of each kind."""
    skipped = [{"session_id": s, "reason": "no_exchange"}
               for s in (STEWARD_SESSION, CHAT, OWN_SESSION)]
    ids = [STEWARD_SESSION, CHAT, OWN_SESSION]
    db = SessionLocal()
    try:
        with project_context(TEST_PROJECT):
            db.add(EvalPipeline(
                id="pipe-admin", workspace_id=DEFAULT_WORKSPACE_ID, name="p",
                status="succeeded",
                config={"source": {"type": "traces"}, "processing": {},
                        "output": {"dataset_name": "d"}},
                last_run={
                    "at": "2026-12-22T00:00:00+00:00", "scanned": 3, "matched": 3,
                    "added": 0, "skipped": [*skipped, {"session_id": "", "reason": "duplicate"}],
                    "dataset_id": None, "error": None,
                    # an AgentCore generation records the ids it sent as well
                    "generation": {
                        "session_ids": ids,
                        "request": {"source": {"selection": {"identifiers": {
                            "sessionIds": ids}}}},
                        "error_details": [{"code": "X", "session_ids": ids}]},
                }))
            db.commit()
    finally:
        db.close()


def _last_runs(client):
    listed = _get(client, "/api/eval/pipelines")["pipelines"]
    return [listed[0]["last_run"], _get(client, "/api/eval/pipelines/pipe-admin")["last_run"]]


def test_a_member_is_shown_no_hidden_session_of_a_pipeline_run(
        member, pipeline, monkeypatch):  # noqa: F811
    _setting(monkeypatch, VALID)
    for last in _last_runs(member):
        assert [s["session_id"] for s in last["skipped"]] == [OWN_SESSION, ""]
        assert STEWARD_SESSION not in str(last) and CHAT not in str(last)
        assert last["generation"]["session_ids"] == [OWN_SESSION]
        assert (last["scanned"], last["matched"]) == (3, 3)  # counts as recorded


@pytest.mark.parametrize("who, setting", [
    ("admin_session", VALID), ("admin_session", UNSET),
    ("member", UNSET), ("member", ADMIN_ONLY_OFF),
])
def test_everyone_else_is_shown_the_run_as_recorded(request, pipeline, monkeypatch, who,
                                                    setting):
    _setting(monkeypatch, setting)
    for last in _last_runs(request.getfixturevalue(who)):
        assert [s["session_id"] for s in last["skipped"]] == [
            STEWARD_SESSION, CHAT, OWN_SESSION, ""]
        assert last["generation"]["session_ids"] == [STEWARD_SESSION, CHAT, OWN_SESSION]
