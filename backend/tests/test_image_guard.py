"""Which container image an agent may be deployed from.

Every case goes through the real route and the real deploy job, up to the address that
AgentCore is given; ECR, IAM and AgentCore are the stand-ins of `image_world.py`."""

import json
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
    from app.services import artifact_copy, cost_tags

    monkeypatch.setattr(cost_tags, "tag_quietly", lambda *a, **k: None)
    monkeypatch.setattr(artifact_copy, "copy_image", w.ecr.copy)
    monkeypatch.setattr(agent_images, "_sleep", lambda s: w.slept.append(s))
    w.slept = []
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


def _move(w, agent_id, to, *, out_of=MINE):
    response = w.client_.post(f"/api/projects/{out_of}/transfer", json={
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


# ── the repository an image is taken from ────────────────────────────────────


@pytest.mark.parametrize("own_repository", [False, True])
def test_an_agent_that_moved_does_not_open_the_repository_it_was_built_in(
    world, monkeypatch, own_repository,
):
    """Its image is the project's now; the repository it lies in is still the other's."""
    theirs = f"{SHARED}/{OTHER}"
    home = SHARED
    if own_repository:
        monkeypatch.setattr(project_storage, "isolated", lambda pid: True)
        home = _own_repository(MINE)
    builder, digest = world.built("builder", OTHER, repository=theirs)
    _, secret = world.built("secret", OTHER, repository=theirs)
    refused(create(world, "early", uri(theirs, digest)))
    _move(world, builder, MINE, out_of=OTHER)
    for name, reference in (("asks", digest), ("asks-2", tag_of("builder"))):
        assert deployed(world, create(world, name, uri(theirs, reference))) == uri(home, digest)
        assert world.pull_statement(_role(name)) == [home]
    refused(create(world, "asks-3", uri(theirs, secret)))
    assert world.ecr.copied == [(theirs, home, digest)] * 2


def test_the_project_an_agent_left_does_not_reach_where_it_went(world, monkeypatch):
    """What an agent built stays usable for the project it leaves, by its content."""
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid == OTHER)
    builder, digest = world.built("builder", MINE)
    _move(world, builder, OTHER)
    theirs = _own_repository(OTHER)
    world.ecr.copy(None, None, src_repo=SHARED, dst_repo=theirs, digest=digest)
    assert deployed(world, create(world, "asks", uri(theirs, digest))) == uri(SHARED, digest)
    assert world.pull_statement(_role("asks")) == [SHARED]


def test_the_repositories_of_another_installation_are_not_given_to_a_role(world):
    """`launchpad-agents` in an account where this console uses another name."""
    set_default_resources({"ecr_repo": "team-images", "artifacts_bucket": BUCKET})
    _, digest = world.built("builder", MINE)
    assert deployed(world, create(world, "asks", uri(SHARED, digest))) == uri(
        "team-images", digest)
    assert world.pull_statement(_role("asks")) == ["team-images"]
    # nor is a project of the same name there this one
    world.ecr.push(f"{SHARED}/{MINE}", "v1")
    refused(create(world, "asks-2", uri(f"{SHARED}/{MINE}", "v1")))


def test_a_copied_image_deploys_after_the_other_repository_lost_it(world):
    theirs = f"{SHARED}/{OTHER}"
    builder, digest = world.built("builder", OTHER, repository=theirs)
    _move(world, builder, MINE, out_of=OTHER)
    by_tag, by_digest = uri(theirs, tag_of("builder")), uri(theirs, digest)
    for name, image in (("tag", by_tag), ("digest", by_digest)):
        deployed(world, create(world, name, image))
    world.ecr.delete(theirs, digest)
    for name, image in (("tag", by_tag), ("digest", by_digest)):
        assert deployed(world, redeploy(world, _id(name), byoc(name, image))) == uri(
            SHARED, digest)
    # the row says what was copied, and gives nothing to anybody: not to another project, and
    # not to this one for what the tag names later
    give(MINE, f"{SHARED}:copied-once", "copied")
    world.ecr.push(SHARED, "copied-once", "pushed by somebody")
    refused(create(world, "asks", uri(SHARED, "copied-once")))
    refused(create(world, "asks", by_tag, project=OTHER))
    assert not any(source == "copied" and reference.startswith("sha256:")
                   for _, reference, source in rows())


def test_a_copy_that_is_refused_stops_the_job(world):
    theirs = f"{SHARED}/{OTHER}"
    builder, digest = world.built("builder", OTHER, repository=theirs)
    _move(world, builder, MINE, out_of=OTHER)
    world.ecr.deny.add("BatchGetImage")
    job = run(create(world, "asks", uri(theirs, digest)))
    assert job.status == "failed" and "could not be copied" in job.error
    assert world.control.deployed == [] and world.iam.policies == {}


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


def provision(w, agent, image, **spec):
    agent_iam.provision_execution_role(
        agent, AgentSpec(**{"name": "mine", "method": "container", "system_prompt": "x", **spec}),
        SimpleNamespace(per_agent_execution_roles=True),
        context_for_workspace(DEFAULT_WORKSPACE_ID), iam=w.iam,
        image=ecr_images.parse(image) if image else None)
    return w.pull_statement(agent_iam.role_name_for("mine", agent.id))


@pytest.mark.parametrize("serving,granted", [
    (None, []), ([SHARED], [SHARED]), (["team/old"], ["team/old"]), ("own", [])])
def test_a_role_pulls_from_what_is_deployed_and_what_still_serves(
    world, monkeypatch, serving, granted,
):
    """An isolated project's agent: the shared repository only while a version in it serves."""
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid == MINE)
    monkeypatch.setattr(agent_iam, "_project_boundary", lambda *a, **k: None)
    monkeypatch.setattr(agent_iam, "_refuse_shared_role_if_isolated", lambda pid: None)
    own = _own_repository(MINE)
    agent = SimpleNamespace(id="a" * 32, name="mine", version=None,
                            project_id=MINE, resource_id=None,
                            workspace_id=DEFAULT_WORKSPACE_ID, spec={}, method="container")
    if serving:
        agent.resource_id = "mine-1"
        world.control.add("mine-1", uri(own, "mine-v2"))
        if serving != "own":
            versions = world.control.runtimes["mine-1"]
            versions["versions"]["0"] = world.control._version(uri(serving[0], "mine-v1"))
            versions["endpoints"]["live"] = "0"
    assert provision(world, agent, uri(own, "mine-v3")) == [own, *granted]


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


