"""What the judgement about outside callers goes by when the ledger and AWS can differ: a move
of `live` that AWS has not confirmed, an agent that was removed while AWS may still run it, an
image whose tag was moved, agents that call each other, several questions at once."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.deployer import pipeline
from app.dlc import releases, scheduler
from app.models.dlc import ReleaseRecord
from app.models.external_entry import ExternalEntryGrant
from app.models.ledger import Agent, Deployment, Job, SpecSnapshot
from app.services import external_entry
from tests.conftest import TEST_PROJECT
from tests.test_external_entry import (  # noqa: F401
    NONE,
    SHELL,
    WS,
    _delegate,
    _deployed,
    _publish,
    allow,
    audit,
    change,
    fresh,
    key,
    make,
    no_deploy,
    publish,
    state,
)


def told(client, agent_id: str) -> tuple[str, list[str]]:
    found = state(client, agent_id)
    return found["state"], found["reasons"]


# ── which version `live` serves ────────────────────────────────────────────────


class Endpoints:
    """The `live` endpoint as AWS has it; ``fail``: what a move ends with, and ``late``:
    AWS does it all the same, once it is let."""

    def __init__(self, version: str):
        self.live, self.target, self.status = version, version, "READY"
        self.fail: Exception | None = None
        self.unreadable = False
        self.during = lambda: None

    def move(self, _control, _agent, name, version, **_kw):
        self.during()
        if name != releases.LIVE:
            return {}
        if self.fail is not None:
            raise self.fail
        self.live = self.target = str(version)
        return {"liveVersion": self.live}

    def read(self, _control, _agent, name):
        if self.unreadable:
            raise RuntimeError("ThrottlingException")
        if name != releases.LIVE:
            return None
        return {"liveVersion": self.live, "targetVersion": self.target, "status": self.status}


@pytest.fixture
def aws(monkeypatch):
    fake = Endpoints("1")
    monkeypatch.setattr(releases, "point_endpoint", fake.move)
    monkeypatch.setattr(releases, "_endpoint", fake.read)
    monkeypatch.setattr("app.services.agentcore.client.control_client", lambda _ws: object())
    monkeypatch.setattr("app.routers.dlc.control_client", lambda _ws: object())
    return fake


def _live(name: str, spec: dict, **fields) -> str:
    return make(name, spec, endpoint_mode="live", **{"live_confirmed": "1", **fields})


def _deploy(agent_id: str, spec: dict, version: str) -> None:
    """The deploy job's end: the version is up, and the release bookkeeping runs."""
    db = SessionLocal()
    try:
        with project_context(None):
            row = db.get(Agent, agent_id)
            row.spec, row.version, row.status = {**row.spec, **spec}, version, "deploying"
            deployment = _publish(db, row, row.spec, None, deploy="succeeded")
            job = Job(workspace_id=WS, type="deploy", status="running", payload={})
            db.add(job)
            db.commit()
            pipeline._finish(db, job.id, deployment, agent_id, None)
    finally:
        db.close()


def _candidate(agent_id: str, spec: dict, version: str = "2") -> None:
    def add(db, row):
        row.version, row.spec = version, {**row.spec, **spec}
        _publish(db, row, row.spec, version)
        db.add(ReleaseRecord(
            workspace_id=WS, project_id=row.project_id, agent_id=row.id,
            candidate_version=version, candidate_endpoint="candidate",
            previous_live_version="1", decision="pending", gate_report={"verdict": "PASS"},
            requested_by="somebody", created_at=datetime.now(UTC) + timedelta(seconds=1)))

    change(agent_id, add)


def _record_of(agent_id: str) -> str | None:
    db = SessionLocal()
    try:
        with project_context(None):
            return db.scalars(select(ReleaseRecord.candidate_version).where(
                ReleaseRecord.agent_id == agent_id)).first()
    finally:
        db.close()


def _restart() -> None:
    with releases._MOVES_LOCK:
        releases._MOVES.clear()


