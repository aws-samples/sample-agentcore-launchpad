"""Project archive / delete lifecycle (projects design §11.5, G11-life): archived means
read-only, the deletion request writes an export bundle and starts a cooling-off that
can be cancelled, the resumable `project_purge` job tears the agents down through the
injectable agent teardown (no AWS here), deletes the project's ledger rows and leaves
a tombstone; the default project cannot be deleted."""

import json
import os
import sqlite3
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal, engine
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent, ApiKey, AuditEvent, ChatSession, Job, Workspace
from app.models.platform_settings import PlatformSetting
from app.models.projects import Project, ProjectMember, ProjectWorkspace
from app.services import image_repositories, inflight, project_purge
from app.services import projects as projects_service
from app.services.audit import record_audit_event
from app.services.workspace import context_for_workspace
from tests.conftest import TEST_DEPARTMENT, TEST_PROJECT
from tests.test_project_scope import (  # noqa: F401
    ADMIN,
    PEER,
    _agent,
    _login,
    _member_of,
    _user,
    app,
)

WS = DEFAULT_WORKSPACE_ID


def _admin(app):  # noqa: F811
    from fastapi.testclient import TestClient

    client = TestClient(app, client=PEER)
    assert client.post("/api/auth/login", json=ADMIN).status_code == 200
    return client


@pytest.fixture
def world(app, tmp_path, monkeypatch):  # noqa: F811
    """alpha (dev a developer) with two agents and some rows; default keeps one agent.
    Exports go to tmp, the teardown is a fake and the job runs inline."""
    monkeypatch.setattr(project_purge, "EXPORT_DIR", tmp_path / "exports")
    torn: list[tuple[str, str | None]] = []
    fail: set[str] = set()

    def teardown(db, agent):
        torn.append((agent.id, current_project()))
        if agent.id in fail:
            fail.discard(agent.id)
            raise RuntimeError("DeleteAgentRuntime throttled")
        agent.status = "deleted"
        db.commit()
        return True

    monkeypatch.setattr(project_purge, "AGENT_TEARDOWN", teardown)
    monkeypatch.setattr(project_purge, "_spawn", project_purge.run_purge)
    admin = _admin(app)
    res = admin.post("/api/projects", json={"id": "alpha", "name": "Alpha",
                                            "workspaces": [WS],
                                            "department_id": TEST_DEPARTMENT})
    assert res.status_code == 201, res.text
    dev = _user("dev", grant=False)
    _member_of("alpha", dev)
    a1, a2 = _agent("alpha-one", "alpha"), _agent("alpha-two", "alpha")
    keep = _agent("default-agent", TEST_PROJECT)
    db = SessionLocal()
    try:
        with project_context("alpha"):
            db.add(ChatSession(workspace_id=WS, agent_id=a1, session_id="s" * 40))
            db.add(ApiKey(workspace_id=WS, name="k", prefix="lp_z", key_hash="h" * 64,
                          created_by=dev))
            db.add(Job(workspace_id=WS, type="deploy_agent", status="succeeded",
                       payload={"agent_id": a1}))
            db.commit()
            record_audit_event(workspace_id=WS, actor="dev", action="agent.create",
                               target=f"agent:{a1}", db=db, project_id="alpha")
            db.commit()
    finally:
        db.close()
    return SimpleNamespace(app=app, admin=admin, dev=dev, a1=a1, a2=a2, keep=keep,
                           torn=torn, fail=fail)


def _row(model, ident):
    db = SessionLocal()
    try:
        with project_context(None):
            return db.get(model, ident)
    finally:
        db.close()


def _set_cooling_off(days: str) -> None:
    db = SessionLocal()
    try:
        db.add(PlatformSetting(key=project_purge.COOLING_OFF_SETTING, value=days))
        db.commit()
    finally:
        db.close()


def _expire_cooling_off(project_id: str = "alpha") -> None:
    db = SessionLocal()
    try:
        row = db.get(Project, project_id)
        state = project_purge.lifecycle(row)
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        state["deletion"] = {**state["deletion"], "purge_after": past}
        project_purge.set_lifecycle(row, state)
        db.commit()
    finally:
        db.close()