def test_versions_that_cannot_be_read_stop_the_deploy_and_leave_the_role(world):
    """A guess would take the repository from the version that serves."""
    world.ecr.push("team/old", "v1")
    world.ecr.push("team/new", "v2")
    agent_id = seed(world, "mine", uri("team/old", "v1"))
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/old", "v1"))))
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    before = world.pull_statement(role)
    world.control.fail_reads = True
    job = run(redeploy(world, agent_id, byoc("mine", uri("team/new", "v2"))))
    assert job.status == "failed" and "deploy it again" in job.error
    assert world.pull_statement(role) == before == ["team/old"]
    world.control.fail_reads = False
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/new", "v2"))))
    assert world.pull_statement(role) == ["team/new", "team/old"]


def test_a_runtime_that_is_gone_or_a_version_that_is_serves_nothing(world, monkeypatch):
    from .conftest import client_error

    def gone(**_):
        raise client_error("ResourceNotFoundException")

    world.control.add("mine-1", uri("team/old", "v1"))
    monkeypatch.setattr(world.control, "get_agent_runtime", gone)
    assert agent_images.in_use(world.control, "mine-1", "7") == []
    monkeypatch.setattr(world.control, "list_agent_runtime_endpoints", gone)
    assert agent_images.in_use(world.control, "mine-1") == []


def test_the_version_an_endpoint_is_moving_to_is_in_use(world):
    world.control.add("mine-1", uri("team/old", "v1"), live="1")
    world.control.runtimes["mine-1"]["versions"]["2"] = world.control._version(
        uri("team/next", "v2"))
    world.control.moving["live"] = "2"
    assert {r.repository for r in agent_images.in_use(world.control, "mine-1")} == {
        "team/old", "team/next"}


def test_an_agent_that_becomes_a_code_package_keeps_the_image_that_still_serves(world):
    agent = SimpleNamespace(id="b" * 32, name="mine", version=None,
                            project_id=MINE, resource_id="mine-1",
                            workspace_id=DEFAULT_WORKSPACE_ID, spec={}, method="byoc")
    world.control.add("mine-1", uri(SHARED, "mine-v1"), live="1")
    code = {"method": "byoc", "byoc": {"artifact_kind": "code_zip", "upload_id": "u1"}}
    assert provision(world, agent, None, **code) == [SHARED]
    agent.resource_id = None  # and without one, a code package pulls nothing
    assert provision(world, agent, None, **code) == []


def test_a_role_is_never_written_from_the_address_in_the_settings(world):
    agent = SimpleNamespace(id="c" * 32, name="mine", version=None,
                            project_id=MINE, resource_id=None,
                            workspace_id=DEFAULT_WORKSPACE_ID, spec={}, method="byoc")
    asked = byoc("mine", uri(f"{SHARED}/{OTHER}", "v1"))
    with pytest.raises(AppError) as err:
        provision(world, agent, None, **asked)
    assert err.value.code == "agent.iam_value_invalid"
    assert not any(world.iam.policies.values())
    assert provision(world, agent, uri(SHARED, digest_of("x")), **asked) == [SHARED]


# ── an agent that moved to another project ───────────────────────────────────


