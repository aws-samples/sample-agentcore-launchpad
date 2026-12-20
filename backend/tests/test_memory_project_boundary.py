"""The Memory console in a workspace bound to several projects.

The bootstrap memory is shared by every project of a workspace and partitioned only by
actor (``<agent>__<human>``), so an actor of another project must be neither listed nor
readable — by a member or by an administrator (``docs/architecture.md`` §Projects).
No AWS: every client is a stub."""

from types import SimpleNamespace

import pytest

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import Agent
from tests.conftest import set_default_resources
from tests.test_project_memory import StubData, _wire
from tests.test_project_scope import (  # noqa: F401
    HOME,
    _agent,
    _login,
    _member_of,
    _project,
    _user,
    app,
)

SHARED = "launchpad_memory-SHARED01"


def _mark_deleted(agent_id: str) -> None:
    db = SessionLocal()
    try:
        with project_context(None):
            db.get(Agent, agent_id).status = "deleted"
            db.commit()
    finally:
        db.close()


@pytest.fixture
def world(app, monkeypatch):  # noqa: F811
    set_default_resources({"memory_id": SHARED})
    _project("alpha")  # bound next to the default project: two projects, one workspace
    mine = _agent("alpha-agent", "alpha")
    gone = _agent("alpha-retired", "alpha")
    _mark_deleted(gone)
    theirs = _agent("default-agent", HOME)
    preset = _agent("architect", None, system_key="aws-agent-solution-architect")
    joan = _user("joan", grant=False)
    _member_of("alpha", joan)
    _user("root", role="admin", grant=False)
    actors = [f"{mine}__joan", f"{gone}__joan", f"{theirs}__lab01", f"{preset}__joan",
              "default", "ghost__joan"]
    data = StubData({SHARED: {
        "list_actors": {"actorSummaries": [{"actorId": a} for a in actors]},
        "list_sessions": {"sessionSummaries": [{"sessionId": "s1", "actorId": "x"}]},
        "list_events": {"events": [{"eventId": "e1", "payload": []}]},
        "list_memory_records": {"memoryRecordSummaries": [
            {"memoryRecordId": "r1", "content": {"text": "fact"}}]},
        "retrieve_memory_records": {"memoryRecordSummaries": [
            {"memoryRecordId": "r1", "content": {"text": "fact"}, "score": 0.9}]},
    }})
    _wire(monkeypatch, data, memories=[{"id": SHARED}])
    return SimpleNamespace(mine=mine, gone=gone, theirs=theirs, preset=preset, data=data)


def _as_member(app):  # noqa: F811
    return _login(app, "joan")


def test_a_member_lists_only_the_project_its_presets_and_its_own_deleted_agents(world, app):  # noqa: F811
    body = _as_member(app).get("/api/memory/actors").json()
    by_actor = {a["actor_id"]: a for a in body["items"]}
    assert set(by_actor) == {
        f"{world.mine}__joan", f"{world.gone}__joan", f"{world.preset}__joan",
    }
    assert by_actor[f"{world.mine}__joan"]["agent_name"] == "alpha-agent"
    assert by_actor[f"{world.mine}__joan"]["agent_deleted"] is False
    # a preset resolves by name instead of falling through to "deleted"
    assert by_actor[f"{world.preset}__joan"]["agent_name"] == "architect"
    assert by_actor[f"{world.preset}__joan"]["agent_deleted"] is False
    # the project's own really-deleted agent keeps its name and the flag
    assert by_actor[f"{world.gone}__joan"]["agent_name"] == "alpha-retired"
    assert by_actor[f"{world.gone}__joan"]["agent_deleted"] is True


