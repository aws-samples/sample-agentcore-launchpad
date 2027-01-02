"""What the administrator inbox still counts as failed (`services/inbox_failures`).

A failed job stays in the ledger for ever; the work it stood for does not. Each job type
says when its failure still needs someone: a deploy while the agent is `failed`, the other
types while the newest run about the same thing is the failed one.
"""

import ast
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.models.assistant import AssistantConversation
from app.models.ledger import Agent, AlertRule, Job, Promotion, ReleaseBundle, Workspace
from app.models.projects import Project
from app.services import inbox_failures
from tests import test_visibility as tv
from tests.conftest import TEST_PROJECT
from tests.test_visibility import _add, _isolate

app, admin, ada, bob = tv.app, tv.admin, tv.ada, tv.bob

NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)
ERROR = ("ValidationException: An error occurred (ValidationException) when calling the "
         "CreateAgentRuntime operation: Role validation failed for "
         "'arn:aws:iam::111122223333:role/x'. Try again.")


def _agent(name="shop-helper", status="active", *, error=None, project=TEST_PROJECT, **kw) -> str:
    return _add(Agent(workspace_id=DEFAULT_WORKSPACE_ID, project_id=project, name=name,
                      method="harness", status=status, error=error,
                      spec=kw.pop("spec", {"name": name}), **kw))


def _job(type_: str, payload: dict, status="failed", *, age=0, error="RuntimeError: it broke",
         project=TEST_PROJECT, workspace=DEFAULT_WORKSPACE_ID) -> str:
    at = NOW - timedelta(hours=age)
    with SessionLocal() as db:  # not `_add`: a hub-level job really has no workspace
        job = Job(type=type_, payload=payload, status=status, error=error, log="",
                  workspace_id=workspace, project_id=project, created_at=at, updated_at=at)
        db.add(job)
        db.commit()
        return job.id


def _items(client) -> dict:
    body = client.get("/api/inbox").json()
    return {item["key"]: item for item in body["items"]}


# ── deploys ───────────────────────────────────────────────────────────────────


def test_a_failed_deploy_counts_only_while_its_agent_is_failed(client):
    recovered, deleted = _agent("recovered"), _agent("gone", "deleted")
    for agent_id in (recovered, recovered, deleted):
        _job("deploy_agent", {"agent_id": agent_id})
    assert not {"deploys_failed", "jobs_failed"} & set(_items(client))

    failed = _agent("shop-helper", "failed", error=ERROR,
                    spec={"name": "shop-helper", "display_name": "门店助手"})
    _job("deploy_agent", {"agent_id": failed}, error=ERROR)
    _job("deploy_agent", {"agent_id": failed}, error=ERROR, age=3)
    items = _items(client)
    assert "jobs_failed" not in items
    item = items["deploys_failed"]
    assert (item["count"], item["severity"]) == (1, "action")
    (entry,) = item["entries"]
    assert (entry["id"], entry["name"]) == (failed, "门店助手")
    assert entry["reason"] == "Role validation failed for '…'"
    assert entry["to"] == f"/v2/agents?view=detail&id={failed}"
    assert entry["project"] == {"id": TEST_PROJECT, "name": "Test project"}
    assert item["sample"] == ["门店助手: Role validation failed for '…'"]


def test_an_agent_deploying_again_is_not_failed(client):
    _agent("retrying", "deploying", error=ERROR)
    assert "deploys_failed" not in _items(client)


def test_every_failed_agent_is_listed_and_other_workspaces_are_not(client):
    _add(Workspace(id="other-ws", name="Other", account_id="999988887777", region="us-east-1",
                   bootstrap_status="ready", resources={}))
    _add(Agent(workspace_id="other-ws", project_id=TEST_PROJECT, name="elsewhere",
               method="harness", status="failed", spec={}, error="RuntimeError: elsewhere"))
    _job("registry_sync_defaults", {}, workspace="other-ws")
    for n in range(23):
        _agent(f"bad-{n}", "failed", error="RuntimeError: no")
    res = client.get("/api/inbox")
    item = {i["key"]: i for i in res.json()["items"]}["deploys_failed"]
    assert item["count"] == len(item["entries"]) == 23
    assert "elsewhere" not in res.text and "jobs_failed" not in res.text


# ── every other job type ──────────────────────────────────────────────────────


