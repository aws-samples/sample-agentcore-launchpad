"""One image repository per project (`services/image_repositories.py`): every step through the
real routes, deploy jobs and role policies, on the stand-ins of `image_world.py`."""

import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.deployer import container as container_method
from app.models.ledger import Agent, Job
from app.models.project_isolation import KIND_ECR_REPO, ProjectResource
from app.services import (
    agent_iam,
    agent_images,
    artifact_copy,
    project_iam,
    project_storage,
    workspace_bootstrap,
)
from app.services import image_repositories as repos
from app.services.agentcore import codebuild as cb
from app.services.project_storage import CODING_REPO, SKILL_LAB_REPO
from app.services.workspace import context_for_workspace
from scripts import scope_agent_images as script

from .conftest import client_error, set_default_resources
from .image_world import REGISTRY, SHARED, ImageWorld, byoc, digest_of, tag_of, uri
from .skill_world import BUCKET, MINE, OTHER, FakeIam, add_project, agent_row, set_agent, unique
from .test_image_guard import create, deployed, redeploy, run, seed, world  # noqa: F401

OWN = f"{SHARED}/{MINE}"
ROLE = "arn:aws:iam::111122223333:role/launchpad-test-execution"


@pytest.fixture
def repositories(world: ImageWorld, monkeypatch):  # noqa: F811
    """The world of the guard tests, with builds that push and copies that land."""
    world.ecr.tags[SHARED] = {"launchpad:project": "shared"}
    set_default_resources({
        "execution_role_arn": ROLE, "artifacts_bucket": BUCKET, "ecr_repo": SHARED,
        "ecr_repo_uri": f"{REGISTRY}/{SHARED}", "codebuild_project": "builder"})
    monkeypatch.setattr(artifact_copy, "copy_image", world.ecr.copy)
    widened = []
    monkeypatch.setattr(workspace_bootstrap, "ensure_codebuild_project_repos",
                        lambda ws, log: widened.append(ws.id) or True)
    world.widened = widened
    # `merge_workspace_resources` mirrors the default workspace into config/launchpad.yaml
    from app.services import bootstrap

    monkeypatch.setattr(bootstrap, "write_config", lambda update, replace=None: update)
    # CodeBuild: the image is pushed where the build was told to
    client = world.client
    monkeypatch.setattr(world, "client", lambda service, **k: (
        "codebuild" if service == "codebuild" else client(service, **k)))
    monkeypatch.setattr(cb, "start_image_build", lambda _c, ecr_repo, image_tag, **_: (
        world.ecr.push(ecr_repo, image_tag, f"{ecr_repo}:{image_tag}:{len(world.ecr.images)}")))
    monkeypatch.setattr(cb, "wait_build", lambda *a, **k: {})
    monkeypatch.setattr(container_method, "get_settings", lambda: SimpleNamespace(
        image_scan_enabled=False, per_agent_execution_roles=True))
    from app.deployer import pipeline

    monkeypatch.setitem(pipeline.get_method("container"), "register",
                        lambda ctx, agent: pipeline.StageResult(skipped=True))
    return world


def ctx():
    return context_for_workspace(DEFAULT_WORKSPACE_ID)


def container(name):
    return {"name": unique(name), "method": "container", "system_prompt": "hi",
            "memory": {"short_term": False, "long_term": False}}


def build(w, name, *, project=MINE) -> tuple[str, str]:
    """A built agent, deployed through the route: (id, the image it runs)."""
    response = w.client_.post("/api/agents", json=container(name),
                              headers={"X-Project": project})
    return response.json()["agent"]["id"], deployed(w, response)


def role(name, agent_id) -> str:
    return agent_iam.role_name_of(agent_row(agent_id))


def states() -> dict[str, str]:
    return {s.agent_id: s.state for s in repos.agents(ctx())}


def show(capsys, *args) -> tuple[int, str]:
    code = script.main(list(args))
    out = capsys.readouterr()
    return code, out.out + out.err


def test_the_whole_way_and_nothing_stops_running(repositories, capsys):
    w = repositories
    mine, image = build(w, "mine")
    theirs, _ = build(w, "theirs", project=OTHER)
    assert image.startswith(f"{REGISTRY}/{SHARED}@")
    # what this is about: both roles read the repository that holds both images
    assert w.pull_statement(role("mine", mine)) == [SHARED]
    assert w.pull_statement(role("theirs", theirs)) == [SHARED]

    before = (json.dumps(w.iam.policies), dict(w.ecr.images), list(w.control.deployed))
    code, text = show(capsys)
    assert code == 1 and text.count("deploy it again") == 2 and "one shared repository" in text
    assert (json.dumps(w.iam.policies), dict(w.ecr.images), list(w.control.deployed)) == before
    assert w.ecr.created == [] and not project_storage.per_project(ctx())
    assert "run --apply first" in show(capsys, "--narrow")[1]

    code, text = show(capsys, "--apply")
    assert code == 1 and w.widened == [DEFAULT_WORKSPACE_ID]  # two agents to deploy
    assert {OWN, f"{SHARED}/{OTHER}"} <= set(w.ecr.created)
    assert w.ecr.tags[OWN]["launchpad:project"] == MINE
    assert w.pull_statement(role("mine", mine)) == [SHARED]  # nothing that runs was touched
    assert w.control.deployed == before[2]
    show(capsys, "--apply")  # again: nothing new
    assert len(w.ecr.created) == len(set(w.ecr.created))

    # deployed again, the image is in the project's repository; the shared one stays in the
    # role for the version that serves while this is going on
    assert deployed(w, redeploy(w, mine, container("mine"))).startswith(f"{REGISTRY}/{OWN}@")
    assert w.pull_statement(role("mine", mine)) == [OWN, SHARED]
    assert states() == {mine: repos.NARROW, theirs: repos.DEPLOY}
    code, text = show(capsys, "--narrow")
    assert code == 1 and w.pull_statement(role("mine", mine)) == [OWN]
    assert w.pull_statement(role("theirs", theirs)) == [SHARED]  # it still serves from there
    assert states() == {mine: repos.OWN, theirs: repos.DEPLOY}
    # the next deploy keeps it so
    deployed(w, redeploy(w, mine, container("mine")))
    assert w.pull_statement(role("mine", mine)) == [OWN]
    deployed(w, redeploy(w, theirs, container("theirs"), project=OTHER))
    assert show(capsys, "--narrow")[0] == 0 == show(capsys)[0]


def test_a_live_endpoint_keeps_the_shared_repository_until_its_release_is_signed(repositories):
    w = repositories
    mine, _ = build(w, "mine")
    runtime = agent_row(mine).resource_id
    w.control.runtimes[runtime]["endpoints"]["live"] = "1"
    repos.enable(ctx(), print)
    deployed(w, redeploy(w, mine, container("mine")))
    repos.narrow(ctx(), print)
    assert states() == {mine: repos.DEPLOY}
    assert w.pull_statement(role("mine", mine)) == [OWN, SHARED]
    w.control.runtimes[runtime]["endpoints"]["live"] = "2"
    repos.narrow(ctx(), print)
    assert w.pull_statement(role("mine", mine)) == [OWN]


