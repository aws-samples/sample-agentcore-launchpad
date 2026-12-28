"""Which skill files an agent may name, package and read.

Every case goes through the real route and, where one is started, the real deploy job;
S3, IAM and the Registry are the stand-ins of `skill_world.py`."""

import io
import zipfile
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal, engine
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.deployer import container as container_method
from app.deployer import pipeline
from app.deployer import zip_runtime as zip_method
from app.models.assistant import AssistantConversation
from app.models.ledger import Agent, Job, SpecSnapshot
from app.models.platform_settings import PlatformSetting
from app.models.resource_mapping import ResourceMapping
from app.models.skill_path import SkillPath
from app.schemas.agent import AgentSpec
from app.services import agent_iam, aws_clients, skill_paths
from app.services.workspace import context_for_workspace

from .conftest import set_default_resources
from .skill_world import (
    BUCKET,
    MINE,
    OTHER,
    World,
    add_project,
    agent_row,
    seed_agent,
    set_agent,
    spec,
    unique,
)

METHODS = ["zip_runtime", "container", "harness"]


@pytest.fixture
def world(client, monkeypatch, tmp_path):
    w = World()
    set_default_resources({
        "execution_role_arn": "arn:aws:iam::111122223333:role/launchpad-test-execution",
        "artifacts_bucket": BUCKET, "registry_id": "reg-1",
        "agent_files_bucket": "launchpad-agent-files-111122223333-us-west-2",
    })
    add_project()

    class Session:
        def client(self, service, **_):
            return w.client(service)

    monkeypatch.setattr(aws_clients, "get_session", lambda *a, **k: Session())
    aws_clients.reset_cache()
    # what is built is the package directory itself, without resolving requirements
    monkeypatch.setattr(zip_method, "build_agent_zip", _build)
    monkeypatch.setattr(pipeline, "start_deploy_async", lambda job_id: None)
    from app.routers import agents as agents_router

    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    # the job ends once the role is written: nothing past it reads a skill
    stop = _raise(RuntimeError("stop: the role is written"))
    for method in METHODS:
        monkeypatch.setitem(pipeline.get_method(method), "deploy", stop)
    monkeypatch.setattr(container_method, "build_and_push_image", _image(w))
    from app.services import cost_tags

    monkeypatch.setattr(cost_tags, "tag_quietly", lambda *a, **k: None)
    w.client_ = client
    _build.world = w
    return w


def _raise(exc):
    def fn(ctx, agent):
        raise exc
    return fn


def _image(w):
    def build(ctx, agent, archive, **_):
        with open(archive, "rb") as fh:
            w.zips.append(fh.read())
        ctx.scratch.update(image_digest="sha256:0", image_uri="x")
        return "tag", 0.1
    return build


def _build(spec_, code, build_dir, *, log=None, on_pkg_ready=None, **_):
    import shutil

    shutil.rmtree(build_dir, ignore_errors=True)
    pkg = build_dir / "pkg"
    pkg.mkdir(parents=True)
    on_pkg_ready(pkg)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        for path in sorted(pkg.rglob("*")):
            if path.is_file():
                zf.write(path, path.relative_to(pkg))
        zf.writestr("main.py", "")
    _build.world.zips.append(out.getvalue())
    target = build_dir / "deployment_package.zip"
    target.write_bytes(out.getvalue())
    return target, None


def create(w, name, skills, *, project=MINE, method="zip_runtime"):
    return w.client_.post("/api/agents", json=spec(name, skills, method),
                          headers={"X-Project": project})


def redeploy(w, agent_id, body, *, project=MINE):
    return w.client_.post(f"/api/agents/{agent_id}/redeploy", json=body,
                          headers={"X-Project": project})


def run(w, response) -> Job:
    assert response.status_code == 202, response.text
    pipeline.execute_deploy_job(response.json()["job_id"])
    job = _job(response.json()["job_id"])
    assert "stop: the role is written" in (job.error or ""), job.error
    return job


def _job(job_id) -> Job:
    db = SessionLocal()
    try:
        with project_context(None):
            job = db.get(Job, job_id)
            db.expunge(job)
            return job
    finally:
        db.close()