def _tick() -> dict:
    db = SessionLocal()
    try:
        with project_context(None):
            return releases.settle_all(db)
    finally:
        db.close()


def test_a_publish_that_could_not_move_live_leaves_the_version_that_answers(client, aws):
    agent_id = _live("direct", SHELL)
    aws.fail = RuntimeError("ThrottlingException")
    _deploy(agent_id, NONE, "2")
    assert client.get(f"/api/agents/{agent_id}").json()["status"] == "active"
    found = state(client, agent_id)
    assert (found["state"], found["reasons"]) == ("paused", ["shell"])
    assert found["live"] == {"confirmed": False, "serves": "1", "latest": "2"}
    assert _tick() == {"asked": 1, "settled": 1}  # AWS: still version 1, nothing under way
    assert told(client, agent_id) == ("paused", ["shell"])
    assert state(client, agent_id)["live"]["confirmed"] is True
    aws.fail = None
    _deploy(agent_id, NONE, "3")
    assert told(client, agent_id) == ("open", [])


def test_a_move_that_aws_finished_late_counts(client, aws):
    agent_id = _live("late", NONE)
    aws.fail = TimeoutError()
    _deploy(agent_id, SHELL, "2")
    aws.target, aws.status = "2", "UPDATING"
    assert told(client, agent_id) == ("paused", ["shell"])
    assert _tick()["settled"] == 0  # on its way: not known yet
    aws.live, aws.status = "2", "READY"
    _tick()
    assert told(client, agent_id) == ("paused", ["shell"])
    assert state(client, agent_id)["live"] == {"confirmed": True, "serves": "2", "latest": "2"}


