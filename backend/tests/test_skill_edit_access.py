"""Who may change the files of a Skill (``services/skill_edits``), asked over HTTP by
signed-in people of every role.

A Skill no agent uses is changed by whoever may write in the project, as ever. One that an
agent uses is part of that agent, so it is changed by who may deploy every agent using it.
S3 and the Registry are the stand-ins of `skill_world.py`; a refusal leaves both untouched."""

import copy
import io
import threading
import zipfile
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.models.ledger import (
    Agent,
    Job,
    Promotion,
    ReleaseBundle,
    ResourceCreator,
    SpecSnapshot,
    Workspace,
)
from app.models.projects import ProjectMember
from app.models.resource_mapping import ResourceMapping
from app.models.shares import ResourceShare
from app.optimization.models import RuntimeCanary
from app.routers import registry as registry_router
from app.services import access, aws_clients, registry_console, skill_paths, visibility
from app.services.agentcore import registry as reg
from app.services.skill_ingest import bundle_from_inline, bundle_from_zip
from tests.conftest import set_default_resources
from tests.skill_world import BUCKET, MINE, OTHER, World, add_project, seed_agent, unique
from tests.skill_world import spec as agent_spec
from tests.test_project_scope import _login, _member_of, _user, app  # noqa: F401
from tests.test_projects_api import _admin

NAME, REC = "reports", "rec-1"
PATH = f"s3://{BUCKET}/skills/{NAME}/"
CANNOT_DEPLOY = ["biz", "ops"]
CAN_DEPLOY = ["dev", "owner", "admin"]


@pytest.fixture
def w(app, monkeypatch):  # noqa: F811
    """One project, everybody below in it, and a Skill of it that no agent uses yet."""
    world = World()
    set_default_resources({
        "execution_role_arn": "arn:aws:iam::111122223333:role/launchpad-test-execution",
        "artifacts_bucket": BUCKET, "registry_id": "reg-1"})

    class Session:
        def client(self, service, **_):
            return world.client(service)

    monkeypatch.setattr(aws_clients, "get_session", lambda *a, **k: Session())
    aws_clients.reset_cache()
    from app.deployer import pipeline
    from app.routers import agents as agents_router

    monkeypatch.setattr(pipeline, "start_deploy_async", lambda job_id: None)
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    monkeypatch.setattr(registry_console, "bundle_from_source", lambda source: bundle_from_inline(
        f"---\nname: {NAME}\ndescription: d\n---\nfetched again"))
    monkeypatch.setattr(registry_console.harness_api, "harnesses_mounting_prefix",
                        lambda *a, **k: [])
    world.app = app
    world.admin = _admin(app)
    world.admin.headers["X-Project"] = MINE
    world.ids = {}
    for name, role in (("dev", "developer"), ("owner", "project_owner"), ("viewer", "viewer"),
                       ("biz", "biz_owner"), ("ops", "release_ops")):
        join(world, name, MINE, role)
    world.skill_record(REC, NAME, MINE)
    from_an_address(world)
    return world


def join(world, name, pid, role):
    """A new person of a project, signed in to it."""
    world.ids[name] = _user(name, grant=False)
    _member_of(pid, world.ids[name], role)
    client = _login(world.app, name)
    client.headers["X-Project"] = pid
    setattr(world, name, client)
    return client


def second_project(world):
    add_project(OTHER)
    join(world, "ola", OTHER, "developer")


def from_an_address(world):
    """The record was imported from an address, so it can be imported again."""
    world.registry.records[REC]["descriptors"] = reg.to_ga_descriptors(
        "AGENT_SKILLS", reg.build_skills_descriptors(skill_md="x", definition={
            "name": NAME, "path": PATH, "description": "d", "files": ["SKILL.md"],
            "source": {"kind": "url", "url": "https://skills.example.test/SKILL.md"}}))


def staged(bundle):
    return registry_router._stage([bundle])


