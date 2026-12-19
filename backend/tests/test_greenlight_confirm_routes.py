"""Who may confirm a Greenlight change (decision 4 of the review): by the conversation's
scope, behind the route's ``perm:project.use``.

* a managed gateway is workspace-shared: ``infra`` — the project's ``project.write``
  while the workspace holds one project, an administrator once it holds several, so
  one project's writer cannot change the gateway another project runs on;
* the refund lab's gateway is bound to the lab project: that project's
  ``project.write``, so a learner needs no administrator account.

Hermetic: the change runs nothing (``changes.confirm`` is stubbed), no AWS.
"""

from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.greenlight_steward import binding, changes, routers, scopes, service
from app.models.greenlight import GreenlightChange, GreenlightConversation
from tests.conftest import TEST_PROJECT
from tests.test_project_gateway import _member_role
from tests.test_project_scope import _project
from tests.test_route_policy import gated_app, member_session  # noqa: F401

SCOPE = scopes.GreenlightScope(
    kind="gateway", key="gw-abcdefghij", account="123456789012", region="us-east-1",
    gateway_id="gw-abcdefghij", engine_id="eng-1234567890",
    results_bucket="launchpad-artifacts-123456789012-us-east-1",
    results_prefix="greenlight/gw-abcdefghij/",
)


@pytest.fixture
def greenlight(monkeypatch, member_session):  # noqa: F811
    cfg = binding.StewardConfig(plugin_dir="/opt/greenlight")
    monkeypatch.setattr(binding, "config", lambda: cfg)
    monkeypatch.setattr(binding, "plugin_check", lambda c: {
        "installed": True, "version": binding.PLUGIN_VERSION, "verified": True,
        "usable": True, "reason": None})
    steward = binding.Steward(scope=SCOPE, config=cfg)
    monkeypatch.setattr(service, "conversation_steward", lambda ws, project, row: steward)
    confirmed = []

    def fake_confirm(db, st, change_id, principal, username, code):
        confirmed.append(change_id)
        return db.get(GreenlightChange, change_id)

    monkeypatch.setattr(changes, "confirm", fake_confirm)
    return SimpleNamespace(client=member_session, confirmed=confirmed)


def _member_principal() -> str:
    db = SessionLocal()
    try:
        uid = db.execute(text("SELECT id FROM users WHERE username_key = 'qa-user'")).scalar_one()
    finally:
        db.close()
    return f"user:{uid}"


def _change(project: str, scope_kind: str) -> str:
    db = SessionLocal()
    try:
        with project_context(project):
            conv = GreenlightConversation(
                workspace_id="default", owner="qa-user", owner_principal=_member_principal(),
                harness_session_id="s" * 40, transcript=[], scope_kind=scope_kind,
                scope_ref=SCOPE.gateway_id if scope_kind == "gateway" else "",
            )
            db.add(conv)
            db.commit()
            row = GreenlightChange(workspace_id="default", conversation_id=conv.id,
                                   owner_principal=conv.owner_principal, kind="enforce",
                                   argv=["sh", "scripts/run", "agentcore.deploy", "apply"],
                                   code="ABCDEF")
            db.add(row)
            db.commit()
            return row.id
    finally:
        db.close()


def _confirm(client, change_id: str, project: str):
    return client.post(f"/api/greenlight-steward/changes/{change_id}/confirm",
                       json={"code": "ABCDEF"}, headers={"X-Project": project})


def test_a_gateway_change_in_a_one_project_workspace_takes_the_projects_write(greenlight):
    _member_role(TEST_PROJECT)
    change = _change(TEST_PROJECT, "gateway")
    r = _confirm(greenlight.client, change, TEST_PROJECT)
    assert r.status_code == 200, r.text
    assert greenlight.confirmed == [change]


def test_a_gateway_change_without_project_write_is_403(greenlight):
    # `sme` participates (project.use) but does not write
    _member_role(TEST_PROJECT, "sme")
    change = _change(TEST_PROJECT, "gateway")
    r = _confirm(greenlight.client, change, TEST_PROJECT)
    assert r.status_code == 403, r.text
    assert greenlight.confirmed == []


def test_another_projects_writer_cannot_confirm_a_shared_gateway_change(greenlight):
    # two projects share the workspace's gateway: only an administrator changes it
    _project("alpha")
    _member_role("alpha")
    change = _change("alpha", "gateway")
    r = _confirm(greenlight.client, change, "alpha")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "auth.infra_admin_required"
    assert greenlight.confirmed == []


def test_the_refund_labs_writer_confirms_without_being_an_administrator(greenlight):
    _project("alpha")  # several projects: infra would be administrator-only
    _member_role("alpha")
    change = _change("alpha", "refund_lab")
    r = _confirm(greenlight.client, change, "alpha")
    assert r.status_code == 200, r.text
    assert greenlight.confirmed == [change]


def test_the_refund_labs_participant_without_write_is_403(greenlight):
    _project("alpha")
    _member_role("alpha", "sme")
    change = _change("alpha", "refund_lab")
    r = _confirm(greenlight.client, change, "alpha")
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "auth.permission_required"
    assert greenlight.confirmed == []


def test_the_route_is_project_use_and_the_handler_decides():
    from app.core.route_policy import PERM_PROJECT_USE, ROUTE_POLICY

    key = ("POST", "/api/greenlight-steward/changes/{change_id}/confirm")
    assert ROUTE_POLICY[key] == PERM_PROJECT_USE
    assert callable(routers.authorize_confirm)


def test_a_refused_confirmation_reads_nothing_from_aws(greenlight, monkeypatch):
    """Review N8: the permission check runs before the scope's live GetGateway."""
    calls = []
    monkeypatch.setattr(service, "conversation_steward",
                        lambda *a, **k: calls.append(a) or pytest.fail("read the gateway"))
    _project("alpha")
    _member_role("alpha")
    change = _change("alpha", "gateway")
    assert _confirm(greenlight.client, change, "alpha").status_code == 403
    assert calls == []