@pytest.mark.parametrize("fails", ["reading", "moving"])
def test_a_gated_publish_without_a_record_changes_nothing(client, aws, monkeypatch, fails):
    agent_id = _live("gated", SHELL)
    monkeypatch.setattr(releases, "release_mode", lambda _ws: "gated")
    if fails == "reading":
        aws.unreadable = True
    else:
        monkeypatch.setattr(releases, "point_endpoint",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no")))
    _deploy(agent_id, NONE, "2")
    assert told(client, agent_id) == ("paused", ["shell"])


@pytest.mark.parametrize("error", [TimeoutError(), RuntimeError("UPDATE_FAILED")])
def test_a_sign_off_that_did_not_end_goes_on_counting(client, aws, error):
    agent_id = _live("signed", NONE)
    _candidate(agent_id, SHELL)
    assert told(client, agent_id) == ("open", [])
    aws.fail = error
    res = client.post(f"/api/agents/{agent_id}/release/sign", json={"note": "x"})
    assert res.status_code in (502, 504), res.text
    _restart()  # or an hour later
    aws.target, aws.status = "2", "UPDATING"
    assert told(client, agent_id) == ("paused", ["shell"])
    aws.live, aws.status = "2", "READY"  # AWS did it in the end
    _tick()
    assert told(client, agent_id) == ("paused", ["shell"])


def test_a_sign_off_that_never_reached_aws_is_taken_off(client, aws):
    agent_id = _live("signed", NONE)
    _candidate(agent_id, SHELL)
    aws.fail = RuntimeError("AccessDenied")
    client.post(f"/api/agents/{agent_id}/release/sign", json={"note": "x"})
    _restart()
    assert told(client, agent_id) == ("paused", ["shell"])
    # the release page asks AWS as well
    page = client.get(f"/api/agents/{agent_id}/release").json()
    assert page["state"]["live_version"] == "1"
    assert told(client, agent_id) == ("open", [])


def test_both_versions_count_while_live_is_being_moved(client, aws):
    agent_id = _live("moving", NONE)
    _candidate(agent_id, SHELL)
    seen = []

    def look():
        seen.append(told(client, agent_id))
        assert _tick()["settled"] == 0  # and nobody takes the mark off meanwhile
        seen.append(told(client, agent_id))

    aws.during = look
    res = client.post(f"/api/agents/{agent_id}/release/sign", json={"note": "x"})
    assert res.status_code == 200, res.text
    assert seen == [("paused", ["shell"])] * 2
    assert state(client, agent_id)["live"] == {"confirmed": True, "serves": "2", "latest": "2"}
    back = client.post(f"/api/agents/{agent_id}/release/rollback", json={})
    assert back.status_code == 200, back.text
    aws.during = lambda: None
    assert told(client, agent_id) == ("open", [])


def test_an_unfinished_move_ends_no_permission(client, aws):
    agent_id = _live("kept", SHELL)
    allow(client, agent_id)
    aws.fail = TimeoutError()
    _deploy(agent_id, {"native_tools": ["shell", "file_operations"]}, "2")
    assert told(client, agent_id)[0] == "paused"
    _tick()  # AWS stayed with version 1
    assert told(client, agent_id)[0] == "allowed" and audit("external_entry.end") == []


def test_before_aws_was_asked_any_version_counts(client, aws):
    """After the upgrade nothing is confirmed yet."""
    agent_id = _live("upgraded", NONE, live_confirmed=None)
    assert told(client, agent_id) == ("open", [])  # none of its versions could
    _candidate(agent_id, SHELL)
    assert told(client, agent_id) == ("paused", ["shell"])
    aws.unreadable = True
    assert _tick()["settled"] == 0
    assert told(client, agent_id) == ("paused", ["shell"])
    aws.unreadable = False
    scheduler_task = {name: task for name, task, _every in scheduler.TASKS}["dlc.live"]
    db = SessionLocal()
    try:
        assert scheduler_task(db) == {"asked": 1, "settled": 1}
    finally:
        db.close()
    assert told(client, agent_id) == ("open", [])


def test_a_live_version_nothing_describes_counts(client, aws):
    agent_id = _live("elsewhere", NONE)
    aws.live = aws.target = "9"  # moved in the AWS console
    assert client.get(f"/api/agents/{agent_id}/release").status_code == 200
    assert told(client, agent_id) == ("paused", ["version_unknown"])


def test_a_confirmed_version_is_read_again_after_a_start_and_every_hour(
    client, aws, monkeypatch,
):
    """An older version of the platform, or somebody in AWS, may have moved it since."""
    agent_id = _live("stale", NONE)
    _candidate(agent_id, SHELL)
    aws.live = aws.target = "2"
    assert told(client, agent_id) == ("open", [])
    assert _tick() == {"asked": 1, "settled": 1}
    assert told(client, agent_id) == ("paused", ["shell"])
    assert _tick() == {"asked": 0, "settled": 0}
    monkeypatch.setattr(releases, "READ_AGAIN_EVERY", timedelta(0))
    assert _tick()["asked"] == 1


def test_a_version_without_any_record_counts(client):
    agent_id = make("unstamped", NONE)
    change(agent_id, lambda db, row: db.scalars(select(SpecSnapshot).where(
        SpecSnapshot.agent_id == row.id)).one().__setattr__("aws_version", None))
    change(agent_id, lambda db, row: db.scalars(select(Deployment)).one().__setattr__(
        "stages", []))
    assert told(client, agent_id) == ("paused", ["version_unknown"])


@pytest.mark.parametrize(("stage", "expected"), [
    ("running", "paused"), ("failed", "paused"), ("succeeded", "paused"), ("pending", "open")])
def test_a_version_counts_from_the_moment_it_may_be_served(client, stage, expected):
    agent_id = make("deploying", NONE)
    change(agent_id, lambda db, row: _publish(db, row, {**row.spec, **SHELL}, None, deploy=stage))
    assert state(client, agent_id)["state"] == expected


@pytest.mark.parametrize("mode", ["direct", "gated"])
def test_the_ledger_is_free_while_aws_moves_live(client, aws, monkeypatch, mode):
    agent_id = _live("free", NONE)
    monkeypatch.setattr(releases, "release_mode", lambda _ws: mode)

    def write():
        db = SessionLocal()
        try:
            db.execute(text("PRAGMA busy_timeout = 50"))
            db.execute(text("UPDATE workspaces SET name = name"))
            db.commit()
        finally:
            db.close()

    aws.during = write
    _deploy(agent_id, NONE, "2")
    assert (_record_of(agent_id) is not None) is (mode == "gated")  # it went through
    _candidate(agent_id, NONE, "3")
    for path in ("sign", "rollback"):
        res = client.post(f"/api/agents/{agent_id}/release/{path}", json={"note": "x"})
        assert res.status_code == 200, res.text


# ── an agent that was removed while AWS may still run it ───────────────────────


def _by_tool(target: str) -> dict:
    return {"agent_tools": [{"agent_id": target, "tool_name": "t"}]}


def test_removing_an_imported_agent_opens_nobody_who_calls_it(client, fresh):  # noqa: F811
    target = make("imported", {"protocol": "http"}, method="discovered_runtime")
    callers = [make("by-tool", _by_tool(target), method="zip_runtime"),
               make("by-list", _delegate(target), method="zip_runtime")]
    callers.append(make("two-hops", _delegate(callers[1]), method="zip_runtime"))
    headers = key(client)
    res = client.delete(f"/api/agents/{target}")
    assert res.status_code == 200 and res.json()["aws_resource_deleted"] is False
    for caller in callers:
        found = state(client, caller)
        assert (found["state"], found["reasons"]) == ("paused", ["specialist"])
        assert [(s["name"], s["removed"]) for s in found["specialists"]] == [("imported", True)]
        assert client.post(f"/v1/agents/{caller}/invoke", json={"prompt": "hi"},
                           headers=headers).status_code == 403
    assert fresh == []
    # an administrator who saw that AWS has it no more, or accepts it, allows the caller
    assert allow(client, callers[0])["state"] == "allowed"


def test_the_permission_of_an_agent_goes_with_it(client):
    target = make("imported", {"protocol": "http"}, method="discovered_runtime")
    caller = make("by-tool", _by_tool(target), method="zip_runtime")
    allow(client, target)
    assert state(client, caller)["state"] == "open"
    client.delete(f"/api/agents/{target}")
    assert state(client, caller)["state"] == "paused"


@pytest.mark.parametrize("calls", [_by_tool, lambda _target: _delegate()], ids=["tool", "search"])
def test_a_removal_that_waits_for_aws_counts_until_it_is_done(client, calls):
    target = make("worker", SHELL)
    caller = make("caller", calls(target), method="zip_runtime")
    change(target, lambda db, row: (setattr(row, "status", "deleted"),
                                    setattr(row, "teardown_pending_at", datetime.now(UTC))))
    assert state(client, caller)["state"] == "paused"
    change(target, lambda db, row: setattr(row, "teardown_pending_at", None))
    assert state(client, caller)["state"] == "open"


def test_an_agent_no_row_explains_counts(client):
    caller = make("stale", _by_tool("0" * 32), method="zip_runtime")
    found = state(client, caller)
    assert (found["state"], found["reasons"]) == ("paused", ["specialist"])
    assert found["specialists"] == [] and found["specialists_hidden"] == 0
    assert found["specialists_missing"] == 1


def test_publishing_without_the_removed_agent_opens_it(client):
    target = make("imported", {"protocol": "http"}, method="discovered_runtime")
    caller = make("by-tool", _by_tool(target), method="zip_runtime")
    client.delete(f"/api/agents/{target}")
    publish(caller, {"agent_tools": []}, "2")
    assert state(client, caller)["state"] == "open"


# ── an image that was brought ──────────────────────────────────────────────────

IMAGE = {"byoc": {"artifact_kind": "container_image",
                  "image_uri": "111122223333.dkr.ecr.us-west-2.amazonaws.com/launchpad-x:latest"}}


def _bring(agent_id: str, version: str, digest: str | None) -> None:
    """One deploy of the same address, as the generate stage leaves it."""
    from app.deployer import byoc

    def add(db, row):
        deployment = _publish(db, row, row.spec, version)
        row.version = version
        db.commit()
        if digest:
            byoc._record_brought_digest(
                SimpleNamespace(session=SessionLocal, deployment_id=deployment), digest)

    change(agent_id, add)


def test_another_image_under_the_same_tag_needs_another_decision(client):
    agent_id = make("image", IMAGE, method="byoc", published=False)
    _bring(agent_id, "1", "sha256:" + "a" * 64)
    allow(client, agent_id)
    _bring(agent_id, "2", "sha256:" + "a" * 64)
    assert state(client, agent_id)["state"] == "allowed"
    _bring(agent_id, "3", "sha256:" + "b" * 64)
    assert state(client, agent_id)["state"] == "paused"
    assert [e.target for e in audit("external_entry.end")] == [agent_id]


def test_an_image_whose_content_is_not_known_counts_as_another(client):
    agent_id = make("image", IMAGE, method="byoc", published=False)
    _bring(agent_id, "1", None)
    allow(client, agent_id)
    assert state(client, agent_id)["state"] == "allowed"  # the same deployment
    _bring(agent_id, "2", None)
    assert state(client, agent_id)["state"] == "paused"


def test_a_brought_image_is_not_recorded_as_a_build(client):
    """Whose an image is goes by who built it (`services/agent_images.py`)."""
    from app.services import agent_images

    digest = "sha256:" + "c" * 64
    agent_id = make("image", IMAGE, method="byoc", published=False)
    _bring(agent_id, "1", digest)
    db = SessionLocal()
    try:
        with project_context(None):
            assert agent_images._builders(db, digest) == set()
    finally:
        db.close()


# ── agents that call each other ────────────────────────────────────────────────


def _circle(n: int) -> list[str]:
    """Each needs a decision of its own and can hand on to every other."""
    return [make(f"m{i}", {**_delegate(), "custom_tools": [{"name": "t", "code": str(i)}]},
                 method="zip_runtime") for i in range(n)]


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 0, 1)])
def test_agents_that_call_each_other_stay_allowed(client, order):
    ids = _circle(3)
    for i in order:
        allow(client, ids[i])
    for _ in range(2):
        assert [state(client, i)["state"] for i in ids] == ["allowed"] * 3
        client.get("/api/inbox")
        client.get("/api/external-entries")
    assert audit("external_entry.end") == []
    # one of them taken back: the others hand on to it, and only what is asked about ends
    client.post(f"/api/agents/{ids[0]}/external-entry/revoke")
    assert state(client, ids[1])["state"] == "paused"
    assert {e.target for e in audit("external_entry.end")} == {ids[1]}
    for i in (ids[0], ids[1], ids[2]):
        if state(client, i)["state"] == "paused":
            allow(client, i)
    assert [state(client, i)["state"] for i in ids] == ["allowed"] * 3