def _request(world):
    assert world.admin.post("/api/projects/alpha/archive").status_code == 200
    res = world.admin.post("/api/projects/alpha/delete-request")
    assert res.status_code == 200, res.text
    return res.json()


# ── archived is read-only ─────────────────────────────────────────────────────


def test_an_archived_project_is_read_only_everywhere(world):
    assert world.admin.post("/api/projects/alpha/archive").status_code == 200
    dev = _login(world.app, "dev")
    alpha = {"X-Project": "alpha"}
    for client in (dev, world.admin):  # a data bypass does not lift it either
        res = client.delete(f"/api/agents/{world.a1}", headers=alpha)
        assert res.status_code == 409 and res.json()["code"] == "project.archived"
        assert client.get(f"/api/agents/{world.a1}", headers=alpha).status_code == 200
    for method, path, body in (
        ("patch", "/api/projects/alpha", {"description": "x"}),
        ("put", "/api/projects/alpha/members", {"upsert": []}),
        ("put", "/api/projects/alpha/roles/qa", {"name": "QA"}),
    ):
        res = getattr(world.admin, method)(path, json=body)
        assert res.status_code == 409 and res.json()["code"] == "project.archived", path
    res = world.admin.post("/api/projects/alpha/transfer",
                           json={"resource_id": world.a1, "to_project_id": TEST_PROJECT})
    assert res.status_code == 409


# ── preconditions ─────────────────────────────────────────────────────────────


def test_the_default_project_cannot_be_deleted(world):
    res = world.admin.post("/api/projects/default/delete-request")
    assert res.status_code == 409 and res.json()["code"] == "project.default_locked"


def test_only_an_archived_project_can_be_requested(world):
    res = world.admin.post("/api/projects/alpha/delete-request")
    assert res.status_code == 409 and res.json()["code"] == "project.not_archived"
    assert world.admin.post("/api/projects/nope/delete-request").status_code == 404


def test_a_workspace_default_project_must_hand_that_over_first(world):
    res = world.admin.put("/api/projects/alpha/workspaces", json={"make_default": [WS]})
    assert res.status_code == 200, res.text
    assert world.admin.post("/api/projects/alpha/archive").status_code == 200
    res = world.admin.post("/api/projects/alpha/delete-request")
    assert res.status_code == 409 and res.json()["code"] == "project.workspace_default"


def test_lifecycle_routes_are_admin_only(world):
    dev = _login(world.app, "dev")
    for method, path in (("get", "/api/projects/alpha/lifecycle"),
                         ("post", "/api/projects/alpha/export"),
                         ("post", "/api/projects/alpha/delete-request"),
                         ("post", "/api/projects/alpha/delete-request/cancel"),
                         ("post", "/api/projects/alpha/purge?dry_run=true")):
        assert getattr(dev, method)(path).status_code == 403, path


# ── request, export, cooling-off, cancel ──────────────────────────────────────


