"""A version `live` goes back to finds its memory in its role again, however far back it is
(`agent_iam.allow_version`), and never a memory of another project."""

import json
import random
from types import SimpleNamespace

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.dlc import releases
from app.models.dlc import ReleaseRecord
from app.models.ledger import Agent, ManagedMemory
from app.schemas.agent import AgentSpec
from app.services import agent_iam, agent_images, memory_ownership
from app.services.agentcore import harness as hc
from app.services.snapshots import record_snapshot
from app.services.workspace import context_for_workspace, merge_workspace_resources

from .conftest import client_error
from .image_world import byoc, uri
from .skill_world import MINE, OTHER, agent_row, set_agent, unique
from .test_image_guard import _move, deployed, gate, redeploy, roll_back, world  # noqa: F401

DEFAULT = "mem-shared"
ON, OFF = {"short_term": True, "long_term": False}, {"short_term": False, "long_term": False}


@pytest.fixture
def gated(world, monkeypatch):  # noqa: F811
    """(world, agent): version 2 serves on `live`, without memory."""
    agent_id = gate(world, monkeypatch)
    merge_workspace_resources(context_for_workspace(DEFAULT_WORKSPACE_ID), {
        "memory_id": DEFAULT})
    monkeypatch.setattr(memory_ownership, "control_client", lambda ws: SimpleNamespace(
        get_memory=lambda memoryId: {"memory": {"status": "ACTIVE", "strategies": []}}))
    return world, agent_id


def own(memory_id: str, project: str) -> None:
    db = SessionLocal()
    try:
        with project_context(project):
            db.add(ManagedMemory(workspace_id=DEFAULT_WORKSPACE_ID, memory_id=memory_id,
                                 origin="created"))
            db.commit()
    finally:
        db.close()


def publish(w, agent_id, memory, *, image="team/v1", project=MINE, sign=True) -> None:
    deployed(w, redeploy(w, agent_id, byoc("mine", uri(image, "v"), memory=memory),
                         project=project))
    if not sign:
        return
    db = SessionLocal()
    try:
        with project_context(project):
            record = releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id)
            record.gate_report = {"verdict": "PASS"}
            releases.sign(db, record, db.get(Agent, agent_id), w.control, actor="signer")
            db.commit()
    finally:
        db.close()


def memories(w, role) -> list[str]:
    found = [s["Resource"] for document in w.iam.policies[role].values()
             for s in document["Statement"] if s.get("Sid") == "AgentCoreMemory"]
    assert len(found) <= 1
    return [arn.rpartition(":memory/")[2] for r in found for arn in agent_iam._as_list(r)]


def role_of(w, version) -> str:
    return w.control.runtimes["mine-1"]["versions"][version]["roleArn"].rpartition("/")[2]


def test_going_back_several_times_gives_the_memory_back_before_live_moves(gated, monkeypatch):
    w, agent_id = gated
    publish(w, agent_id, ON)
    for _ in range(3):
        publish(w, agent_id, OFF)
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    assert memories(w, role) == []  # neither what serves nor the next one back uses it
    seen = []
    w.control.on_start = lambda detail: seen.append(memories(w, role))
    assert [roll_back(w, agent_id) for _ in range(3)] == ["5", "4", "3"]
    assert seen == [[], [], [DEFAULT]] and w.slept == [agent_images.ROLE_CHANGE_S]
    # the next publish keeps it for the version that serves
    publish(w, agent_id, OFF, sign=False)
    assert memories(w, role) == [DEFAULT]


def test_a_memory_of_ones_own_is_given_back_next_to_the_one_in_use(gated):
    w, agent_id = gated
    own("mem-mine", MINE)
    publish(w, agent_id, {**ON, "memory_id": "mem-mine"})
    for _ in range(3):
        publish(w, agent_id, ON)
    role = role_of(w, "3")
    assert memories(w, role) == [DEFAULT]
    for _ in range(3):
        roll_back(w, agent_id)
    assert set(memories(w, role)) == {DEFAULT, "mem-mine"}


def test_image_and_memory_are_given_back_together(gated, monkeypatch):
    w, agent_id = gated
    publish(w, agent_id, ON, image="team/v2")
    for _ in range(3):
        publish(w, agent_id, OFF, image="team/v3")
    writes, real = [], w.iam.put_role_policy
    monkeypatch.setattr(w.iam, "put_role_policy",
                        lambda **k: (writes.append(k["PolicyName"]), real(**k))[1])
    for _ in range(3):
        roll_back(w, agent_id)
    assert len(writes) == 1 and w.slept == [agent_images.ROLE_CHANGE_S]
    role = role_of(w, "3")
    assert memories(w, role) == [DEFAULT] and "team/v2" in w.pull_statement(role)


def test_live_stays_when_the_memory_cannot_be_given_back(gated, monkeypatch):
    w, agent_id = gated
    publish(w, agent_id, ON)
    for _ in range(3):
        publish(w, agent_id, OFF)
    roll_back(w, agent_id)
    roll_back(w, agent_id)

    def denied(**_):
        raise client_error("AccessDenied")

    monkeypatch.setattr(w.iam, "put_role_policy", denied)
    response = w.client_.post(f"/api/agents/{agent_id}/release/rollback", json={"note": ""},
                              headers={"X-Project": MINE})
    assert response.status_code == 502
    assert response.json()["code"] == "release.role_not_updated"
    assert w.control.runtimes["mine-1"]["endpoints"]["live"] == "4"


# ── an agent that moved ─────────────────────────────────────────────────────