def _pulls(w, agent_id) -> dict[str, list[str]]:
    """What each role of the agent pulls from."""
    return {name: w.pull_statement(name) for name in agent_iam.role_names_of(agent_row(agent_id))}


def _moved(w, monkeypatch, *, live: bool) -> tuple[str, str]:
    """An agent whose image is in the repository of the isolated project it came from:
    (agent id, that repository)."""
    from app.dlc import releases

    monkeypatch.setattr(releases, "release_mode", lambda workspace: "gated")
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid == OTHER)
    theirs = _own_repository(OTHER)
    w.ecr.push(theirs, "v1")
    agent_id = seed(w, "mine", uri(theirs, "v1"), project=OTHER)
    deployed(w, redeploy(w, agent_id, byoc("mine", uri(theirs, "v1")), project=OTHER))
    if live:
        set_agent(agent_id, endpoint_mode="live")
        w.control.runtimes["mine-1"]["endpoints"]["live"] = "2"
    _move(w, agent_id, MINE, out_of=OTHER)
    for repository in ("team/v2", "team/v3", "team/v4"):
        w.ecr.push(repository, "v")
    return agent_id, theirs


@pytest.mark.parametrize("live", [False, True])
def test_an_agent_that_moved_runs_new_code_without_the_repository_it_came_from(
    world, monkeypatch, live,
):
    agent_id, theirs = _moved(world, monkeypatch, live=live)
    before = json.dumps(world.iam.policies)
    old = agent_iam.role_name_for(unique("mine"), agent_id)
    started = world.starts_only_what_the_role_pulls()
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v2", "v"))))
    versions = world.control.runtimes["mine-1"]
    new = agent_iam.role_name_of(agent_row(agent_id))
    assert new != old and len(new) <= 64
    assert _pulls(world, agent_id) == {old: [theirs], new: ["team/v2"]}
    assert versions["versions"]["3"]["roleArn"].endswith(f"/{new}")
    # the version that served until now can still be started, with the role it had
    assert json.loads(before)[old] == world.iam.policies[old]
    assert versions["versions"]["2"]["roleArn"].endswith(f"/{old}")
    assert not live or versions["endpoints"]["live"] == "2"
    for version in ("2", "3"):
        world.control.on_start(world.control._answer("mine-1", version))
    # and so it goes on, with the same role
    for n in (3, 4):
        set_agent(agent_id, status="active")
        deployed(world, redeploy(world, agent_id, byoc("mine", uri(f"team/v{n}", "v"))))
        assert theirs not in world.pull_statement(new)
        assert agent_row(agent_id).execution_roles == [new]
        assert world.pull_statement(old) == [theirs]
    assert started


def test_a_moved_agent_can_be_taken_back_to_the_version_it_came_with(world, monkeypatch):
    agent_id, theirs = _moved(world, monkeypatch, live=True)
    old = agent_iam.role_name_for(unique("mine"), agent_id)
    started = world.starts_only_what_the_role_pulls()
    release(world, agent_id, "team/v2")
    release(world, agent_id, "team/v3")
    new = agent_iam.role_name_of(agent_row(agent_id))
    assert roll_back(world, agent_id) == "3"
    assert roll_back(world, agent_id) == "2"  # from before the move
    assert started[-1].startswith(f"{REGISTRY}/{theirs}@")
    assert theirs not in world.pull_statement(new) and world.pull_statement(old) == [theirs]


def test_a_role_that_no_version_of_the_former_project_runs_with_is_kept(world, monkeypatch):
    """The agent moves on; the version it came with is not in use any more."""
    agent_id, theirs = _moved(world, monkeypatch, live=False)
    world.control.runtimes["mine-1"]["endpoints"]["DEFAULT"] = "3"
    world.control.runtimes["mine-1"]["versions"]["3"] = world.control._version(
        uri("team/v3", "v"))
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v2", "v"))))
    assert agent_row(agent_id).execution_roles is None
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    assert world.pull_statement(role) == ["team/v2", "team/v3"]


def test_an_agent_that_moves_on_and_back_never_gets_a_role_that_is_in_use(world, monkeypatch):
    agent_id, theirs = _moved(world, monkeypatch, live=False)
    monkeypatch.setattr(project_storage, "isolated", lambda pid: True)
    mine = _own_repository(MINE)
    names = []
    started = world.starts_only_what_the_role_pulls()
    for project, home in ((MINE, mine), (OTHER, theirs), (MINE, mine)):
        world.ecr.push(home, "next")
        set_agent(agent_id, status="active")
        deployed(world, redeploy(world, agent_id, byoc("mine", uri(home, "next")),
                                 project=project))
        names.append(agent_iam.role_name_of(agent_row(agent_id)))
        assert world.pull_statement(names[-1]) == [home]
        for version in agent_row(agent_id).version, str(int(agent_row(agent_id).version) - 1):
            world.control.on_start(world.control._answer("mine-1", version))
        _move(world, agent_id, OTHER if project == MINE else MINE, out_of=project)
    assert len(set(names)) == 3 and agent_row(agent_id).execution_roles == names
    assert len(started) >= 6