CASES = {
    "registry_sync_defaults": ({}, "/v2/registry"),
    "storage_provision": ({"op": "create", "storage_id": "st1"}, "/v3/storage"),
    "coding_runtime_install": ({}, "/v2/coding"),
    "cost_tags_backfill": ({"scope": {"project_id": None, "agent_ids": None}}, "/v3/cost-tags"),
    "project_provision": ({"project_id": TEST_PROJECT},
                          f"/v3/projects?id={TEST_PROJECT}"),
    "project_isolate": ({"project_id": TEST_PROJECT}, f"/v3/projects?id={TEST_PROJECT}"),
    "something_new": ({"agent_id": "a1"}, "/v2/fleet"),
}


@pytest.mark.parametrize("type_", CASES)
def test_another_failed_job_counts_until_a_newer_run_of_the_same_thing(client, type_):
    payload, to = CASES[type_]
    _job(type_, payload, age=5)
    _job(type_, payload, age=4, error="RuntimeError: still broken. More.")
    item = _items(client)["jobs_failed"]
    assert (item["count"], item["severity"]) == (1, "warn")
    (entry,) = item["entries"]
    assert (entry["type"], entry["to"], entry["reason"]) == (type_, to, "still broken")
    _job(type_, payload, "succeeded", age=1, error=None)
    assert "jobs_failed" not in _items(client)


def test_an_unknown_job_that_names_nothing_is_settled_by_no_other(client):
    """A type added later: nobody said what its runs are about, so each one counts."""
    _job("something_new", {"thing_id": "one"}, age=5)
    _job("something_new", {"thing_id": "two"}, "succeeded", age=1, error=None)
    assert _items(client)["jobs_failed"]["count"] == 1


def _closing(deletion: dict | None, status="archived") -> None:
    with SessionLocal() as db:
        db.add(Project(id="closing", name="门店项目", status=status, settings={
            "lifecycle": {"deletion": deletion}} if deletion else None))
        db.commit()


ASKED = {"requested_at": "2026-12-20T00:00:00+00:00", "purge_after": "2026-12-27T00:00:00+00:00"}


@pytest.mark.parametrize("workspace", [None, "prod-ws"])
def test_a_failed_project_purge_is_listed_until_it_is_retried_or_called_off(client, workspace):
    """It belongs to no workspace, so every workspace's inbox has it."""
    _prod()
    _closing(ASKED)
    _job("project_purge", {"project_id": "closing"}, project="closing", workspace=workspace, age=3,
         error="agents: the runtime is still deleting. Try later.")
    (entry,) = _items(client)["jobs_failed"]["entries"]
    assert (entry["type"], entry["name"]) == ("project_purge", "门店项目")
    assert entry["reason"] == "agents: the runtime is still deleting"
    assert entry["to"] == "/v3/projects?id=closing&tab=settings"
    assert entry["project"] is None  # an archived project cannot be switched to
    _job("project_purge", {"project_id": "closing"}, "running", project="closing",
         workspace=workspace, error=None)
    assert "jobs_failed" not in _items(client)


@pytest.mark.parametrize(("deletion", "status"), [(None, "active"), (ASKED, "deleted")])
def test_a_purge_called_off_or_done_is_not_listed(client, deletion, status):
    _closing(deletion, status)
    _job("project_purge", {"project_id": "closing"}, project="closing", workspace=None)
    assert "jobs_failed" not in _items(client)


def test_a_retry_in_progress_is_not_a_failure(client):
    _job("storage_provision", {"op": "create", "storage_id": "st1"}, age=2)
    _job("storage_provision", {"op": "create", "storage_id": "st1"}, "running", error=None)
    assert "jobs_failed" not in _items(client)


def test_runs_about_different_things_do_not_settle_each_other(client):
    _job("storage_provision", {"op": "create", "storage_id": "st1"}, age=2)
    _job("storage_provision", {"op": "create", "storage_id": "st2"}, "succeeded", error=None)
    assert _items(client)["jobs_failed"]["count"] == 1


def test_a_workspace_wide_tag_run_settles_a_narrower_one_and_not_the_reverse(client):
    wide = {"scope": {"project_id": None, "agent_ids": None}}
    narrow = {"scope": {"project_id": TEST_PROJECT, "agent_ids": None}}
    _job("cost_tags_backfill", wide, age=5)
    _job("cost_tags_backfill", narrow, "succeeded", age=4, error=None)
    assert _items(client)["jobs_failed"]["count"] == 1
    _job("cost_tags_backfill", narrow, age=3)
    _job("cost_tags_backfill", wide, "succeeded", age=1, error=None)
    assert "jobs_failed" not in _items(client)