def test_naming_an_image_of_the_shared_repository_does_not_open_it(repositories):
    """The project's own image from before is copied; the role never gets the repository
    that also holds everyone else's."""
    w = repositories
    _, digest = w.built("builder", MINE)
    w.built("theirs", OTHER)
    repos.enable(ctx(), print)
    assert create(w, "asks", uri(SHARED, tag_of("theirs"))).status_code == 404
    response = create(w, "asks", uri(SHARED, tag_of("builder")))
    assert deployed(w, response) == uri(OWN, digest)
    agent_id = response.json()["agent"]["id"]
    assert w.pull_statement(role("asks", agent_id)) == [OWN]
    assert w.ecr.images[(OWN, digest)]["tags"] == {f"brought-{digest[7:19]}"}
    assert states()[agent_id] == repos.OWN
    # its settings stay as they were written, and it deploys again
    assert agent_row(agent_id).spec["byoc"]["image_uri"] == uri(SHARED, tag_of("builder"))
    assert deployed(w, redeploy(w, agent_id, byoc("asks", uri(SHARED, digest)))) == uri(
        OWN, digest)
    # a repository of one's own is not copied
    own = w.ecr.push("team/my-app", "v1")
    assert deployed(w, create(w, "own", uri("team/my-app", "v1"))) == uri("team/my-app", own)


def test_an_account_that_only_receives_releases_says_what_to_do(repositories):
    w = repositories
    w.built("builder", MINE)
    repos.enable(ctx(), print)
    w.ecr.deny.add("BatchGetImage")
    job = run(create(w, "asks", uri(SHARED, tag_of("builder"))))
    assert job.status == "failed" and "release the agent again" in job.error


def test_a_project_that_comes_later_gets_its_repository_with_its_first_build(repositories):
    w = repositories
    repos.enable(ctx(), print)
    add_project("late")
    agent_id, image = build(w, "first", project="late")
    assert image.startswith(f"{REGISTRY}/{SHARED}/late@")
    assert w.pull_statement(role("first", agent_id)) == [f"{SHARED}/late"]
    # or with the first image it brings; either way it carries the project's tags
    add_project("later")
    w.built("before", "later")
    deployed(w, create(w, "brings", uri(SHARED, tag_of("before")), project="later"))
    for name in ("late", "later"):
        assert w.ecr.tags[f"{SHARED}/{name}"]["launchpad:project"] == name


def test_without_the_switch_nothing_is_different(repositories):
    w = repositories
    agent_id, image = build(w, "mine")
    assert image.startswith(f"{REGISTRY}/{SHARED}@") and w.ecr.created == []
    assert w.pull_statement(role("mine", agent_id)) == [SHARED]
    assert project_storage.platform_repos(ctx(), SKILL_LAB_REPO) == [SHARED]


# ── only the project's own repository ─────────────────────────────────────────


def _transfer(w, agent_id, out_of, to) -> None:
    response = w.client_.post(f"/api/projects/{out_of}/transfer", json={
        "kind": "agent", "resource_id": agent_id, "to_project_id": to})
    assert response.status_code == 200, response.text


def test_an_agent_that_moves_opens_no_repository_in_either_direction(repositories):
    w = repositories
    repos.enable(ctx(), print)
    built, image = build(w, "builder", project=OTHER)
    _transfer(w, built, OTHER, MINE)
    asked = create(w, "asks", image)  # the address in the other project's repository
    assert deployed(w, asked) == uri(OWN, image.partition("@")[2])
    assert w.pull_statement(role("asks", asked.json()["agent"]["id"])) == [OWN]
    # back: the project it leaves keeps the image, and not the repository it went to
    _transfer(w, built, MINE, OTHER)
    deployed(w, redeploy(w, built, container("builder"), project=OTHER))
    again = create(w, "asks-2", uri(f"{SHARED}/{OTHER}", image.partition("@")[2]))
    assert deployed(w, again) == uri(OWN, image.partition("@")[2])


@pytest.mark.parametrize("where", ["endpoint", "role"])
def test_another_projects_repository_is_never_listed_as_done(repositories, where):
    """An agent that was deployed from there before it was refused."""
    w = repositories
    theirs = f"{SHARED}/{OTHER}"
    repos.enable(ctx(), print)
    mine, image = build(w, "mine")
    if where == "endpoint":
        runtime = w.control.runtimes[agent_row(mine).resource_id]
        version = runtime["versions"]["1"]
        runtime["versions"]["1"] = {
            **version, **w.control._version(uri(theirs, image.partition("@")[2]))}
    for document in w.iam.policies[role("mine", mine)].values():
        for statement in document["Statement"]:
            if statement.get("Sid") == "EcrPull":
                statement["Resource"] = [
                    *statement["Resource"],
                    f"arn:aws:ecr:us-west-2:111122223333:repository/{theirs}"]
    assert states()[mine] == (repos.DEPLOY if where == "endpoint" else repos.NARROW)
    if where == "endpoint":
        deployed(w, redeploy(w, mine, container("mine")))
    repos.narrow(ctx(), print)
    assert w.pull_statement(role("mine", mine)) == [OWN] and states()[mine] == repos.OWN


@pytest.mark.parametrize("seed_", range(4))
def test_for_any_repository_and_digest_the_projects_own_repository_is_granted(
    repositories, seed_,
):
    """The comparison of `test_image_guard.py` in a workspace that was switched over."""
    import random

    from app.core.ecr_images import parse

    from .test_image_guard import give, through_the_job

    w, rng = repositories, random.Random(2000 + seed_)
    theirs = f"{SHARED}/{OTHER}"
    w.built("mine", MINE, content="mine", repository=theirs)
    w.built("theirs", OTHER, content="theirs", repository=theirs)
    give(MINE, digest_of("moved"), "moved")
    repos.enable(ctx(), print)
    allowed = {digest_of("mine"), digest_of("moved")}
    places = [SHARED, OWN, theirs, f"{SHARED}/platform/x", "team/plain"]
    for place in places:
        w.ecr.tags.setdefault(place, {})
    outcomes = set()
    for _ in range(120):
        place, content = rng.choice(places), rng.choice(["mine", "theirs", "moved", "nobody's"])
        tag = f"t{rng.randrange(4)}"
        if rng.random() < 0.7:
            w.ecr.push(place, tag, content)
        named = uri(place, rng.choice([tag, digest_of(content)]))
        found = w.ecr._find(place, parse(named).image_id)
        if found is None and place != OWN and place.startswith(SHARED):
            continue  # a copy made earlier may answer
        may = found is not None and (
            place in (OWN, "team/plain") or found["digest"] in allowed)
        try:
            got, granted = through_the_job(w, byoc("asks", named))
        except AppError as exc:
            assert not may and exc.code == "byoc.image_not_available", named
            outcomes.add("refused")
            continue
        ref = parse(got)
        assert may and ref.digest == found["digest"] and granted == [ref.repository]
        assert ref.repository == ("team/plain" if place == "team/plain" else OWN)
        assert (ref.repository, ref.digest) in w.ecr.images
        outcomes.add("deployed")
    assert outcomes == {"refused", "deployed"}