def test_a_job_that_is_resumed_goes_on_with_the_new_role(world, monkeypatch):
    agent_id, _ = _moved(world, monkeypatch, live=True)
    real = world.iam.put_role_policy

    def stop(**_):
        raise TimeoutError("stopped")

    monkeypatch.setattr(world.iam, "put_role_policy", stop)
    assert run(redeploy(world, agent_id, byoc("mine", uri("team/v2", "v")))).status == "failed"
    (new,) = agent_row(agent_id).execution_roles
    monkeypatch.setattr(world.iam, "put_role_policy", real)
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v2", "v"))))
    assert agent_row(agent_id).execution_roles == [new]
    assert world.pull_statement(new) == ["team/v2"]


def test_the_new_role_is_in_the_ledger_before_anything_is_created_in_aws(world, monkeypatch):
    """Whatever ends the process after that: the next job uses the same role, and every
    place that asks for the agent's roles knows both."""
    from app.services import cost_tags

    agent_id, _ = _moved(world, monkeypatch, live=True)
    seen = []

    def create_role(RoleName, **_):
        seen.append((RoleName, agent_row(agent_id).execution_roles))
        raise TimeoutError("the process ended")

    monkeypatch.setattr(world.iam, "create_role", create_role)
    with pytest.raises(TimeoutError):
        provision(world, agent_row(agent_id), uri("team/v2", "v"))
    ((name, stored),) = seen
    assert stored == [name]
    db = SessionLocal()
    try:
        found = cost_tags.plan_resources(
            db, context_for_workspace(DEFAULT_WORKSPACE_ID),
            cost_tags.Scope(agent_ids=(agent_id,)), SimpleNamespace(
                runtime_endpoints=lambda *a: [], log_groups=lambda *a: []))
    finally:
        db.close()
    assert {r["name"] for r in found if r["kind"] == cost_tags.IAM_ROLE} == {
        name, agent_iam.role_name_for(unique("mine"), agent_id)}


def test_an_earlier_role_is_given_back_what_it_dropped(world, monkeypatch):
    """A version from before the move that its own role had let go."""
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid == OTHER)
    theirs = _own_repository(OTHER)
    world.ecr.push(theirs, "v")
    agent_id = gate(world, monkeypatch)
    for repository in ("team/v2", "team/v3"):
        release(world, agent_id, repository)
    old = agent_iam.role_name_for(unique("mine"), agent_id)
    versions = world.control.runtimes["mine-1"]
    versions["versions"]["4"]["agentRuntimeArtifact"] = world.control._version(
        uri(theirs, "v"))["agentRuntimeArtifact"]
    release(world, agent_id, "team/v3")
    new = agent_iam.role_name_of(agent_row(agent_id))
    document = next(iter(world.iam.policies[old].values()))
    (statement,) = [s for s in document["Statement"] if s.get("Sid") == "EcrPull"]
    statement["Resource"] = [r for r in statement["Resource"] if not r.endswith("team/v1")]
    before = world.pull_statement(new)
    started = world.starts_only_what_the_role_pulls()
    versions["versions"]["4"]["agentRuntimeArtifact"] = world.control._version(
        uri("team/v3", "v"))["agentRuntimeArtifact"]  # else the way back stops here
    for _ in range(3):
        roll_back(world, agent_id)
    assert started[-1].startswith(f"{REGISTRY}/team/v1@")
    assert "team/v1" in world.pull_statement(old) and world.pull_statement(new) == before


def test_execution_roles_is_migrated_onto_an_old_agents_table(tmp_path):
    import sqlalchemy as sa

    from app.core import db as db_module

    engine = sa.create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    db_module.Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(sa.text("ALTER TABLE agents DROP COLUMN execution_roles"))
        conn.execute(sa.text("DROP TABLE project_images"))
    db_module.Base.metadata.create_all(bind=engine)
    db_module._migrate(engine)
    assert db_module.schema_drift(engine) == {}


def test_deleting_a_moved_agent_deletes_both_roles(world, monkeypatch):
    agent_id, _ = _moved(world, monkeypatch, live=False)
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v2", "v"))))
    gone = []

    class Iam:
        def list_role_policies(self, RoleName):
            return {"PolicyNames": []}

        def delete_role(self, RoleName):
            gone.append(RoleName)
            if len(gone) == 1:
                raise RuntimeError("throttled")

    assert not agent_iam.delete_role(Iam(), agent_row(agent_id))  # reported, and the other goes
    assert gone == agent_iam.role_names_of(agent_row(agent_id)) and len(gone) == 2