def upload(w, name, *, project=MINE) -> str:
    """A Skill uploaded in the create page: the path the console sends back."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("SKILL.md", f"---\nname: {name}\ndescription: d\n---\nbody")
    staged = w.client_.post("/api/registry/skills/inspect", headers={"X-Project": project},
                            files={"file": ("s.zip", buf.getvalue(), "application/zip")})
    assert staged.status_code == 200, staged.text
    done = w.client_.post("/api/agent-skills/import", headers={"X-Project": project}, json={
        "staging_id": staged.json()["staging_id"], "selections": [{"index": 0}]})
    assert done.status_code == 200 and done.json()["skills"][0]["ok"], done.text
    return done.json()["skills"][0]["path"]


# ── what is not a Skill of this platform ─────────────────────────────────────

NOT_A_SKILL = {
    "every upload": f"s3://{BUCKET}/agent-skills",
    "every upload, with a slash": f"s3://{BUCKET}/agent-skills/",
    "one upload's parent": f"s3://{BUCKET}/agent-skills/ab12cd34/",
    "every registered skill": f"s3://{BUCKET}/skills/",
    "source packages": f"s3://{BUCKET}/builds",
    "one agent's source package": f"s3://{BUCKET}/builds/their-agent/",
    "one agent's package": f"s3://{BUCKET}/agents/their-agent/",
    "a project's files": f"s3://{BUCKET}/projects/alpha/",
    "knowledge base files": f"s3://{BUCKET}/kb/KB123/",
    "job files": f"s3://{BUCKET}/skill-lab",
    "one job's files": f"s3://{BUCKET}/skill-lab/exec-jobs/",
    "the bucket": f"s3://{BUCKET}/",
    "the bucket, no slash": f"s3://{BUCKET}",
    "star": f"s3://{BUCKET}/*",
    "star in a name": f"s3://{BUCKET}/skills/web*/",
    "star for an upload": f"s3://{BUCKET}/agent-skills/*/notes/",
    "question mark": f"s3://{BUCKET}/skills/note?/",
    "policy variable": f"s3://{BUCKET}/skills/${{aws:userid}}/",
    "escaped star": f"s3://{BUCKET}/skills/${{*}}/",
    "dot dot": f"s3://{BUCKET}/skills/../builds/",
    "dot dot at the end": f"s3://{BUCKET}/skills/..",
    "double slash": f"s3://{BUCKET}//skills/notes/",
    "below a skill": f"s3://{BUCKET}/skills/notes/deeper/",
    "encoded slash": f"s3://{BUCKET}/skills/a%2f..%2fb/",
    "another bucket": "s3://someone-elses/skills/notes/",
    "bucket prefix": f"s3://{BUCKET}-copy/skills/notes/",
    "line break": f"s3://{BUCKET}/skills/notes/\n",
    "upper-case scheme": f"S3://{BUCKET}/skills/notes/",
    "a file path with a wildcard": "/mnt/skills/*",
    "a file path going up": "/mnt/../etc",
    "an ARN": f"arn:aws:s3:::{BUCKET}/skills/notes/",
    "one slash": f"s3:/{BUCKET}/skills/notes/",
    "encoded space": "%20skills/notes/",
    **{f"{name} {where}": path for name, char in {
        "space": " ", "tab": "\t", "no-break space": "\u00a0", "wide space": "\u3000",
        "next line": "\u0085", "line separator": "\u2028", "zero-width space": "\u200b",
        "byte order mark": "\ufeff", "null": "\x00"}.items() for where, path in {
        "before": f"{char}skills/notes/", "after": f"skills/notes/{char}",
        "before a bucket": f"{char}s3://{BUCKET}/skills/notes/",
        "after a bucket": f"s3://{BUCKET}/skills/notes/{char}",
        "inside": f"skills/no{char}tes/"}.items()},
    "only a space": " ",
    "look-alike letter": "skills/n\u043etes/",
    "look-alike slash": "skills\u2215notes/",
}


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("path", NOT_A_SKILL.values(), ids=NOT_A_SKILL)
def test_a_path_that_names_no_skill_is_refused_before_any_row(world, path, method):
    world.registry.add("rec-1", "notes", f"s3://{BUCKET}/skills/notes/")
    world.s3.skill("skills/notes/")
    res = create(world, "asks", [path], method=method)
    assert (res.status_code, res.json()["code"]) == (422, "agent.skill_path_invalid"), res.text
    assert world.client_.get("/api/agents", headers={"X-Project": MINE}).json()["agents"] == []
    assert world.s3.downloaded == [] and world.iam.policies == {}


# ── whose Skill it is ────────────────────────────────────────────────────────


@pytest.mark.parametrize("method", METHODS)
def test_another_projects_registered_skill_reads_as_missing(world, method):
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    missing = f"s3://{BUCKET}/skills/no-such-skill/"
    refused = create(world, "asks", [theirs], method=method)
    unknown = create(world, "asks", [missing], method=method)
    assert (refused.status_code, refused.json()["code"]) == (404, "agent.skill_not_found")
    # the same answer: a refusal does not say that the other project's Skill exists
    assert refused.json()["message"].replace("their-skill", "no-such-skill") == \
        unknown.json()["message"]
    assert create(world, "owner", [theirs], project=OTHER, method=method).status_code == 202


@pytest.mark.parametrize("method", METHODS)
def test_another_projects_upload_reads_as_missing(world, method):
    theirs = upload(world, "their-notes", project=OTHER)
    refused = create(world, "asks", [theirs], method=method)
    assert (refused.status_code, refused.json()["code"]) == (404, "agent.skill_not_found")
    assert create(world, "owner", [theirs], project=OTHER, method=method).status_code == 202


@pytest.mark.parametrize("method", ["zip_runtime", "container"])
def test_a_package_holds_exactly_the_skills_the_project_may_use(world, method):
    mine = world.skill_record("rec-mine", "my-skill", MINE)
    workspace = world.skill_record("rec-ws", "team-skill", None)  # no owner: everyone's
    preset = world.skill_record("rec-sys", "preset-skill", None,
                                path="system-skills/preset-skill/1.0.0-0123456789ab/")
    uploaded = upload(world, "my-notes")
    world.s3.skill("skills/my-skill-two/")  # begins with the name of one that is used
    world.s3.skill("skills/their-skill/")
    run(world, create(world, "builds", [mine, workspace, preset, uploaded], method=method))
    root = "skills" if method == "zip_runtime" else ".claude/skills"
    assert [n for n in world.packaged() if n.startswith(root) and not n.endswith("/")] == [
        f"{root}/{n}/SKILL.md" for n in ("my-notes", "my-skill", "preset-skill", "team-skill")]
    assert len(world.s3.downloaded) == 4


@pytest.mark.parametrize("method", METHODS)
def test_the_role_reads_exactly_the_skills_the_agent_names(world, method):
    mine = world.skill_record("rec-mine", "my-skill", MINE)
    uploaded = upload(world, "my-notes")
    run(world, create(world, "reads", [mine, uploaded.rstrip("/"), "/mnt/skills"]
                      if method == "harness" else [mine, uploaded.rstrip("/")], method=method))
    prefix = uploaded.removeprefix(f"s3://{BUCKET}/")
    assert world.iam.s3_resources() == sorted([
        f"arn:aws:s3:::{BUCKET}",
        f"arn:aws:s3:::{BUCKET}/skills/my-skill/*",
        f"arn:aws:s3:::{BUCKET}/{prefix}*",
    ])
    (policies,) = world.iam.policies.values()
    (listing,) = [s for d in policies.values() for s in d["Statement"]
                  if s.get("Sid") == "SkillBundleList"]
    assert listing["Condition"] == {"StringLike": {"s3:prefix": sorted([
        f"{prefix}*", "skills/my-skill/*"])}}


# ── the other ways into a deploy ─────────────────────────────────────────────


def _deployed(w, name="mine", skills=None, **kw) -> str:
    """An agent that went live through the routes."""
    res = create(w, name, skills or [], **kw)
    assert res.status_code == 202, res.text
    agent_id = res.json()["agent"]["id"]
    set_agent(agent_id, status="active", version="1", resource_id=f"{name}-1",
              arn=f"arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/{name}-1")
    return agent_id


@pytest.mark.parametrize("bad", ["another project's", "every upload", "wildcard"])
def test_a_redeploy_checks_what_it_is_given(world, bad):
    mine = world.skill_record("rec-mine", "my-skill", MINE)
    path = {"another project's": world.skill_record("rec-theirs", "their-skill", OTHER),
            "every upload": f"s3://{BUCKET}/agent-skills/",
            "wildcard": f"s3://{BUCKET}/*"}[bad]
    agent_id = _deployed(world, skills=[mine])
    res = redeploy(world, agent_id, spec("mine", [mine, path]))
    assert res.json()["code"] in ("agent.skill_not_found", "agent.skill_path_invalid"), res.text
    assert agent_row(agent_id).spec["skills"] == [mine]
    assert redeploy(world, agent_id, spec("mine", [mine])).status_code == 202


def test_a_rollback_checks_the_older_settings(world):
    mine = world.skill_record("rec-mine", "my-skill", MINE)
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    agent_id = _deployed(world, skills=[mine])
    db = SessionLocal()
    try:
        with project_context(MINE):
            for seq, skills in ((8, [mine]), (9, [theirs])):
                db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id,
                                    seq=seq, spec=spec("mine", skills)))
            db.commit()
    finally:
        db.close()

    def rollback(seq):
        return world.client_.post(f"/api/agents/{agent_id}/snapshots/{seq}/rollback",
                                  headers={"X-Project": MINE})

    assert rollback(9).json()["code"] == "agent.skill_not_found"
    assert rollback(8).status_code == 202


@pytest.mark.parametrize("method", ["zip_runtime", "container"])
def test_only_a_harness_is_created_with_a_directory_of_its_own_file_system(world, method):
    """Nothing would come of it for another method: a mistake, said at once."""
    res = create(world, "asks", ["/mnt/skills"], method=method)
    assert res.json()["code"] == "agent.skill_path_invalid"
    assert create(world, "ok", ["/mnt/skills"], method="harness").status_code == 202
    # an agent that has one already is not held up by it
    agent_id = seed_agent("old", MINE, ["/mnt/skills"], method=method, **LIVE)
    assert redeploy(world, agent_id, spec("old", ["/mnt/skills"], method)).status_code == 202


def _start_job(agent_id) -> Job:
    db = SessionLocal()
    try:
        with project_context(MINE):
            _, job = pipeline.create_deployment(db, db.get(Agent, agent_id), mode="update")
            job_id = job.id
    finally:
        db.close()
    pipeline.execute_deploy_job(job_id)
    return _job(job_id)


def test_a_job_goes_on_with_the_entries_as_they_were_parsed(world):
    """Also one that no route prepared: a Harness is told the address, not the old text."""
    uploaded = upload(world, "my-notes")
    agent_id = seed_agent("old", MINE, [f"{uploaded}SKILL.md", "", "/mnt/skills"],
                          method="harness", **LIVE)
    assert "stop: the role is written" in _start_job(agent_id).error
    assert agent_row(agent_id).spec["skills"] == [uploaded, "/mnt/skills"]


@pytest.mark.parametrize("entry", ["\u00a0skills/their-skill/", " s3://x/skills/their-skill/"])
def test_a_job_does_not_start_with_an_entry_that_is_no_path(world, entry):
    world.skill_record("rec-theirs", "their-skill", OTHER)
    assert "is not a Skill" in _start_job(seed_agent("old", MINE, [entry], **LIVE)).error
    assert world.s3.downloaded == []


def test_a_job_that_no_route_checked_does_not_start(world):
    """A promotion, a migration or a resumed job reaches the deploy job without a route."""
    theirs = upload(world, "their-notes", project=OTHER)
    agent_id = seed_agent("mine", MINE, [theirs])
    job = _start_job(agent_id)
    assert job.status == "failed" and "Skill" in job.error, job.error
    assert world.s3.downloaded == [] and world.iam.policies == {}


# ── knowledge bases ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("bucket,prefix", [
    (BUCKET, "kb/"), (BUCKET, "kb/KBTHEIRS/"), (BUCKET, ""), (BUCKET, "skill-lab/"),
    ("launchpad-agent-files-111122223333-us-west-2", ""),
    ("launchpad-agent-files-111122223333-us-west-2", "projects/alpha/"),
    ("customer-docs", "a/*"), ("customer-docs", "a/?/"), ("customer-docs", "${aws:userid}/"),
])
def test_a_knowledge_base_cannot_index_the_platforms_own_files(world, bucket, prefix):
    from app.services import knowledge

    with project_context(MINE), pytest.raises(AppError) as err:
        knowledge._resolve_source(context_for_workspace(DEFAULT_WORKSPACE_ID), "KBMINE",
                                  {"mode": "existing", "bucket": bucket, "prefix": prefix})
    assert err.value.code == (
        "kb.invalid_prefix" if bucket == "customer-docs" else "kb.platform_bucket")


@pytest.mark.parametrize("source,code", [
    ({"mode": "existing", "bucket": BUCKET, "prefix": "kb/"}, "kb.platform_bucket"),
    ({"mode": "existing", "bucket": "customer-docs", "prefix": "a*"}, "kb.invalid_prefix"),
    ({"mode": "existing", "bucket": "No"}, "kb.invalid_bucket"),
    ({"mode": "existing"}, "kb.bucket_required"),
])
def test_a_knowledge_base_is_not_created_for_a_source_it_cannot_have(world, source, code):
    res = world.client_.post("/api/knowledge-bases", headers={"X-Project": MINE},
                             json={"name": "docs", "source": source})
    assert (res.status_code, res.json()["code"]) == (400, code), res.text
    assert world.unexpected == []  # no Bedrock client was even asked for


def test_a_knowledge_base_may_index_a_bucket_of_ones_own_and_the_projects_own_output(world):
    from app.services import knowledge

    def resolve(bucket, prefix):
        return knowledge._resolve_source(
            context_for_workspace(DEFAULT_WORKSPACE_ID), "KBMINE",
            {"mode": "existing", "bucket": bucket, "prefix": prefix})

    output = "launchpad-agent-files-111122223333-us-west-2"
    with project_context(MINE):
        assert resolve("customer-docs", "Annual reports/") == ("customer-docs", "Annual reports/")
        assert resolve("customer-docs", "") == ("customer-docs", "")
        assert resolve(output, f"projects/{MINE}/agents/") == (
            output, f"projects/{MINE}/agents/")


# ── agents from before the check ─────────────────────────────────────────────


def backfill() -> int:
    """The first start of this version on a ledger written by the one before it."""
    with engine.begin() as conn:
        conn.execute(delete(PlatformSetting).where(
            PlatformSetting.key.startswith(skill_paths.BACKFILL_MARKER)))
        conn.execute(delete(SkillPath))
    return skill_paths.backfill(engine)


def rows() -> set[tuple[str, str]]:
    db = SessionLocal()
    try:
        with project_context(None):
            return {(r.project_id, r.prefix) for r in db.scalars(select(SkillPath))}
    finally:
        db.close()


LIVE = {"version": "1", "resource_id": "mine-1",
        "arn": "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/mine-1"}


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("path", [
    f"s3://{BUCKET}/agent-skills/ab12cd34/notes/",
    f"s3://{BUCKET}/agent-skills/ab12cd34/notes",
    f"s3://{BUCKET}/agent-skills/ab12cd34/notes/SKILL.md",
    f"s3://{BUCKET}/assistant-skills/0123456789abcdef/",
    f"s3://{BUCKET}/skills/gone/",  # its record was deleted; the files stay while it is used
    f"s3://{BUCKET}/system-skills/preset/1.0.0/",  # a release the Registry no longer names
    f"s3://{BUCKET}/skills/Old_Name.v2/",
])
def test_an_agent_from_before_deploys_and_rolls_back_as_it_is(world, method, path):
    prefix = path.removeprefix(f"s3://{BUCKET}/").removesuffix("SKILL.md").rstrip("/") + "/"
    world.s3.skill(prefix)
    agent_id = seed_agent("mine", MINE, [path], method=method, **LIVE)
    db = SessionLocal()
    try:
        with project_context(MINE):
            db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, seq=1,
                                spec=spec("mine", [path], method)))
            db.commit()
    finally:
        db.close()
    assert backfill() == 1 and rows() == {(MINE, prefix)}
    run(world, redeploy(world, agent_id, {**spec("mine", [path], method), "system_prompt": "b"}))
    assert f"arn:aws:s3:::{BUCKET}/{prefix}*" in world.iam.s3_resources()
    set_agent(agent_id, status="active")
    run(world, world.client_.post(f"/api/agents/{agent_id}/snapshots/1/rollback",
                                  headers={"X-Project": MINE}))
    assert agent_row(agent_id).spec["skills"] == [f"s3://{BUCKET}/{prefix}"]  # as it was read
    # the other project did not get it
    assert create(world, "asks", [path], project=OTHER, method=method).status_code == 404


def test_the_backfill_leaves_out_what_is_no_skill_and_runs_once(world):
    good, bad = f"s3://{BUCKET}/agent-skills/aa11/notes/", f"s3://{BUCKET}/agent-skills/*/"
    seed_agent("one", MINE, [good, bad, f"s3://{BUCKET}/builds/x/", "s3://elsewhere/skills/abc/",
                             "/mnt/skills"], method="harness")
    seed_agent("two", OTHER, [f"s3://{BUCKET}/skills/abc/"])
    db = SessionLocal()
    try:
        with project_context(OTHER):
            db.add(AssistantConversation(
                workspace_id=DEFAULT_WORKSPACE_ID, owner="p", owner_principal="p", title="t",
                catalog={},
                preparation_sources=[{"path": f"s3://{BUCKET}/agent-skills/bb22/draft/"}]))
            db.add(ResourceMapping(workspace_id=DEFAULT_WORKSPACE_ID, kind="skill", name="m",
                                   resource_id=f"s3://{BUCKET}/agent-skills/cc33/mapped/"))
            db.commit()
    finally:
        db.close()
    assert backfill() == 4
    want = {(MINE, "agent-skills/aa11/notes/"), (OTHER, "skills/abc/"),
            (OTHER, "agent-skills/bb22/draft/"), (OTHER, "agent-skills/cc33/mapped/")}
    assert rows() == want
    seed_agent("three", MINE, [f"s3://{BUCKET}/skills/later/"])
    assert skill_paths.backfill(engine) == 0 and rows() == want


def test_the_backfill_waits_for_a_workspace_whose_bucket_is_not_known(world):
    agent_id = seed_agent("mine", MINE, [f"s3://{BUCKET}/agent-skills/aa11/notes/"], **LIVE)
    set_default_resources({"registry_id": "reg-1"})
    assert backfill() == 0 and rows() == set()
    set_default_resources({"registry_id": "reg-1", "artifacts_bucket": BUCKET})
    assert skill_paths.backfill(engine) == 1
    assert redeploy(world, agent_id, agent_row(agent_id).spec).status_code == 202


@pytest.mark.parametrize("path", ["agent-skills", "*", "builds/their-agent/"])
def test_an_agent_that_names_no_skill_is_refused_until_the_entry_is_removed(world, path):
    agent_id = seed_agent("mine", MINE, [f"s3://{BUCKET}/{path}"], **LIVE)
    assert backfill() == 0
    refused = redeploy(world, agent_id, spec("mine", [f"s3://{BUCKET}/{path}"]))
    assert refused.json()["code"] == "agent.skill_path_invalid"
    assert agent_row(agent_id).status == "active"  # still running as it was
    run(world, redeploy(world, agent_id, spec("mine", [])))


def test_an_agent_that_used_another_projects_registered_skill_is_refused(world):
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    agent_id = seed_agent("mine", MINE, [theirs], **LIVE)
    backfill()
    res = redeploy(world, agent_id, spec("mine", [theirs]))
    assert (res.status_code, res.json()["code"]) == (409, "agent.skill_other_project")
    for part in ("'their-skill'", "another project", "Remove it", "upload your own copy"):
        assert part in res.json()["message"]
    assert res.json()["detail"] == {"skill": "their-skill"}
    # what runs is left alone, and the way out works
    row = agent_row(agent_id)
    assert (row.status, row.version, row.spec["skills"]) == ("active", "1", [theirs])
    assert world.iam.policies == {} and world.s3.downloaded == []
    run(world, redeploy(world, agent_id, spec("mine", [upload(world, "their-skill")])))


def test_a_skill_stays_usable_after_its_record_is_deleted(world):
    mine = world.skill_record("rec-mine", "my-skill", MINE)
    agent_id = _deployed(world, skills=[mine])
    del world.registry.records["rec-mine"]
    run(world, redeploy(world, agent_id, spec("mine", [mine])))
    # a project that never had it does not get it from a deleted record
    assert create(world, "asks", [mine], project=OTHER).status_code == 404
    # nor from another project's new record of the same name
    set_agent(agent_id, status="active")
    world.skill_record("rec-new", "my-skill", OTHER)
    assert redeploy(world, agent_id, spec("mine", [mine])).status_code == 409


@pytest.mark.parametrize("moved", ["now", "before the upgrade"])
def test_an_agent_that_was_moved_keeps_its_skills(world, monkeypatch, moved):
    from app.services import cost_tags

    monkeypatch.setattr(cost_tags, "schedule_retag", lambda *a, **k: [])
    private = world.skill_record("rec-mine", "my-skill", MINE)
    uploaded = upload(world, "my-notes")
    agent_id = _deployed(world, skills=[private, uploaded])
    db = SessionLocal()
    try:
        with project_context(None):
            db.query(Job).delete()
            db.commit()
    finally:
        db.close()
    res = world.client_.post(f"/api/projects/{MINE}/transfer", json={
        "kind": "agent", "resource_id": agent_id, "to_project_id": OTHER})
    assert res.status_code == 200, res.text
    if moved == "before the upgrade":
        backfill()
    run(world, redeploy(world, agent_id, spec("mine", [private, uploaded]), project=OTHER))
    if moved == "before the upgrade":  # what it was given after the move did not come along
        later = world.skill_record("rec-later", "later", MINE)
        db = SessionLocal()
        try:
            with project_context(OTHER):
                db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent_id, seq=99,
                                    spec=spec("mine", [later])))
                db.commit()
        finally:
            db.close()
        backfill()
        assert create(world, "asks", [later], project=OTHER).status_code == 409
    # moving the agent did not share the Registry's record
    other = world.skill_record("rec-2", "second", MINE)
    assert create(world, "asks", [other], project=OTHER).status_code == 404


def test_a_shared_skill_is_usable_and_the_registry_must_answer(world, monkeypatch):
    from app.services import resource_shares

    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    monkeypatch.setattr(resource_shares, "received_ids", lambda db, kind, project_id=None, **k:
                        frozenset({"rec-theirs"} if project_id == MINE else ()))
    assert create(world, "borrows", [theirs]).status_code == 202
    monkeypatch.setattr(world.registry, "list_registry_records", _down)
    before = agent_count()
    assert create(world, "asks", [theirs]).status_code in (429, 503)
    assert agent_count() == before


def _down(**_):
    from .conftest import client_error

    raise client_error("ThrottlingException", operation="ListRegistryRecords")


def agent_count() -> int:
    db = SessionLocal()
    try:
        with project_context(None):
            return db.query(Agent).count()
    finally:
        db.close()


# ── a name that is registered again ──────────────────────────────────────────


def register(w, name, *, project):
    return w.client_.post("/api/registry/records", headers={"X-Project": project}, json={
        "type": "AGENT_SKILLS", "name": name, "skill_md": f"---\nname: {name}\n---\nnew"})


def test_a_new_skill_never_takes_over_files_of_another_project(world):
    """The folder is named after the Skill, and files stay in it while an agent uses them."""
    mine = world.skill_record("rec-1", "my-skill", MINE)
    world.s3.put("skills/my-skill/private.py", b"mine")
    agent_id = _deployed(world, skills=[mine])
    del world.registry.records["rec-1"]
    before = dict(world.s3.objects)
    res = register(world, "my-skill", project=OTHER)
    assert (res.status_code, res.json()["code"]) == (409, "registry.skill_files_exist"), res.text
    assert world.s3.objects == before and world.registry.records == {}
    # the project itself may register it again, and its agent goes on
    assert register(world, "my-skill", project=MINE).status_code == 201
    assert redeploy(world, agent_id, spec("mine", [mine])).status_code == 202


def test_files_nobody_is_known_to_own_are_not_taken_over_either(world):
    world.s3.skill("skills/left-over/")
    assert register(world, "left-over", project=OTHER).json()["code"] == \
        "registry.skill_files_exist"


def test_an_empty_folder_starts_a_new_skill_for_everybody(world):
    mine = world.skill_record("rec-1", "my-skill", MINE)
    agent_id = _deployed(world, skills=[mine])
    del world.registry.records["rec-1"]
    world.s3.objects.clear()
    assert register(world, "my-skill", project=OTHER).status_code == 201
    world.registry.records.clear()  # deleted again, its files kept
    assert redeploy(world, agent_id, spec("mine", [mine])).status_code == 404
    assert create(world, "asks", [mine]).status_code == 404


@pytest.mark.parametrize("when", ["now", "before the upgrade"])
def test_a_moved_agent_keeps_the_skill_it_came_with_not_a_later_one(world, monkeypatch, when):
    from datetime import UTC, datetime, timedelta

    from app.models.ledger import Agent as AgentRow
    from app.services import cost_tags

    monkeypatch.setattr(cost_tags, "schedule_retag", lambda *a, **k: [])
    third = "gamma"
    add_project(third)
    skill = world.skill_record("rec-1", "my-skill", MINE)
    agent_id = _deployed(world, skills=[skill])
    db = SessionLocal()
    try:
        with project_context(None):
            db.query(Job).delete()
            db.get(AgentRow, agent_id).status = "active"
            db.commit()
    finally:
        db.close()
    assert world.client_.post(f"/api/projects/{MINE}/transfer", json={
        "kind": "agent", "resource_id": agent_id, "to_project_id": OTHER}).status_code == 200
    assert create(world, "ok", [skill], project=OTHER).status_code == 202
    # the record is deleted and a third project registers the name
    del world.registry.records["rec-1"]
    world.skill_record("rec-2", "my-skill", third)
    world.registry.records["rec-2"]["createdAt"] = datetime.now(UTC) + timedelta(seconds=1)
    if when == "before the upgrade":
        backfill()
    assert redeploy(world, agent_id, spec("mine", [skill]), project=OTHER).json()["code"] == \
        "agent.skill_other_project"
    assert create(world, "asks", [skill], project=OTHER).status_code == 409


def test_a_record_without_an_owner_is_everyones_only_once_it_is_approved(world):
    """While a Skill is being registered its record exists before its owner is written."""
    draft = world.skill_record("rec-1", "half-done", None, status="DRAFT")
    assert create(world, "asks", [draft]).status_code == 404
    world.registry.records["rec-1"]["status"] = "APPROVED"
    assert create(world, "asks", [draft]).status_code == 202
    own = world.skill_record("rec-2", "own-draft", MINE, status="DRAFT")
    assert create(world, "own", [own]).status_code == 202


# ── canary, conversion, release, mapping ─────────────────────────────────────


def test_a_canary_candidate_and_its_way_back(world, monkeypatch):
    from app.optimization import canary_infra, canary_routers, canary_service
    from app.services.agentcore import runtime as rt

    mine = world.skill_record("rec-mine", "my-skill", MINE)
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    monkeypatch.setattr(canary_service, "_agent_meta", lambda agent, control: {"id": agent.id})
    monkeypatch.setattr(canary_service, "control_client", lambda ws: None)
    monkeypatch.setattr(canary_routers, "_validate_evaluators", lambda *a: (None, None))

    def start(agent_id):
        return world.client_.post("/api/runtime-canaries", headers={"X-Project": MINE}, json={
            "agent_id": agent_id, "candidate": {"system_prompt": "edited"}})

    good = _deployed(world, skills=[mine])
    assert start(good).status_code == 201
    bad = seed_agent("planted", MINE, [theirs], **LIVE)
    backfill()
    assert start(bad).json()["code"] == "agent.skill_other_project"

    # going back to what ran before is never held up: a bad entry is left out of the package
    monkeypatch.setattr(rt, "get_runtime", lambda c, rid: {
        "roleArn": "arn:role", "agentRuntimeVersion": "3"})
    monkeypatch.setattr(rt, "update_code_runtime", lambda *a, **k: {"agentRuntimeVersion": "4"})
    monkeypatch.setattr(rt, "wait_runtime_ready", lambda *a, **k: None)
    monkeypatch.setattr(canary_infra, "original_runtime_config", lambda *a: None)
    monkeypatch.setattr(canary_infra, "runtime_config_kwargs", lambda *a, **k: {})
    monkeypatch.setattr(canary_infra, "_candidate_mounts", lambda *a: None)
    monkeypatch.setattr(canary_infra, "build_agent_zip", _build)
    row = agent_row(good)
    restored = canary_infra.mint_candidate_version(
        agent=row, edited_spec=AgentSpec(**spec("mine", [mine, f"s3://{BUCKET}/builds/"])),
        control_client=None, workspace=context_for_workspace(DEFAULT_WORKSPACE_ID),
        canary_id="c1", role="restore", original_version="3")
    assert restored[1] == "4" and world.packaged() == ["skills/my-skill/SKILL.md"]


def test_a_conversion_takes_only_skills_the_project_may_use(world, monkeypatch):
    from app.services import harness_convert as hc

    mine = world.skill_record("rec-mine", "my-skill", MINE)
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    agent_id = _deployed(world, name="source", skills=[mine], method="harness")
    exported: list[str] = []
    monkeypatch.setattr(hc, "export_harness", lambda arn: {})
    monkeypatch.setattr(hc, "build_conversion_spec", lambda source, files, platform, name, ws,
                        harness=None: AgentSpec(**{**spec("x", exported), "name": name}))

    def convert():
        return world.client_.post(f"/api/agents/{agent_id}/convert", headers={"X-Project": MINE})

    exported[:] = [mine, theirs]  # what the exported code reads, not only what the ledger says
    assert convert().json()["code"] == "agent.skill_not_found"
    exported[:] = [f"s3://{BUCKET}/*"]
    assert convert().json()["code"] == "agent.skill_path_invalid"
    exported[:] = [mine]
    run(world, convert())


def test_a_release_maps_only_to_skills_of_its_own_project(world, monkeypatch):
    from app.services import promotion_exec, resource_mapping

    mine = world.skill_record("rec-mine", "my-skill", MINE)
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    put = "/api/resource-mappings/skill/triage"
    for bad in (theirs, f"s3://{BUCKET}/agent-skills/", "s3://elsewhere/skills/abc/"):
        res = world.client_.put(put, headers={"X-Project": MINE}, json={"resource_id": bad})
        assert res.json()["code"] in ("agent.skill_not_found", "agent.skill_path_invalid")
    assert world.client_.put(put, headers={"X-Project": MINE},
                             json={"resource_id": mine}).status_code == 200

    # a mapping written before the check, or by an administrator for every project
    bundle = SimpleNamespace(spec=spec("ship", []), workspace_id=None, agent_name=unique("ship"),
                             method="zip_runtime")
    run_ = SimpleNamespace(promotion_id="p", target_id=DEFAULT_WORKSPACE_ID, project_id=MINE,
                           bundle=lambda db: bundle)
    db = SessionLocal()
    try:
        from app.models.ledger import Workspace

        db.get(Workspace, DEFAULT_WORKSPACE_ID).bootstrap_status = "ready"
        db.commit()
    finally:
        db.close()
    monkeypatch.setattr(promotion_exec, "_patch_execution", lambda *a, **k: None)

    def resolve(path):
        monkeypatch.setattr(resource_mapping, "resolve_spec", lambda *a, **k:
                            resource_mapping.Resolution(spec("ship", [path]), [], []))
        with project_context(MINE):
            promotion_exec._stage_resolve(run_)

    with pytest.raises(promotion_exec.StageFailed, match="not available"):
        resolve(theirs)
    resolve(mine)
    assert (MINE, "skills/my-skill/") in rows()


def test_an_isolation_migration_does_not_package_another_projects_skill(world):
    from app.services import project_migration

    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    agent_id = seed_agent("planted", MINE, [theirs], **LIVE)
    good = seed_agent("good", MINE, [world.skill_record("rec-mine", "my-skill", MINE)], **LIVE)
    backfill()
    db = SessionLocal()
    try:
        with project_context(MINE):
            start = project_migration.PipelineRepublisher().start
            with pytest.raises(AppError) as err:
                start(db, db.get(Agent, agent_id), actor="a", note="n")
            assert err.value.code == "agent.skill_other_project"
            assert start(db, db.get(Agent, good), actor="a", note="n")
    finally:
        db.close()
    assert agent_row(agent_id).status == "active"


# ── the assistant, Studio code, BYOC uploads ─────────────────────────────────


def test_the_assistant_offers_only_skills_of_its_project(world):
    from app.assistant import service
    from app.services.visibility import Viewer

    world.skill_record("rec-mine", "my-skill", MINE)
    world.skill_record("rec-theirs", "their-skill", OTHER)
    world.skill_record("rec-ws", "team-skill", None)
    catalog = {"knowledge_bases": [], "skills": [
        {"key": n, "record_id": r} for n, r in (
            ("my-skill", "rec-mine"), ("their-skill", "rec-theirs"), ("team-skill", "rec-ws"),
            ("imported:1", None))]}
    db = SessionLocal()
    try:
        with project_context(MINE):
            seen = service.restrict_catalog(db, DEFAULT_WORKSPACE_ID, Viewer.ALL, catalog)
        assert [s["key"] for s in seen["skills"]] == ["my-skill", "team-skill", "imported:1"]
        with project_context(None):  # the deploy job compares with everything
            assert service.restrict_catalog(
                db, DEFAULT_WORKSPACE_ID, Viewer.ALL, catalog)["skills"] == catalog["skills"]
    finally:
        db.close()


def test_code_of_a_studio_agent_gets_only_skills_of_its_project(world, monkeypatch, tmp_path):
    from app.services import registry_console

    monkeypatch.setattr(registry_console, "_list_live_mcp_gateways", lambda c: [])
    monkeypatch.setattr(registry_console, "control_client", lambda ws: None)
    world.skill_record("rec-mine", "my-skill", MINE)
    world.skill_record("rec-theirs", "their-skill", OTHER)
    code = "".join(f'os.path.join(_skills_dir, "{n}")\n' for n in ("my-skill", "their-skill"))
    result = zip_method.bundle_skills(
        SimpleNamespace(method="studio"), code, tmp_path, lambda m: None,
        context_for_workspace(DEFAULT_WORKSPACE_ID), project_id=MINE)
    assert result["bundled"] == ["my-skill"]


def test_another_projects_source_upload_reads_as_missing(world):
    """The deploy refuses it; so does the page that shows an agent's source."""
    from app.services import agent_source, byoc_uploads

    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    world.s3.put(byoc_uploads.manifest_key(ctx.id, "u1"),
                 b'{"upload_id": "u1", "project_id": "alpha", "root_prefix": ""}')
    agent = SimpleNamespace(workspace_id=ctx.id, spec={"byoc": {
        "artifact_kind": "code_zip", "upload_id": "u1"}})
    with project_context(MINE), pytest.raises(AppError):
        agent_source._byoc_source(ctx, world.s3, agent, None)
    with project_context(OTHER):
        assert byoc_uploads.get_manifest(ctx, "u1")["upload_id"] == "u1"