def test_the_old_images_can_be_deleted_once_nothing_is_listed(repositories, monkeypatch):
    """As docs/upgrade.md says: what named one of them goes on with its copy."""
    from .test_image_guard import _inbound

    w = repositories
    _, digest = w.built("builder", MINE, status="deleted")
    names = {"by-tag": uri(SHARED, tag_of("builder")), "by-digest": uri(SHARED, digest)}
    ids = {}
    for name, image in names.items():
        response = create(w, name, image)
        deployed(w, response)
        ids[name] = response.json()["agent"]["id"]
    repos.enable(ctx(), print)
    for name, image in names.items():
        deployed(w, redeploy(w, ids[name], byoc(name, image)))
    repos.narrow(ctx(), print)
    assert set(states().values()) == {repos.OWN}
    w.ecr.images = {k: v for k, v in w.ecr.images.items() if k[0] != SHARED}
    for name, image in names.items():
        assert deployed(w, redeploy(w, ids[name], byoc(name, image))) == uri(OWN, digest)
        assert deployed(w, _inbound(w, ids[name])) == uri(OWN, digest)
    assert create(w, "late", names["by-tag"], project=OTHER).status_code == 404
    # an agent that moves now names the copy in the project it left; it is copied from there
    moved = ids["by-tag"]
    _transfer(w, moved, MINE, OTHER)
    assert redeploy(w, moved, byoc("by-tag", names["by-tag"]), project=OTHER).status_code == 404
    assert deployed(w, redeploy(w, moved, byoc("by-tag", uri(OWN, digest)),
                                project=OTHER)) == uri(f"{SHARED}/{OTHER}", digest)


# ── a release that is taken back ─────────────────────────────────────────────


@pytest.fixture
def gated(repositories, monkeypatch):
    """An agent behind a release gate, live on a version in the shared repository:
    (world, agent id). A version starts only when its role may pull its image."""
    from app.dlc import releases

    from .skill_world import set_agent

    w = repositories
    monkeypatch.setattr(releases, "release_mode", lambda workspace: "gated")
    mine, _ = build(w, "mine")
    set_agent(mine, endpoint_mode="live")
    w.control.runtimes[agent_row(mine).resource_id]["endpoints"]["live"] = "1"
    w.started = w.starts_only_what_the_role_pulls()
    return w, mine


def _release(w, agent_id) -> None:
    from app.dlc import releases

    deployed(w, redeploy(w, agent_id, container("mine")))
    db = SessionLocal()
    try:
        with project_context(MINE):
            record = releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id)
            record.gate_report = {"verdict": "PASS"}
            releases.sign(db, record, db.get(Agent, agent_id), w.control, actor="signer")
            db.commit()
    finally:
        db.close()


def _roll_back(w, agent_id) -> None:
    response = w.client_.post(f"/api/agents/{agent_id}/release/rollback", json={"note": ""},
                              headers={"X-Project": MINE})
    assert response.status_code == 200, response.text


def _repository(image) -> str:
    return image.partition("/")[2].partition("@")[0]


def test_a_signed_release_can_be_taken_back_after_narrowing(gated, capsys):
    w, mine = gated
    repos.enable(ctx(), print)
    _release(w, mine)
    code, text = show(capsys, "--narrow")
    assert code == 1 and "the version a rollback goes to" in text
    assert states() == {mine: repos.ROLLBACK}
    assert w.pull_statement(role("mine", mine)) == [OWN, SHARED]
    w.started.clear()
    _roll_back(w, mine)
    assert [_repository(i) for i in w.started] == [SHARED]
    # and once the version before is in the project's repository as well, it goes
    _release(w, mine)
    _release(w, mine)
    assert states() == {mine: repos.NARROW} and show(capsys, "--narrow")[0] == 0
    assert w.pull_statement(role("mine", mine)) == [OWN]
    w.started.clear()
    _roll_back(w, mine)
    assert [_repository(i) for i in w.started] == [OWN]


def test_going_further_back_opens_the_role_and_the_boundary_first(gated, monkeypatch):
    """The second release in a row that is taken back: its version is in the shared
    repository, which nothing needed any more when it was taken away."""
    w, mine = gated
    boundary = []
    monkeypatch.setattr(project_iam, "ensure_boundary_policy",
                        lambda iam, inp, ws, log=None: boundary.append(inp.shared_images))
    monkeypatch.setattr(project_iam, "isolated_project", lambda pid: pid == MINE)
    monkeypatch.setattr(agent_iam, "_project_boundary", lambda *a, **k: None)
    repos.enable(ctx(), print)
    _release(w, mine)
    _release(w, mine)
    repos.narrow(ctx(), print)
    assert w.pull_statement(role("mine", mine)) == [OWN] and boundary == [False]
    w.started.clear()
    _roll_back(w, mine)
    assert boundary == [False]
    _roll_back(w, mine)
    assert [_repository(i) for i in w.started] == [OWN, SHARED]
    assert boundary == [False, True] and _boundary_repositories() == [OWN, SHARED]
    assert SHARED in w.pull_statement(role("mine", mine)) and states() == {mine: repos.DEPLOY}


def test_a_deploy_opens_the_boundary_for_a_version_that_still_serves(gated, monkeypatch):
    """An agent with a version in the shared repository came into the project later."""
    w, mine = gated
    repos.enable(ctx(), print)
    project_storage.mark_shared_left(MINE, DEFAULT_WORKSPACE_ID, True)
    seen = []
    monkeypatch.setattr(agent_iam, "_project_boundary",
                        lambda *a, **k: seen.append(_boundary_repositories()))
    deployed(w, redeploy(w, mine, container("mine")))
    assert seen == [[OWN, SHARED]]


def test_a_boundary_the_ledger_only_believes_to_be_open_is_opened_for_a_rollback(
    gated, monkeypatch,
):
    """A deploy notes that the boundary opens and then writes it. It ended in between."""
    w, mine = gated
    closed, fails = [True], []

    def write(iam, inp, ws, log=None):
        if fails:
            raise TimeoutError("IAM")
        changed = closed[0] == inp.shared_images
        closed[0] = not inp.shared_images
        return SimpleNamespace(changed=changed)

    monkeypatch.setattr(project_iam, "ensure_boundary_policy", write)
    monkeypatch.setattr(project_iam, "isolated_project", lambda pid: pid == MINE)
    monkeypatch.setattr(agent_iam, "_project_boundary", lambda *a, **k: None)
    repos.enable(ctx(), print)
    _release(w, mine)
    assert SHARED in w.pull_statement(role("mine", mine)) and closed == [True]
    slept = len(w.slept)
    _roll_back(w, mine)
    assert closed == [False] and len(w.slept) == slept + 1  # the role had it: only the boundary
    # known to be closed and not to be opened: `live` stays
    _release(w, mine)
    _release(w, mine)
    repos.narrow(ctx(), print)
    assert closed == [True] and _boundary_repositories() == [OWN]
    _roll_back(w, mine)
    live = w.control.runtimes[agent_row(mine).resource_id]["endpoints"]["live"]
    fails.append(1)
    refused = w.client_.post(f"/api/agents/{mine}/release/rollback", json={"note": ""},
                             headers={"X-Project": MINE})
    assert refused.status_code == 502 and refused.json()["code"] == "release.role_not_updated"
    assert w.control.runtimes[agent_row(mine).resource_id]["endpoints"]["live"] == live
    # not known to be closed: a rollback is not held up
    project_storage.mark_shared_left(MINE, DEFAULT_WORKSPACE_ID, False)
    _roll_back(w, mine)


