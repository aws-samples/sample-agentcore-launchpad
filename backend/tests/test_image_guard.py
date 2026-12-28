"""Which container image an agent may be deployed from.

Every case goes through the real route and the real deploy job, up to the address that
AgentCore is given; ECR, IAM and AgentCore are the stand-ins of `image_world.py`."""

import random
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import delete, select

from app.core import ecr_images
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal, engine
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.deployer import byoc as byoc_method
from app.deployer import pipeline
from app.models.ledger import Agent, AuditEvent, Deployment, SpecSnapshot
from app.models.platform_settings import PlatformSetting
from app.models.project_image import EARLIER, MOVED, PROMOTED, ProjectImage
from app.models.project_isolation import KIND_ECR_REPO, STATUS_READY, ProjectResource
from app.schemas.agent import AgentSpec
from app.services import agent_iam, agent_images, aws_clients, project_storage
from app.services.workspace import context_for_workspace

from .conftest import set_default_resources
from .image_world import (
    REGISTRY,
    SHARED,
    ImageWorld,
    byoc,
    digest_of,
    tag_of,
    uri,
)
from .skill_world import BUCKET, MINE, OTHER, add_project, agent_row, set_agent, unique
from .test_skill_path_guard import _job

LIVE = {"version": "1", "resource_id": "mine-1",
        "arn": "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/mine-1"}


@pytest.fixture
def world(client, monkeypatch):
    w = ImageWorld()
    set_default_resources({
        "execution_role_arn": "arn:aws:iam::111122223333:role/launchpad-test-execution",
        "artifacts_bucket": BUCKET, "ecr_repo": SHARED, "ecr_repo_uri": f"{REGISTRY}/{SHARED}",
    })
    add_project()

    class Session:
        def client(self, service, **_):
            return w.client(service)

    monkeypatch.setattr(aws_clients, "get_session", lambda *a, **k: Session())
    aws_clients.reset_cache()
    monkeypatch.setattr(pipeline, "start_deploy_async", lambda job_id: None)
    from app.routers import agents as agents_router

    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    from app.services import cost_tags

    monkeypatch.setattr(cost_tags, "tag_quietly", lambda *a, **k: None)
    # nothing after the runtime is of interest
    monkeypatch.setitem(pipeline.get_method("byoc"), "register",
                        lambda ctx, agent: pipeline.StageResult(skipped=True))
    w.client_ = client
    return w


def create(w, name, image, *, project=MINE):
    return w.client_.post("/api/agents", json=byoc(name, image),
                          headers={"X-Project": project})


def redeploy(w, agent_id, body, *, project=MINE):
    return w.client_.post(f"/api/agents/{agent_id}/redeploy", json=body,
                          headers={"X-Project": project})


def run(response):
    assert response.status_code == 202, response.text
    pipeline.execute_deploy_job(response.json()["job_id"])
    return _job(response.json()["job_id"])


def deployed(w, response) -> str:
    job = run(response)
    assert job.status == "succeeded", job.error
    return w.control.deployed[-1]


def seed(w, name, image, *, project=MINE, serves=None, **fields) -> str:
    """A BYOC agent as an earlier version stored and deployed it."""
    db = SessionLocal()
    try:
        with project_context(project):
            body = byoc(name, image)
            agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=body["name"], method="byoc",
                          project_id=project, spec=AgentSpec(**body).model_dump(),
                          **{"status": "active", **LIVE, **fields})
            db.add(agent)
            db.commit()
            w.control.add("mine-1", serves or image)
            return agent.id
    finally:
        db.close()


def rows() -> set[tuple[str, str, str]]:
    db = SessionLocal()
    try:
        with project_context(None):
            return {(r.project_id, r.reference, r.source)
                    for r in db.scalars(select(ProjectImage))}
    finally:
        db.close()


def give(project: str, reference: str, source: str = PROMOTED) -> None:
    db = SessionLocal()
    try:
        agent_images.remember(db, DEFAULT_WORKSPACE_ID, project, [reference], source)
        db.commit()
    finally:
        db.close()


def refused(response, code="byoc.image_not_available", status=404) -> dict:
    assert (response.status_code, response.json().get("code")) == (status, code), response.text
    return response.json()


# ── the platform's repositories ──────────────────────────────────────────────


@pytest.mark.parametrize("by", ["tag", "digest"])
def test_a_project_deploys_the_image_its_own_agent_built(world, by):
    _, digest = world.built("builder", MINE, version=3)
    reference = tag_of("builder", 3) if by == "tag" else digest
    assert deployed(world, create(world, "runner", uri(SHARED, reference))) == uri(SHARED, digest)


@pytest.mark.parametrize("recorded", [True, False])
@pytest.mark.parametrize("by", ["tag", "digest"])
def test_another_projects_image_is_refused(world, by, recorded):
    _, digest = world.built("theirs", OTHER, digest_recorded=recorded)
    image = uri(SHARED, tag_of("theirs") if by == "tag" else digest)
    refused(create(world, "asks", image))
    mine = seed(world, "mine", uri(SHARED, tag_of("mine-old")))
    refused(redeploy(world, mine, byoc("mine", image)))
    assert agent_row(mine).status == "active" and world.control.deployed == []


