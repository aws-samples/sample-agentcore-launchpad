"""No `GET` route answers with the user name and password of a stored URL, or with the
provider key of an agent from the retired Studio canvas.

Rows of every kind that can hold or quote one are put into the ledger and the registry, as an
earlier version left them, and every route is read. The routes that must show the URL are
named, so the sweep cannot pass because nothing was there."""

import json
import re
import socket

import pytest
from fastapi.testclient import TestClient

from app.core.db import SessionLocal
from app.models.assistant import AssistantConversation, AssistantProposal
from app.models.ledger import Agent, Deployment, Job, Promotion, ReleaseBundle
from app.optimization.models import Experiment, RuntimeCanary
from app.services import aws_clients, snapshots
from tests.conftest import TEST_PROJECT
from tests.test_registry_url_credentials import registry  # noqa: F401 — a fixture

PW = "FAKEPW77"
KEY = "sk-fake-node-key"
HOST = "mcp.example.test"
URL = f"https://mcpuser:{PW}@{HOST}/mcp"
ODD = f"https://u:q'{PW}@odd.example.test/a"  # a quote ends a URL in most texts
DB = f"postgres://u:{PW}@db.example.test/x"
ERROR = f"ValidationException: Value '{URL}' and \"{DB}\" and '{ODD}' failed"
ROW = {"workspace_id": "default", "project_id": TEST_PROJECT}

# Read before anything else would be: they ask the network or the machine's package manager.
SKIPPED = re.compile(r"/stream|/events|/capabilities$|/system-update")

SHOWN = {
    "/api/agents", "/api/agents/a-harness", "/api/agents/a-zip", "/api/agents/a-studio",
    "/api/agents/a-container", "/api/agents/a-byoc", "/api/agents/a-zip/snapshots/1",
    "/api/agents/a-studio/snapshots/diff?from_seq=1&to_seq=2",
    "/api/jobs/j-harness", "/api/jobs/j-promotion", "/api/inbox",
    "/api/promotions", "/api/promotions/p1", "/api/promotions/p1/plan",
    "/api/promotions/p1/execution", "/api/release-bundles/b1/export",
    "/api/release-bundles/b1/resolution?target_workspace_id=default",
    "/api/runtime-canaries", "/api/runtime-canaries/c1", "/api/runtime-canaries/c2",
    "/api/release-bundles/b2/export",
    "/api/release-bundles/b2/resolution?target_workspace_id=default", "/api/experiments",
    "/api/experiments/e1", "/api/registry/records", "/api/registry/records/rec-docs",
    "/api/registry/records/discoverable", "/api/registry/attachables",
    "/api/assistant/architect/conversations/cv1",
}


def _spec(name, method, **fields):
    return {
        "name": name, "method": method, "model_id": "m", "system_prompt": "hi",
        "env": {"DATABASE": DB}, "tools": [
            {"type": "mcp", "name": "docs", "config": {"url": URL, "headers": {"X-Next": URL}}},
            {"type": "rest", "name": "odd", "config": {"url": ODD}}],
        **fields}


SPECS = {
    "harness": _spec("n-harness", "harness"),
    "zip": _spec("n-zip", "zip_runtime", code_bundle={"main.py": f"a = {URL!r}\nb = {ODD!r}\n"}),
    "container": _spec("n-container", "container", env={"LAUNCHPAD_MCP_SERVERS": json.dumps(
        {"docs": {"url": URL}, "local": {"command": "x", "args": [DB], "env": {"A": ODD}}})}),
    "byoc": _spec("n-byoc", "byoc"),
    "studio": {"name": "n-studio", "method": "studio", "system_prompt": "x", "tools": [],
               "env": {"OPENAI_API_KEY": KEY},
               "code": f'x("{URL}")\ny("{ODD}")\n',
               "studio_flow": {"nodes": [{"id": "1", "data": {"url": URL, "env": {"D": DB}}},
                                         {"id": "2", "data": {"url": ODD, "apiKey": KEY}}],
                               "edges": []}},
}
CATALOG = {
    "tools": [{"key": "mcp:docs", "kind": "mcp", "name": "docs", "url": URL,
               "record_id": "rec-docs", "attachable": True,
               "description": f"remote MCP server · {URL}"}],
    "warnings": [f"runtime tools unavailable: {ERROR}"], "skills": [], "knowledge_bases": [],
    "resources": {}}