def test_a_workspace_that_publishes_directly_again_can_be_finished(gated, monkeypatch):
    """The one release that was signed is no reason to keep the shared repository."""
    from app.dlc import releases

    w, mine = gated
    repos.enable(ctx(), print)
    _release(w, mine)
    monkeypatch.setattr(releases, "release_mode", lambda workspace: "direct")
    set_agent(mine, status="active")
    deployed(w, redeploy(w, mine, container("mine")))
    repos.narrow(ctx(), print)
    assert states() == {mine: repos.OWN} and w.pull_statement(role("mine", mine)) == [OWN]


def test_an_agent_that_moved_is_finished_without_the_repository_it_came_from(
    repositories, monkeypatch, capsys,
):
    w = repositories
    repos.enable(ctx(), print)
    agent_id, _ = build(w, "mover", project=OTHER)
    old, theirs = role("mover", agent_id), f"{SHARED}/{OTHER}"
    _transfer(w, agent_id, OTHER, MINE)
    db = SessionLocal()
    with project_context(None):
        db.query(Job).update({"status": "succeeded"})  # the move tags the agent's resources
        db.commit()
    db.close()
    assert states()[agent_id] == repos.DEPLOY
    deployed(w, redeploy(w, agent_id, container("mover")))
    new = role("mover", agent_id)
    assert new != old and w.pull_statement(new) == [OWN] and w.pull_statement(old) == [theirs]
    repos.narrow(ctx(), print)
    assert states()[agent_id] == repos.OWN
    # a rollback that goes there is named for what it is, not as the shared repository
    with monkeypatch.context() as m:
        m.setattr(agent_images, "rollback_versions", lambda agent: ["1"])
        assert states()[agent_id] == repos.ROLLBACK_MOVED
        assert "the project the agent came from" in show(capsys)[1]
    # going back to the version from before opens nothing: it runs with the role it had
    assert not agent_iam.allow_version(agent_row(agent_id), ctx(), w.control, "1")
    assert w.pull_statement(new) == [OWN]
    left = repos.restore(ctx(), print)
    assert left == [agent_id] and w.pull_statement(new) == [OWN, SHARED]
    # and forward again
    repos.enable(ctx(), print)
    repos.narrow(ctx(), print)
    assert w.pull_statement(new) == [OWN] and states()[agent_id] == repos.OWN


# ── what stands in the way ───────────────────────────────────────────────────


def test_nothing_is_switched_over_while_something_stands_in_the_way(
    repositories, monkeypatch, capsys,
):
    w = repositories
    db = SessionLocal()
    try:
        with project_context(MINE):
            job = Job(workspace_id=DEFAULT_WORKSPACE_ID, type="deploy_agent", status="running",
                      payload={})
            db.add(job)
            db.commit()
            for step in ("--apply", "--restore", "--narrow"):
                assert show(capsys, step)[0] == 1
            assert "IN THE WAY: jobs are queued or running" in show(capsys)[1]
            job.status = "succeeded"
            db.commit()
    finally:
        db.close()
    assert w.ecr.created == []
    # CodeBuild that may not push would fail every build of the workspace afterwards
    monkeypatch.setattr(workspace_bootstrap, "ensure_codebuild_project_repos",
                        lambda ws, log: False)
    code, text = show(capsys, "--apply")
    assert code == 1 and "--build-role-checked" in text and w.ecr.created == []
    assert not project_storage.per_project(ctx())
    # a workspace role from before may create the repository but not push to it
    w.ecr.deny.add("InitiateLayerUpload")
    code, text = show(capsys, "--apply", "--build-role-checked")
    assert code == 1 and "update the workspace role" in text
    assert not project_storage.per_project(ctx())
    monkeypatch.setattr(get_settings(), "per_agent_execution_roles", False)
    assert "per_agent_execution_roles is off" in show(capsys, "--apply")[1]
    assert script.main(["--workspace", "nope"]) == 2


def test_an_agent_that_cannot_be_judged_is_listed_and_left_alone(repositories, monkeypatch):
    w = repositories
    shared_role = seed(w, "old", uri(SHARED, "old-v1"), resource_id="old")
    w.control.add("old", uri(SHARED, "old-v1"))
    w.control.runtimes["old"]["versions"]["1"]["roleArn"] = ROLE
    mine, _ = build(w, "mine")
    repos.enable(ctx(), print)
    assert states() == {shared_role: repos.SHARED_ROLE, mine: repos.DEPLOY}
    w.control.fail_reads = True
    before = json.dumps(w.iam.policies)
    assert {s.state for s in repos.narrow(ctx(), print)} == {repos.UNREADABLE}
    assert json.dumps(w.iam.policies) == before


def test_one_role_that_cannot_be_narrowed_does_not_stop_the_others(repositories):
    w = repositories
    ids = {name: build(w, name)[0] for name in ("one", "two")}
    repos.enable(ctx(), print)
    for name, agent_id in ids.items():
        deployed(w, redeploy(w, agent_id, container(name)))
    odd, other = sorted(ids, key=lambda name: ids[name])  # the first one is done first
    for document in w.iam.policies[role(odd, ids[odd])].values():
        for statement in document["Statement"]:
            if statement.get("Sid") == "EcrPull":  # written by hand
                statement["Resource"] = f"arn:aws:ecr:us-west-2:111122223333:repository/{SHARED}"
    logs = []
    repos.narrow(ctx(), logs.append)
    assert w.pull_statement(role(other, ids[other])) == [OWN]
    assert any(ids[odd] in line and "deploy it again" in line for line in logs)
    assert states() == {ids[odd]: repos.NARROW, ids[other]: repos.OWN}


# ── the way back ─────────────────────────────────────────────────────────────


def test_the_way_back_before_an_older_version(repositories, capsys):
    w = repositories
    mine, _ = build(w, "mine")
    repos.enable(ctx(), print)
    deployed(w, redeploy(w, mine, container("mine")))
    repos.narrow(ctx(), print)
    assert w.pull_statement(role("mine", mine)) == [OWN]
    # an older version would write a role without the repository that is in use now
    code, text = show(capsys, "--restore")
    assert code == 1 and f"agent {mine}: deploy it again with THIS version" in text
    # what runs keeps running, and what an older version builds can be pulled
    assert w.pull_statement(role("mine", mine)) == [OWN, SHARED]
    assert deployed(w, redeploy(w, mine, container("mine"))).startswith(f"{REGISTRY}/{SHARED}@")
    assert show(capsys, "--restore")[0] == 0
    assert {OWN} <= set(w.ecr.tags)  # nothing was deleted
    show(capsys, "--apply")
    assert deployed(w, redeploy(w, mine, container("mine"))).startswith(f"{REGISTRY}/{OWN}@")