def test_every_refusal_reads_the_same(world):
    """An image of another project, one nobody knows, one that does not exist and a
    repository that does not exist: nothing tells them apart."""
    _, digest = world.built("theirs", OTHER)
    world.ecr.push(SHARED, "by-hand", "x")
    world.ecr.push(SHARED, None, "untagged")
    world.ecr.push(SHARED, "skill-lab-worker-0123456789ab")
    world.ecr.push(SHARED, "coding-runtime-0123456789ab")
    world.ecr.push(f"{SHARED}/alpha", tag_of("theirs-2"))
    images = [uri(SHARED, r) for r in (
        tag_of("theirs"), digest, "by-hand", "nothing", digest_of("nothing"),
        digest_of("untagged"), "skill-lab-worker-0123456789ab", "coding-runtime-0123456789ab")]
    images += [uri(f"{SHARED}/alpha", tag_of("theirs-2")), uri(f"{SHARED}/none", "x")]
    answers = {str(refused(create(world, "asks", image))).replace(image, "IMAGE")
               .split("'request_id'")[0] for image in images}
    assert len(answers) == 1
    # the wizard's question about an image's platforms says no more either
    seen = {str(world.client_.get(
        "/api/agents/byoc/image-platforms", params={"image_uri": image},
        headers={"X-Project": MINE}).json()).replace(image, "IMAGE") for image in images}
    assert len(seen) == 1 and "not available in this project" in seen.pop()


def test_a_digest_is_looked_up_by_all_its_tags(world):
    """Pushed again under a name of one's own, another project's image stays theirs."""
    _, digest = world.built("theirs", OTHER, content="same", digest_recorded=False)
    world.built("mine", MINE, content="same", digest_recorded=False)
    for reference in (digest, tag_of("mine"), tag_of("theirs")):
        refused(create(world, "asks", uri(SHARED, reference)))


def test_an_image_both_projects_built_belongs_to_both(world):
    _, digest = world.built("theirs", OTHER, content="same")
    world.built("mine", MINE, content="same")
    assert deployed(world, create(world, "asks", uri(SHARED, digest))) == uri(SHARED, digest)


def test_a_name_that_was_used_before_does_not_open_the_earlier_agents_images(world):
    """`bot` of one project was deleted, its images stayed; another project's `bot` is new."""
    then = datetime(2026, 1, 10, tzinfo=UTC)
    for version, recorded in ((3, True), (4, False)):
        world.built("bot", OTHER, version=version, status="deleted", created=then,
                    pushed=then + timedelta(days=1), digest_recorded=recorded)
    _, new = world.built("bot", MINE, version=1)
    world.built("bot", MINE, version=9, digest_recorded=False, status="deleted")
    for version in (3, 4, 9):  # 9: pushed when both could have built it, and no digest kept
        refused(create(world, "asks", uri(SHARED, tag_of("bot", version))))
    assert deployed(world, create(world, "asks", uri(SHARED, tag_of("bot")))) == uri(SHARED, new)


def test_an_image_from_before_digests_were_kept_is_found_by_its_tag(world):
    _, digest = world.built("old", MINE, digest_recorded=False,
                            created=datetime(2026, 1, 1, tzinfo=UTC),
                            pushed=datetime(2026, 2, 1, tzinfo=UTC))
    assert deployed(world, create(world, "asks", uri(SHARED, digest))) == uri(SHARED, digest)
    # but not when it was pushed before the only agent of that name existed
    world.built("late", MINE, digest_recorded=False, created=datetime(2026, 5, 1, tzinfo=UTC),
                pushed=datetime(2026, 2, 1, tzinfo=UTC))
    refused(create(world, "asks-2", uri(SHARED, tag_of("late"))))


def test_a_deleted_agents_image_stays_usable_in_its_project(world):
    _, digest = world.built("gone", MINE, status="deleted")
    assert deployed(world, create(world, "asks", uri(SHARED, digest))) == uri(SHARED, digest)


def test_a_projects_own_repository_is_its_own(world):
    digest = world.ecr.push(f"{SHARED}/{MINE}", "anything")
    image = uri(f"{SHARED}/{MINE}", "anything")
    assert deployed(world, create(world, "asks", image)) == uri(f"{SHARED}/{MINE}", digest)
    refused(create(world, "asks-2", image, project=OTHER))


def test_a_workspace_with_another_repository_name_guards_both(world):
    set_default_resources({"ecr_repo": "team-images", "artifacts_bucket": BUCKET})
    for repository in ("team-images", SHARED):
        world.ecr.push(repository, "by-hand")
        refused(create(world, "asks", uri(repository, "by-hand")))
    # a row of the upgrade is for one tag of one repository, and never for the platform's own
    give(MINE, "team-images:by-hand", EARLIER)
    assert create(world, "asks", uri("team-images", "by-hand")).status_code == 202
    refused(create(world, "asks-2", uri(SHARED, "by-hand")))
    world.ecr.push("team-images", "coding-runtime-0123456789ab")
    give(MINE, "team-images:coding-runtime-0123456789ab", EARLIER)
    refused(create(world, "asks-2", uri("team-images", "coding-runtime-0123456789ab")))


