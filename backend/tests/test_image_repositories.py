"""One image repository per project (`services/image_repositories.py`): every step through the
real routes, deploy jobs and role policies, on the stand-ins of `image_world.py`."""

import json
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.deployer import container as container_method
from app.models.ledger import Agent, Job
from app.models.project_isolation import KIND_ECR_REPO, ProjectResource
from app.services import (
    agent_iam,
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

from .conftest import set_default_resources
from .image_world import REGISTRY, SHARED, ImageWorld, byoc, tag_of, uri
from .skill_world import BUCKET, MINE, OTHER, add_project, agent_row, unique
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
    return agent_iam.role_name_for(unique(name), agent_id)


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


def test_without_the_switch_nothing_is_different(repositories):
    w = repositories
    agent_id, image = build(w, "mine")
    assert image.startswith(f"{REGISTRY}/{SHARED}@") and w.ecr.created == []
    assert w.pull_statement(role("mine", agent_id)) == [SHARED]
    assert project_storage.platform_repos(ctx(), SKILL_LAB_REPO) == [SHARED]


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
    # a workspace role from before may create the repository but not push to it
    w.ecr.deny.add("InitiateLayerUpload")
    code, text = show(capsys, "--apply")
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
    assert show(capsys, "--restore")[0] == 0
    # what runs keeps running, and what an older version builds can be pulled
    assert w.pull_statement(role("mine", mine)) == [OWN, SHARED]
    assert deployed(w, redeploy(w, mine, container("mine"))).startswith(f"{REGISTRY}/{SHARED}@")
    assert {OWN} <= set(w.ecr.tags)  # nothing was deleted
    show(capsys, "--apply")
    assert deployed(w, redeploy(w, mine, container("mine"))).startswith(f"{REGISTRY}/{OWN}@")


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


@pytest.fixture
def runtimes(repositories, monkeypatch):
    """Both runtimes installed by the real code, on their stand-in roles and runtimes."""
    from app.coding import infra as coding
    from app.services import workspace_iam
    from app.services.agentcore import runtime as rt
    from app.skill_lab import infra as skill_lab

    w = repositories
    w.log = []  # (runtime name, image repository, the repositories its role reads then)
    roles: dict[str, list[str]] = {}

    def ensure_role(_iam, *, role_name, inline_policies, **_):
        (document,) = inline_policies.values()
        (pull,) = [s for s in document["Statement"] if s["Sid"] == "EcrPull"]
        roles[role_name] = [arn.partition(":repository/")[2] for arn in repos._resources(pull)]
        return f"arn:aws:iam::1:role/{role_name}"

    def runtime(name):
        def ensure(_ws, *, image_uri, role_arn, **_):
            w.log.append((name, image_uri.partition("/")[2].partition("@")[0],
                          roles[role_arn.rpartition("/")[2]]))
            return {"runtime_id": name, "runtime_arn": f"arn:{name}"}
        return ensure

    monkeypatch.setattr(workspace_iam, "ensure_role", ensure_role)
    monkeypatch.setattr(skill_lab, "role_scope", lambda ws: skill_lab.SCOPE_SESSION)
    monkeypatch.setattr(skill_lab, "ensure_worker_runtime", runtime("skill_lab_worker"))
    monkeypatch.setattr(coding, "ensure_runtime", runtime("coding_runtime"))
    monkeypatch.setattr(rt, "wait_runtime_ready", lambda *a, **k: {})
    for key in RUNTIMES:
        repos._reconcile(ctx(), key, lambda m: None)
    w.roles = roles
    w.log.clear()
    return w


@pytest.mark.parametrize("key", list(RUNTIMES))
def test_a_platform_runtime_moves_and_its_role_follows_after_the_new_version_serves(
    runtimes, capsys, key,
):
    w, (option, name, target) = runtimes, RUNTIMES[key]
    digest = ctx().resources[repos._IMAGE_KEYS[key][1]]
    code, text = show(capsys, "--platform", option)
    assert f"{target.removeprefix(SHARED + '/')}: done" in text and code == 1  # agents are left
    # the update runs with both; only then the shared repository goes
    assert w.log == [(name, target, [target, SHARED]), (name, target, [target])]
    assert (target, digest) in w.ecr.images and w.ecr.tags[target]["launchpad:project"] == \
        "platform"
    assert ctx().resources[repos._IMAGE_KEYS[key][1]] == digest  # copied, not built again
    assert repos.moved(ctx(), key)
    # the next bootstrap leaves it there, and the other runtime is where it was
    w.log.clear()
    repos._reconcile(ctx(), key, lambda m: None)
    assert w.log == [(name, target, [target])]
    (other,) = set(RUNTIMES) - {key}
    assert project_storage.platform_repos(ctx(), other) == [SHARED]
    # and back
    w.log.clear()
    repos.restore(ctx(), lambda m: None)
    assert w.log == [(name, SHARED, [SHARED, target]), (name, SHARED, [SHARED])]


def test_an_interrupted_move_goes_on_and_never_leaves_a_role_without_its_image(
    runtimes, monkeypatch,
):
    w, (_, name, target) = runtimes, RUNTIMES[SKILL_LAB_REPO]
    from app.skill_lab import infra as skill_lab

    ensure = skill_lab.ensure_worker_runtime

    def stop(*_a, **_k):
        raise TimeoutError("not READY")

    monkeypatch.setattr(skill_lab, "ensure_worker_runtime", stop)
    with pytest.raises(TimeoutError):
        repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert not repos.moved(ctx(), SKILL_LAB_REPO)
    (role_name,) = [r for r in w.roles if "skill-lab" in r]
    assert w.roles[role_name] == [target, SHARED]
    monkeypatch.setattr(skill_lab, "ensure_worker_runtime", ensure)
    repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert repos.moved(ctx(), SKILL_LAB_REPO) and w.log[-1] == (name, target, [target])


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
    assert runtimes.log == [] and not ctx().resources.get(key)


def test_a_runtime_that_is_behind_is_brought_up_to_date_first(runtimes):
    from app.services.workspace import merge_workspace_resources

    merge_workspace_resources(ctx(), {"skill_lab_worker_image_tag": "skill-lab-worker-old"})
    with pytest.raises(repos.RepositoryError, match="run the bootstrap"):
        repos.move_platform(ctx(), SKILL_LAB_REPO, lambda m: None)
    assert runtimes.log == []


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