def test_going_back_gives_no_role_what_it_never_needed(repositories, monkeypatch, capsys):
    """Only a role that pulls from its project's repository, whose next build is in the shared
    one, gets that one again."""
    w = repositories
    w.ecr.push("team/my-app", "v1")
    brought = create(w, "brought", uri("team/my-app", "v1"))
    deployed(w, brought)
    kept, _ = build(w, "kept")  # stays on the shared repository all along
    repos.enable(ctx(), print)
    turned, _ = build(w, "turned")
    alone, _ = build(w, "alone", project=OTHER)
    ids = {"brought": brought.json()["agent"]["id"], "kept": kept, "turned": turned,
           "alone": alone}
    before = {name: w.pull_statement(role(name, i)) for name, i in ids.items()}
    assert before == {"brought": ["team/my-app"], "kept": [SHARED], "turned": [OWN],
                      "alone": [f"{SHARED}/{OTHER}"]}
    monkeypatch.setattr(project_storage, "isolated", lambda pid: pid == OTHER)
    for _ in range(2):  # also when it is run again
        show(capsys, "--restore")
        assert {name: w.pull_statement(role(name, i)) for name, i in ids.items()} == {
            **before, "turned": [OWN, SHARED]}


def _failing(monkeypatch, target, name, times=1):
    """The next calls fail, as when AWS throttles."""
    real, left = getattr(target, name), [times]

    def call(*args, **kwargs):
        if left[0]:
            left[0] -= 1
            raise client_error("ThrottlingException")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, call)


def test_a_role_that_could_not_be_opened_is_reported_and_done_the_next_time(
    repositories, monkeypatch, capsys,
):
    w = repositories
    ids = {name: build(w, name)[0] for name in ("one", "two")}
    repos.enable(ctx(), print)
    for name, agent_id in ids.items():
        deployed(w, redeploy(w, agent_id, container(name)))
    repos.narrow(ctx(), print)
    _failing(monkeypatch, w.iam, "put_role_policy")
    capsys.readouterr()
    code, text = show(capsys, "--restore")
    assert code == 1 and "done:" not in text and "1 step(s) failed" in text
    assert "ThrottlingException" in text and "run --restore again" in text
    opened = [SHARED in w.pull_statement(role(name, i)) for name, i in ids.items()]
    assert sorted(opened) == [False, True]  # the other one got its own
    _, text = show(capsys, "--restore")
    assert "done:" in text and "FAILED" not in text
    assert all(SHARED in w.pull_statement(role(name, i)) for name, i in ids.items())


@pytest.mark.parametrize("fails", ["the boundary", "the ledger"])
def test_a_boundary_that_could_not_be_written_is_written_the_next_time(
    repositories, monkeypatch, capsys, fails,
):
    w, boundary = repositories, []
    monkeypatch.setattr(project_iam, "ensure_boundary_policy",
                        lambda iam, inp, ws, log=None: boundary.append(inp.shared_images))
    monkeypatch.setattr(project_iam, "isolated_project", lambda pid: pid == MINE)
    monkeypatch.setattr(agent_iam, "_project_boundary", lambda *a, **k: None)
    target = ((project_iam, "ensure_boundary_policy") if fails == "the boundary"
              else (project_storage, "mark_shared_left"))
    mine, _ = build(w, "mine")
    repos.enable(ctx(), print)
    deployed(w, redeploy(w, mine, container("mine")))
    with monkeypatch.context() as m:
        _failing(m, *target)
        assert show(capsys, "--narrow")[0] == 1
        assert not project_iam.has_left_shared_images(MINE, DEFAULT_WORKSPACE_ID)
        assert show(capsys, "--narrow")[0] == 0
    assert boundary[-1] is False and project_iam.has_left_shared_images(
        MINE, DEFAULT_WORKSPACE_ID)
    with monkeypatch.context() as m:
        _failing(m, *target)
        code, text = show(capsys, "--restore")
        assert code == 1 and f"the boundary of project {MINE}" in text and "done:" not in text
        assert "done:" in show(capsys, "--restore")[1]
    assert boundary[-1] is True and _boundary_repositories() == [OWN, SHARED]
    # also when the ledger never learned that the boundary was closed
    boundary.clear()
    show(capsys, "--restore")
    assert boundary == [True]


def test_no_step_runs_while_something_is_deployed(repositories, capsys):
    w = repositories
    repos.enable(ctx(), print)
    mine, _ = build(w, "mine")
    db = SessionLocal()
    try:
        with project_context(MINE):
            db.add(Job(workspace_id=DEFAULT_WORKSPACE_ID, type="deploy_agent", status="running",
                       payload={}))
            db.commit()
    finally:
        db.close()
    before = json.dumps(w.iam.policies), dict(ctx().resources)
    with pytest.raises(repos.RepositoryError, match="queued or running"):
        repos.narrow(ctx(), print)
    with pytest.raises(repos.RepositoryError, match="queued or running"):
        repos.move_platform(ctx(), SKILL_LAB_REPO, print)
    with pytest.raises(repos.RepositoryError, match="queued or running"):
        repos.restore(ctx(), print)
    assert (json.dumps(w.iam.policies), dict(ctx().resources)) == before


# ── releases ─────────────────────────────────────────────────────────────────


def test_a_release_takes_the_image_from_and_puts_it_into_the_projects_repository(
    repositories, monkeypatch,
):
    w = repositories
    repos.enable(ctx(), print)
    _, image = build(w, "mine")
    digest = image.partition("@")[2]
    bundle = SimpleNamespace(artifact={"image_digest": digest}, project_id=MINE,
                             method="container")
    w.ecr.images = {k: v for k, v in w.ecr.images.items() if k[0] == OWN}
    taken = []
    real = w.ecr.copy

    def copy(src, dst, **kwargs):
        taken.append((kwargs["src_repo"], kwargs["dst_repo"]))
        return real(src, dst, **kwargs)

    monkeypatch.setattr(artifact_copy, "copy_image", copy)
    result = artifact_copy.copy_artifact(bundle, ctx(), ctx())
    assert taken == [(OWN, OWN)] and result.target_artifact["image_uri"] == uri(OWN, digest)
    # a target that was not switched over takes it into the shared one, as before; for an
    # isolated project, too: the workspace's role may not push to the other yet
    monkeypatch.setattr(project_storage, "isolated", lambda pid: True)
    target = ctx()
    target.resources.pop(project_storage.KEY_MODE)
    artifact_copy.copy_artifact(bundle, ctx(), target)
    assert taken[-1] == (OWN, SHARED)


# ── the boundary of an isolated project ──────────────────────────────────────