# ── repositories of one's own ────────────────────────────────────────────────


def test_an_image_in_an_ordinary_repository_deploys_as_before(world):
    digest = world.ecr.push("team/my-app", "v1")
    assert deployed(world, create(world, "asks", uri("team/my-app", "v1"))) == uri(
        "team/my-app", digest)
    # its platforms were read from the digest, too
    assert world.ecr.asked[-1] == ("team/my-app", {"imageDigest": digest})
    assert world.pull_statement(_role("asks")) == ["team/my-app"]
    assert agent_row(_id("asks")).spec["byoc"]["image_uri"] == uri("team/my-app", "v1")


@pytest.mark.parametrize("owner,allowed", [
    (None, True), (MINE, True), ("shared", True), ("platform", True), ("", True),
    (OTHER, False), ("not-bound-here", False)])
def test_a_repository_tagged_for_another_project_is_refused(world, owner, allowed):
    world.ecr.push("team/my-app", "v1")
    if owner is not None:
        world.ecr.tags["team/my-app"]["launchpad:project"] = owner
    response = create(world, "asks", uri("team/my-app", "v1"))
    if allowed:
        assert response.status_code == 202, response.text
    else:
        body = refused(response)
        world.ecr.push("team/plain", "v1")
        other = refused(create(world, "asks", uri("team/plain", "nothing")))
        assert body["message"].replace("my-app:v1", "") == other["message"].replace(
            "plain:nothing", "")


def test_tags_that_may_not_be_read_do_not_stop_an_ordinary_repository(world):
    """A workspace role from before `ecr:ListTagsForResource` on every repository."""
    world.ecr.push("team/my-app", "v1")
    world.ecr.deny.add("ListTagsForResource")
    job = run(create(world, "asks", uri("team/my-app", "v1")))
    assert job.status == "succeeded" and "could not be read" in str(job.log)


def test_ecr_that_does_not_answer_is_no_permission(world, monkeypatch):
    from .conftest import client_error

    world.ecr.push("team/my-app", "v1")
    world.built("builder", MINE)

    def down(**_):
        raise client_error("ThrottlingException", operation="x")

    monkeypatch.setattr(world.ecr, "list_tags_for_resource", down)
    refused(create(world, "asks", uri("team/my-app", "v1")), "byoc.image_unreadable", 502)
    world.ecr.deny.add("DescribeImages")
    refused(create(world, "asks", uri(SHARED, tag_of("builder"))), "byoc.image_unreadable", 502)


# ── every way into a deploy ──────────────────────────────────────────────────


def _id(name) -> str:
    db = SessionLocal()
    try:
        with project_context(None):
            return db.scalars(select(Agent.id).where(
                Agent.name == unique(name), Agent.status != "deleted")).one()
    finally:
        db.close()


def _role(name) -> str:
    return agent_iam.role_name_for(unique(name), _id(name))


def _snapshot(agent_id, image) -> None:
    db = SessionLocal()
    try:
        with project_context(MINE):
            db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, seq=1,
                                spec=AgentSpec(**byoc("mine", image)).model_dump()))
            db.commit()
    finally:
        db.close()


def _rollback(w, agent_id):
    return w.client_.post(f"/api/agents/{agent_id}/snapshots/1/rollback",
                          headers={"X-Project": MINE})


def _inbound(w, agent_id):
    return w.client_.post(f"/api/agents/{agent_id}/inbound-auth", json={"inbound_auth": None},
                          headers={"X-Project": MINE})


@pytest.mark.parametrize("again", [_rollback, _inbound])
def test_a_stored_image_is_checked_when_it_is_published_again(world, again):
    world.built("theirs", OTHER)
    _, digest = world.built("builder", MINE)
    for image, allowed in ((uri(SHARED, tag_of("theirs")), False),
                           (uri(SHARED, tag_of("builder")), True)):
        agent_id = seed(world, "mine", image)
        _snapshot(agent_id, image)
        if allowed:
            assert deployed(world, again(world, agent_id)) == uri(SHARED, digest)
        else:
            refused(again(world, agent_id))
            assert agent_row(agent_id).status == "active"
        set_agent(agent_id, status="deleted")


def test_an_isolation_migration_checks_the_image(world):
    from app.services import project_migration

    world.built("theirs", OTHER)
    agent_id = seed(world, "mine", uri(SHARED, tag_of("theirs")))
    db = SessionLocal()
    try:
        with project_context(MINE), pytest.raises(AppError) as err:
            project_migration.PipelineRepublisher().start(
                db, db.get(Agent, agent_id), actor="a", note="n")
        assert err.value.code == "byoc.image_not_available"
    finally:
        db.close()
    assert agent_row(agent_id).status == "active"