def test_a_bootstrap_failure_is_the_workspace_entry_only(client):
    _job("bootstrap_workspace", {"workspace_id": DEFAULT_WORKSPACE_ID}, project=None)
    assert "jobs_failed" not in _items(client)
    with SessionLocal() as db:
        db.get(Workspace, DEFAULT_WORKSPACE_ID).bootstrap_status = "failed"
        db.commit()
    items = _items(client)
    assert items["workspaces_attention"]["count"] == 1 and "jobs_failed" not in items


def test_a_project_job_of_a_project_that_is_gone_is_not_counted(client):
    with SessionLocal() as db:
        db.add(Project(id="closed", name="Closed", status="deleted"))
        db.commit()
    _job("project_provision", {"project_id": "closed"}, project="closed")
    _job("project_provision", {"project_id": "never-was"}, project=None)
    assert "jobs_failed" not in _items(client)


def test_a_preset_uninstall_counts_while_the_preset_is_still_there(client):
    agent_id = _agent("architect", "uninstalling", project=None, system_key="architect")
    _job("uninstall_system_agent", {"agent_id": agent_id}, project=None)
    (entry,) = _items(client)["jobs_failed"]["entries"]
    assert entry["name"] == "architect" and entry["project"] is None
    with SessionLocal() as db:
        db.get(Agent, agent_id).status = "deleted"
        db.commit()
    assert "jobs_failed" not in _items(client)


def test_a_failed_conversation_clear_counts_while_the_conversation_exists(client):
    row = _add(AssistantConversation(workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT,
                                     owner="ada", title="裁员计划"))
    job = _job("purge_assistant_conversation", {"conversation_id": row, "title": "裁员计划"})
    with SessionLocal() as db:
        db.get(AssistantConversation, row).purge_job_id = job
        db.commit()
    res = client.get("/api/inbox")
    (entry,) = {i["key"]: i for i in res.json()["items"]}["jobs_failed"]["entries"]
    assert entry["type"] == "purge_assistant_conversation"
    assert "裁员计划" not in res.text  # a member's own words are not for the home page
    with SessionLocal() as db:
        db.delete(db.get(AssistantConversation, row))
        db.commit()
    assert "jobs_failed" not in _items(client)


def _prod(wid="prod-ws", name="Prod") -> None:
    regions = {"prod-ws": "us-east-1", "stage-ws": "us-east-2", "old-dev": "eu-west-1"}
    _add(Workspace(id=wid, name=name, account_id="999988887777", region=regions[wid],
                   bootstrap_status="ready", resources={}))


def _promotion(agent_id: str, status: str, *, age=0, error="StageFailed: smoke test failed",
               source=DEFAULT_WORKSPACE_ID, target="prod-ws", started: int | None = None,
               project=TEST_PROJECT) -> str:
    """``age`` / ``started``: hours ago it was requested / last executed."""
    bundle = _add(ReleaseBundle(workspace_id=source, project_id=project,
                                agent_id=agent_id, agent_name="shop-helper", method="harness",
                                digest="d" * 64, artifact={}, spec={}))
    at = NOW - timedelta(hours=age)
    ran = status not in ("pending", "approved", "rejected", "cancelled")
    return _add(Promotion(workspace_id=source, project_id=project,
                          bundle_id=bundle, target_workspace_id=target, status=status,
                          error=error, created_at=at, updated_at=at, change_note="新提示词",
                          started_at=NOW - timedelta(hours=age if started is None else started)
                          if ran else None))


def test_a_failed_release_counts_until_a_newer_one_to_the_same_place_ran(client):
    _prod()
    agent_id = _agent()
    failed = _promotion(agent_id, "failed", age=3)
    _job("promotion_execute", {"promotion_id": failed}, workspace="prod-ws")
    (entry,) = _items(client)["jobs_failed"]["entries"]
    assert (entry["type"], entry["name"]) == ("promotion_execute", "shop-helper")
    assert entry["to"] == f"/v2/promotions?view=detail&id={failed}"
    assert entry["reason"] == "smoke test failed"
    assert entry["target"] == {"id": "prod-ws", "name": "Prod"}
    assert entry["workspace"] is None  # it opens right here
    _promotion(agent_id, "succeeded", age=1, error=None)
    assert "jobs_failed" not in _items(client)