def test_every_read_keyed_by_another_projects_actor_is_a_404(world, app):  # noqa: F811
    joan = _as_member(app)
    foreign = f"{world.theirs}__lab01"
    for path, params in (
        ("/api/memory/sessions", {"actor_id": foreign}),
        ("/api/memory/events", {"actor_id": foreign, "session_id": "s1"}),
        ("/api/memory/namespaces", {"actor_id": foreign}),
        ("/api/memory/namespaces", {"actor_id": foreign, "session_id": "s1"}),
        ("/api/memory/records", {"actor_id": foreign}),
        ("/api/memory/records", {"actor_id": foreign, "session_id": "s1"}),
        ("/api/memory/records", {"namespace": f"/facts/{foreign}"}),
        ("/api/memory/extraction-jobs", {"actor_id": foreign}),
    ):
        res = joan.get(path, params=params)
        assert res.status_code == 404, (path, params, res.text)
        assert res.json()["code"] == "memory.actor_not_found", (path, res.text)
    res = joan.post("/api/memory/records/search",
                    json={"query": "q", "actor_id": foreign})
    assert res.status_code == 404
    res = joan.post("/api/memory/records/search",
                    json={"query": "q", "namespace": f"/facts/{foreign}"})
    assert res.status_code == 404
    # nothing was asked of AWS for it
    assert world.data.calls == []


def test_a_namespace_prefix_cannot_sweep_every_projects_records(world, app):  # noqa: F811
    joan = _as_member(app)
    for namespace in ("/facts", "/facts/", "/facts/default"):
        assert joan.get("/api/memory/records", params={"namespace": namespace}).status_code == 404
        res = joan.post("/api/memory/records/search", json={"query": "q", "namespace": namespace})
        assert res.status_code == 404, namespace


def test_an_unscoped_actor_is_not_reachable(world, app):  # noqa: F811
    res = _as_member(app).get("/api/memory/sessions", params={"actor_id": "default"})
    assert res.status_code == 404


def test_the_projects_own_actors_still_read(world, app):  # noqa: F811
    joan = _as_member(app)
    actor = f"{world.mine}__joan"
    assert joan.get("/api/memory/sessions", params={"actor_id": actor}).status_code == 200
    events = joan.get("/api/memory/events", params={"actor_id": actor, "session_id": "s1"})
    assert events.status_code == 200
    assert joan.get("/api/memory/namespaces", params={"actor_id": actor}).status_code == 200
    assert joan.get("/api/memory/records", params={"actor_id": actor}).status_code == 200
    assert joan.get("/api/memory/records",
                    params={"namespace": f"/facts/{actor}"}).status_code == 200
    res = joan.post("/api/memory/records/search", json={"query": "q", "actor_id": actor})
    assert res.status_code == 200
    # the project's deleted agent and a preset are its own too
    for other in (f"{world.gone}__joan", f"{world.preset}__joan"):
        assert joan.get("/api/memory/sessions", params={"actor_id": other}).status_code == 200


def test_extraction_jobs_list_drops_another_projects_actors(world, app, monkeypatch):  # noqa: F811
    world.data.by_memory[SHARED]["list_memory_extraction_jobs"] = {"jobs": [
        {"jobId": "j1", "actorId": f"{world.mine}__joan", "sessionId": "s1"},
        {"jobId": "j2", "actorId": f"{world.theirs}__lab01", "sessionId": "s1"},
    ]}
    res = _as_member(app).get("/api/memory/extraction-jobs")
    assert res.status_code == 200, res.text
    assert [j["job_id"] for j in res.json()["items"]] == ["j1"]


def test_an_administrator_sees_the_current_project_only(world, app):  # noqa: F811
    root = _login(app, "root")
    home = {a["actor_id"] for a in root.get(
        "/api/memory/actors", headers={"X-Project": HOME}).json()["items"]}
    assert home == {f"{world.theirs}__lab01", f"{world.preset}__joan"}
    assert root.get("/api/memory/sessions", headers={"X-Project": HOME},
                    params={"actor_id": f"{world.mine}__joan"}).status_code == 404
    # switching project is how an administrator reaches the other one
    alpha = {a["actor_id"] for a in root.get(
        "/api/memory/actors", headers={"X-Project": "alpha"}).json()["items"]}
    assert f"{world.mine}__joan" in alpha and f"{world.theirs}__lab01" not in alpha
    assert root.get("/api/memory/sessions", headers={"X-Project": "alpha"},
                    params={"actor_id": f"{world.mine}__joan"}).status_code == 200