def test_a_tables_location_becomes_a_grant_only_when_it_is_a_literal_bucket_of_ones_own(world):
    from app.services import aws_context

    locations = ["s3://data/sales/", f"s3://{BUCKET}/agent-skills/", "s3://data/*/",
                 "s3://launchpad-agent-files-1-us-east-1/projects/"]

    class Pages:
        def paginate(self, DatabaseName):
            yield {"TableList": [{"StorageDescriptor": {"Location": x}} for x in locations]}

    ctx = SimpleNamespace(
        partition="aws", region="us-west-2", account_id="1", resources={"artifacts_bucket": BUCKET},
        client=lambda service: SimpleNamespace(get_paginator=lambda op: Pages()))
    skipped: list[str] = []
    source = aws_context._glue_source(ctx, "sales", skipped)
    assert source["s3_locations"] == ["s3://data/sales/"]
    assert len(skipped) == 1 and skipped[0].startswith("glue database sales: 3 table(s)")


def test_an_experiment_does_not_promote_an_agent_with_another_projects_skill(world, monkeypatch):
    from app.optimization import service

    mine = world.skill_record("rec-mine", "my-skill", MINE)
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    planted = seed_agent("planted", MINE, [theirs], **LIVE)
    good = seed_agent("good", MINE, [mine], **LIVE)
    backfill()
    monkeypatch.setattr(service, "_update", lambda *a, **k: None)
    stopped: list[int] = []
    monkeypatch.setattr(service, "_stop_ab_test", lambda *a: stopped.append(1) or {})
    monkeypatch.setattr(service, "data_client", lambda ws: None)
    started: list[str] = []
    monkeypatch.setattr(service, "execute_deploy_job", started.append)

    def promote(agent_id):
        monkeypatch.setattr(service, "_get", lambda exp_id: SimpleNamespace(
            agent_id=agent_id, workspace_id=DEFAULT_WORKSPACE_ID,
            artifacts={"abtest": {"ab_test_id": "t"}}))
        with project_context(MINE):
            service.act_promote("exp", lambda m: None)

    with pytest.raises(AppError) as err:
        promote(planted)
    assert err.value.code == "agent.skill_other_project" and started == []
    assert stopped == []  # refused before the running test is touched
    assert agent_row(planted).status == "active"
    with pytest.raises(RuntimeError, match="production deployment failed"):  # nothing ran it
        promote(good)
    assert len(started) == 1