def _boundary_repositories() -> list[str]:
    document = project_iam.boundary_policy_document(project_iam.inputs_for(MINE, ctx()))
    (statement,) = [s for s in document["Statement"] if s["Sid"] == "Ecr"]
    return [arn.partition(":repository/")[2] for arn in statement["Resource"]]


def test_a_boundary_drops_the_shared_repository_once_nothing_uses_it(repositories, monkeypatch):
    w = repositories
    written = []
    monkeypatch.setattr(project_iam, "ensure_boundary_policy",
                        lambda iam, inp, ws, log=None: written.append(inp.shared_images))
    mine, _ = build(w, "mine")
    repos.enable(ctx(), print)
    monkeypatch.setattr(project_iam, "isolated_project", lambda pid: pid == MINE)
    monkeypatch.setattr(agent_iam, "_project_boundary", lambda *a, **k: None)
    repos.narrow(ctx(), print)
    assert _boundary_repositories() == [OWN, SHARED] and written == []
    deployed(w, redeploy(w, mine, container("mine")))
    repos.narrow(ctx(), print)
    assert _boundary_repositories() == [OWN] and written == [False]
    # a later isolation run records the repository again and does not open the shared one
    recorded = []
    project_storage.StorageProvisioner().ensure_ecr_repo(SimpleNamespace(
        workspace=ctx(), project_id=MINE, workspace_id=DEFAULT_WORKSPACE_ID,
        log=lambda m: None, record=recorded.append))
    assert recorded[0].detail["shared_left"] is True
    repos.restore(ctx(), print)
    assert _boundary_repositories() == [OWN, SHARED] and written == [False, True]


# ── the platform's own runtimes ──────────────────────────────────────────────

RUNTIMES = {
    SKILL_LAB_REPO: ("skill-lab", "skill_lab_worker", f"{SHARED}/platform/skill-lab-worker"),
    CODING_REPO: ("coding", "coding_runtime", f"{SHARED}/platform/coding-runtime"),
}