def _open_grants() -> set[str]:
    db = SessionLocal()
    try:
        with project_context(None):
            return set(db.scalars(select(ExternalEntryGrant.agent_id).where(
                ExternalEntryGrant.ended_at.is_(None))))
    finally:
        db.close()


def test_a_question_about_one_agent_ends_nobody_elses_permission(client):
    target = make("worker", SHELL)
    front = make("front", _delegate(target), method="zip_runtime")
    allow(client, target)
    publish(target, {"native_tools": ["shell", "file_operations"]}, "2")
    assert state(client, front)["state"] == "paused"
    client.get("/v1/agents", headers=key(client, agent_ids=[front, target]))
    assert len(client.get("/api/external-entries").json()["paused"]) == 2
    assert _open_grants() == {target} and audit("external_entry.end") == []
    assert state(client, target)["state"] == "paused"
    assert _open_grants() == set()


# ── several at once, and inside a publish ──────────────────────────────────────

TOOL = ("from strands import tool\n@tool\ndef t(a: str) -> str:\n    \"\"\"x\"\"\"\n"
        "    return a\n")
STRANDS = {"name": "kept", "method": "zip_runtime", "system_prompt": "x",
           "memory": {"short_term": False, "long_term": False},
           "custom_tools": [{"name": "t", "description": "d", "code": TOOL}]}