# ── packaging, whatever got past everything else ─────────────────────────────


@pytest.mark.parametrize("path", [
    "agent-skills", "builds", "agent-skills/ab12cd34", "agent-skills/ab12cd34/notes/deeper",
    "*", "skills/../agent-skills/ab12cd34/notes"])
def test_nothing_is_packaged_for_a_path_that_names_no_skill(world, tmp_path, path):
    for key in ("agent-skills/ab12cd34/notes/SKILL.md", "builds/their-agent/source.zip",
                "agent-skills/ab12cd34/notes/deeper/x.md"):
        world.s3.put(key)
    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    for bucket in (BUCKET, "elsewhere"):
        logs: list[str] = []
        done = zip_method.bundle_spec_skills_into(
            AgentSpec(**spec("mine", [f"s3://{bucket}/{path}"])), tmp_path, logs.append, ctx)
        assert done["bundled"] == [] and logs
    # and not for a record that points there, by its name in Studio code either
    done = zip_method.bundle_skills_into(
        'os.path.join(_skills_dir, "notes")', tmp_path, lambda m: None, ctx,
        skill_records={"notes": f"s3://{BUCKET}/{path}"})
    assert done["bundled"] == [] and world.s3.listed == [] and world.s3.downloaded == []


# ── the role policy, whatever got past everything else ───────────────────────