def test_an_image_of_a_repository_tagged_for_the_former_project_is_left_behind_too(world):
    world.ecr.push("team/theirs", "v1")
    world.ecr.tags["team/theirs"]["launchpad:project"] = OTHER
    world.ecr.push("team/v2", "v")
    agent_id = seed(world, "mine", uri("team/theirs", "v1"), project=OTHER)
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/theirs", "v1")),
                             project=OTHER))
    _move(world, agent_id, MINE, out_of=OTHER)
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v2", "v"))))
    old, new = agent_iam.role_names_of(agent_row(agent_id))
    assert _pulls(world, agent_id) == {old: ["team/theirs"], new: ["team/v2"]}


def test_a_rollback_never_gives_a_role_the_repository_of_another_project(world, monkeypatch):
    """A version on the same role, from before roles were kept apart: nothing is moved."""
    agent_id = gate(world, monkeypatch)
    theirs = f"{SHARED}/{OTHER}"
    release(world, agent_id, "team/v2")
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    versions = world.control.runtimes["mine-1"]
    versions["versions"]["2"] = {**world.control._version(uri(theirs, "v")),
                                 "roleArn": f"arn:aws:iam::1:role/{role}"}
    before = world.pull_statement(role)
    response = world.client_.post(f"/api/agents/{agent_id}/release/rollback", json={"note": ""},
                                  headers={"X-Project": MINE})
    assert response.status_code == 409
    assert response.json()["code"] == "release.version_of_another_project"
    assert versions["endpoints"]["live"] == "3" and world.pull_statement(role) == before


def test_a_rollback_stops_when_the_role_cannot_be_given_what_it_lacks(world, monkeypatch):
    from .conftest import client_error

    agent_id = gate(world, monkeypatch)
    release(world, agent_id, "team/v2")
    release(world, agent_id, "team/v3")
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v3", "v"))))
    roll_back(world, agent_id)
    real = world.iam.put_role_policy

    def denied(**_):
        raise client_error("Throttling")

    monkeypatch.setattr(world.iam, "put_role_policy", denied)
    response = world.client_.post(f"/api/agents/{agent_id}/release/rollback", json={"note": ""},
                                  headers={"X-Project": MINE})
    assert response.status_code == 502 and "Throttling" in response.json()["message"]
    assert world.control.runtimes["mine-1"]["endpoints"]["live"] == "3"
    monkeypatch.setattr(world.iam, "put_role_policy", real)
    assert roll_back(world, agent_id) == "2"


def test_a_direct_publish_after_a_release_lets_the_older_repository_go(world, monkeypatch):
    """The release before it is no longer what a role is kept ready for; a rollback over the
    direct versions gives the repository back first."""
    from app.dlc import releases

    agent_id = gate(world, monkeypatch)
    release(world, agent_id, "team/v2")
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    monkeypatch.setattr(releases, "release_mode", lambda workspace: "direct")
    # team/v2 is still on the candidate endpoint
    for expected in (["team/v3", "team/v2", "team/v1"], ["team/v3", "team/v2"]):
        set_agent(agent_id, status="active")
        deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v3", "v"))))
        assert world.pull_statement(role) == expected
    started = world.starts_only_what_the_role_pulls()
    assert roll_back(world, agent_id) == "2"
    assert started == [uri("team/v1", digest_of("team/v1:v"))] and world.slept


@pytest.mark.parametrize("seed_", range(12))
def test_for_any_moves_and_releases_no_new_code_reads_another_projects_images(
    world, monkeypatch, seed_,
):
    """Moves, deploys, signatures and rollbacks in any order: whatever `live` serves starts,
    and the role a version runs with never pulls from the repository of a project the agent
    was in before. (A project that takes an agent over runs what it came with as its own.)"""
    from app.dlc import releases

    rng = random.Random(3000 + seed_)
    monkeypatch.setattr(releases, "release_mode", lambda workspace: "gated")
    isolated = {MINE, OTHER} if seed_ % 2 else {OTHER}
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid in isolated)
    homes = {p: _own_repository(p) if p in isolated else SHARED for p in (MINE, OTHER)}
    agent_id = seed(world, "mine", uri("team/plain", "v"), resource_id=None, arn=None,
                    version=None, status="draft")
    world.ecr.push("team/plain", "v")
    world.control.runtimes.clear()
    started = world.starts_only_what_the_role_pulls()
    project, published, done = MINE, {}, set()
    for step in range(40):
        agent = agent_row(agent_id)
        action = rng.choice(["deploy", "deploy", "sign", "back", "move"])
        if action == "deploy" or agent.resource_id is None:
            place = rng.choice([homes[project], "team/plain"])
            tag = f"s{step}" if place != "team/plain" else "v"
            if place != "team/plain":
                give(project, world.ecr.push(place, tag))
            deployed(world, redeploy(world, agent_id, byoc("mine", uri(place, tag)),
                                     project=project))
            row = agent_row(agent_id)
            published[row.version] = project
            if row.endpoint_mode != "live":
                set_agent(agent_id, endpoint_mode="live")
                world.control.runtimes[row.resource_id]["endpoints"]["live"] = row.version
        elif action == "move":
            to = OTHER if project == MINE else MINE
            _move(world, agent_id, to, out_of=project)
            project = to
        else:
            db = SessionLocal()
            try:
                with project_context(None):
                    row = db.get(Agent, agent_id)
                    pending = releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id)
                    last = releases.last_released(db, agent_id)
                    if action == "sign" and pending is not None:
                        pending.gate_report = {"verdict": "PASS"}
                        releases.sign(db, pending, row, world.control, actor="signer")
                    elif action == "back" and last is not None:
                        releases.rollback(db, row, world.control, actor="signer")
                    else:
                        continue
                    db.commit()
            finally:
                db.close()
        done.add(action)
        resource = agent_row(agent_id).resource_id
        for version, by in published.items():
            detail = world.control.runtimes[resource]["versions"][version]
            pulled = world.pull_statement(detail["roleArn"].rpartition("/")[2])
            other = OTHER if by == MINE else MINE
            role = detail["roleArn"]
            taken_over = any(
                p == other and int(v) > int(version)
                and world.control.runtimes[resource]["versions"][v]["roleArn"] == role
                for v, p in published.items())
            assert taken_over or homes[other] == SHARED or homes[other] not in pulled, (
                step, action, version)
        live = world.control.runtimes[resource]["endpoints"]["live"]
        world.control.on_start(world.control._answer(resource, live))  # a cold start
    assert done == {"deploy", "sign", "back", "move"} and started