def test_new_code_does_not_get_the_memory_of_the_project_an_agent_came_from(gated):
    w, agent_id = gated
    own("mem-theirs", MINE)
    publish(w, agent_id, {**ON, "memory_id": "mem-theirs"})
    old = role_of(w, "3")
    before = json.dumps(w.iam.policies[old])
    _move(w, agent_id, OTHER, out_of=MINE)
    publish(w, agent_id, OFF, project=OTHER)
    new = role_of(w, "4")
    assert new != old and memories(w, new) == []
    assert json.dumps(w.iam.policies[old]) == before  # what served until now has its memory
    publish(w, agent_id, OFF, project=OTHER)
    assert role_of(w, "5") == new and memories(w, new) == []
    db = SessionLocal()
    try:
        with project_context(OTHER):
            for _ in range(2):
                releases.rollback(db, db.get(Agent, agent_id), w.control, actor="ops")
            db.commit()
    finally:
        db.close()
    assert w.control.runtimes["mine-1"]["endpoints"]["live"] == "3"
    assert memories(w, new) == [] and memories(w, old) == ["mem-theirs"]


def test_a_memory_that_is_now_another_projects_is_not_given_back(gated):
    w, agent_id = gated
    own("mem-x", MINE)
    publish(w, agent_id, {**ON, "memory_id": "mem-x"})
    for _ in range(3):
        publish(w, agent_id, OFF)
    db = SessionLocal()
    with project_context(None):
        db.query(ManagedMemory).update({"project_id": OTHER})
        db.commit()
    db.close()
    roll_back(w, agent_id)
    roll_back(w, agent_id)
    response = w.client_.post(f"/api/agents/{agent_id}/release/rollback", json={"note": ""},
                              headers={"X-Project": MINE})
    assert response.status_code == 409
    assert response.json()["code"] == "release.version_of_another_project"
    assert w.control.runtimes["mine-1"]["endpoints"]["live"] == "4"
    assert memories(w, role_of(w, "3")) == []


# ── a Harness ───────────────────────────────────────────────────────────────


def _harness(w, monkeypatch, memory_by_version) -> tuple[str, str]:
    """Released versions 1, 2, …; the role is as the last publish left it."""
    body = {"name": unique("h"), "method": "harness", "system_prompt": "x"}
    db = SessionLocal()
    try:
        with project_context(MINE):
            agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=body["name"], method="harness",
                          status="active", project_id=MINE, resource_id="h-1", version="1",
                          endpoint_mode="live", spec={})
            db.add(agent)
            db.flush()
            for n, memory in enumerate(memory_by_version, 1):
                agent.spec = AgentSpec(**body, memory=memory).model_dump()
                record_snapshot(db, agent).aws_version = str(n)
                if n > 1:
                    db.add(ReleaseRecord(
                        workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
                        candidate_version=str(n), candidate_endpoint="candidate",
                        previous_live_version=str(n - 1), decision="released",
                        decided_at=releases._now()))
                agent.version = str(n)
                db.flush()
            db.commit()
            agent_id = agent.id
    finally:
        db.close()
    role = agent_iam.role_name_for(body["name"], agent_id)
    monkeypatch.setattr(hc, "get_harness", lambda c, i, version=None: {
        "harnessVersion": version, "executionRoleArn": f"arn:aws:iam::1:role/{role}"})
    row = agent_row(agent_id)
    agent_iam.provision_execution_role(
        row, AgentSpec(**row.spec), SimpleNamespace(per_agent_execution_roles=True),
        context_for_workspace(DEFAULT_WORKSPACE_ID), iam=w.iam)
    return agent_id, role


def test_a_harness_gets_its_memory_back(gated, monkeypatch):
    w, _ = gated
    agent_id, role = _harness(w, monkeypatch, [ON, OFF, OFF])
    assert memories(w, role) == []
    live = [("3", [])]
    monkeypatch.setattr(releases, "endpoint_version", lambda *a: live[-1][0])
    monkeypatch.setattr(releases, "point_endpoint",
                        lambda c, a, name, v, **_: live.append((v, memories(w, role))))
    roll_back(w, agent_id)
    roll_back(w, agent_id)
    assert live[1:] == [("2", []), ("1", [DEFAULT])]


# ── any order ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("seed_", range(6))
def test_whatever_live_serves_has_its_memory_and_its_image(gated, seed_):
    w, agent_id = gated
    rng = random.Random(4000 + seed_)
    own("mem-mine", MINE)
    choices = {"none": OFF, DEFAULT: ON, "mem-mine": {**ON, "memory_id": "mem-mine"}}
    uses = {"1": "none", "2": "none"}
    backs = 0
    for _ in range(30):
        db = SessionLocal()
        with project_context(None):
            can_go_back = releases.last_released(db, agent_id) is not None
        db.close()
        if can_go_back and rng.random() < 0.45:
            roll_back(w, agent_id)
            backs += 1
        else:
            name = rng.choice(list(choices))
            set_agent(agent_id, status="active")
            publish(w, agent_id, choices[name], image=f"team/v{rng.randint(1, 3)}",
                    sign=rng.random() < 0.8)
            uses[agent_row(agent_id).version] = name
        live = w.control.runtimes["mine-1"]["endpoints"]["live"]
        role = role_of(w, live)
        assert uses[live] == "none" or uses[live] in memories(w, role)
        image = w.control._answer("mine-1", live)["agentRuntimeArtifact"][
            "containerConfiguration"]["containerUri"]
        assert image.partition("/")[2].partition("@")[0] in w.pull_statement(role)
    assert backs > 5