@pytest.mark.parametrize("status", ["pending", "approved", "rejected", "cancelled"])
def test_a_request_that_never_ran_does_not_hide_a_failed_release(client, status):
    _prod()
    agent_id = _agent()
    failed = _promotion(agent_id, "failed", age=3)
    _promotion(agent_id, status, age=1, error=None)
    assert [e["id"] for e in _items(client)["jobs_failed"]["entries"]] == [failed]


@pytest.mark.parametrize("status", ["executing", "succeeded", "rolled_back"])
def test_a_release_that_ran_later_settles_an_earlier_failure(client, status):
    _prod()
    agent_id = _agent()
    _promotion(agent_id, "failed", age=3)
    _promotion(agent_id, status, age=1, error=None)
    assert "jobs_failed" not in _items(client)


def test_the_latest_run_decides_and_not_the_latest_request(client):
    """An older request retried after a newer one succeeded: the target's last run failed."""
    _prod()
    agent_id = _agent()
    retried = _promotion(agent_id, "failed", age=5, started=0)
    _promotion(agent_id, "succeeded", age=2, error=None)
    assert [e["id"] for e in _items(client)["jobs_failed"]["entries"]] == [retried]


def test_the_target_workspace_lists_the_failed_release_and_says_where_it_is_from(client):
    _prod()
    failed = _promotion(_agent(), "failed")
    body = client.get("/api/inbox", headers={"X-Workspace": "prod-ws"}).json()
    (entry,) = {i["key"]: i for i in body["items"]}["jobs_failed"]["entries"]
    assert (entry["id"], body["total"]) == (failed, 1)
    # the release opens in the workspace that asked for it, so the console switches there
    assert entry["workspace"]["id"] == DEFAULT_WORKSPACE_ID and entry["workspace"]["name"]
    assert entry["to"] == f"/v2/promotions?view=detail&id={failed}"


def test_a_release_whose_source_is_gone_points_at_the_agent_it_touched(client):
    _prod()
    _prod("old-dev", "Old dev")
    source_agent = _add(Agent(workspace_id="old-dev", project_id=TEST_PROJECT, name="shop-helper",
                              method="harness", status="active", spec={}))
    copy = _add(Agent(workspace_id="prod-ws", project_id=TEST_PROJECT, name="shop-helper",
                      method="harness", status="active", spec={}))
    failed = _promotion(source_agent, "failed", source="old-dev")
    with SessionLocal() as db:
        db.get(Promotion, failed).execution = {"target_agent_id": copy}
        db.delete(db.get(Workspace, "old-dev"))
        db.commit()
    body = client.get("/api/inbox", headers={"X-Workspace": "prod-ws"}).json()
    (entry,) = {i["key"]: i for i in body["items"]}["jobs_failed"]["entries"]
    assert entry["to"] == f"/v2/agents?view=detail&id={copy}" and entry["workspace"] is None
    assert entry["source"] == {"id": "old-dev", "name": "old-dev"}


def test_a_failed_release_between_two_other_workspaces_is_not_listed(client):
    _prod()
    _prod("stage-ws", "Stage")
    agent_id = _add(Agent(workspace_id="stage-ws", project_id=TEST_PROJECT, name="elsewhere",
                          method="harness", status="active", spec={}))
    _promotion(agent_id, "failed", source="stage-ws")
    res = client.get("/api/inbox")
    assert "jobs_failed" not in {i["key"] for i in res.json()["items"]}
    assert "smoke test" not in res.text


def test_a_failed_release_into_a_removed_workspace_is_not_listed(client):
    _promotion(_agent(), "failed", target="gone-ws")
    assert "jobs_failed" not in _items(client)


def test_a_failed_release_of_a_deleted_agent_is_not_counted(client):
    _prod()
    _promotion(_agent("gone", "deleted"), "failed")
    assert "jobs_failed" not in _items(client)