def test_a_job_checks_whatever_started_it(world):
    """A job queued by something that did not check, or before this version."""
    world.built("theirs", OTHER)
    agent_id = seed(world, "mine", uri(SHARED, tag_of("theirs")), resource_id=None, arn=None)
    db = SessionLocal()
    try:
        with project_context(MINE):
            _, job = pipeline.create_deployment(db, db.get(Agent, agent_id))
            job_id = job.id
    finally:
        db.close()
    pipeline.execute_deploy_job(job_id)
    job = _job(job_id)
    assert job.status == "failed" and "not available in this project" in job.error
    assert world.control.deployed == [] and world.iam.policies == {}


def test_the_tag_may_move_after_the_check(world, monkeypatch):
    """What was checked is what is deployed; a resumed job does not follow the tag again."""
    _, digest = world.built("builder", MINE)
    image = uri(SHARED, tag_of("builder"))
    real = agent_iam.provision_execution_role

    def moved(*args, **kwargs):
        world.ecr.push(SHARED, tag_of("builder"), "something else")
        return real(*args, **kwargs)

    monkeypatch.setattr(agent_iam, "provision_execution_role", moved)
    assert deployed(world, create(world, "asks", image)) == uri(SHARED, digest)

    # interrupted between generate and deploy: the process that goes on knows nothing
    world.ecr.push(SHARED, tag_of("builder"), f"{SHARED}:{tag_of('builder')}")
    deploy = pipeline.get_method("byoc")["deploy"]

    def killed(ctx, agent):
        raise RuntimeError("killed")

    monkeypatch.setitem(pipeline.get_method("byoc"), "deploy", killed)
    job_id = run(create(world, "resumes", image)).id
    world.ecr.push(SHARED, tag_of("builder"), "something else")
    monkeypatch.setitem(pipeline.get_method("byoc"), "deploy", deploy)
    db = SessionLocal()
    try:
        with project_context(None):
            from app.models.ledger import Job

            db.get(Job, job_id).status = "running"
            db.commit()
    finally:
        db.close()
    pipeline.execute_deploy_job(job_id)
    assert _job(job_id).status == "succeeded" and world.control.deployed[-1] == uri(SHARED, digest)
    # a new deploy follows it
    assert deployed(world, redeploy(world, _id("resumes"), byoc("resumes", image))) == uri(
        SHARED, digest_of("something else"))


def test_a_digest_sent_with_the_spec_is_not_believed(world):
    _, mine = world.built("builder", MINE)
    _, theirs = world.built("theirs", OTHER)
    body = byoc("asks", uri(SHARED, tag_of("builder")))
    body["byoc"]["provenance"] = {"sha256": theirs}
    response = world.client_.post("/api/agents", json=body, headers={"X-Project": MINE})
    assert deployed(world, response) == uri(SHARED, mine)
    assert agent_row(_id("asks")).spec["byoc"]["provenance"]["sha256"] == mine


# ── releases and moves ───────────────────────────────────────────────────────


def test_an_image_a_release_copied_deploys_again_in_the_target(world):
    digest = world.ecr.push(SHARED, "promoted-0123456789ab", "copied")
    image = uri(SHARED, digest)
    refused(create(world, "asks", image))
    give(MINE, digest)
    assert deployed(world, create(world, "asks", image)) == image
    refused(create(world, "asks-2", image, project=OTHER))


def _move(w, agent_id, to):
    response = w.client_.post(f"/api/projects/{MINE}/transfer", json={
        "kind": "agent", "resource_id": agent_id, "to_project_id": to})
    assert response.status_code == 200, response.text


def test_an_agent_an_administrator_moves_keeps_its_image_and_the_others_keep_theirs(world):
    builder, digest = world.built("builder", MINE)
    _, theirs = world.built("theirs", OTHER)
    image = uri(SHARED, tag_of("builder"))
    runner = seed(world, "runner", image)
    _snapshot(runner, uri(SHARED, theirs))
    _move(world, runner, OTHER)
    # the image it ran is usable there, what it could not deploy before is not made so
    assert rows() == {(OTHER, digest, MOVED)}
    assert deployed(world, redeploy(world, runner, byoc("runner", image), project=OTHER)) == uri(
        SHARED, digest)
    # moving the builder does not take the image from the project's other agents
    stays = seed(world, "stays", image)
    _move(world, builder, OTHER)
    assert deployed(world, redeploy(world, stays, byoc("stays", image))) == uri(SHARED, digest)


def test_a_move_goes_on_when_ecr_does_not_answer(world):
    world.built("builder", MINE)
    runner = seed(world, "runner", uri(SHARED, tag_of("builder")))
    world.ecr.deny.add("DescribeImages")
    _move(world, runner, OTHER)
    assert agent_row(runner).project_id == OTHER and rows() == set()


# ── agents from before the check ─────────────────────────────────────────────


def backfill() -> int:
    with engine.begin() as conn:
        conn.execute(delete(PlatformSetting).where(
            PlatformSetting.key == agent_images.BACKFILL_MARKER))
        conn.execute(delete(ProjectImage))
    return agent_images.backfill(engine)