# ── going back ───────────────────────────────────────────────────────────────


def gate(w, monkeypatch, *, versions=("team/v1", "team/v2", "team/v3")) -> str:
    """An agent behind a release gate; each version has its own repository: (agent id)."""
    from app.dlc import releases

    monkeypatch.setattr(releases, "release_mode", lambda workspace: "gated")
    for repository in versions:
        w.ecr.push(repository, "v")
    agent_id = seed(w, "mine", uri(versions[0], "v"), serves=uri(versions[0], "v"))
    deployed(w, redeploy(w, agent_id, byoc("mine", uri(versions[0], "v"))))  # its own role
    set_agent(agent_id, endpoint_mode="live")
    w.control.runtimes["mine-1"]["endpoints"]["live"] = "2"
    return agent_id


def release(w, agent_id, repository) -> None:
    """Deploy the version, sign it."""
    from app.dlc import releases

    deployed(w, redeploy(w, agent_id, byoc("mine", uri(repository, "v"))))
    db = SessionLocal()
    try:
        with project_context(MINE):
            record = releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id)
            record.gate_report = {"verdict": "PASS"}
            releases.sign(db, record, db.get(Agent, agent_id), w.control, actor="signer")
            db.commit()
    finally:
        db.close()


def roll_back(w, agent_id) -> str:
    response = w.client_.post(f"/api/agents/{agent_id}/release/rollback", json={"note": ""},
                              headers={"X-Project": MINE})
    assert response.status_code == 200, response.text
    return response.json()["live_version"]


def test_a_release_can_be_taken_back_after_the_next_deploy(world, monkeypatch):
    agent_id = gate(world, monkeypatch)
    release(world, agent_id, "team/v2")
    # live serves v2 now, and going back means v1
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v3", "v"))))
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    assert world.pull_statement(role) == ["team/v3", "team/v2", "team/v1"]
    started = world.starts_only_what_the_role_pulls()
    assert roll_back(world, agent_id) == "2"
    assert started == [uri("team/v1", digest_of("team/v1:v"))] and world.slept == []


def test_going_back_twice_gives_the_repository_back_first(world, monkeypatch):
    agent_id = gate(world, monkeypatch)
    release(world, agent_id, "team/v2")
    release(world, agent_id, "team/v3")
    deployed(world, redeploy(world, agent_id, byoc("mine", uri("team/v3", "v"))))
    role = agent_iam.role_name_for(unique("mine"), agent_id)
    assert world.pull_statement(role) == ["team/v3", "team/v2"]  # what the next one needs
    started = world.starts_only_what_the_role_pulls()
    roll_back(world, agent_id)
    assert world.slept == []
    roll_back(world, agent_id)
    assert [image.partition("/")[2].partition("@")[0] for image in started] == [
        "team/v2", "team/v1"]
    assert "team/v1" in world.pull_statement(role)
    assert world.slept == [agent_images.ROLE_CHANGE_S]


def test_a_rollback_is_not_held_up_by_a_role_that_cannot_be_read(world, monkeypatch, caplog):
    from .conftest import client_error

    agent_id = gate(world, monkeypatch)
    release(world, agent_id, "team/v2")

    def denied(**_):
        raise client_error("AccessDenied")

    monkeypatch.setattr(world.iam, "get_role_policy", denied)
    assert roll_back(world, agent_id) == "2"
    assert "could not be checked: AccessDenied" in caplog.text