def test_a_publish_is_not_held_up_by_a_permission_that_is_out_of_date(
    client, no_deploy,  # noqa: F811
):
    target = make("worker", SHELL)
    agent_id = make("kept", STRANDS, method="zip_runtime")
    allow(client, target)
    allow(client, agent_id)
    publish(target, {"native_tools": ["shell", "file_operations"]}, "2")
    started = datetime.now(UTC)
    res = client.post(f"/api/agents/{agent_id}/redeploy?keep_external_entry=true",
                      json={**STRANDS, **_delegate(target)})
    assert res.status_code == 202, res.text
    assert datetime.now(UTC) - started < timedelta(seconds=3)
    _deployed(agent_id, "2")
    assert state(client, agent_id)["state"] == "allowed"


def test_the_answer_does_not_wait_for_the_ledger(client):
    agent_id = make("busy", SHELL)
    allow(client, agent_id)
    publish(agent_id, {"native_tools": ["shell", "file_operations"]}, "2")
    writer = SessionLocal()
    try:
        writer.execute(text("UPDATE workspaces SET name = name"))  # holds the ledger
        started = datetime.now(UTC)
        db = SessionLocal()
        try:
            with project_context(TEST_PROJECT):
                assert external_entry.paused(db, db.get(Agent, agent_id))
        finally:
            db.close()
        assert datetime.now(UTC) - started < timedelta(seconds=2)
        # the same inside a request that has written already
        writer.execute(text("UPDATE workspaces SET name = name"))
        with project_context(TEST_PROJECT):
            assert external_entry.paused(writer, writer.get(Agent, agent_id))
        assert _open_grants() == {agent_id}
    finally:
        writer.rollback()
        writer.close()
    assert state(client, agent_id)["state"] == "paused" and _open_grants() == set()