def test_an_image_pushed_by_hand_that_is_in_use_goes_on(world):
    digest = world.ecr.push(SHARED, "by-hand")
    image = uri(SHARED, "by-hand")
    agent_id = seed(world, "mine", image)
    _snapshot(agent_id, image)
    assert backfill() == 1 and rows() == {(MINE, f"{SHARED}:by-hand", EARLIER)}
    assert agent_images.backfill(engine) == 0  # once
    assert deployed(world, redeploy(world, agent_id, byoc("mine", image))) == uri(SHARED, digest)
    assert deployed(world, _rollback(world, agent_id)) == uri(SHARED, digest)
    refused(create(world, "asks", image, project=OTHER))
    # the same tag in another repository of the platform is another image
    world.ecr.push(f"{SHARED}/{OTHER}", "by-hand", "theirs")
    refused(create(world, "asks", uri(f"{SHARED}/{OTHER}", "by-hand")))


def test_using_another_projects_image_before_the_upgrade_does_not_make_it_ones_own(world):
    _, digest = world.built("theirs", OTHER)
    world.built("old", OTHER, digest_recorded=False)
    untagged = world.ecr.push(SHARED, "hand", "later known")
    for name, reference in {"by-tag": tag_of("theirs"), "by-digest": digest,
                            "no-digest": tag_of("old"), "worker": "skill-lab-worker-0123456789ab",
                            }.items():
        seed(world, name, uri(SHARED, reference))
    late = seed(world, "late", uri(SHARED, untagged))
    assert backfill() == 1 and rows() == {(MINE, untagged, EARLIER)}
    for name in ("by-tag", "by-digest", "no-digest"):
        refused(redeploy(world, _id(name), byoc(name, agent_row(_id(name)).spec["byoc"][
            "image_uri"])))
    # the ledger could not know this one; its tags in ECR do
    world.built("theirs-2", OTHER, content="later known", digest_recorded=False)
    refused(redeploy(world, late, byoc("late", uri(SHARED, untagged))))


def test_an_agent_that_was_moved_before_the_upgrade_keeps_its_image(world):
    _, digest = world.built("builder", OTHER)
    image = uri(SHARED, tag_of("builder"))
    moved, planted = seed(world, "moved", image), seed(world, "planted", image)
    for agent_id in (moved, planted):
        row = agent_row(agent_id).spec
        set_agent(agent_id, spec={**row, "byoc": {**row["byoc"], "provenance": {"sha256": digest}}})
    db = SessionLocal()
    try:
        with project_context(None):
            db.add(AuditEvent(
                workspace_id=DEFAULT_WORKSPACE_ID, actor="a", action="project.transfer",
                target=f"agent:{moved} project:{OTHER}->project:{MINE}"))
            db.commit()
    finally:
        db.close()
    backfill()
    assert rows() == {(MINE, digest, MOVED)}
    db = SessionLocal()
    try:
        with project_context(None):
            db.execute(delete(AuditEvent))
            db.commit()
    finally:
        db.close()
    assert backfill() == 0  # without the move, it is another project's image


# ── the role ─────────────────────────────────────────────────────────────────


def _own_repository(project) -> str:
    db = SessionLocal()
    try:
        with project_context(None):
            db.add(ProjectResource(project_id=project, workspace_id=DEFAULT_WORKSPACE_ID,
                                   kind=KIND_ECR_REPO, resource_id=f"{SHARED}/{project}",
                                   status=STATUS_READY))
            db.commit()
    finally:
        db.close()
    return f"{SHARED}/{project}"


@pytest.mark.parametrize("serving,granted", [
    (None, []), ([SHARED], [SHARED]), (["team/old"], ["team/old"]), ("own", []),
    ("unreadable", [SHARED])])
def test_a_role_pulls_from_what_is_deployed_and_what_still_serves(
    world, monkeypatch, serving, granted,
):
    """An isolated project's agent: the shared repository only while a version in it serves."""
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid == MINE)
    monkeypatch.setattr(agent_iam, "_project_boundary", lambda *a, **k: None)
    monkeypatch.setattr(agent_iam, "_refuse_shared_role_if_isolated", lambda pid: None)
    own = _own_repository(MINE)
    agent = SimpleNamespace(id="a" * 32, name="mine", project_id=MINE, resource_id=None,
                            workspace_id=DEFAULT_WORKSPACE_ID, spec={}, method="container")
    if serving:
        agent.resource_id = "mine-1"
        world.control.add("mine-1", uri(own, "mine-v2"))
        if serving == "unreadable":
            world.control.fail_reads = True
        elif serving != "own":
            versions = world.control.runtimes["mine-1"]
            versions["versions"]["0"] = world.control._version(uri(serving[0], "mine-v1"))
            versions["endpoints"]["live"] = "0"
    agent_iam.provision_execution_role(
        agent, AgentSpec(name="mine", method="container", system_prompt="x"),
        SimpleNamespace(per_agent_execution_roles=True),
        context_for_workspace(DEFAULT_WORKSPACE_ID), iam=world.iam)
    assert world.pull_statement(agent_iam.role_name_for("mine", agent.id)) == [own, *granted]