def test_a_role_without_any_image_gets_one_back_for_a_rollback(world):
    """The version that serves is code, the one to go back to is an image."""
    agent = SimpleNamespace(id="d" * 32, name="mine", version=None,
                            project_id=MINE, resource_id=None,
                            workspace_id=DEFAULT_WORKSPACE_ID, spec={}, method="byoc")
    code = {"method": "byoc", "byoc": {"artifact_kind": "code_zip", "upload_id": "u1"}}
    assert provision(world, agent, None, **code) == []
    role = agent_iam.role_name_for("mine", agent.id)
    world.control.add("mine-1", uri(SHARED, "mine-v1"))
    world.control.runtimes["mine-1"]["versions"]["1"]["roleArn"] = f"arn:aws:iam::1:role/{role}"
    agent.resource_id = "mine-1"
    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    assert agent_iam.allow_version(agent, ctx, world.control, "1")
    assert world.pull_statement(role) == [SHARED]
    assert not agent_iam.allow_version(agent, ctx, world.control, "1")  # it has it


def test_an_mcp_server_goes_back_to_a_version_it_can_pull(world, monkeypatch):
    from app.models.mcp_review import McpToolReview
    from app.services import mcp_servers

    world.control.add("mcp-1", uri("team/v1", "v"))
    for n in (2, 3):
        world.control.runtimes["mcp-1"]["versions"][str(n)] = world.control._version(
            uri(f"team/v{n}", "v"))
    world.control.runtimes["mcp-1"]["endpoints"]["DEFAULT"] = "3"
    agent_id = seed(world, "mcp", uri("team/v3", "v"), resource_id="mcp-1")
    world.control.runtimes["mcp-1"]["versions"]["3"] = world.control._version(
        uri("team/v3", "v"))
    row = agent_row(agent_id).spec
    set_agent(agent_id, spec={**row, "protocol": "mcp", "mcp": {
        "target_name": "t", "provider_arn": "arn:p"}})
    db = SessionLocal()
    try:
        with project_context(MINE):
            now = datetime.now(UTC)
            reviews = [McpToolReview(
                workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, version=str(n), tools=[],
                tools_hash="h", status="approved", created_at=now + timedelta(minutes=n))
                for n in (1, 2, 3)]
            db.add_all(reviews)
            db.commit()
            oldest = reviews[0].id
    finally:
        db.close()
    agent = agent_row(agent_id)
    assert set(agent_images.rollback_versions(agent)) == {"2", "3"}
    asked = []
    monkeypatch.setattr(agent_images, "before_rollback",
                        lambda a, ws, control, version: asked.append((a.id, version)))
    monkeypatch.setattr(mcp_servers.rt, "ensure_runtime_endpoint",
                        lambda *a, **k: asked.append("moved"))
    monkeypatch.setattr(mcp_servers, "ensure_target", lambda *a, **k: ("t-1", "ok"))
    mcp_servers.run_rollback(context_for_workspace(DEFAULT_WORKSPACE_ID), agent_id, oldest,
                             actor="a")
    assert asked == [(agent_id, "1"), "moved"]
    # after a change of the role a move that fails is tried again
    asked.clear()

    def once(*_args, timeout_s, **_kwargs):
        asked.append(timeout_s)
        if len(asked) == 1:
            raise RuntimeError("endpoint live entered UPDATE_FAILED")

    monkeypatch.setattr(agent_images, "before_rollback", lambda *a: True)
    monkeypatch.setattr(mcp_servers.rt, "ensure_runtime_endpoint", once)
    done = mcp_servers.run_rollback(context_for_workspace(DEFAULT_WORKSPACE_ID), agent_id,
                                    oldest, actor="a")
    assert done["status"] == "succeeded" and len(asked) == 2 and asked[0] <= 600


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


def through_the_job(w, body, project=MINE) -> tuple[str, list[str]]:
    """What the stages of a deploy job do with an image: (the address AgentCore is given,
    the repositories the role may pull from)."""
    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    agent = SimpleNamespace(id="e" * 32, name="asks", version=None,
                            project_id=project, resource_id=None,
                            workspace_id=ctx.id, spec=AgentSpec(**body).model_dump(),
                            method="byoc", system_key=None)
    stage = SimpleNamespace(scratch={}, workspace=ctx, session=SessionLocal,
                            log=lambda m: None)
    byoc_method._stage_provision(stage, agent, iam_client=w.iam)
    cfg = byoc_method._config(AgentSpec(**agent.spec))
    return (byoc_method._container_uri(stage, agent, cfg),
            w.pull_statement(agent_iam.role_name_for("asks", agent.id)))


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
            assert through_the_job(world, byoc("asks", text)) == (
                image.uri, [image.ref.repository])
    finally:
        db.close()
    assert accepted > 50