def test_the_request_writes_the_export_and_starts_the_cooling_off(world):
    view = _request(world)
    deletion = view["deletion"]
    assert view["cooling_off_days"] == project_purge.DEFAULT_COOLING_OFF_DAYS
    assert deletion["purge_ready"] is False and deletion["seconds_left"] > 6 * 86400
    assert deletion["requested_by"] == ADMIN["username"]
    export = view["exports"][0]
    assert export["id"] == deletion["export_id"]
    path = project_purge.export_path("alpha", export["id"])
    with zipfile.ZipFile(path) as zf:
        names = set(zf.namelist())
        manifest = json.loads(zf.read("manifest.json"))
        agents = zf.read("tables/agents.jsonl").decode().splitlines()
        audit = zf.read("audit.csv").decode()
    assert manifest["project"]["id"] == "alpha" and manifest["tables"]["agents"] == 2
    assert len(agents) == 2 and world.keep not in "".join(agents)
    assert sum(n.startswith("agents/") and n.endswith(".spec.yaml") for n in names) == 2
    assert "agent.create" in audit and "project.archive" in audit
    assert "tables/criteria.jsonl" in names and "tables/eval_datasets.jsonl" in names
    res = world.admin.get(f"/api/projects/alpha/exports/{export['id']}")
    assert res.status_code == 200 and res.content == path.read_bytes()
    # an export id of another project, or an unknown one, reads as missing
    res = world.admin.post("/api/projects", json={"id": "beta", "name": "Beta",
                                                  "workspaces": [WS],
                                                  "department_id": TEST_DEPARTMENT})
    assert res.status_code == 201
    assert world.admin.get(f"/api/projects/beta/exports/{export['id']}").status_code == 404
    assert world.admin.get("/api/projects/alpha/exports/" + "0" * 32).status_code == 404
    # cooling-off: the purge waits, and the request cannot be doubled
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 409 and res.json()["code"] == "project.cooling_off"
    res = world.admin.post("/api/projects/alpha/delete-request")
    assert res.status_code == 409 and res.json()["code"] == "project.deletion_pending"
    assert world.torn == []


def test_cancel_during_the_cooling_off(world):
    _request(world)
    res = world.admin.post("/api/projects/alpha/unarchive")
    assert res.status_code == 409 and res.json()["code"] == "project.deletion_pending"
    res = world.admin.post("/api/projects/alpha/delete-request/cancel")
    assert res.status_code == 200 and res.json()["deletion"] is None
    assert res.json()["exports"]  # the bundle stays
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 409 and res.json()["code"] == "project.deletion_not_requested"
    assert world.admin.post("/api/projects/alpha/unarchive").json()["status"] == "active"
    res = world.admin.post("/api/projects/alpha/delete-request/cancel")
    assert res.status_code == 409


def test_the_cooling_off_is_a_platform_setting(world):
    _set_cooling_off("0")
    view = _request(world)
    assert view["cooling_off_days"] == 0 and view["deletion"]["purge_ready"] is True


# ── the purge job ─────────────────────────────────────────────────────────────


def test_the_purge_deletes_what_the_dry_run_listed_and_leaves_a_tombstone(world):
    _request(world)
    _expire_cooling_off()
    plan = world.admin.post("/api/projects/alpha/purge?dry_run=true").json()
    assert plan["dry_run"] is True
    assert {a["id"] for a in plan["agents"]} == {world.a1, world.a2}
    assert plan["rows"]["agents"] == 2 and plan["rows"]["chat_sessions"] == 1
    assert plan["rows"]["project_members"] == 1 and "audit_events" not in plan["rows"]
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 202, res.text
    job_id = res.json()["job_id"]
    assert res.json()["rows"] == plan["rows"]
    # each agent went through the teardown, inside the project's context
    assert sorted(world.torn) == sorted([(world.a1, "alpha"), (world.a2, "alpha")])
    job = _row(Job, job_id)
    assert job.status == "succeeded", job.error
    assert job.payload["rows"] == plan["rows"]
    project = _row(Project, "alpha")
    assert project.status == "deleted" and project.name == "Alpha"
    db = SessionLocal()
    try:
        with project_context(None):
            assert db.scalars(select(Agent.id).where(Agent.project_id == "alpha")).all() == []
            assert db.get(Agent, world.keep) is not None
            assert db.scalars(select(ProjectMember).where(
                ProjectMember.project_id == "alpha")).all() == []
            assert db.scalars(select(ProjectWorkspace).where(
                ProjectWorkspace.project_id == "alpha")).all() == []
            kept = db.scalars(select(AuditEvent.action).where(
                AuditEvent.project_id == "alpha")).all()
            assert "agent.create" in kept  # the journal outlives the project
            assert db.scalars(select(AuditEvent).where(
                AuditEvent.action == "project.delete",
                AuditEvent.target == "project:alpha")).first() is not None
    finally:
        db.close()
    # a tombstone: listed only when asked for, still readable by an administrator
    listed = {p["id"] for p in world.admin.get("/api/projects").json()["projects"]}
    assert "alpha" not in listed
    tombs = world.admin.get("/api/projects?status=deleted").json()["projects"]
    assert [p["id"] for p in tombs] == ["alpha"]
    view = world.admin.get("/api/projects/alpha/lifecycle").json()
    assert view["status"] == "deleted" and view["deleted"]["job_id"] == job_id
    assert view["purge_job"]["status"] == "succeeded"
    for path in ("/api/projects/alpha/delete-request", "/api/projects/alpha/purge",
                 "/api/projects/alpha/archive", "/api/projects/alpha/unarchive"):
        assert world.admin.post(path).status_code == 409, path
    res = world.admin.put("/api/projects/alpha/workspaces", json={"bind": [WS]})
    assert res.status_code == 409 and res.json()["code"] == "project.deleted"
    # the export bundle survives the project
    export_id = view["exports"][0]["id"]
    assert world.admin.get(f"/api/projects/alpha/exports/{export_id}").status_code == 200
    # the member lost it
    dev = _login(world.app, "dev")
    assert dev.get("/api/projects/alpha").status_code == 404