def test_a_brought_image_leaves_the_repository_of_the_live_version_in_the_role(world):
    world.ecr.push("team/new", "v2")
    agent_id = seed(world, "mine", uri("team/old", "v1"))
    world.control.runtimes["mine-1"]["endpoints"]["live"] = "1"
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/new", "v2"))))
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    assert world.pull_statement(role) == ["team/new", "team/old"]
    world.control.runtimes["mine-1"]["endpoints"]["live"] = "2"
    set_agent(agent_id, status="active")
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/new", "v2"))))
    assert world.pull_statement(role) == ["team/new"]


@pytest.mark.parametrize("repository", ["x*", "x?", "x${aws:userid}", "*", "a/*"])
def test_a_repository_of_the_workspace_is_a_literal_in_the_policy(repository):
    from .conftest import ws_ctx

    with pytest.raises(AppError) as err:
        agent_iam.role_context(ws_ctx({"ecr_repo": repository}))
    assert err.value.code == "agent.iam_value_invalid"


# ── what is checked is what is used ──────────────────────────────────────────

ODD = [" ", "\t", "\n", "\r", "\x0b", "\x0c", "\x1f", "\x85", "\xa0", "\u2003", "\u2028", "\u3000",
       "\u200b", "\u2060", "\ufeff", "\u00ad", "\x00"]


def _twist(rng, text):
    at = rng.randrange(len(text) + 1)
    return rng.choice([
        text.upper(), text.title(), text.replace("/", "//"), text.replace("/", "/./"),
        text.replace("/", "%2f"), text.replace(":", "%3A"), text.replace("-", "\u2010"),
        text.replace("a", "\u0430"), text.replace("/", "\\"), f"{text}/", f"/{text}",
        text.replace("amazonaws.com/", "amazonaws.com:443/"), f"https://{text}",
        f"{text}:latest", f"{text}@{digest_of('mine')}", f"{text}@sha256:{'0' * 64}",
        text.replace("launchpad-agents", "launchpad-agents/../launchpad-agents"),
        text.replace("launchpad-agents", "team/../launchpad-agents"),
        text.replace("sha256:", "SHA256:"), text.replace("sha256:", "sha512:"), text + text,
        text[:at] + rng.choice(ODD) + text[at:], text[:at] + rng.choice("*?${}[]#&'\"") + text[at:],
        text.rpartition(":")[0], text.rpartition("@")[0],
        text.replace("111122223333", "999988887777"), text.replace("us-west-2", "us-east-1"),
        text.replace(".amazonaws.com", ".amazonaws.com.cn"), f"x@{text}",
    ])


@pytest.mark.parametrize("seed_", range(6))
def test_for_any_way_to_write_an_address_one_image_is_checked_granted_and_deployed(
    world, seed_,
):
    """The later steps get the address as it was sent, as if nothing had stopped it."""
    rng = random.Random(seed_)
    _, mine = world.built("mine", MINE, content="mine")
    _, theirs = world.built("theirs", OTHER, content="theirs")
    own = world.ecr.push("team/my-app", "v1", "own")
    allowed = {uri(SHARED, mine), uri("team/my-app", own)}
    right = [uri(SHARED, tag_of("mine")), uri(SHARED, mine), uri(SHARED, tag_of("theirs")),
             uri(SHARED, theirs), uri("team/my-app", "v1"), uri("team/my-app", own)]
    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    role_ctx = agent_iam.role_context(ctx)
    accepted = 0
    db = SessionLocal()
    try:
        for _ in range(500):
            text = rng.choice(right)
            for _ in range(rng.choice([0, 1, 1, 2])):
                text = _twist(rng, text)
            world.ecr.asked.clear()
            try:
                image = agent_images.check(db, ctx, text, project_id=MINE)
            except AppError as exc:
                assert exc.code in ("byoc.image_invalid", "byoc.image_not_available"), text
                assert text not in {u for u in right if u.partition(":")[0] and (
                    "mine" in u or own in u or u.endswith("my-app:v1") or mine in u)}
                continue
            finally:
                # ECR is asked about exactly what was written, or about nothing
                for repository, image_id in world.ecr.asked:
                    reference = image_id.get("imageTag") or image_id["imageDigest"]
                    assert uri(repository, reference) == text
            accepted += 1
            assert image.uri in allowed and image.named.uri == text
            built = AgentSpec(**byoc("asks", text))
            (pull,) = [s for s in agent_iam.policy_document(built, role_ctx)["Statement"]
                       if s.get("Sid") == "EcrPull"]
            assert pull["Resource"] == [
                f"arn:aws:ecr:us-west-2:111122223333:repository/{image.ref.repository}"]
            stage = SimpleNamespace(scratch={}, workspace=ctx, session=SessionLocal,
                                    log=lambda m: None)
            agent = SimpleNamespace(project_id=MINE)
            assert byoc_method._container_uri(stage, agent, built.byoc) == image.uri
    finally:
        db.close()
    assert accepted > 50