@pytest.mark.parametrize("seed_", range(8))
def test_for_any_repository_and_digest_the_same_pair_is_checked_granted_and_deployed(
    world, monkeypatch, seed_,
):
    """Images of every kind in repositories of every kind, named by tag or digest. What is
    deployed is a pair of a repository that may be given to this project and a digest whose
    content is the project's; the role gets exactly that repository."""
    rng = random.Random(1000 + seed_)
    isolated = bool(seed_ % 2)  # with a repository of its own, or without
    monkeypatch.setattr(project_storage, "isolated", lambda pid: isolated)
    own, theirs = f"{SHARED}/{MINE}", f"{SHARED}/{OTHER}"
    if isolated:
        _own_repository(MINE)
    home = own if isolated else SHARED
    _, mine = world.built("mine", MINE, content="mine", repository=theirs)
    world.built("theirs", OTHER, content="theirs", repository=theirs)
    world.built("both-a", OTHER, content="both", repository=theirs)
    world.built("both-b", MINE, content="both", repository=SHARED)
    give(MINE, digest_of("moved"), MOVED)
    give(MINE, digest_of("released"), PROMOTED)
    give(MINE, f"{SHARED}:hand", EARLIER)
    contents = ["mine", "theirs", "both", "moved", "released", "nobody's"]
    allowed = {digest_of(c) for c in ("mine", "both", "moved", "released")}
    places = [SHARED, own, theirs, f"{SHARED}/platform/x", "team/plain", "team/theirs"]
    for place in places:
        world.ecr.tags.setdefault(place, {})
    world.ecr.tags["team/theirs"]["launchpad:project"] = OTHER
    outcomes = set()
    for _ in range(120):
        place, content = rng.choice(places), rng.choice(contents)
        tag = f"t{rng.randrange(4)}"
        if rng.random() < 0.7:
            world.ecr.push(place, tag, content)
        named = uri(place, rng.choice([tag, digest_of(content)]))
        found = world.ecr._find(place, ecr_images.parse(named).image_id)
        platform = place.startswith(SHARED)
        may = found is not None and (
            place == own or found["digest"] in allowed if platform else place != "team/theirs")
        if found is None and place not in (SHARED, own) and platform:
            continue  # a copy made earlier may answer: tested above
        try:
            got, granted = through_the_job(world, byoc("asks", named))
        except AppError as exc:
            assert not may and exc.code == "byoc.image_not_available", named
            outcomes.add("refused")
            continue
        assert may, named
        ref = ecr_images.parse(got)
        assert ref.digest == found["digest"] and granted == [ref.repository]
        assert ref.repository == (place if place in (SHARED, own) or not platform else home)
        assert (ref.repository, ref.digest) in world.ecr.images  # AgentCore finds it there
        outcomes.add("moved" if ref.repository != place else "as named")
    assert outcomes == {"refused", "moved", "as named"}


def test_a_resumed_build_is_deployed_from_the_repository_it_was_pushed_to(world, monkeypatch):
    """The project's own repository became ready while the job was interrupted."""
    from app.deployer import container as container_method

    monkeypatch.setattr(project_storage, "isolated", lambda pid: True)
    agent_id, digest = world.built("mine", MINE)
    db = SessionLocal()
    try:
        with project_context(None):
            deployment = db.scalars(select(Deployment.id).where(
                Deployment.agent_id == agent_id)).one()
    finally:
        db.close()
    stage = SimpleNamespace(scratch={}, workspace=context_for_workspace(DEFAULT_WORKSPACE_ID),
                            session=SessionLocal, log=lambda m: None, deployment_id=deployment)
    own = _own_repository(MINE)
    world.ecr.tags[own] = {}
    agent = agent_row(agent_id)
    assert container_method.built_image_uri(stage, agent) == uri(SHARED, digest)
    container_method._stage_provision(stage, agent, iam_client=world.iam)
    assert world.pull_statement(agent_iam.role_name_for(agent.name, agent.id)) == [SHARED]
    world.ecr.push(own, None, f"{SHARED}:{tag_of('mine')}")
    assert container_method.built_image_uri(stage, agent) == uri(own, digest)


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
        "inside": uri(f"{SHARED}/{OTHER}", "v1"), "reaches": uri(SHARED, own),
    }
    ids = {}
    for name, image in images.items():
        ids[name] = seed(world, name, image, resource_id=name, status=(
            "deleted" if name == "deleted" else "active"))
        world.control.add(name, uri(SHARED, tag_of("theirs")) if name == "serves" else image)
    # deployed from there before it was refused: its role reads the whole repository
    world.ecr.copy(None, None, src_repo=SHARED, dst_repo=f"{SHARED}/{OTHER}", digest=own)
    world.control.add("reaches", uri(f"{SHARED}/{OTHER}", own))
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
        ids["serves"]: "serves_other", ids["reaches"]: "foreign_repository",
        ids["later"]: "unknown_image", ids["broken"]: "runtime_unreadable"}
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