def zipped(text="replaced"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("SKILL.md", f"---\nname: {NAME}\ndescription: d\n---\n{text}")
        zf.writestr("scripts/run.py", "print(1)")
    return bundle_from_zip(out.getvalue())


# ── every way the files of a Skill change ────────────────────────────────────


def edit(client, text="edited", record=REC):
    return client.put(f"/api/registry/records/{record}", json={
        "skill_md": f"---\nname: {NAME}\ndescription: d\n---\n{text}"})


def replace(client):
    return client.put(f"/api/registry/records/{REC}", json={"staging_id": staged(zipped())})


def reimport(client):
    return client.post(f"/api/registry/records/{REC}/reimport")


def remove(client):
    return client.delete(f"/api/registry/records/{REC}")


def register(client, name=NAME):
    return client.post("/api/registry/records", json={
        "type": "AGENT_SKILLS", "name": name, "skill_md": f"---\nname: {name}\n---\nnew"})


def publish(client):
    """A finished Skill Lab training of this record, pushed back onto it."""
    from app.skill_lab import artifacts
    from app.skill_lab.models import SkillLabJob

    with SessionLocal() as db, project_context(MINE):
        job = SkillLabJob(workspace_id=DEFAULT_WORKSPACE_ID, type="train", status="succeeded",
                          taskset_id="ts-1", params={},
                          skill_source={"kind": "registry", "record_id": REC, "name": NAME})
        db.add(job)
        db.commit()
        job_id = job.id
    out = artifacts.out_root(job_id)
    (out / "skills").mkdir(parents=True)
    (out / "skills" / "skill_v0000.md").write_text("before")
    (out / "best_skill.md").write_text(f"---\nname: {NAME}\n---\ntrained")
    return client.post(f"/api/skill-lab/jobs/{job_id}/publish", json={"reapprove": True})


WAYS = [edit, replace, reimport, remove, publish]


@pytest.fixture(autouse=True)
def lab_data(tmp_path, monkeypatch):
    from app.skill_lab import artifacts

    monkeypatch.setattr(artifacts, "DATA_DIR", tmp_path, raising=False)
    monkeypatch.setattr(artifacts, "job_dir", lambda job_id: tmp_path / "lab" / job_id)


def state(w):
    return dict(w.s3.objects), copy.deepcopy(w.registry.records)


def refused(w, response, before, *names, others=False, ask="deployer"):
    body = response.json()
    assert (response.status_code, body.get("code")) == (403, "registry.skill_in_use"), response.text
    assert state(w) == before
    assert body["detail"] == {"skill": NAME, "agents": sorted(names), "others": others,
                              "ask": ask}
    for name in names:
        assert name in body["message"]
    return body


def allowed(response):
    assert response.status_code in (200, 201), response.text
    return response.json()


# ── a Skill no agent uses ────────────────────────────────────────────────────


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("who", ["biz", "ops", "dev", "admin"])
def test_a_skill_no_agent_uses_is_changed_as_before(w, who, way):
    seed_agent("bystander", MINE, [f"s3://{BUCKET}/skills/reports-2/"])
    before = state(w)
    allowed(way(getattr(w, who)))
    assert state(w) != before


def test_a_new_skill_is_registered_as_before(w):
    assert register(w.biz, "brand-new").status_code == 201


@pytest.mark.parametrize("way", [edit, replace, reimport, remove])
def test_who_may_not_write_is_refused_as_before(w, way):
    assert way(w.viewer).json()["code"] == "auth.permission_required"


# ── a Skill an agent uses ────────────────────────────────────────────────────


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("who", CANNOT_DEPLOY)
def test_who_may_not_deploy_the_agent_does_not_change_its_skill(w, who, way):
    seed_agent("reader", MINE, [PATH])
    before = state(w)
    body = refused(w, way(getattr(w, who)), before, unique("reader"))
    assert "deploy" in body["message"]


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("who", CAN_DEPLOY)
def test_who_may_deploy_it_does(w, who, way):
    seed_agent("reader", MINE, [PATH])
    allowed(way(getattr(w, who)))


def test_what_is_no_file_of_the_skill_is_changed_as_before(w):
    """The description and the lifecycle are the catalogue's: no agent is given them."""
    seed_agent("reader", MINE, [PATH])
    files = dict(w.s3.objects)
    allowed(w.biz.put(f"/api/registry/records/{REC}", json={"description": "for readers"}))
    for action in ("submit", "approve", "reject", "approve", "disable"):
        allowed(w.biz.post(f"/api/registry/records/{REC}/action", json={"action": action}))
    assert w.s3.objects == files


@pytest.mark.parametrize("method", ["harness", "zip_runtime", "container"])
@pytest.mark.parametrize("status", ["active", "deploying", "failed"])
def test_every_kind_of_agent_counts_in_every_state(w, method, status):
    seed_agent("reader", MINE, [f"{PATH}SKILL.md"], method=method, status=status)
    refused(w, edit(w.biz), state(w), unique("reader"))


def test_a_harness_from_before_entries_were_checked_counts(w):
    seed_agent("old", MINE, [f"{PATH}parts/"], method="harness")
    refused(w, edit(w.biz), state(w), unique("old"))


def test_nothing_is_fetched_for_a_change_that_will_not_be_made(w, monkeypatch):
    seed_agent("reader", MINE, [PATH])
    monkeypatch.setattr(registry_console, "bundle_from_source",
                        lambda source: pytest.fail("fetched"))
    refused(w, reimport(w.biz), state(w), unique("reader"))


def test_a_deleted_agent_does_not(w):
    agent_id = seed_agent("gone", MINE, [PATH], status="deleted")
    snapshot(agent_id, [PATH])
    allowed(edit(w.biz))


def snapshot(agent_id, skills, **spec):
    with SessionLocal() as db, project_context(None):
        agent = db.get(Agent, agent_id)
        db.add(SpecSnapshot(workspace_id=agent.workspace_id, agent_id=agent_id, seq=1,
                            project_id=agent.project_id,
                            spec={**(agent.spec or {}), "skills": skills, **spec}))
        db.commit()


def test_a_version_the_agent_can_go_back_to_counts(w):
    snapshot(seed_agent("moved-on", MINE, []), [PATH])
    refused(w, edit(w.biz), state(w), unique("moved-on"))
    allowed(edit(w.dev))


def test_a_studio_agent_names_its_skills_in_its_code(w):
    code = f'p = os.path.join(_skills_dir, "{NAME}")'
    seed_agent("canvas", MINE, [], method="studio", spec={"code": code})
    refused(w, edit(w.biz), state(w), unique("canvas"))
    allowed(edit(w.dev))


def test_a_canary_that_runs_counts_and_one_that_ended_does_not(w):
    agent_id = seed_agent("champion", MINE, [])
    with SessionLocal() as db, project_context(MINE):
        db.add(RuntimeCanary(
            id="can-1", workspace_id=DEFAULT_WORKSPACE_ID, name="c", champion_agent_id=agent_id,
            champion_agent_name="x", challenger_agent_id=agent_id, challenger_agent_name="x",
            artifacts={"edited_spec": agent_spec("champion", [PATH])}))
        db.commit()
    refused(w, edit(w.biz), state(w), unique("champion"))
    with SessionLocal() as db, project_context(MINE):
        db.get(RuntimeCanary, "can-1").status = "cleaned"
        db.commit()
    allowed(edit(w.biz))


@pytest.mark.parametrize("status", ["pending", "approved", "executing", "rejected", "succeeded"])
@pytest.mark.parametrize("exists", [True, False])
def test_a_release_on_its_way_counts(w, status, exists):
    """Its settings name the Skill of the source; the mapping names the one it will use here."""
    source = seed_agent("shipper", MINE, [])
    if exists:
        seed_agent("target", MINE, [])
    with SessionLocal() as db, project_context(MINE):
        db.add(Workspace(id="lab", name="lab", account_id="444455556666", region="us-west-2",
                         resources={}))
        db.flush()
        db.add(ResourceMapping(workspace_id=DEFAULT_WORKSPACE_ID, kind="skill", name="drafts",
                               resource_id=PATH))
        db.add(ReleaseBundle(
            id="b1", workspace_id="lab", agent_id=source, agent_name=unique("target"),
            method="zip_runtime", digest="d" * 64,
            spec=agent_spec("target", ["s3://lab-bucket/skills/drafts/"])))
        db.flush()
        db.add(Promotion(id="p1", workspace_id="lab", bundle_id="b1", status=status,
                         target_workspace_id=DEFAULT_WORKSPACE_ID))
        db.commit()
    if status in ("rejected", "succeeded"):
        allowed(edit(w.biz))
    else:
        refused(w, edit(w.biz), state(w), unique("target"))
        allowed(edit(w.dev))


def test_every_agent_counts_not_just_one(w):
    second_project(w)
    share()
    seed_agent("mine", MINE, [PATH])
    seed_agent("theirs", OTHER, [PATH])
    before = state(w)
    for way in (edit, replace, reimport, remove):
        body = refused(w, way(w.dev), before, others=True)
        assert unique("theirs") not in str(body) and OTHER not in str(body).lower()
    refused(w, edit(w.biz), before, unique("mine"), others=True)


def share():
    with SessionLocal() as db, project_context(None):
        db.add(ResourceShare(id="s1", kind="registry_skill", resource_id=REC,
                             workspace_id=DEFAULT_WORKSPACE_ID, owner_project_id=MINE,
                             grantee_project_id=OTHER, access="use"))
        access.bump_epoch(db)
        db.commit()


def test_who_may_deploy_in_both_projects_changes_a_shared_skill(w):
    second_project(w)
    share()
    seed_agent("theirs", OTHER, [PATH])
    _member_of(OTHER, w.ids["dev"], "viewer")
    # a member of the other project sees the agent there, so it is named
    refused(w, edit(w.dev), state(w), unique("theirs"))
    role_in(OTHER, w.ids["dev"], "developer")
    allowed(edit(w.dev))
    allowed(edit(w.admin))


def role_in(pid, user_id, role):
    with SessionLocal() as db, project_context(None):
        row = db.scalar(select(ProjectMember).where(
            ProjectMember.project_id == pid, ProjectMember.user_id == user_id))
        row.role_key = role
        access.bump_epoch(db)
        db.commit()


def test_a_studio_agent_of_another_project_is_not_given_a_skill_that_is_not_shared(w):
    second_project(w)
    seed_agent("canvas", OTHER, [], method="studio",
               spec={"code": f'os.path.join(_skills_dir, "{NAME}")'})
    allowed(edit(w.biz))
    share()
    refused(w, edit(w.biz), state(w), others=True)


def test_taking_the_permission_away_counts_at_once(w):
    seed_agent("reader", MINE, [PATH])
    allowed(edit(w.dev))
    role_in(MINE, w.ids["dev"], "biz_owner")
    refused(w, edit(w.dev), state(w), unique("reader"))


def test_an_agent_hidden_by_the_workspace_is_not_named(w):
    with SessionLocal() as db:
        visibility.set_mode(db, db.get(Workspace, DEFAULT_WORKSPACE_ID), visibility.ISOLATED)
    seed_agent("private", MINE, [PATH], created_by=w.ids["owner"])
    before = state(w)
    # dev may deploy here, but not an agent that reads as missing
    body = refused(w, edit(w.dev), before, others=True)
    assert unique("private") not in str(body)
    allowed(edit(w.owner))


def test_a_preset_is_an_administrators(w):
    seed_agent("steward", None, [PATH], method="harness", system_key="some-preset")
    refused(w, edit(w.dev), state(w), unique("steward"), ask="admin")
    allowed(edit(w.admin))


def test_a_production_workspace_keeps_its_rule(w):
    with SessionLocal() as db:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).tier = "prod"
        db.commit()
    allowed(edit(w.dev))  # no agent uses it
    seed_agent("live", MINE, [PATH])
    for who in (w.dev, w.owner, w.biz):
        refused(w, edit(who), state(w), unique("live"), ask="admin")
    allowed(edit(w.admin))