def test_many_questions_at_once_end_a_permission_once(client):
    ids = _circle(3)
    for i in ids:
        allow(client, i)
    grown = make("grown", SHELL)
    allow(client, grown)
    publish(grown, {"native_tools": ["shell", "file_operations"]}, "2")
    for i in ids:  # they can hand on to it: allowed again with it in view
        allow(client, i)
    before = {e.id for e in audit("external_entry.end")}
    together = threading.Barrier(8)
    failed: list[BaseException] = []

    def ask(n: int) -> None:
        together.wait()
        for turn in range(6):
            db = SessionLocal()
            try:
                with project_context(TEST_PROJECT):
                    agent = db.get(Agent, [*ids, grown][(n + turn) % 4])
                    if n % 4 == 0:  # as a request that writes before it asks
                        db.execute(text("UPDATE workspaces SET name = name"))
                    assert external_entry.paused(db, agent) == (agent.id == grown)
                    db.commit()
            except BaseException as exc:  # noqa: BLE001 - reported below
                failed.append(exc)
            finally:
                db.close()

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(ask, range(8)))
    assert failed == []
    assert [state(client, i)["state"] for i in [*ids, grown]] == ["allowed"] * 3 + ["paused"]
    assert [e.target for e in audit("external_entry.end") if e.id not in before] == [grown]


def test_the_publish_ends_a_permission_that_nobody_asked_about(client, aws):
    """So publishing it back does not bring the permission back."""
    agent_id = make("unseen", SHELL)
    allow(client, agent_id)
    _deploy(agent_id, {"native_tools": ["shell", "file_operations"]}, "2")
    assert _open_grants() == set()
    _deploy(agent_id, SHELL, "3")
    assert state(client, agent_id)["state"] == "paused"


def test_a_release_ends_it_too(client, aws):
    agent_id = _live("unseen", SHELL)
    allow(client, agent_id)
    _candidate(agent_id, {"native_tools": ["shell", "file_operations"]})
    res = client.post(f"/api/agents/{agent_id}/release/sign", json={"note": "x"})
    assert res.status_code == 200, res.text
    assert _open_grants() == set()