@pytest.mark.parametrize("seed_", range(2))
def test_the_routes_agree_with_the_check(world, seed_):
    rng = random.Random(100 + seed_)
    _, mine = world.built("mine", MINE, content="mine")
    world.built("theirs", OTHER, content="theirs")
    right = [uri(SHARED, tag_of("mine")), uri(SHARED, tag_of("theirs"))]
    for n in range(30):
        text = rng.choice(right)
        if n % 3:
            text = _twist(rng, text)
        response = create(world, f"n{n}", text)
        if response.status_code == 202:
            assert text == right[0] and deployed(world, response) == uri(SHARED, mine)
        else:
            assert response.status_code in (404, 422), response.text
    assert set(world.control.deployed) == {uri(SHARED, mine)}


@pytest.mark.parametrize("text", [
    f"{REGISTRY}/repo", f"{REGISTRY}/repo:", f"{REGISTRY}/repo@", f"{REGISTRY}/:tag",
    f"{REGISTRY}/repo:t@{digest_of('x')}", f"{REGISTRY}/Repo:t", f"{REGISTRY}/repo:t\n",
    f" {REGISTRY}/repo:t", f"{REGISTRY}:443/repo:t", f"{REGISTRY}/a//b:t", f"{REGISTRY}/a/../b:t",
    f"{REGISTRY}/repo:.t", f"{REGISTRY}/repo:{'t' * 129}", f"{REGISTRY}/repo@sha256:{'A' * 64}",
    f"https://{REGISTRY}/repo:t", "public.ecr.aws/x/y:t", "repo:t", "", None, 5, ["x"]])
def test_only_the_form_ecr_prints_is_an_image(text):
    assert ecr_images.parse(text) is None


# ── a Dockerfile a member wrote ──────────────────────────────────────────────


def _build(tmp_path: Path, buildspec: Path, docker: str) -> tuple[int, list[str], str]:
    """Run a buildspec's commands the way CodeBuild does, with stand-ins for the CLIs:
    (exit code, the calls in order, output)."""
    log = tmp_path / "calls"
    for name, body in {"docker": docker, "aws": "echo token"}.items():
        tool = tmp_path / name
        tool.write_text(f'#!/bin/bash\necho "{name} $1" >> {log}\n{body}\n')
        tool.chmod(0o755)
    phases = yaml.safe_load(buildspec.read_text())["phases"]
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "AWS_REGION": "us-west-2",
           "ECR_REGISTRY": REGISTRY, "ECR_REPO": SHARED, "IMAGE_TAG": "mine-v1",
           "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": "/v2/credentials/secret"}
    out = ""
    for phase in ("install", "pre_build", "build", "post_build"):
        for command in (phases.get(phase) or {}).get("commands", []):
            done = subprocess.run(["sh", "-c", command], env=env, cwd=tmp_path, text=True,
                                  capture_output=True, timeout=30)
            out += done.stdout + done.stderr
            if done.returncode:
                return done.returncode, log.read_text().splitlines(), out
    return 0, log.read_text().splitlines(), out


def test_a_members_dockerfile_is_built_before_the_login(tmp_path):
    """Images a Dockerfile names are pulled with the login of the docker client."""
    code, calls, _ = _build(tmp_path, byoc_method.MEMBER_BUILDSPEC, 'echo "$@" >> args')
    assert code == 0
    # the token is piped into the login, so these two start together
    assert (calls[0], sorted(calls[1:3]), calls[3:]) == (
        "docker build", ["aws ecr", "docker login"], ["docker push"])
    build = (tmp_path / "args").read_text().splitlines()[0]
    # nothing hands the build the role's credentials, the host's network or privileges
    for given in ("--build-arg", "--secret", "--ssh", "--network", "--allow", "--cache", "secret"):
        assert given not in build
    assert build.endswith(f"-t {REGISTRY}/{SHARED}:mine-v1 .")


@pytest.mark.parametrize("error,code", [
    (f"ERROR: failed to solve: {REGISTRY}/{SHARED}:theirs-v1: unexpected status from HEAD request "
     f"to https://{REGISTRY}/v2/{SHARED}/manifests/theirs-v1: 401 Unauthorized", 78),
    (f"ERROR: failed to solve: {REGISTRY}/base:1: no basic auth credentials", 78),
    ("ERROR: failed to solve: process \"/bin/sh -c false\" did not complete: exit code: 1", 1),
    ("ERROR: failed to solve: docker.io/library/nope:1: pull access denied", 1),
], ids=["private image", "private image, another wording", "a failing step", "public image"])
def test_a_private_base_image_ends_the_build_with_its_own_code(tmp_path, error, code):
    script = f"echo '{error}' >&2; exit 1"
    got, calls, out = _build(tmp_path, byoc_method.MEMBER_BUILDSPEC, script)
    assert got == code and calls == ["docker build"]
    assert ("Use a public base image" in out) is (code == 78)