def test_a_release_waiting_for_review_names_its_agent_and_opens_itself(client):
    _prod()
    with SessionLocal() as db:
        db.add(Project(id="shop", name="门店", status="active"))
        db.commit()
    first = _promotion(_agent(), "pending", error=None)
    other = _promotion(_agent("policy-helper", project="shop"), "pending", age=2, error=None,
                       project="shop")
    item = _items(client)["promotions_pending"]
    assert (item["count"], item["severity"]) == (2, "action")
    mine, theirs = item["entries"]
    assert (mine["id"], mine["type"], mine["name"]) == (first, "promotion_review", "shop-helper")
    assert mine["to"] == f"/v2/promotions?view=detail&id={first}"
    assert mine["reason"] == "新提示词" and mine["target"] == {"id": "prod-ws", "name": "Prod"}
    assert (theirs["id"], theirs["name"]) == (other, "policy-helper")
    # the inbox is cross-project and the page is not: the link has to say which project
    assert theirs["project"] == {"id": "shop", "name": "门店"}


def test_leftover_network_interfaces_are_a_note_that_says_whose_they_are(client):
    agent_id = _agent("vpc-helper", "deleted")
    _job("agent_eni_release", {"agent_id": agent_id, "profile_id": "np1"},
         error="2 ENI(s) still present after 6 h: eni-0aa1, eni-0bb2 — check them in the EC2 "
               "console before deleting the subnets or security groups")
    body = client.get("/api/inbox").json()
    items = {i["key"]: i for i in body["items"]}
    assert "jobs_failed" not in items
    note = items["network_leftovers"]
    assert (note["severity"], note["count"]) == ("info", 1)
    (entry,) = note["entries"]
    assert (entry["name"], entry["resources"]) == ("vpc-helper", ["eni-0aa1", "eni-0bb2"])
    assert entry["to"] == "/v3/network"
    assert body["total"] == 0


# ── an archived project ────────────────────────────────────────────────────────


def _set_status(project: str, status: str) -> None:
    with SessionLocal() as db:
        db.get(Project, project).status = status
        db.commit()


def test_an_archived_project_s_work_waits_until_it_is_unarchived(client):
    """It is read-only, administrators included: nothing of it can be handled."""
    _prod()
    _closing(None, "active")
    _agent("broken", "failed", project="closing", error=ERROR)
    released = _agent("shop", project="closing")
    _promotion(released, "failed", project="closing")
    _promotion(released, "pending", project="closing")
    _job("cost_tags_backfill", {"scope": {"project_id": "closing"}}, project="closing")
    kinds = {"deploys_failed": 1, "promotions_pending": 1, "jobs_failed": 2}

    def counted() -> tuple[dict, int]:
        body = client.get("/api/inbox").json()
        return {i["key"]: i["count"] for i in body["items"] if i["key"] in kinds}, body["total"]

    assert counted() == (kinds, 4)
    _set_status("closing", "archived")
    assert counted() == ({}, 0)
    target = client.get("/api/inbox", headers={"X-Workspace": "prod-ws"}).json()
    assert "jobs_failed" not in {i["key"] for i in target["items"]}
    _set_status("closing", "active")
    assert counted() == (kinds, 4)


# Whose work each job type is. A project's own waits with the project; what serves the whole
# workspace (or the platform) was only started from it, and any other project can retry it.
OWN = {
    "deploy_agent", "promotion_execute", "purge_assistant_conversation", "cost_tags_backfill",
    "project_provision", "project_isolate",
}
SHARED = {
    "coding_runtime_install", "coding_runtime_uninstall", "registry_sync_defaults",
    "storage_provision", "uninstall_system_agent", "bootstrap_workspace",
}
ELSEWHERE = {"project_purge", "agent_eni_release"}  # the tests below


def _job_types(source: str) -> set[str]:
    """The types a module queues: written into `Job(type=…)`, or its `…JOB_TYPE` constants."""
    calls = [node for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Call)
             and isinstance(node.func, ast.Name) and node.func.id == "Job"]
    given = [word.value for call in calls for word in call.keywords if word.arg == "type"]
    found = {value.value for value in given if isinstance(value, ast.Constant)}
    if len(found) < len(given):  # a name
        found |= set(re.findall(r'^\w*JOB_TYPE = "(\w+)"', source, re.M))
    return found


def test_a_job_type_is_found_however_it_is_written():
    assert _job_types('Job(workspace_id=w, type="a")') == {"a"}
    assert _job_types('JOB_TYPE = "b"\ndb.add(Job(type=JOB_TYPE, payload={}))') == {"b"}
    assert _job_types('JOB_TYPE = "b"\nselect(Job).where(Job.type == JOB_TYPE)') == set()