CTX = agent_iam.RoleContext(account_id="111122223333", region="us-west-2",
                            artifacts_bucket=BUCKET, ecr_repo_arn="arn:ecr", memory_id="m-1")


@pytest.mark.parametrize("path", [
    p for p in NOT_A_SKILL.values() if p.startswith("s3://")])
def test_no_policy_is_written_for_a_path_that_names_no_skill(path):
    with pytest.raises(AppError):
        agent_iam.policy_document(AgentSpec(**spec("mine", [path])), CTX)


@pytest.mark.parametrize("wild", ["zz*", "zz?", "zz${aws:userid}"])
@pytest.mark.parametrize("field", [
    "model_id", "profile", "summary_model", "memory_id", "image_uri", "kb", "runtime_arn",
    "gateway_id", "source_arn", "source_location", "s3files", "efs", "bucket", "bucket_prefix"])
def test_no_value_of_a_spec_becomes_a_wildcard_in_the_policy(field, wild):
    """Schemas and services refuse most of these earlier; the policy does not rely on it."""
    from app.services.storage_mounts import bucket_iam_statements

    built = AgentSpec(**spec("mine", []))
    ap = "arn:aws:{}:us-west-2:111122223333:{}access-point/ap-1"
    ns = SimpleNamespace
    changes = {
        "model_id": {"model_id": f"anthropic.x{wild}"},
        "profile": {"model_id": f"global.{wild}"},
        "summary_model": {"conversation": ns(summary_model=f"us.{wild}")},
        "memory_id": {"memory": ns(short_term=True, long_term=False, memory_id=f"m{wild}")},
        "image_uri": {"method": "byoc", "byoc": ns(
            artifact_kind="container_image",
            image_uri=f"111122223333.dkr.ecr.us-west-2.amazonaws.com/{wild}:t",
            allowed_models=None)},
        "runtime_arn": {"agent_tools": [ns(runtime_user=False, runtime_arn=(
            f"arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/{wild}"))]},
        "gateway_id": {"tools": [ns(type="gateway", name="g", auth=None,
                                    config={"gateway_id": f"{wild}-abcdefghij"})]},
        "source_arn": {"agent_context": {"agent_context_id": "a", "sources": [
            {"kind": "knowledge_base", "arn": f"arn:aws:bedrock:us-west-2:1:x/{wild}"}]}},
        "source_location": {"agent_context": {"agent_context_id": "a", "sources": [
            {"kind": "glue_database", "arn": "arn:aws:glue:us-west-2:1:database/d",
             "s3_locations": [f"s3://data/{wild}/"]}]}},
        "s3files": {"filesystem": ns(efs=[], mounts=[], outputs=None, s3_files=[
            ns(access_point_arn=ap.format("s3files", "file-system/fs-1/") + wild)])},
        "efs": {"filesystem": ns(s3_files=[], mounts=[], outputs=None, efs=[
            ns(access_point_arn=ap.format("elasticfilesystem", "") + wild)])},
    }
    if field == "kb":  # the pattern of the field itself
        with pytest.raises(ValueError):
            AgentSpec(**spec("mine", []), knowledge_bases=[{"kb_id": f"KB{wild}"}])
        return
    if field in ("bucket", "bucket_prefix"):
        grant = {"bucket": "data", "prefix": "a/", "mode": "ro"}
        grant["bucket" if field == "bucket" else "prefix"] += wild
        with pytest.raises(AppError):
            bucket_iam_statements([grant])
        return
    built = built.model_copy(update=changes[field])
    try:
        document = (agent_iam.fs_policy_document(built, "a" * 32) if field in ("s3files", "efs")
                    else agent_iam.policy_document(built, CTX))
    except AppError as exc:
        assert exc.code == "agent.iam_value_invalid"
    else:  # the value was left out, and the rest of the policy is the platform's
        assert "zz" not in str(document)