def test_a_failed_purge_returns_to_archived_and_resumes_from_its_checkpoints(world):
    _request(world)
    _expire_cooling_off()
    world.fail.add(world.a2)
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 202
    first = _row(Job, res.json()["job_id"])
    assert first.status == "failed" and first.error.startswith("agents:")
    assert first.payload["agents_done"] == [world.a1]
    project = _row(Project, "alpha")
    assert project.status == "archived"
    assert project_purge.lifecycle(project)["deletion"]  # the request is kept
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 202
    second = _row(Job, res.json()["job_id"])
    assert second.status == "succeeded", second.error
    # a1 was not torn down twice
    assert [a for a, _ in world.torn] == [world.a1, world.a2, world.a2]
    assert _row(Project, "alpha").status == "deleted"


def test_a_running_purge_is_not_started_twice_but_a_stale_one_is_taken_over(world):
    _request(world)
    _expire_cooling_off()
    db = SessionLocal()
    try:
        with project_context(None):
            job = Job(type=project_purge.JOB_TYPE, workspace_id=WS, status="running",
                      project_id="alpha", payload={"project_id": "alpha", "stage": "ledger",
                                                   "agents_done": [world.a1, world.a2]})
            db.add(job)
            db.commit()
            job_id = job.id
    finally:
        db.close()
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 409 and res.json()["code"] == "project.purge_running"
    db = SessionLocal()
    try:
        with project_context(None):
            stale = db.get(Job, job_id)
            stale.updated_at = datetime.now(UTC) - project_purge.STALE_AFTER * 2
            db.commit()
    finally:
        db.close()
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 202, res.text
    assert _row(Job, job_id).status == "failed"
    assert _row(Job, res.json()["job_id"]).status == "succeeded"
    assert world.torn == []  # both agents were in the stale job's checkpoint


def test_due_purges_start_after_the_cooling_off(world):
    _set_cooling_off("0")
    _request(world)
    db = SessionLocal()
    try:
        started = project_purge.start_due_purges(db)
    finally:
        db.close()
    assert len(started) == 1
    assert _row(Job, started[0]).status == "succeeded"
    assert _row(Project, "alpha").status == "deleted"


def test_a_restart_resumes_a_live_purge(world):
    db = SessionLocal()
    try:
        with project_context(None):
            db.add(Job(type=project_purge.JOB_TYPE, workspace_id=WS, status="running",
                       project_id="alpha", payload={"project_id": "alpha"}))
            db.commit()
        items = [i for i in inflight.collect_inflight(db)
                 if i.label.startswith(project_purge.JOB_TYPE)]
    finally:
        db.close()
    assert len(items) == 1 and items[0].restart_outcome == inflight.RESUMES
    assert items[0].handled_by == "resume_pending_jobs"