def _seed():
    failed = [{"name": "deploy", "status": "failed", "detail": ERROR}]
    log = json.dumps({"stage": "deploy", "level": "error", "msg": ERROR})
    with SessionLocal() as db:
        for key, spec in SPECS.items():
            agent = Agent(id=f"a-{key}", name=spec["name"], method=spec["method"], spec=spec,
                          status="active", resource_id=f"r-{key}", version="2", error=ERROR, **ROW)
            db.add(agent)
            db.flush()
            snapshots.record_snapshot(db, agent)
            agent.spec = json.loads(json.dumps(spec).replace("/mcp", "/mcp2"))
            snapshots.record_snapshot(db, agent)
            db.add(Job(id=f"j-{key}", type="deploy", status="failed", error=ERROR, log=log,
                       payload={"agent_id": agent.id, "note": URL}, workspace_id="default"))
            db.flush()
            db.add(Deployment(id=f"d-{key}", agent_id=agent.id, job_id=f"j-{key}",
                              status="failed", stages=failed, workspace_id="default"))
        db.add(ReleaseBundle(id="b1", agent_id="a-zip", agent_name="n-zip", method="zip_runtime",
                             digest="d" * 64, spec=SPECS["zip"], artifact={}, **ROW))
        db.flush()
        db.add(ReleaseBundle(id="b2", agent_id="a-studio", agent_name="n-studio", method="studio",
                             digest="e" * 64, spec=SPECS["studio"], artifact={}, **ROW))
        db.flush()
        db.add(Promotion(id="p2", bundle_id="b2", target_workspace_id="default",
                         status="pending", **ROW))
        db.add(Job(id="j-promotion", type="promotion", status="failed", error=ERROR,
                   log=log,
                   payload={"promotion_id": "p1"}, workspace_id="default"))
        db.flush()
        db.add(Promotion(id="p1", bundle_id="b1", target_workspace_id="default", status="failed",
                         error=ERROR, job_id="j-promotion", stages=failed, **ROW))
        subject = {"champion_agent_id": "a-zip", "champion_agent_name": "n-zip",
                   "challenger_agent_id": "a-zip", "challenger_agent_name": "n-zip"}
        db.add(RuntimeCanary(id="c1", name="c", error=ERROR, **subject, **ROW, artifacts={
            "edited_spec": SPECS["zip"], "rounds": [{"error": ERROR}]}))
        db.add(RuntimeCanary(
            id="c2", name="c2", champion_agent_id="a-studio", champion_agent_name="n-studio",
            challenger_agent_id="a-studio", challenger_agent_name="n-studio", **ROW,
            artifacts={"edited_spec": SPECS["studio"]}))
        db.add(Experiment(id="e1", name="e", agent_id="a-zip", agent_name="n-zip", error=ERROR,
                          artifacts={"promote": {"edited_spec": SPECS["zip"], "error": ERROR}},
                          **ROW))
        db.add(AssistantConversation(id="cv1", owner="admin", owner_principal="local-operator",
                                     title="t", catalog=CATALOG, **ROW))
        db.flush()
        bindings = {"tools": SPECS["harness"]["tools"],
                    "resources": {"remote_mcp": {"docs": {"url": URL}, "odd": {"url": ODD}}}}
        db.add(AssistantProposal(
            id="pp1", workspace_id="default", conversation_id="cv1", revision=1, source="model",
            status="approved", content={"name": "x", "tools": ["mcp:docs"]}, content_hash="h",
            bindings=bindings, created_by="admin", agent_id="a-harness", job_id="j-harness"))
        db.commit()


@pytest.fixture
def offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("this test makes no connection")

    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(aws_clients, "client", refuse)
    monkeypatch.setattr(aws_clients, "get_session", refuse)


def test_no_get_route_shows_a_stored_user_name_and_password(
    client, registry, offline, caplog  # noqa: F811
):
    caplog.set_level("INFO")
    registry.add("docs", URL)
    registry.add("odd", ODD)
    _seed()
    ids = {
        "agent_id": [f"a-{key}" for key in SPECS], "job_id": [*(f"j-{k}" for k in SPECS),
                                                              "j-promotion"],
        "seq": ["1", "2"], "bundle_id": ["b1", "b2"], "promotion_id": ["p1", "p2"],
        "canary_id": ["c1", "c2"],
        "exp_id": ["e1"], "record_id": ["rec-docs", "rec-odd"], "conversation_id": ["cv1"],
        "project_id": [TEST_PROJECT], "workspace_id": ["default"],
        "deployment_id": ["d-harness"], "revision": ["1"],
    }
    urls = set(SHOWN)
    for path, operations in client.app.openapi()["paths"].items():
        if "get" not in operations or SKIPPED.search(path):
            continue
        names = re.findall(r"{(\w+)}", path)
        for n in range(max((len(ids.get(name, [])) for name in names), default=1) or 1):
            urls.add(re.sub(r"{(\w+)}", lambda m, n=n: (
                values := ids.get(m[1]) or ["x"])[n % len(values)], path))
    http = TestClient(client.app, raise_server_exceptions=False)
    leaks, silent = [], []
    for url in sorted(urls):
        response = http.get(url)
        if PW in response.text or KEY in response.text:
            leaks.append(url)
        # the inbox hides the whole address, not only what is before its "@"
        mark = "Value '…'" if url == "/api/inbox" else "***@"
        if url in SHOWN and (response.status_code != 200 or mark not in response.text):
            silent.append((url, response.status_code))
    assert leaks == []
    assert silent == []
    assert len(urls) > 300
    assert PW not in caplog.text and KEY not in caplog.text


def test_refreshing_the_assistants_catalog_does_not_answer_with_it(client, monkeypatch):
    from app.assistant import preparation, service

    _seed()
    monkeypatch.setattr(preparation, "live_catalog", lambda *args: json.loads(json.dumps(CATALOG)))
    monkeypatch.setattr(service, "restrict_catalog", lambda db, ws, viewer, catalog: catalog)
    refreshed = client.post("/api/assistant/architect/conversations/cv1/catalog")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["catalog"]["tools"][0]["url"] == f"https://***@{HOST}/mcp"
    assert PW not in refreshed.text
    with SessionLocal() as db:  # what a proposal is resolved against
        assert db.get(AssistantConversation, "cv1").catalog["tools"][0]["url"] == URL