def test_a_workspace_whose_memory_id_is_null_still_gets_a_policy():
    from dataclasses import replace

    built = AgentSpec(**{**spec("mine", []), "memory": {"short_term": True}})
    (memory,) = [s for s in agent_iam.policy_document(
        built, replace(CTX, memory_id=None))["Statement"] if s.get("Sid") == "AgentCoreMemory"]
    assert memory["Resource"] == "*"  # as without a memory id


# ── what is checked is what is used ──────────────────────────────────────────

SPACES = [" ", "\t", "\n", "\r", "\x0b", "\x0c", "\x1f", "\x85", "\xa0", "\u1680", "\u2003",
          "\u2028", "\u2029", "\u202f", "\u205f", "\u3000", "\u200b", "\u200e", "\u2060",
          "\ufeff", "\u00ad", "\x00", "\x7f"]
OWNED = {MINE: ["skills/mine-a/", "agent-skills/aa11/up-a/", "system-skills/preset-a/1.0.0/"],
         OTHER: ["skills/their-a/", "agent-skills/bb22/up-b/"]}


def _twist(rng, key):
    """``key`` as somebody might write it who hopes that it is read in two ways."""
    at = rng.randrange(len(key) + 1)
    return rng.choice([
        key.rstrip("/"), f"{key}SKILL.md", f"{key}/SKILL.md", key.upper(), key.title(),
        key.replace("/", "//"), key.replace("/", "/./"), f"skills/../{key}", f"/{key}",
        key.replace("/", "%2f"), key.replace("-", "%2D"), key.replace("/", "\\"),
        key.replace("/", "\u2215"), key.replace("a", "\u0430"), key.replace("s", "\uff53"),
        key[:at] + rng.choice(SPACES) + key[at:],
        key[:at] + rng.choice("*?[]{}$#;&'\"+~@=,") + key[at:],
        f"{key}?versionId=1", f"{key}#x", key + key,
    ])