# ── a name whose files outlived its record ───────────────────────────────────


def import_again(client):
    sid = staged(bundle_from_inline(f"---\nname: {NAME}\ndescription: d\n---\nnew"))
    row = client.post("/api/registry/skills/import", json={
        "staging_id": sid, "selections": [{"index": 0}]}).json()["records"][0]
    return row


def test_a_name_an_agent_uses_is_not_registered_again_over_its_files(w):
    seed_agent("reader", MINE, [PATH])
    allowed(remove(w.dev))
    assert w.s3.keys(f"skills/{NAME}/")
    before = state(w)
    refused(w, register(w.biz), before, unique("reader"))
    row = import_again(w.biz)
    assert (row["ok"], row["error_code"]) == (False, "registry.skill_in_use")
    assert state(w) == before
    row = import_again(w.dev)
    assert row["ok"] is True, row
    allowed(w.dev.delete(f"/api/registry/records/{row['record']['record_id']}"))
    assert register(w.dev).status_code == 201


def test_the_name_of_a_deprecated_record_stays_taken(w):
    seed_agent("reader", MINE, [PATH])
    allowed(w.biz.post(f"/api/registry/records/{REC}/action", json={"action": "disable"}))
    before = state(w)
    assert register(w.biz).json()["code"] == "registry.name_exists"
    assert edit(w.biz).json()["code"] == "registry.not_editable"
    refused(w, remove(w.biz), before, unique("reader"))