def test_the_default_teardown_is_the_agent_delete_pipeline(monkeypatch):
    from app.routers import agents as agents_router
    from app.services import workspace as workspace_service

    calls = []
    monkeypatch.setattr(workspace_service, "context_for_workspace", lambda ws: f"ctx:{ws}")
    monkeypatch.setattr(agents_router, "delete_agent_row",
                        lambda db, agent, ctx: calls.append((agent.id, ctx)) or True)
    agent = SimpleNamespace(id="a1", workspace_id=WS)
    assert project_purge._default_agent_teardown(None, agent) is True
    assert calls == [("a1", f"ctx:{WS}")]


# ── the next start of the backend ─────────────────────────────────────────────

BACKEND = Path(__file__).resolve().parents[1]
# what uvicorn does with `app.main:app`, short of listening: config, init_db, the resume
# of interrupted jobs. The agent teardown is the same fake as `world`'s (no AWS).
_BOOT = """
import sys
from pathlib import Path

import app.core.config as config

config.CONFIG_FILE = Path(sys.argv[1])
config.get_settings.cache_clear()
from app.services import project_purge


def teardown(db, agent):
    print("TORN", agent.id)
    agent.status = "deleted"
    db.commit()
    return True


project_purge.AGENT_TEARDOWN = teardown
import app.main

for thread in list(project_purge._LIVE.values()):
    thread.join(60)
print("BOOTED")
"""


def _ledger_copy(tmp_path) -> Path:
    """The ledger as a restarted process finds it (a copy: the suite keeps its own)."""
    path = tmp_path / "restart.db"
    with sqlite3.connect(engine.url.database) as src, sqlite3.connect(path) as dst:
        src.backup(dst)
    return path


def _boot(ledger: Path) -> subprocess.CompletedProcess:
    """Start the backend on `ledger` in a new process that cannot reach AWS."""
    config = ledger.with_suffix(".yaml")
    config.write_text("account_id: '111122223333'\nresources:\n  artifacts_bucket: b\n",
                      encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env |= {"LAUNCHPAD_DATABASE_URL": f"sqlite:///{ledger}", "PYTHONPATH": str(BACKEND),
            "AWS_ACCESS_KEY_ID": "test", "AWS_SECRET_ACCESS_KEY": "test",
            "AWS_EC2_METADATA_DISABLED": "true", "AWS_ENDPOINT_URL": "http://127.0.0.1:9",
            "AWS_CONFIG_FILE": os.devnull, "AWS_SHARED_CREDENTIALS_FILE": os.devnull}
    return subprocess.run([sys.executable, "-c", _BOOT, str(config)], cwd=ledger.parent,
                          env=env, capture_output=True, text=True, timeout=180, check=False)


def _sql(ledger: Path, statement: str, *args) -> list[tuple]:
    with sqlite3.connect(ledger) as conn:
        return conn.execute(statement, args).fetchall()


def _purge_rows(ledger: Path) -> list[tuple]:
    return _sql(ledger, "SELECT * FROM jobs WHERE type = ? ORDER BY id", project_purge.JOB_TYPE)


class _BackendStopped(BaseException):
    """The process dying mid-job: nothing after it runs, not even the failure path."""


def _purge_until(world, monkeypatch, outcome: str) -> str:
    """The real purge flow up to `outcome`; the job's id."""
    _request(world)
    _expire_cooling_off()
    if outcome == "failed":
        world.fail.add(world.a2)
    elif outcome == "running":
        teardown = project_purge.AGENT_TEARDOWN

        def dies_on_the_second(db, agent):
            if agent.id == world.a2:
                raise _BackendStopped
            return teardown(db, agent)

        def spawn(job_id):
            try:
                project_purge.run_purge(job_id)
            except _BackendStopped:
                pass

        monkeypatch.setattr(project_purge, "AGENT_TEARDOWN", dies_on_the_second)
        monkeypatch.setattr(project_purge, "_spawn", spawn)
    res = world.admin.post("/api/projects/alpha/purge")
    assert res.status_code == 202, res.text
    job_id = res.json()["job_id"]
    assert _row(Job, job_id).status == outcome
    return job_id


@pytest.mark.parametrize("written_by", ["this build", "an older build"])
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "running"])
def test_the_backend_starts_again_after_a_purge(world, tmp_path, monkeypatch, outcome,
                                                written_by):
    job_id = _purge_until(world, monkeypatch, outcome)
    # as written, before any start repairs it: an older version may be what starts next
    assert _row(Job, job_id).workspace_id == WS
    ledger = _ledger_copy(tmp_path)
    if written_by == "an older build":  # it filed the job under no workspace
        _sql(ledger, "UPDATE jobs SET workspace_id = NULL WHERE id = ?", job_id)
    first = _boot(ledger)
    assert first.returncode == 0 and "BOOTED" in first.stdout, first.stderr[-2000:]
    # a purge the stop interrupted goes on from its checkpoint; a finished one stays as it is
    resumed = outcome == "running"
    assert ("TORN" in first.stdout) is resumed and world.a1 not in first.stdout
    assert _sql(ledger, "SELECT workspace_id, project_id, status FROM jobs WHERE id = ?",
                job_id) == [(WS, "alpha", "succeeded" if resumed else outcome)]
    assert _sql(ledger, "SELECT status FROM projects WHERE id = 'alpha'") == [
        ("archived" if outcome == "failed" else "deleted",)]
    # starting once more changes nothing
    settled = _purge_rows(ledger)
    again = _boot(ledger)
    assert again.returncode == 0, again.stderr[-2000:]
    assert _purge_rows(ledger) == settled