class RoleIam(FakeIam):
    """With the tags of a role: one of them says how far a Skill Lab worker reaches."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: dict[str, dict[str, str]] = {}

    def create_role(self, RoleName, Tags=(), **kwargs):
        if RoleName in self.tags:
            raise client_error("EntityAlreadyExists")
        self.tags[RoleName] = {t["Key"]: t["Value"] for t in Tags}
        return super().create_role(RoleName, **kwargs)

    def get_role(self, RoleName):
        return {"Role": {"Arn": f"arn:aws:iam::111122223333:role/{RoleName}"}}

    def list_role_tags(self, RoleName, **_):
        if RoleName not in self.tags:
            raise client_error("NoSuchEntity")
        return {"Tags": [{"Key": k, "Value": v} for k, v in self.tags[RoleName].items()],
                "IsTruncated": False}

    def tag_role(self, RoleName, Tags):
        self.tags[RoleName].update({t["Key"]: t["Value"] for t in Tags})

    def update_assume_role_policy(self, **_):
        return None


@pytest.fixture
def runtimes(repositories, monkeypatch, tmp_path):
    """Both runtimes as the platform installs them: the worker on V2, its role narrowed.
    From then on a version starts only when its role may pull its image."""
    from app.coding import infra as coding
    from app.services.workspace import merge_workspace_resources
    from app.skill_lab import infra as skill_lab
    from app.skill_lab import worker_scope

    w = repositories
    w.iam = RoleIam()
    merge_workspace_resources(ctx(), {
        **skill_lab.ensure_skill_lab_worker(ctx(), DEFAULT_WORKSPACE_ID),
        **coding.ensure_coding_runtime(ctx(), DEFAULT_WORKSPACE_ID)})
    w.worker = w.control.runtimes[ctx().resources["skill_lab_worker_runtime_id"]]
    w.worker["versions"]["1"]["platformVersion"] = "V2"
    w.roles = {SKILL_LAB_REPO: skill_lab.role_name(ctx()),
               CODING_REPO: coding.role_name("us-west-2")}
    monkeypatch.setattr(worker_scope, "SAVED_DIR", tmp_path)
    monkeypatch.setattr(worker_scope, "_check", lambda *a: "session")  # needs a real worker
    monkeypatch.setattr(worker_scope, "_logged", lambda *a: True)
    w.started = w.starts_only_what_the_role_pulls()
    return w


def platform(w, key) -> tuple[list[str], dict, str]:
    """(what the role pulls, the rest of its policies, the repository of the image that
    runs)."""
    name = w.roles[key]
    policies = json.loads(json.dumps(w.iam.policies[name]))
    for document in policies.values():
        document["Statement"] = [s for s in document["Statement"] if s.get("Sid") != "EcrPull"]
    runtime = w.control.runtimes[ctx().resources[repos._RUNTIME_KEYS[key]]]
    image = runtime["versions"][str(len(runtime["versions"]))]["agentRuntimeArtifact"][
        "containerConfiguration"]["containerUri"]
    return (pulls(w, name), {**policies, "tags": dict(w.iam.tags[name])},
            image.partition("/")[2].partition("@")[0])


def pulls(w, name) -> list[str]:
    (statement,) = [s for d in w.iam.policies[name].values() for s in d["Statement"]
                    if s.get("Sid") == "EcrPull"]
    return [arn.partition(":repository/")[2] for arn in repos._resources(statement)]


@pytest.mark.parametrize("key", list(RUNTIMES))
def test_a_platform_runtime_moves_and_its_role_follows_after_the_new_version_serves(
    runtimes, capsys, monkeypatch, key,
):
    w, (option, _, target) = runtimes, RUNTIMES[key]
    _, rest, _ = platform(w, key)
    before = w.control.runtimes[ctx().resources[repos._RUNTIME_KEYS[key]]]
    image = before["versions"]["1"]
    seen = []
    real = w.iam.put_role_policy
    monkeypatch.setattr(w.iam, "put_role_policy", lambda **k: (
        real(**k), seen.append(pulls(w, k["RoleName"]))))
    code, text = show(capsys, "--platform", option)
    assert f"{target.removeprefix(SHARED + '/')}: done" in text and code == 1  # the other is left
    # the update ran with both; only then the shared repository went
    assert seen == [[target, SHARED], [target]] and len(w.started) == 1
    assert platform(w, key) == ([target], rest, target)
    # the same image, and nothing else of the runtime is different
    after = before["versions"]["2"]
    uri_of = lambda v: v["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"]  # noqa: E731
    assert uri_of(after).partition("@")[2] == uri_of(image).partition("@")[2]
    for field in ("roleArn", "environmentVariables", "filesystemConfigurations",
                  "lifecycleConfiguration", "platformVersion"):
        assert after.get(field) == image.get(field), field
    assert w.ecr.tags[target]["launchpad:project"] == "platform" and repos.moved(ctx(), key)
    (other,) = set(RUNTIMES) - {key}
    assert platform(w, other)[0] == [SHARED]
    # and back
    repos.restore(ctx(), lambda m: None)
    assert platform(w, key) == ([SHARED], rest, SHARED) and not repos.moved(ctx(), key)


def _aws_sees_roles_late(w, monkeypatch, seconds: float, error=None) -> list[str]:
    """As measured: an update is refused until the change of the role is known everywhere."""
    refused, changed = [], []
    put, update = w.iam.put_role_policy, w.control.update_agent_runtime

    def put_role_policy(**kwargs):
        changed[:] = [sum(w.slept)]
        return put(**kwargs)

    def update_agent_runtime(agentRuntimeId, **kwargs):
        if changed and sum(w.slept) - changed[0] < seconds:
            refused.append(agentRuntimeId)
            raise error or client_error(
                "ValidationException", "Access denied while validating ECR URI 'x'. The execution "
                "role requires permissions for ecr:BatchGetImage", operation="UpdateAgentRuntime")
        return update(agentRuntimeId, **kwargs)

    monkeypatch.setattr(w.iam, "put_role_policy", put_role_policy)
    monkeypatch.setattr(w.control, "update_agent_runtime", update_agent_runtime)
    # the coding runtime's installer has short retries of its own around the update
    monkeypatch.setattr(agent_iam.retry_iam_propagation, "__defaults__",
                        (6, 10, w.slept.append))
    return refused


@pytest.mark.parametrize("key", list(RUNTIMES))
@pytest.mark.parametrize("seconds,refusals", [(42, 0), (100, 1), (170, 2)])
def test_a_move_waits_until_aws_has_seen_the_role(runtimes, monkeypatch, key, seconds, refusals):
    w = runtimes
    _, rest, _ = platform(w, key)
    refused = _aws_sees_roles_late(w, monkeypatch, seconds)
    repos.move_platform(ctx(), key, lambda m: None)
    assert platform(w, key) == ([RUNTIMES[key][2]], rest, RUNTIMES[key][2])
    assert w.slept[0] == 60 and sum(w.slept) < 600
    if key == SKILL_LAB_REPO:
        assert len(refused) == refusals and w.slept == [60] * (refusals + 1)
    repos.restore(ctx(), lambda m: None)  # in one go as well
    assert platform(w, key) == ([SHARED], rest, SHARED)


def test_a_move_gives_up_when_the_permission_never_comes(runtimes, monkeypatch, capsys):
    w, key = runtimes, SKILL_LAB_REPO
    refused = _aws_sees_roles_late(w, monkeypatch, 10_000)
    code, text = show(capsys, "--platform", "skill-lab")
    assert code == 1 and "Access denied while validating" in text and len(refused) == 3
    pulled, _, running = platform(w, key)
    assert running == SHARED and SHARED in pulled  # what runs can be started


def test_a_move_does_not_wait_for_what_waiting_does_not_help(runtimes, monkeypatch):
    w = runtimes
    refused = _aws_sees_roles_late(w, monkeypatch, 10_000, client_error("ConflictException"))
    with pytest.raises(ClientError):
        repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert len(refused) == 1 and w.slept == [60]
    # run again: the role is as it has to be, so there is nothing to wait for
    with pytest.raises(ClientError):
        repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert len(refused) == 2 and w.slept == [60]


@pytest.mark.parametrize("key", list(RUNTIMES))
def test_the_next_install_or_bootstrap_leaves_a_moved_runtime_where_it_is(runtimes, key):
    from app.coding import infra as coding
    from app.skill_lab import infra as skill_lab

    repos.move_platform(ctx(), key, lambda m: None)
    before = platform(runtimes, key)
    if key == SKILL_LAB_REPO:
        skill_lab.ensure_skill_lab_worker(ctx(), DEFAULT_WORKSPACE_ID)
    else:
        coding.ensure_coding_runtime(ctx(), DEFAULT_WORKSPACE_ID)
    assert platform(runtimes, key) == before and len(runtimes.started) == 1


@pytest.mark.parametrize("key", list(RUNTIMES))
@pytest.mark.parametrize("stopped_at", ["copy", "both", "map", "update", "narrow", "last"])
def test_a_move_that_stops_anywhere_can_go_on_or_go_back(
    runtimes, monkeypatch, key, stopped_at,
):
    """And whatever runs in between can start."""
    w, target = runtimes, RUNTIMES[key][2]
    _, rest, _ = platform(w, key)
    puts = iter(range(9))
    maps = iter(range(9))

    def stop(*_a, **_k):
        raise TimeoutError("stopped")

    def once(real, count, at):
        return lambda *a, **k: stop() if next(count) == at else real(*a, **k)

    with monkeypatch.context() as m:
        if stopped_at == "copy":
            m.setattr(artifact_copy, "copy_image", stop)
        elif stopped_at in ("both", "narrow"):
            m.setattr(w.iam, "put_role_policy",
                      once(w.iam.put_role_policy, puts, 0 if stopped_at == "both" else 1))
        elif stopped_at in ("map", "last"):
            m.setattr(repos, "merge_workspace_resources",
                      once(repos.merge_workspace_resources, maps, 0 if stopped_at == "map" else 1))
        else:
            m.setattr(repos, "_update_image", stop)
        with pytest.raises(TimeoutError):
            repos.move_platform(ctx(), key, lambda m: None)
    pulled, _, running = platform(w, key)
    assert running in pulled and not repos.moved(ctx(), key)
    for _ in range(2):  # and again
        repos.move_platform(ctx(), key, lambda m: None)
        assert platform(w, key) == ([target], rest, target) and repos.moved(ctx(), key)
    # the same from there, the other way
    with monkeypatch.context() as m:
        m.setattr(repos, "_update_image", stop)
        with pytest.raises(repos.RepositoryError, match="run --restore again"):
            repos.restore(ctx(), lambda m: None)
    pulled, _, running = platform(w, key)
    assert running in pulled
    repos.restore(ctx(), lambda m: None)
    assert platform(w, key) == ([SHARED], rest, SHARED)


@pytest.mark.parametrize("key", list(RUNTIMES))
def test_a_runtime_in_use_is_not_updated(runtimes, key):
    from app.coding.models import CodingRepo
    from app.skill_lab.models import SkillLabJob

    db = SessionLocal()
    try:
        with project_context(MINE):
            db.add(SkillLabJob(workspace_id=DEFAULT_WORKSPACE_ID, type="eval", status="running",
                               taskset_id="t") if key == SKILL_LAB_REPO
                   else CodingRepo(workspace_id=DEFAULT_WORKSPACE_ID, name="r", session_id="s",
                                   status="running"))
            db.commit()
    finally:
        db.close()
    with pytest.raises(repos.RepositoryError, match="in use"):
        repos.move_platform(ctx(), key, lambda m: None)
    assert runtimes.started == [] and not ctx().resources.get(key)
    assert RUNTIMES[key][2] not in runtimes.ecr.tags
    # on the way back it is reported, and stays where it runs
    _set_moved(key)
    with pytest.raises(repos.RepositoryError, match="run --restore again"):
        repos.restore(ctx(), lambda m: None)
    assert runtimes.started == [] and ctx().resources[key] == RUNTIMES[key][2]


def _set_moved(key: str) -> None:
    from app.services.workspace import merge_workspace_resources

    merge_workspace_resources(ctx(), {key: RUNTIMES[key][2]})


@pytest.mark.parametrize("key", list(RUNTIMES))
def test_whoever_writes_the_role_during_a_move_keeps_what_runs(runtimes, monkeypatch, key):
    """The install, Repair and the other script, after a move that stopped half-way."""
    from app.coding import infra as coding
    from app.skill_lab import infra as skill_lab
    from app.skill_lab import worker_scope

    w, name = runtimes, runtimes.roles[key]
    with monkeypatch.context() as m:
        m.setattr(repos, "_update_image", lambda *a: (_ for _ in ()).throw(TimeoutError()))
        with pytest.raises(TimeoutError):
            repos.move_platform(ctx(), key, lambda m: None)
    written, real = [], w.iam.put_role_policy

    def put(**kwargs):
        real(**kwargs)
        if kwargs["RoleName"] == name:
            written.append(platform(w, key)[2] in pulls(w, name))

    monkeypatch.setattr(w.iam, "put_role_policy", put)
    if key == SKILL_LAB_REPO:
        worker_scope.restore(ctx(), lambda m: None)
        worker_scope.apply(ctx(), lambda m: None)
        skill_lab.ensure_skill_lab_worker(ctx(), DEFAULT_WORKSPACE_ID)
    else:
        coding.ensure_coding_runtime(ctx(), DEFAULT_WORKSPACE_ID)
    assert written and all(written)


@pytest.mark.parametrize("key", list(RUNTIMES))
def test_the_image_that_runs_is_moved_not_the_one_that_was_noted(runtimes, key):
    """A build can be ahead of the runtime when an install stopped in between."""
    from app.services.workspace import merge_workspace_resources

    w = runtimes
    newer = w.ecr.push(SHARED, "newer")
    merge_workspace_resources(ctx(), dict(zip(repos._IMAGE_KEYS[key], ("newer", newer),
                                              strict=True)))
    before = w.control.deployed[-1 if key == CODING_REPO else -2]
    repos.move_platform(ctx(), key, lambda m: None)
    assert w.control.deployed[-1].partition("@")[2] == before.partition("@")[2] != newer
    assert [i["digest"] for i in w.ecr.of(RUNTIMES[key][2])] == [before.partition("@")[2]]


def test_a_platform_role_that_was_edited_by_hand_is_left_alone(runtimes):
    w = runtimes
    name = w.roles[SKILL_LAB_REPO]
    (document,) = w.iam.policies[name].values()
    document["Statement"].append({"Sid": "EcrPull", "Effect": "Allow", "Action": "ecr:*",
                                  "Resource": "arn:aws:ecr:us-west-2:1:repository/x"})
    before = json.dumps(w.iam.policies)
    with pytest.raises(repos.RepositoryError, match="edited by hand"):
        repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert json.dumps(w.iam.policies) == before and w.started == []


# ── together with the script that narrows the Skill Lab worker ───────────────


def _wide(w) -> None:
    """The worker role of an installation from before it was narrowed."""
    from app.skill_lab import infra

    name = w.roles[SKILL_LAB_REPO]
    w.iam.policies[name] = {infra.POLICY_NAME: infra.worker_policy(ctx(), infra.SCOPE_PREFIX)}
    w.iam.tags[name][infra.SCOPE_TAG] = infra.SCOPE_PREFIX


def _reach(w) -> str:
    from app.skill_lab import infra

    (document,) = w.iam.policies[w.roles[SKILL_LAB_REPO]].values()
    return "wide" if infra.reaches_every_job(document) else "narrow"


@pytest.mark.parametrize("order", [
    "narrow move unnarrow", "narrow move narrow-fails", "move narrow back unnarrow",
    "narrow back unnarrow", "move unnarrow narrow back", "narrow move back narrow unnarrow"])
def test_the_two_scripts_in_any_order_leave_a_worker_that_starts(runtimes, monkeypatch, order):
    """The image is where its role pulls from, and how far the worker reaches is what the
    other script said last."""
    from app.skill_lab import worker_scope

    w, target, quiet = runtimes, RUNTIMES[SKILL_LAB_REPO][2], (lambda m: None)
    _wide(w)
    reach, home = "wide", SHARED
    for step in order.split():
        if step == "narrow":
            worker_scope.apply(ctx(), quiet)
            reach = "narrow"
        elif step == "narrow-fails":
            with monkeypatch.context() as m:
                def flaky(*_a):
                    raise worker_scope.ScopeError("flaky")

                m.setattr(worker_scope, "_check", flaky)
                with pytest.raises(worker_scope.ScopeError):
                    worker_scope.apply(ctx(), quiet)
            reach = "wide"  # as it was found; it says so
        elif step == "unnarrow":
            worker_scope.restore(ctx(), quiet)
            reach = "wide"
        elif step == "move":
            repos.move_platform(ctx(), SKILL_LAB_REPO, quiet)
            home = target
        else:
            repos.restore(ctx(), quiet)
            home = SHARED
        pulled, _, running = platform(w, SKILL_LAB_REPO)
        assert (pulled, running, _reach(w)) == ([home], home, reach), step


@pytest.mark.parametrize("state", ["narrowed", "unchecked", "stale-tag", "open"])
def test_moving_the_worker_never_changes_how_far_it_reaches(runtimes, state):
    """In no state: also not while a check of the other script was interrupted, which the
    bootstrap would answer with the wide policy."""
    from app.skill_lab import infra, worker_scope

    w, name = runtimes, runtimes.roles[SKILL_LAB_REPO]
    if state in ("stale-tag", "open"):
        _wide(w)
    w.iam.tags[name][infra.SCOPE_TAG] = (
        infra.SCOPE_SESSION if state in ("narrowed", "stale-tag") else infra.SCOPE_PREFIX)

    def found():
        return worker_scope.state(ctx(), infra.role_document(ctx()))

    assert found() == state
    _, rest, _ = platform(w, SKILL_LAB_REPO)
    repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert (platform(w, SKILL_LAB_REPO)[1], found()) == (rest, state)
    repos.restore(ctx(), lambda m: None)
    assert (platform(w, SKILL_LAB_REPO)[1], found()) == (rest, state)
    assert w.worker["versions"]["3"]["platformVersion"] == "V2"


def test_no_project_can_have_the_name_of_a_platform_repository():
    """`platform` is one segment more than a project's repository has."""
    ws = SimpleNamespace(resources={})
    for name in project_storage.PLATFORM_REPOS.values():
        assert name.count("/") == 1
        assert project_storage.project_repo_name(ws, "platform") != f"{SHARED}/{name}"


def test_the_rows_name_the_repository_of_each_project(repositories):
    repos.enable(ctx(), print)
    db = SessionLocal()
    try:
        with project_context(None):
            for project in (MINE, OTHER):
                row = db.get(ProjectResource, (project, DEFAULT_WORKSPACE_ID, KIND_ECR_REPO))
                assert (row.resource_id, row.status) == (f"{SHARED}/{project}", "ready")
            assert db.query(Agent).count() == 0
    finally:
        db.close()