# ── what the pages are told ──────────────────────────────────────────────────


def lock_of(client, url=f"/api/registry/records/{REC}"):
    body = client.get(url).json()
    return (body["records"][0] if "records" in body else body)["content_lock"]


@pytest.mark.parametrize("url", [f"/api/registry/records/{REC}", "/api/registry/records"])
def test_a_record_says_whether_its_files_may_be_changed(w, url):
    assert lock_of(w.biz, url) is None
    seed_agent("reader", MINE, [PATH])
    assert lock_of(w.biz, url) == {"agents": [unique("reader")], "others": False,
                                   "ask": "deployer"}
    assert lock_of(w.viewer, url) == lock_of(w.biz, url)
    assert lock_of(w.dev, url) is None and lock_of(w.admin, url) is None
    second_project(w)
    share()
    seed_agent("theirs", OTHER, [PATH])
    assert lock_of(w.dev, url) == {"agents": [], "others": True, "ask": "deployer"}


# ── nothing happens between the check and the change ─────────────────────────


def create(client, name="newcomer"):
    return client.post("/api/agents", json=agent_spec(name, [PATH]))


def agents():
    with SessionLocal() as db, project_context(None):
        return {a.name for a in db.scalars(select(Agent))}


@pytest.mark.parametrize("way,call", [
    (edit, "put_object"), (replace, "upload_fileobj"), (remove, "delete_object")])