def test_every_job_type_says_whose_work_it_is():
    """A type missing here is listed whatever becomes of the project: nothing is hidden by
    default. Say which it is, and hide it only if it is the project's own."""
    app_dir = Path(__file__).resolve().parents[1] / "app"
    declared = set()
    for path in app_dir.rglob("*.py"):
        if "skill_lab" in path.parts:
            continue  # its jobs are rows of their own table
        declared |= _job_types(path.read_text(encoding="utf-8"))
    assert declared == OWN | SHARED | ELSEWHERE
    # a deploy and a release are read from their own rows, by the agent's / release's project
    assert set(inbox_failures._PROJECT_JOBS) == OWN - {"deploy_agent", "promotion_execute"}


@pytest.mark.parametrize("type_", sorted(SHARED - {"uninstall_system_agent",
                                                   "bootstrap_workspace"}))
def test_work_of_the_workspace_is_listed_whatever_becomes_of_the_project(client, type_):
    """The row names the project it was started in (`project_scope` stamps it), no more."""
    _closing(None, "active")
    payload = {"storage_id": "st1"} if type_ == "storage_provision" else {}
    _job(type_, payload, project="closing", age=3)
    for status in ("active", "archived"):
        _set_status("closing", status)
        (entry,) = _items(client)["jobs_failed"]["entries"]
        # no project: the console must not switch to the archived one before the link opens
        assert (entry["type"], entry["project"]) == (type_, None), status
    _job(type_, payload, "succeeded", error=None)  # started from another project
    assert "jobs_failed" not in _items(client)


def test_a_registry_sync_and_the_coding_runtime_do_not_settle_each_other(client):
    def failed() -> list[str]:
        item = _items(client).get("jobs_failed", {"entries": []})
        return sorted(entry["type"] for entry in item["entries"])

    _job("registry_sync_defaults", {}, age=5)
    _job("coding_runtime_install", {}, age=5)
    assert failed() == ["coding_runtime_install", "registry_sync_defaults"]
    _job("registry_sync_defaults", {}, "succeeded", age=3, error=None)
    assert failed() == ["coding_runtime_install"]
    _job("registry_sync_defaults", {}, age=2)
    _job("coding_runtime_install", {}, "succeeded", age=1, error=None)
    assert failed() == ["registry_sync_defaults"]


def test_a_preset_that_failed_to_uninstall_is_listed_whatever_the_row_names(client):
    _closing(None)
    preset = _agent("architect", "uninstalling", system_key="architect", project=None)
    _job("uninstall_system_agent", {"agent_id": preset}, project="closing")
    assert _items(client)["jobs_failed"]["count"] == 1


@pytest.mark.parametrize("type_", ["registry_sync_later", "something_new"])
def test_a_type_nobody_placed_is_never_hidden(client, type_):
    _closing(None)
    _job(type_, {}, project="closing")
    assert _items(client)["jobs_failed"]["count"] == 1


def test_a_project_s_own_tag_run_waits_and_the_workspace_s_does_not(client):
    _closing(None)
    _job("cost_tags_backfill", {"scope": {"project_id": "closing", "agent_ids": None}},
         project="closing")
    assert "jobs_failed" not in _items(client)
    _job("cost_tags_backfill", {"scope": {"project_id": None, "agent_ids": None},
                                "platform": True}, project=None)
    assert _items(client)["jobs_failed"]["count"] == 1


def _alert(name: str, project: str | None, **kw) -> str:
    """A firing rule; the insert stamps a project, so a workspace rule clears it after."""
    rule = _add(AlertRule(workspace_id=DEFAULT_WORKSPACE_ID, project_id=project or TEST_PROJECT,
                          name=name, **{"kind": "error_rate", "threshold": 0.1,
                                        "state": "firing", **kw}))
    if project is None:
        with SessionLocal() as db:
            db.get(AlertRule, rule).project_id = None
            db.commit()
    return rule