def test_the_member_is_told_what_to_do_in_both_languages(monkeypatch, tmp_path):
    def failed(status):
        def build(*_a, **_k):
            raise RuntimeError("codebuild b-1 ended FAILED — BUILD: Error while executing "
                               f"command: docker build. Reason: exit status {status}")
        return build

    def package():
        monkeypatch.setattr(byoc_method.byoc_uploads, "download_upload", lambda *a: None)
        src = tmp_path / "src"
        src.mkdir(exist_ok=True)
        (src / "Dockerfile").write_text("FROM x")
        monkeypatch.setattr(byoc_method.byoc_uploads, "extract_zip", lambda *a: src)
        byoc_method._build_container_source(
            SimpleNamespace(workspace=None, log=lambda m: None),
            SimpleNamespace(workspace_id="w", spec={}), SimpleNamespace(upload_id="u"), tmp_path)

    monkeypatch.setattr(byoc_method, "build_and_push_image", failed(78))
    with pytest.raises(AppError) as err:
        package()
    assert err.value.code == "byoc.private_base_image"
    assert "public base image" in str(err.value) and "请改用公共基础镜像" in str(err.value)
    monkeypatch.setattr(byoc_method, "build_and_push_image", failed(1))
    with pytest.raises(RuntimeError, match="exit status 1"):
        package()


def test_the_platforms_own_dockerfiles_keep_their_recipe():
    from app.coding import image_build
    from app.deployer import container
    from app.skill_lab import worker_build

    own = container.platform_buildspec_path()
    assert own == worker_build.BUILDSPEC_TEMPLATE != byoc_method.MEMBER_BUILDSPEC
    assert own.name == "buildspec.yml" and image_build
    assert list(yaml.safe_load(own.read_text())["phases"]) == ["pre_build", "build", "post_build"]


def test_only_a_build_records_a_digest(world):
    """`Deployment.image_digest` says who built an image. A brought one must not get there."""
    _, digest = world.built("builder", MINE)
    deployed(world, create(world, "asks", uri(SHARED, digest)))
    db = SessionLocal()
    try:
        with project_context(None):
            assert db.scalars(select(Deployment.image_digest).where(
                Deployment.agent_id == _id("asks"))).all() == [None]
    finally:
        db.close()


# ── the read-only check ──────────────────────────────────────────────────────


def test_the_check_lists_ids_and_reasons_only(world):
    from scripts import check_agent_images as script

    world.built("theirs", OTHER)
    _, own = world.built("builder", MINE)
    for tag in ("by-hand", "later"):
        world.ecr.push(SHARED, tag)
    for repository in ("team/plain", "team/theirs", f"{SHARED}/{OTHER}"):
        world.ecr.push(repository, "v1")
    world.ecr.tags["team/theirs"]["launchpad:project"] = OTHER
    images = {
        "clean": uri(SHARED, tag_of("builder")), "plain": uri("team/plain", "v1"),
        "theirs": uri(SHARED, tag_of("theirs")), "hand": uri(SHARED, "by-hand"),
        "tagged": uri("team/theirs", "v1"), "gone": uri("team/plain", "v0"),
        "serves": uri(SHARED, own), "deleted": uri(SHARED, tag_of("theirs")),
        "inside": uri(f"{SHARED}/{OTHER}", "v1"),
    }
    ids = {}
    for name, image in images.items():
        ids[name] = seed(world, name, image, resource_id=name, status=(
            "deleted" if name == "deleted" else "active"))
        world.control.add(name, uri(SHARED, tag_of("theirs")) if name == "serves" else image)
    backfill()
    ids["later"] = seed(world, "later", uri(SHARED, "later"), resource_id="later")
    world.control.add("later", uri(SHARED, "later"))
    ids["broken"] = seed(world, "broken", uri("team/plain", "v1"), resource_id="unknown")
    before = rows()
    lines: list[str] = []
    assert script.check(out=lines.append) == 2
    assert {line.split()[1]: line.split("  ")[2] for line in lines[:-1]} == {
        ids["theirs"]: "other_project", ids["inside"]: "other_project",
        ids["hand"]: "in_use_earlier",
        ids["tagged"]: "other_repository", ids["gone"]: "image_gone",
        ids["serves"]: "serves_other", ids["later"]: "unknown_image",
        ids["broken"]: "runtime_unreadable"}
    text = "\n".join(lines)
    assert not any(word in text for word in ("dkr.ecr", "by-hand", "team/", unique("theirs")))
    assert rows() == before and world.control.deployed == []
    # it asks, and asks only
    assert script.check(workspace_id="another", out=lines.append) == 0


def test_the_check_cannot_write(world, monkeypatch):
    from sqlalchemy import create_engine, text

    from scripts import check_agent_images as script

    own = create_engine("sqlite://")  # the process engine stays writable for other tests
    monkeypatch.setattr(script, "engine", own)
    script.read_only()
    with own.connect() as conn, pytest.raises(Exception, match="readonly"):
        conn.execute(text("CREATE TABLE t (a)"))