def test_no_agent_takes_a_skill_up_while_its_files_change(w, monkeypatch, way, call):
    with SessionLocal() as db:  # the project used it before, so its record is not needed
        skill_paths.remember(db, DEFAULT_WORKSPACE_ID, MINE, [f"skills/{NAME}/"])
        db.commit()
    real, seen = getattr(w.s3, call), []

    def while_it_changes(*args, **kwargs):
        if not seen:
            seen.append(create(w.dev))
        return real(*args, **kwargs)

    monkeypatch.setattr(w.s3, call, while_it_changes)
    allowed(way(w.biz))
    assert (seen[0].status_code, seen[0].json()["code"]) == (409, "agent.skill_changing")
    assert unique("newcomer") not in agents()
    if way is not remove:
        assert create(w.dev).status_code == 202


def test_an_edit_that_failed_leaves_the_skill_free(w, monkeypatch):
    def down(**_):
        raise RuntimeError("no S3")

    with monkeypatch.context() as broken:
        broken.setattr(w.s3, "put_object", down)
        with pytest.raises(RuntimeError, match="no S3"):
            edit(w.biz)
    assert create(w.dev).status_code == 202


def test_an_edit_waits_for_an_agent_that_is_being_saved(w, monkeypatch):
    """The agent is not in the ledger for others yet, and the edit already asks."""
    from app.services import snapshots

    real, answers, before = snapshots.record_snapshot, [], state(w)
    asked = threading.Thread(target=lambda: answers.append(edit(w.biz)))

    def record(db, agent, **kwargs):
        out = real(db, agent, **kwargs)
        asked.start()
        asked.join(timeout=1.0)
        assert not answers, "the edit did not wait"
        return out

    monkeypatch.setattr(snapshots, "record_snapshot", record)
    assert create(w.dev).status_code == 202
    asked.join(timeout=20)
    refused(w, answers[0], before, unique("newcomer"))


def test_a_restart_frees_what_an_edit_had_taken(w, monkeypatch):
    from app.services import skill_edits

    with project_context(None), SessionLocal() as db:
        db.add(skill_edits.SkillEdit(workspace_id=DEFAULT_WORKSPACE_ID,
                                     prefix=f"skills/{NAME}/"))
        db.commit()
    assert create(w.dev).status_code == 409
    skill_edits.forget_unfinished()
    assert create(w.dev).status_code == 202


# ── what runs without a request ──────────────────────────────────────────────


SAMPLE = registry_console.SKILL_NAME


def sync(w, client, monkeypatch):
    """The sync of the default records, as its worker runs it."""
    from app.services import registry_sync

    monkeypatch.setattr(registry_console.mcp_client, "tools_list", lambda ws: [])
    monkeypatch.setattr(registry_sync, "start_async", registry_sync.execute)
    job_id = client.post("/api/registry/sync-defaults").json()["job_id"]
    return client.get(f"/api/registry/sync-defaults/{job_id}").json()