def test_an_archived_project_s_alert_waits_and_the_workspace_s_still_counts(client):
    """It is not read again, and nobody may switch it off: 409 `project.archived`."""
    _closing(None, "active")
    rule = _alert("shop errors", "closing")
    _alert("all spend", None, kind="cost_mtd_usd")
    _alert("other errors", TEST_PROJECT)

    def firing() -> list[str]:
        item = _items(client)["alerts_firing"]
        assert item["count"] == len(item["sample"])
        return sorted(s.split(":")[0] for s in item["sample"])

    assert firing() == ["all spend", "other errors", "shop errors"]
    _set_status("closing", "archived")
    for call in (client.patch(f"/api/alerts/{rule}", json={"enabled": False},
                              headers={"X-Project": "closing"}),
                 client.delete(f"/api/alerts/{rule}", headers={"X-Project": "closing"})):
        assert call.status_code in (404, 409)
    assert firing() == ["all spend", "other errors"]
    assert client.get("/api/inbox").json()["total"] == 2
    _set_status("closing", "active")
    assert firing() == ["all spend", "other errors", "shop errors"]


def test_an_archived_project_hides_no_other_project_s_work_nor_its_own_failed_purge(client):
    _closing(ASKED)
    _agent("broken", "failed", project="closing")
    _agent("other", "failed")
    _job("project_purge", {"project_id": "closing"}, project="closing", workspace=None)
    items = _items(client)
    assert [e["name"] for e in items["deploys_failed"]["entries"]] == ["other"]
    assert [e["type"] for e in items["jobs_failed"]["entries"]] == ["project_purge"]


def test_an_archived_project_s_leftover_interfaces_are_still_worth_knowing(client):
    """Whoever deletes the subnet needs them, whatever became of the project."""
    _closing(None)
    agent = _agent("vpc-helper", "deleted", project="closing")
    _job("agent_eni_release", {"agent_id": agent}, project="closing", error="eni-0aa1")
    assert _items(client)["network_leftovers"]["count"] == 1


# ── what the total means ──────────────────────────────────────────────────────


def test_the_total_leaves_out_notes_and_work_in_progress(client):
    _agent("never-evaluated")
    _agent("broken", "failed", error="RuntimeError: no")
    _add(Workspace(id="new-ws", name="New", account_id="999988887777", region="us-east-1",
                   bootstrap_status="bootstrapping", resources={}))
    body = client.get("/api/inbox").json()
    items = {i["key"]: i for i in body["items"]}
    assert items["agents_unevaluated"]["severity"] == "info"
    assert items["workspaces_bootstrapping"]["severity"] == "info"
    assert "workspaces_attention" not in items
    assert body["total"] == 1


# ── who may read it ───────────────────────────────────────────────────────────


def test_a_member_reads_neither_the_inbox_nor_a_hidden_agents_reason(admin, ada, bob):
    (ada_id, ada_client), (_, bob_client) = ada, bob
    _agent("ada-secret", "failed", created_by=ada_id, error=ERROR)
    _isolate()
    _prod()
    _closing(ASKED)
    _job("project_purge", {"project_id": "closing"}, project="closing", workspace=None)
    _promotion(_agent("ada-release", created_by=ada_id), "failed")
    seen = admin.get("/api/inbox").text
    assert all(name in seen for name in ("ada-secret", "ada-release", "门店项目"))
    for client in (ada_client, bob_client):
        res = client.get("/api/inbox")
        assert res.status_code == 403
        assert not any(name in res.text for name in ("ada-", "门店项目"))
    (own,) = [a for a in ada_client.get("/api/agents").json()["agents"]
              if a["name"] == "ada-secret"]
    assert own["error_summary"] == "Role validation failed for '…'"
    listed = bob_client.get("/api/agents")
    assert listed.json()["agents"] == []
    assert "ada-secret" not in listed.text and "Role validation" not in listed.text


def test_no_secret_or_address_reaches_the_inbox(client):
    url = "https://mcpuser:hunter2-pass@tools.internal.example.com/mcp"
    error = f"RuntimeError: {'x' * 30} {url} at 10.0.12.7 token=abc123"
    _agent("leaky", "failed", error=error,
           spec={"name": "leaky", "tools": [{"type": "mcp", "name": "t", "config": {"url": url}}]})
    _job("registry_sync_defaults", {}, error=error)
    for path in ("/api/inbox", "/api/agents"):
        text = client.get(path).text
        assert "hunter2" not in text and "mcpuser" not in text
    text = client.get("/api/inbox").text
    assert not any(part in text for part in ("10.0.12.7", "internal.example", "abc123"))
    with SessionLocal() as db:
        assert db.scalar(select(Agent.error)) == error  # the detail page keeps the whole error