@pytest.mark.parametrize("table, statement", [
    ("jobs", "UPDATE jobs SET workspace_id = NULL WHERE type = 'deploy_agent'"),
    ("agents", "UPDATE agents SET workspace_id = NULL WHERE project_id <> 'alpha'"),
])
def test_any_other_row_with_no_workspace_still_stops_the_start(world, tmp_path, monkeypatch,
                                                               table, statement):
    job_id = _purge_until(world, monkeypatch, "failed")
    ledger = _ledger_copy(tmp_path)
    _sql(ledger, "UPDATE jobs SET workspace_id = NULL WHERE id = ?", job_id)
    _sql(ledger, statement)
    res = _boot(ledger)
    assert res.returncode != 0
    assert f"ledger rows with no workspace_id: {table}=1." in res.stderr, res.stderr[-2000:]


def test_a_purge_job_is_read_on_the_lifecycle_view_only(world, monkeypatch):
    """It is the hub's: filing it under `default` does not open it to the project's
    members there, who may read the project again once a purge failed."""
    job_id = _purge_until(world, monkeypatch, "failed")
    headers = {"X-Workspace": WS, "X-Project": "alpha"}
    dev = _login(world.app, "dev")
    assert dev.get(f"/api/agents/{world.a2}", headers=headers).status_code == 200
    for client in (dev, world.admin):
        res = client.get(f"/api/jobs/{job_id}", headers=headers)
        assert res.status_code == 404 and res.json()["code"] == "job.not_found"
    view = world.admin.get("/api/projects/alpha/lifecycle").json()
    assert view["purge_job"]["id"] == job_id and view["purge_job"]["status"] == "failed"


# ── a purge is not the work of the workspace its job is filed under ───────────

SPOKE = "spoke-ws"