def test_the_sync_leaves_a_skill_alone_that_the_caller_may_not_change(w, monkeypatch):
    body = sync(w, w.biz, monkeypatch)
    assert body["status"] == "succeeded" and "skipped" not in body["results"][0]
    w.s3.put(f"skills/{SAMPLE}/SKILL.md", b"ours")
    seed_agent("reader", MINE, [f"s3://{BUCKET}/skills/{SAMPLE}/"])
    before = state(w)
    body = sync(w, w.biz, monkeypatch)
    assert body["status"] == "succeeded", body
    assert body["results"][0]["skipped"] == "registry.skill_in_use"
    assert unique("reader") not in str(body)
    assert state(w) == before
    body = sync(w, w.dev, monkeypatch)
    assert "skipped" not in body["results"][0]
    assert w.s3.objects[(BUCKET, f"skills/{SAMPLE}/SKILL.md")] != b"ours"


def test_a_sync_from_before_or_of_nobody_changes_no_skill_in_use(w, monkeypatch):
    from app.services import registry_sync

    monkeypatch.setattr(registry_console.mcp_client, "tools_list", lambda ws: [])
    seed_agent("reader", MINE, [f"s3://{BUCKET}/skills/{SAMPLE}/"])
    before = state(w)
    for payload in ({"workspace_id": DEFAULT_WORKSPACE_ID, "actor": None, "results": []},
                    {"workspace_id": DEFAULT_WORKSPACE_ID, "principal": "user:gone"}):
        with SessionLocal() as db, project_context(MINE):
            job = Job(workspace_id=DEFAULT_WORKSPACE_ID, type=registry_sync.JOB_TYPE,
                      status="running", payload=payload)
            db.add(job)
            db.commit()
            job_id = job.id
        registry_sync.execute(job_id)
        with SessionLocal() as db, project_context(None):
            assert db.get(Job, job_id).payload["results"][0]["skipped"]
    assert state(w) == before


def test_the_samples_do_not_fill_a_name_an_agent_uses(w):
    from app.services.workspace import context_for_workspace
    from app.skill_lab import samples

    sample = samples.SAMPLE_SKILLS[0].name
    seed_agent("reader", MINE, [f"s3://{BUCKET}/skills/{sample}/"])
    lines = []
    samples._seed_skills(context_for_workspace(DEFAULT_WORKSPACE_ID), lines.append)
    assert f"sample skill {sample} skipped · registry.skill_in_use" in lines
    assert not w.s3.keys(f"skills/{sample}/")


# ── nobody writes the folder another way ─────────────────────────────────────


def test_every_write_to_the_folder_goes_through_the_check():
    """A new writer of `skills/<name>/` has to use `skill_edits.editing`: the functions that
    write objects are called in `registry_console` only from within it."""
    import ast
    import inspect

    writers = {"put_object", "upload_file", "upload_fileobj", "upload_bundle_files",
               "_delete_prefix", "upload_skill_bundle", "_drop_skill_files", "upsert_record"}
    tree = ast.parse(inspect.getsource(registry_console))
    unguarded = []
    for fn in [n for n in tree.body if isinstance(n, ast.FunctionDef)]:
        within = {id(node) for block in ast.walk(fn) if isinstance(block, ast.With)
                  and "skill_edits.editing" in ast.unparse(block.items[0].context_expr)
                  for node in ast.walk(block)}
        for call in [n for n in ast.walk(fn) if isinstance(n, ast.Call)]:
            name = getattr(call.func, "attr", getattr(call.func, "id", ""))
            if name in writers and id(call) not in within:
                unguarded.append((fn.name, name))
    assert sorted(set(unguarded)) == [
        # the helpers themselves, called from within the check
        ("_drop_skill_files", "_delete_prefix"),
        # an agent's card and a Gateway's record: no Skill
        ("_update_mcp_url", "upsert_record"),
        ("ensure_default_records", "upsert_record"),
        ("import_gateway_record", "upsert_record"),
        ("register_agent_record", "upsert_record"),
        ("register_mcp_server", "upsert_record"),
        # the description only
        ("update_record", "upsert_record"),
        ("upload_bundle_files", "upload_fileobj"),
        ("upload_skill_bundle", "upload_file"),
    ]


def test_the_page_of_a_record_without_an_owner_row(w):
    """Registered before projects: every project of the workspace may use it."""
    with SessionLocal() as db, project_context(None):
        db.query(ResourceCreator).delete()
        db.commit()
    seed_agent("reader", MINE, [PATH])
    refused(w, edit(w.biz), state(w), unique("reader"))
    assert SimpleNamespace(**lock_of(w.biz)).agents == [unique("reader")]
