"""A Harness publish that outlasts the wait must not strand the agent as failed.

Live 2026-12-20 (lab 2, chapter 07): an UpdateHarness took ~6 min to reach READY; the
deploy gave up at 300 s, marked the agent failed with
``TimeoutError: harness … still UPDATING after 300s`` and nothing ever looked again.
The deploy now waits ``harness_ready_timeout_s`` (default 20 min) and, past that, fails
with a distinct ``HarnessPublishTimeout`` the agent detail re-checks against AWS.
"""

import threading
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer import harness as harness_deploy
from app.deployer import harness_reconcile, pipeline
from app.deployer.pipeline import StageResult, create_deployment, execute_deploy_job
from app.models.ledger import Agent, Deployment, Job, SpecSnapshot
from app.schemas.agent import AgentSpec
from app.services.agentcore import harness as hc

HARNESS_ID = "h-123"
ARN = "arn:aws:bedrock-agentcore:us-west-2:111122223333:harness/h-123"


class Clock:
    """Simulated time: the wait's sleeper advances it, so a 6-minute publish is instant."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeHarness:
    """GetHarness answers by simulated time: UPDATING until ``ready_at`` (READY) or
    ``failed_at`` (UPDATE_FAILED)."""

    def __init__(self, clock: Clock, *, ready_at=None, failed_at=None, version="2"):
        self.clock = clock
        self.ready_at = ready_at
        self.failed_at = failed_at
        self.version = version
        self.reads = 0
        self.updates = 0

    def update_harness(self, **kwargs):
        self.updates += 1
        return {"harness": {"harnessId": kwargs["harnessId"], "arn": ARN,
                            "status": "UPDATING", "harnessVersion": self.version}}

    def get_harness(self, harnessId):
        self.reads += 1
        now = self.clock.now
        if self.failed_at is not None and now >= self.failed_at:
            status = "UPDATE_FAILED"
        elif self.ready_at is not None and now >= self.ready_at:
            status = "READY"
        else:
            status = "UPDATING"
        return {"harness": {
            "harnessId": harnessId, "arn": ARN, "status": status,
            "harnessVersion": self.version,
            "failureReason": "role cannot be assumed" if "FAILED" in status else None,
        }}


@pytest.fixture
def world(monkeypatch):
    """A harness method whose deploy stage is real and whose other stages are counted
    no-ops, a simulated clock, and the threads the reconcile starts (to join)."""
    clock = Clock()
    fake = FakeHarness(clock)
    stage_calls: list[str] = []
    for name in ("generate", "package", "provision", "register"):
        monkeypatch.setitem(
            harness_deploy.STAGES, name,
            lambda ctx, agent, _n=name: (stage_calls.append(_n), StageResult(detail=_n))[1],
        )
    monkeypatch.setattr(hc, "time", SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep))
    real_wait = hc.wait_harness_ready
    monkeypatch.setattr(
        hc, "wait_harness_ready", lambda c, h, **kw: real_wait(c, h, sleeper=clock.sleep, **kw)
    )
    monkeypatch.setattr(harness_deploy, "control_client", lambda _ws=None: fake)
    monkeypatch.setattr(harness_reconcile, "control_client", lambda _ws=None: fake)
    threads: list[threading.Thread] = []
    real_start = pipeline.start_deploy_async

    def start(job_id: str) -> threading.Thread:
        thread = real_start(job_id)
        threads.append(thread)
        return thread

    monkeypatch.setattr(pipeline, "start_deploy_async", start)

    def settle() -> None:
        for thread in threads:
            thread.join(timeout=20)

    return SimpleNamespace(clock=clock, fake=fake, calls=stage_calls, settle=settle,
                           threads=threads)


def _publish(*, mode: str = "update") -> tuple[str, str, str]:
    """An agent with a live harness and a queued re-publish; (agent, deployment, job) ids."""
    db = SessionLocal()
    try:
        spec = AgentSpec(name="hr-policy-assistant", method="harness",
                         system_prompt="You are an HR assistant.")
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=spec.name, method="harness",
                      status="deploying", resource_id=HARNESS_ID, arn=ARN, version="1",
                      spec=spec.model_dump())
        db.add(agent)
        db.commit()
        deployment, job = create_deployment(db, agent, mode=mode)
        return agent.id, deployment.id, job.id
    finally:
        db.close()


def _state(agent_id: str, deployment_id: str, job_id: str) -> dict:
    db = SessionLocal()
    try:
        agent, deployment, job = db.get(Agent, agent_id), db.get(Deployment, deployment_id), \
            db.get(Job, job_id)
        snap = db.query(SpecSnapshot).filter(SpecSnapshot.deployment_id == deployment_id).first()
        return {
            "agent": agent.status, "error": agent.error, "version": agent.version,
            "deployment": deployment.status,
            "stages": {s["name"]: s for s in deployment.stages},
            "job": job.status, "job_error": job.error, "aws_version": snap.aws_version,
            "log": job.log,
        }
    finally:
        db.close()


def _time_out(world, monkeypatch, *, wait_s: int = 60) -> tuple[str, str, str]:
    """Run a re-publish whose harness never leaves UPDATING within a ``wait_s`` bound."""
    monkeypatch.setattr(get_settings(), "harness_ready_timeout_s", wait_s)
    ids = _publish()
    execute_deploy_job(ids[2])
    return ids


# ── the wait ────────────────────────────────────────────────────────────────────────


def test_a_publish_slower_than_the_old_300s_wait_still_deploys(world):
    """The observed case: READY ~6 min after UpdateHarness. The agent ends deployed."""
    world.fake.ready_at = world.clock.now + 372
    agent_id, deployment_id, job_id = _publish()

    execute_deploy_job(job_id)

    state = _state(agent_id, deployment_id, job_id)
    assert state["job"] == "succeeded" and state["agent"] == "active"
    assert state["error"] is None and state["version"] == "2"
    assert state["aws_version"] == "2"
    assert world.calls.count("register") == 1
    assert "is UPDATING" in state["log"]  # the long wait is visible in the job log


def test_the_wait_bound_is_configurable(world, monkeypatch):
    monkeypatch.setattr(get_settings(), "harness_ready_timeout_s", 30)
    world.fake.ready_at = world.clock.now + 100  # READY, but after the bound
    agent_id, deployment_id, job_id = _publish()

    execute_deploy_job(job_id)

    assert _state(agent_id, deployment_id, job_id)["job"] == "failed"


def test_a_publish_that_never_finishes_fails_with_a_distinct_timeout(world, monkeypatch):
    agent_id, deployment_id, job_id = _time_out(world, monkeypatch, wait_s=60)

    state = _state(agent_id, deployment_id, job_id)
    assert state["agent"] == "failed" and state["job"] == "failed"
    assert state["error"].startswith("HarnessPublishTimeout:")
    assert "AWS may still finish" in state["error"]
    assert hc.is_publish_timeout(state["error"])
    assert state["stages"]["deploy"]["status"] == "failed"
    assert state["stages"]["register"]["status"] == "pending"


def test_an_aws_failure_is_not_a_timeout(world):
    world.fake.failed_at = world.clock.now + 10
    agent_id, deployment_id, job_id = _publish()

    execute_deploy_job(job_id)

    state = _state(agent_id, deployment_id, job_id)
    assert state["agent"] == "failed" and "UPDATE_FAILED" in state["error"]
    assert not hc.is_publish_timeout(state["error"])


def test_the_legacy_300s_error_is_recognised():
    assert hc.is_publish_timeout(
        "TimeoutError: harness anycompany_hr_policy_assistant-pMRtv0Yfks still UPDATING after 300s"
    )
    assert not hc.is_publish_timeout("RuntimeError: harness h entered UPDATE_FAILED: boom")
    assert not hc.is_publish_timeout(None)


# ── reconcile on load / refresh ─────────────────────────────────────────────────────


def _get(client, agent_id: str) -> dict:
    res = client.get(f"/api/agents/{agent_id}")
    assert res.status_code == 200, res.text
    return res.json()


def test_refresh_marks_an_agent_deployed_once_aws_reports_ready(world, monkeypatch, client):
    ids = _time_out(world, monkeypatch)
    agent_id, deployment_id, job_id = ids
    assert world.calls.count("register") == 0
    assert _state(*ids)["aws_version"] is None  # nothing stamped by a failed deploy
    world.fake.ready_at = world.clock.now  # AWS finished after the wait gave up

    body = _get(client, agent_id)
    world.settle()

    assert body["status"] == "deploying"  # the rest of the pipeline is running
    state = _state(*ids)
    assert state["agent"] == "active" and state["error"] is None
    assert state["deployment"] == "succeeded" and state["job"] == "succeeded"
    assert state["job_error"] is None
    assert state["version"] == "2" and state["aws_version"] == "2"
    assert state["stages"]["deploy"]["status"] == "succeeded"
    assert "READY" in state["stages"]["deploy"]["detail"]
    assert state["stages"]["register"]["status"] == "succeeded"
    assert world.calls.count("register") == 1
    assert _get(client, agent_id)["status"] == "active"


def test_reconcile_is_idempotent(world, monkeypatch, client):
    ids = _time_out(world, monkeypatch)
    world.fake.ready_at = world.clock.now

    _get(client, ids[0])
    world.settle()
    reads = world.fake.reads
    first = _state(*ids)
    _get(client, ids[0])
    _get(client, ids[0])
    world.settle()

    assert world.fake.reads == reads  # an active agent is not looked at again
    assert _state(*ids) == first
    assert world.calls.count("register") == 1
    assert len(world.threads) == 1
    db = SessionLocal()
    try:
        assert db.query(SpecSnapshot).filter(SpecSnapshot.deployment_id == ids[1]).count() == 1
    finally:
        db.close()


def test_two_reconciles_racing_resume_the_job_once(world, monkeypatch):
    """The failed → queued flip is one conditional UPDATE: of two callers holding the
    same stale view exactly one wins."""
    ids = _time_out(world, monkeypatch)
    world.fake.ready_at = world.clock.now
    first, second = SessionLocal(), SessionLocal()
    try:
        a, b = first.get(Agent, ids[0]), second.get(Agent, ids[0])
        assert harness_reconcile.reconcile_publish_timeout(first, a) is True
        assert harness_reconcile.reconcile_publish_timeout(second, b) is False
    finally:
        first.close()
        second.close()
    world.settle()

    assert world.calls.count("register") == 1
    assert _state(*ids)["agent"] == "active"


def test_refresh_keeps_the_failure_when_aws_reports_failed(world, monkeypatch, client):
    ids = _time_out(world, monkeypatch)
    world.fake.failed_at = world.clock.now

    body = _get(client, ids[0])

    assert body["status"] == "failed"
    assert "UPDATE_FAILED" in body["error"] and "role cannot be assumed" in body["error"]
    state = _state(*ids)
    assert state["agent"] == "failed" and state["job"] == "failed"
    assert "role cannot be assumed" in state["stages"]["deploy"]["detail"]
    assert world.calls.count("register") == 0
    reads = world.fake.reads
    _get(client, ids[0])  # settled: no longer a timeout, AWS is not asked again
    assert world.fake.reads == reads


def test_refresh_leaves_a_publish_that_is_still_updating_pending(world, monkeypatch, client):
    ids = _time_out(world, monkeypatch)
    before = _state(*ids)

    body = _get(client, ids[0])

    assert body["status"] == "failed" and body["error"].startswith("HarnessPublishTimeout:")
    assert _state(*ids) == before
    assert world.threads == []
    # and it can still land later
    world.fake.ready_at = world.clock.now
    _get(client, ids[0])
    world.settle()
    assert _state(*ids)["agent"] == "active"


def test_refresh_reconciles_the_failure_recorded_before_this_change(world, client):
    """The live row: failed with the old 300 s TimeoutError text, stale version 1."""
    world.fake.version = "3"
    world.fake.ready_at = world.clock.now
    agent_id, deployment_id, job_id = _publish()
    legacy = f"TimeoutError: harness {HARNESS_ID} still UPDATING after 300s"
    db = SessionLocal()
    try:
        deployment, job, agent = (db.get(Deployment, deployment_id), db.get(Job, job_id),
                                  db.get(Agent, agent_id))
        deployment.stages = [
            {**s, "status": "succeeded"} if s["name"] in ("generate", "package", "provision")
            else {**s, "status": "failed", "detail": legacy} if s["name"] == "deploy" else s
            for s in deployment.stages
        ]
        deployment.status, job.status, job.error = "failed", "failed", legacy
        agent.status, agent.error = "failed", legacy
        db.commit()
    finally:
        db.close()

    _get(client, agent_id)
    world.settle()

    state = _state(agent_id, deployment_id, job_id)
    assert state["agent"] == "active" and state["job"] == "succeeded"
    assert state["version"] == "3" and state["aws_version"] == "3"
    assert world.calls == ["register"]  # the stages that had succeeded do not run again


def test_a_failure_that_is_not_a_timeout_is_never_reconciled(world, client):
    """A READY harness does not rescue an agent whose deploy failed for another reason."""
    world.fake.ready_at = world.clock.now
    agent_id, deployment_id, job_id = _publish()
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status, agent.error = "failed", "RuntimeError: bad role arn"
        db.commit()
    finally:
        db.close()

    assert _get(client, agent_id)["status"] == "failed"
    assert world.fake.reads == 0
    assert world.threads == []