@pytest.fixture
def two_projects(world):
    """alpha, bound to `default`, and delta, bound to another workspace only: both with
    agents, both asked to be deleted and past the cooling-off."""
    db = SessionLocal()
    try:
        db.add(Workspace(id=SPOKE, name="Spoke", account_id="444455556677", region="eu-west-1",
                         bootstrap_status="ready", resources={}))
        db.commit()
    finally:
        db.close()
    res = world.admin.post("/api/projects", json={"id": "delta", "name": "Delta",
                                                  "workspaces": [SPOKE],
                                                  "department_id": TEST_DEPARTMENT})
    assert res.status_code == 201, res.text
    world.d1 = _agent("delta-one", "delta")
    with engine.begin() as conn:
        conn.execute(text("UPDATE agents SET workspace_id = :ws WHERE id = :id"),
                     {"ws": SPOKE, "id": world.d1})
    for project in ("alpha", "delta"):
        assert world.admin.post(f"/api/projects/{project}/archive").status_code == 200
        res = world.admin.post(f"/api/projects/{project}/delete-request")
        assert res.status_code == 200, res.text
        _expire_cooling_off(project)
    return world


def _purge(world, project: str) -> Job:
    res = world.admin.post(f"/api/projects/{project}/purge")
    assert res.status_code == 202, res.text
    return _row(Job, res.json()["job_id"])


def _fleet(world, project: str | None = None) -> tuple[dict[str, int], int]:
    res = world.admin.get("/api/fleet", params={"project": project} if project else None)
    assert res.status_code == 200, res.text
    body = res.json()
    return ({r["id"]: r["jobs_failed"] for r in body["workspaces"]},
            body["totals"]["needs_attention"])


def test_the_fleet_counts_a_failed_purge_for_no_workspace(two_projects):
    world = two_projects
    world.fail.update({world.a1, world.d1})
    assert [_purge(world, p).status for p in ("alpha", "delta")] == ["failed", "failed"]
    nothing = ({WS: 0, SPOKE: 0}, 0)
    assert _fleet(world) == nothing
    assert _fleet(world, "alpha") == ({WS: 0}, 0) and _fleet(world, "delta") == ({SPOKE: 0}, 0)
    # the inbox is where it is handled
    (item,) = [i for i in world.admin.get("/api/inbox").json()["items"]
               if i["key"] == "jobs_failed"]
    assert {e["name"] for e in item["entries"]} == {"Alpha", "Delta"}
    # retried and done: the failed attempts stay in the ledger and count nowhere either
    assert [_purge(world, p).status for p in ("alpha", "delta")] == ["succeeded", "succeeded"]
    assert _fleet(world) == nothing
    # a failure of the workspace's own still counts
    db = SessionLocal()
    try:
        db.add(Job(workspace_id=WS, project_id=TEST_PROJECT, type="deploy_agent",
                   status="failed", payload={}))
        db.commit()
    finally:
        db.close()
    assert _fleet(world) == ({WS: 1, SPOKE: 0}, 1)


def test_a_purge_job_is_not_a_row_the_project_holds_in_the_workspace(two_projects):
    """What an unbind counts as standing in its way."""
    world = two_projects
    world.fail.update({world.a1, world.d1})
    for project in ("alpha", "delta"):
        assert _purge(world, project).status == "failed"
    db = SessionLocal()
    try:
        assert projects_service.rows_in_workspace(db, "alpha", WS)["jobs"] == 1  # its deploy
        # only its journal, which the deletion request already filed there
        assert set(projects_service.rows_in_workspace(db, "delta", WS)) == {"audit_events"}
    finally:
        db.close()


def test_a_running_purge_holds_up_the_image_repositories_of_its_own_workspaces(
        two_projects, monkeypatch):
    world = two_projects
    seen = {}

    def in_the_way(workspace_id: str) -> bool:
        return any("jobs are queued or running" in b for b in image_repositories.blockers(
            context_for_workspace(workspace_id)))

    teardown = project_purge.AGENT_TEARDOWN

    def looks_around(db, agent):
        seen[agent.project_id] = {ws: in_the_way(ws) for ws in (WS, SPOKE)}
        return teardown(db, agent)

    monkeypatch.setattr(project_purge, "AGENT_TEARDOWN", looks_around)
    for project in ("alpha", "delta"):
        assert _purge(world, project).status == "succeeded"
    assert seen == {"alpha": {WS: True, SPOKE: False}, "delta": {WS: False, SPOKE: True}}
    assert not in_the_way(WS) and not in_the_way(SPOKE)