def _random_entry(rng):
    """A way to write a path: right, nearly right, or meant to be read in two ways."""
    keys = [k for owned in OWNED.values() for k in owned]
    key = rng.choice([*keys, *keys, *keys, "skills/", "agent-skills/", "agent-skills/bb22/",
                      "builds/x/", "skills/their-a/deeper/", "skill-lab/jobs/", "skills/none/", ""])
    for _ in range(rng.choice([0, 0, 0, 1, 1, 2])):
        key = _twist(rng, key)
    right = ["", f"s3://{BUCKET}/"]
    lead = rng.choice([*right * 9, *(
        f"s3://{BUCKET}", f"S3://{BUCKET}/", f"s3a://{BUCKET}/", f"s3://{BUCKET}//",
        f"s3:///{BUCKET}/", f"s3://x@{BUCKET}/", f"s3://{BUCKET}.s3.amazonaws.com/",
        "s3://elsewhere/", f"{BUCKET}/", f"arn:aws:s3:::{BUCKET}/",
        f"https://{BUCKET}.s3.amazonaws.com/", "./", "/", "/mnt/")])
    before, after = (rng.choice(["", "", "", "", rng.choice(SPACES)]) for _ in range(2))
    return f"{before}{lead}{key}{after}"


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("seed", range(4))
def test_the_files_that_are_checked_are_the_files_that_are_used(
    world, tmp_path, monkeypatch, method, seed,
):
    """For any way to write an entry: what the ownership check looked at, what is downloaded,
    what the role may read and what a Harness is told to load are the same files. The later
    steps get the entry as it was sent, as if nothing had stopped it."""
    import random

    for n, key in enumerate(OWNED[MINE][:1] + OWNED[OTHER][:1] + OWNED[MINE][2:]):
        owner = MINE if key == "skills/mine-a/" else OTHER if key == "skills/their-a/" else None
        world.skill_record(f"rec-{n}", key.split("/")[1], owner, path=key)
    for prefix in (*OWNED[MINE], *OWNED[OTHER], "builds/x/", "skills/mine-a-two/",
                   "skills/their-a/deeper/", "agent-skills/bb22/", "MINE-A/"):
        world.s3.put(f"{prefix}SKILL.md")
    db = SessionLocal()
    for project, keys in OWNED.items():
        skill_paths.remember(db, DEFAULT_WORKSPACE_ID, project, keys, "upload")
    db.commit()
    ctx = context_for_workspace(DEFAULT_WORKSPACE_ID)
    looked: list[str] = []
    real = skill_paths.registry_verdict
    monkeypatch.setattr(skill_paths, "registry_verdict", lambda db, ws, files, pid: (
        looked.append(files.prefix), real(db, ws, files, pid))[1])
    from app.deployer import harness as harness_method

    every = {p for keys in OWNED.values() for p in keys}
    rng = random.Random(f"{method}-{seed}")
    seen = {"used": 0, "refused": 0, "theirs": 0}
    for _ in range(500):
        sent = [_random_entry(rng) for _ in range(rng.choice([1, 1, 2]))]
        given = SimpleNamespace(method=method, skills=sent)
        looked.clear()
        world.s3.downloaded.clear()
        accepted = refused = None
        with project_context(MINE):
            try:
                accepted = skill_paths.check(db, ctx, given)
            except AppError as exc:
                refused = exc.code
        checked = set(looked)
        zip_method.bundle_spec_skills_into(given, tmp_path, lambda m: None, ctx)
        downloaded = {p for key in world.s3.downloaded for p in every if key.startswith(p)}
        assert len(world.s3.downloaded) == sum(len(world.s3.keys(p)) for p in downloaded), sent
        try:
            policy = agent_iam.policy_document(
                AgentSpec(**spec("mine", [], method)).model_copy(update={"skills": sent}), CTX)
        except AppError as exc:
            assert exc.code == refused == "agent.skill_path_invalid", sent
            granted = None
        else:
            granted = {r.removeprefix(f"arn:aws:s3:::{BUCKET}/").removesuffix("*")
                       for s in policy["Statement"] if s.get("Sid") == "SkillBundleObjects"
                       for r in s["Resource"]}
        if refused == "agent.skill_path_invalid":
            seen["refused"] += 1
            assert granted is None, sent
            # beside a bad entry a good one may be packaged; for the bad one, nothing is
            one_by_one: set[str] = set()
            for entry in sent:
                one_by_one |= {f.prefix for f in skill_paths.named(
                    SimpleNamespace(method=method, skills=[entry]), BUCKET,
                    on_invalid=lambda exc: None)}
            assert downloaded <= one_by_one, sent
            continue
        if refused:  # the check stops at the first Skill the project may not use
            seen["theirs"] += 1
            assert checked <= granted and granted - set(OWNED[MINE]), sent
            continue
        seen["used"] += 1
        exists = {p for p in checked if world.s3.keys(p)}
        assert granted == checked and downloaded == exists, sent
        assert checked <= set(OWNED[MINE]), sent
        assert accepted.prefixes == sorted(accepted.prefixes, key=accepted.prefixes.index)
        loaded = {x["s3"]["uri"] for x in map(harness_method._skill_source, accepted.skills)
                  if "s3" in x}
        assert loaded == {f"s3://{BUCKET}/{p}" for p in checked}, sent
        # and what is stored means the same when it is read again
        again = skill_paths.named(SimpleNamespace(method=method, skills=accepted.skills), BUCKET)
        assert [f.prefix for f in again] == accepted.prefixes, sent
    db.close()
    assert min(seen["used"], seen["refused"]) >= 50 and seen["theirs"] >= 5, seen


def test_random_entries_through_the_routes(world):
    """The same through the create route and the deploy job: nothing of another project."""
    import random

    mine = world.skill_record("rec-1", "mine-a", MINE)
    world.skill_record("rec-2", "their-a", OTHER)
    world.s3.skill("agent-skills/bb22/up-b/")
    assert create(world, "warm", [mine]).status_code == 202
    rng = random.Random(7)
    answers = set()
    for n in range(120):
        sent = _random_entry(rng) if n % 3 else rng.choice(SPACES) + rng.choice(
            ["skills/their-a/", "skills/their-a", "agent-skills/bb22/up-b/"])
        world.s3.downloaded.clear()
        world.iam.policies.clear()
        res = create(world, f"r{n}", [sent], method=rng.choice(METHODS))
        answers.add(res.status_code)
        if res.status_code == 202:
            pipeline.execute_deploy_job(res.json()["job_id"])
        read = {*world.s3.downloaded, *(r.split(":::")[1].partition("/")[2]
                                        for r in world.iam.s3_resources())} - {""}
        assert all(key.startswith("skills/mine-a/") for key in read), (sent, read)
    assert answers == {202, 404, 422}


# ── the check to run after an upgrade ────────────────────────────────────────


def _policy(resource, action="s3:GetObject", **extra):
    return {"Version": "2012-10-17", "Statement": [
        {"Effect": "Allow", "Action": [action], "Resource": resource, **extra}]}


def test_the_check_lists_ids_and_reasons_only(world):
    from scripts import check_agent_skill_paths as script

    mine = world.skill_record("rec-mine", "my-skill", MINE)
    theirs = world.skill_record("rec-theirs", "their-skill", OTHER)
    upload_ = f"s3://{BUCKET}/agent-skills/ab12cd34/notes/"
    gone = f"s3://{BUCKET}/skills/gone/"
    arn = f"arn:aws:s3:::{BUCKET}"
    ids = {
        "clean": seed_agent("clean", MINE, [mine, "/mnt/skills"], method="harness"),
        "parent": seed_agent("parent", MINE, [f"s3://{BUCKET}/agent-skills"]),
        "theirs": seed_agent("theirs", MINE, [theirs]),
        "upload": seed_agent("upload", OTHER, [upload_]),
        "copied": seed_agent("copied", MINE, [upload_]),
        "gone": seed_agent("gone", MINE, [gone]),
        "role": seed_agent("role", MINE, []),
        "spaced": seed_agent("spaced", MINE, ["\u00a0skills/their-skill/"]),
        "spaced-s3": seed_agent("spaced-s3", MINE, [f"{mine} "]),
        "deleted": seed_agent("deleted", MINE, ["s3://x/*"], status="deleted"),
    }
    backfill()

    def role(name, document):
        world.iam.policies[agent_iam.role_name_for(unique(name), ids[name])] = {"caps": document}

    role("clean", agent_iam.policy_document(
        AgentSpec(**{**spec("clean", [mine], "harness"),
                     "network": {"subnets": ["subnet-a"], "security_groups": ["sg-1"]}}), CTX))
    role("role", _policy([f"{arn}/*/*"]))
    before = (rows(), {k: dict(v) for k, v in world.iam.policies.items()})
    lines: list[str] = []
    assert script.check(aws=True, out=lines.append) == 1
    found = {line.split()[1]: line.split("  ")[2] for line in lines[:-1]}
    assert found == {
        ids["parent"]: "path_invalid", ids["theirs"]: "other_project",
        ids["upload"]: "shared_upload", ids["copied"]: "shared_upload",
        ids["gone"]: "record_gone", ids["role"]: "role_wildcard",
        ids["spaced"]: "path_invalid", ids["spaced-s3"]: "path_invalid",
    }
    text = "\n".join(lines)
    assert not any(word in text for word in ("s3://", "notes", "their-skill", BUCKET))
    assert (rows(), world.iam.policies) == before

    world.unexpected.clear()
    lines.clear()
    assert script.check(aws=False, out=lines.append) == 1
    assert ids["parent"] in "\n".join(lines) and ids["role"] not in "\n".join(lines)


@pytest.mark.parametrize("document,wide", [
    (_policy(f"arn:aws:s3:::{BUCKET}/skills/abc/*"), False),
    (_policy([f"arn:aws:s3:::{BUCKET}/agent-skills/*"]), True),
    (_policy([f"arn:aws:s3:::{BUCKET}/skills/a?c/*"]), True),
    (_policy([f"arn:aws:s3:::{BUCKET}/*"]), True),
    (_policy([f"arn:aws:s3:::{BUCKET}"], "s3:ListBucket"), True),
    (_policy([f"arn:aws:s3:::{BUCKET}"], "s3:ListBucket",
             Condition={"StringLike": {"s3:prefix": ["*/*"]}}), True),
    (_policy([f"arn:aws:s3:::{BUCKET}"], "s3:ListBucket",
             Condition={"StringLike": {"s3:prefix": ["skills/abc/*"]}}), False),
    (_policy("arn:aws:s3:::data/a/${aws:AgentCoreRuntimeSourceSid}/*"), False),
    (_policy("arn:aws:s3:::data*/a/*"), True),
    (_policy("arn:aws:bedrock:us-west-2:1:inference-profile/global.*"), True),
    (_policy("arn:aws:bedrock:*::foundation-model/*"), False),
    (_policy("arn:aws:ecr:us-west-2:*:repository/harness-*"), False),
    (_policy("arn:aws:ecr:us-west-2:1:repository/*"), True),
    (_policy("*"), False),
])
def test_what_the_check_calls_too_wide(document, wide):
    from scripts import check_agent_skill_paths as script

    assert script.policy_is_too_wide(document, BUCKET) is wide


def test_the_check_cannot_write_and_says_what_it_could_not_read(world, monkeypatch):
    from sqlalchemy import create_engine, text

    from scripts import check_agent_skill_paths as script

    seed_agent("one", MINE, [world.skill_record("rec-mine", "my-skill", MINE)])
    backfill()
    monkeypatch.setattr(world.registry, "list_registry_records", _down)
    monkeypatch.setattr(world.iam, "list_role_policies", _down)
    lines: list[str] = []
    assert script.check(aws=True, out=lines.append) == 2
    assert "registry_unreadable, role_unreadable" in lines[0]

    own = create_engine("sqlite://")  # the process engine stays writable for other tests
    monkeypatch.setattr(script, "engine", own)
    script.read_only()
    with own.connect() as conn, pytest.raises(Exception, match="readonly"):
        conn.execute(text("CREATE TABLE t (a)"))
