"""User names and passwords in URLs: hidden in what the console shows, exports and logs,
kept in what is deployed, and never replaced by the mask. Through the real routes."""

import copy
import io
import json
import logging
import sys
import types
import zipfile
from unittest.mock import MagicMock

import pytest
import yaml
from fastapi.testclient import TestClient

import app.routers.agents as agents_router
import app.routers.governance as governance_router
import app.routers.identity as identity_router
import app.routers.tools as tools_router
from app.core import url_credentials as uc
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer import pipeline
from app.main import create_app
from app.models.ledger import Agent, Deployment, Job, Promotion, ReleaseBundle
from app.services import policy_guardrails, project_purge
from app.services.workspace import WorkspaceContext
from tests.conftest import TEST_PROJECT, set_default_resources

PW = "FAKEPW77"
HOST = "mcp.example.test"
URL = f"https://mcpuser:{PW}@{HOST}/mcp"
SHOWN = f"https://***@{HOST}/mcp"
TOOLS = [
    {"type": "mcp", "name": "docs", "config": {"url": URL}},
    {"type": "rest", "name": "orders", "config": {"url": f"{URL}/orders?x=1", "method": "GET"}},
    {"type": "mcp", "name": "open", "config": {"url": "https://open.example.test/mcp"}},
]
SPEC = {"name": "url-agent", "method": "zip_runtime", "system_prompt": "Be brief.", "tools": TOOLS}
# full-width symbols that `urlsplit` refuses, quoting the user name and password
UNREADABLE = f"https://u:{PW}：x@idp.example.test"


@pytest.fixture(autouse=True)
def deploys(monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", started.append)
    return started


@pytest.fixture
def server(caplog):
    """The app as under uvicorn: an unhandled error is a 500, and its traceback is logged."""
    caplog.set_level("DEBUG")
    http = TestClient(create_app())

    class Server:
        def __getattr__(self, method):
            def call(path, **kwargs):
                try:
                    return getattr(http, method)(path, **kwargs)
                except Exception:
                    logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
                    return types.SimpleNamespace(status_code=500, text="", json=dict)
            return call

    return Server()


def _stored(agent_id: str) -> dict:
    with SessionLocal() as db:
        return copy.deepcopy(db.get(Agent, agent_id).spec)


def _urls(spec: dict) -> dict[str, str]:
    return {tool["name"]: tool["config"]["url"] for tool in spec["tools"]}


def _activate(agent_id: str) -> None:
    with SessionLocal() as db:
        row = db.get(Agent, agent_id)
        row.status, row.resource_id = "active", "rt-1"
        db.commit()


def _create(client, spec=SPEC) -> str:
    created = client.post("/api/agents", json=spec)
    assert created.status_code == 202, created.text
    assert PW not in created.text
    agent_id = created.json()["agent"]["id"]
    _activate(agent_id)
    return agent_id


def _seed(method: str, spec: dict, name: str = "url-agent") -> str:
    with SessionLocal() as db:
        row = Agent(workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, name=name,
                    method=method, status="active", resource_id="rt-1", version="3",
                    spec={"name": name, "method": method, **spec})
        db.add(row)
        db.commit()
        return row.id


# ── shown and exported ───────────────────────────────────────────────────────


def test_the_agent_views_hide_it_and_the_ledger_keeps_it(client):
    agent_id = _create(client)
    assert _urls(_stored(agent_id))["docs"] == URL  # what a deploy reads
    shown = client.get(f"/api/agents/{agent_id}")
    assert _urls(shown.json()["spec"]) == {
        "docs": SHOWN, "orders": f"{SHOWN}/orders?x=1", "open": "https://open.example.test/mcp"}
    for path in (f"/api/agents/{agent_id}", "/api/agents", f"/api/agents/{agent_id}/snapshots/1"):
        response = client.get(path)
        assert response.status_code == 200 and HOST in response.text and PW not in response.text


def test_a_version_diff_shows_that_only_the_password_changed(client):
    agent_id = _create(client)
    changed = copy.deepcopy(SPEC)
    changed["tools"][0]["config"]["url"] = URL.replace(PW, PW + "-new")
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=changed).status_code == 202
    diff = client.get(f"/api/agents/{agent_id}/snapshots/diff?from_seq=1&to_seq=2")
    [row] = diff.json()["changes"]
    assert row["field"] == "tools" and row["added"][0]["config"]["url"] == SHOWN
    assert PW not in diff.text


@pytest.mark.parametrize("method,field,value", [
    ("zip_runtime", "code_bundle", {"main.py": "x = 1\n", "mcp/client.py": f"url = {URL!r}\n"}),
    ("container", "env", {
        "LAUNCHPAD_MCP_SERVERS": json.dumps({"docs": {"type": "http", "url": URL}}),
        "OTHER": "kept as it is"}),
])
def test_the_places_that_repeat_the_address_hide_it_too(client, method, field, value):
    agent_id = _seed(method, {"tools": TOOLS[:1], field: value})
    response = client.get(f"/api/agents/{agent_id}")
    assert PW not in response.text
    shown = response.json()["spec"][field]
    assert shown == {key: text.replace(f"mcpuser:{PW}", "***") for key, text in value.items()}


def test_the_code_view_hides_it_in_generated_files(client, monkeypatch):
    odd = f"p'q\"{PW}：é"  # ends a URL in a text, and Python and JSON escape it
    url = f"https://u:{odd}@{HOST}/mcp"
    files = {
        "main.py": f"A = {url!r}\nB = {json.dumps(url)}\nC = {URL!r}  # of an older version\n",
        "requirements.txt": "x==1\n",
        "skills/s/SKILL.md": "use https://user:example@host/ for this\n",
    }
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    data = packed.getvalue()
    s3 = MagicMock()
    s3.head_object.return_value = {"ContentLength": len(data)}

    def get(Range, **_):  # noqa: N803 — boto3 kwargs
        start, end = map(int, Range.removeprefix("bytes=").split("-"))
        return {"Body": io.BytesIO(data[start:end + 1])}

    s3.get_object.side_effect = get
    control = MagicMock()
    control.get_agent_runtime.return_value = {"agentRuntimeArtifact": {"codeConfiguration": {
        "code": {"s3": {"bucket": "b", "prefix": "k.zip"}}, "entryPoint": ["main.py"]}}}
    monkeypatch.setattr(agents_router, "control_client", lambda _ws=None: control)
    monkeypatch.setattr(WorkspaceContext, "client", lambda self, service, **kw: s3)
    agent_id = _seed("zip_runtime", {"tools": [
        {"type": "mcp", "name": "docs", "config": {"url": url}}]})
    shown = client.get(f"/api/agents/{agent_id}/source")
    assert shown.status_code == 200, shown.text
    text = {entry["path"]: entry["content"] for entry in shown.json()["files"]}
    assert PW not in shown.text and text["main.py"].count(SHOWN) == 3
    assert text["skills/s/SKILL.md"] == files["skills/s/SKILL.md"]


@pytest.mark.parametrize("url,shown", [
    (URL, SHOWN),
    (f"{URL}?key={PW}#top", f"{SHOWN}?******#top"),
    (f"https://u:{PW}：x@{HOST}/mcp?key=1", f"{SHOWN}?******"),
    (f"https://{HOST}/mcp?", f"https://{HOST}/mcp?"),
])
def test_the_harness_configuration_hides_it(client, monkeypatch, url, shown):
    control = MagicMock()
    control.get_harness.return_value = {"harness": {"harnessVersion": "2", "tools": [
        {"type": "remote_mcp", "name": "docs", "config": {"remoteMcp": {"url": url}}}]}}
    monkeypatch.setattr(agents_router, "control_client", lambda _ws=None: control)
    response = client.get(f"/api/agents/{_seed('harness', {})}/source")
    assert response.status_code == 200, response.text
    [tool] = response.json()["config"]["tools"]
    assert tool["config"]["remoteMcp"]["url"] == shown and PW not in response.text


def test_release_and_project_exports_hide_it(client, monkeypatch, tmp_path):
    monkeypatch.setattr(project_purge, "EXPORT_DIR", tmp_path)
    agent_id = _create(client)
    with SessionLocal() as db:
        spec = db.get(Agent, agent_id).spec
        bundle = ReleaseBundle(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, agent_id=agent_id,
            agent_name="url-agent", method="zip_runtime", digest="d" * 64, spec=spec, artifact={})
        db.add(bundle)
        db.flush()
        promotion = Promotion(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, bundle_id=bundle.id,
            target_workspace_id=DEFAULT_WORKSPACE_ID)
        db.add(promotion)
        # the agent it is compared with differs in the password only
        db.get(Agent, agent_id).spec = json.loads(json.dumps(spec).replace(PW, PW + "-old"))
        db.commit()
        bundle_id, promotion_id = bundle.id, promotion.id

    exported = client.get(f"/api/release-bundles/{bundle_id}/export")
    assert exported.status_code == 200 and PW not in exported.text
    assert _urls(yaml.safe_load(exported.text)["spec"]["agent"])["docs"] == SHOWN

    review = client.get(f"/api/promotions/{promotion_id}")
    assert review.status_code == 200 and PW not in review.text
    assert [row["field"] for row in review.json()["diff"]] == ["tools"]

    resolved = client.get(f"/api/release-bundles/{bundle_id}/resolution"
                          f"?target_workspace_id={DEFAULT_WORKSPACE_ID}")
    assert resolved.status_code == 200 and _urls(resolved.json()["spec"])["docs"] == SHOWN
    assert PW not in resolved.text

    assert client.post(f"/api/projects/{TEST_PROJECT}/export").status_code in (200, 201)
    [archive] = tmp_path.rglob("*.zip")
    with zipfile.ZipFile(archive) as files:
        content = {name: files.read(name).decode() for name in files.namelist()}
    assert any(HOST in text for name, text in content.items() if name.endswith(".jsonl"))
    assert [name for name, text in content.items() if PW in text] == []


def test_a_deploy_error_that_quotes_the_address_hides_it(client, monkeypatch, caplog):
    agent_id = _create(client)

    def refuse(ctx, agent):
        ctx.log(f"connecting to {URL}")
        raise RuntimeError(f"ValidationException: Value '{URL}' failed to satisfy constraint")

    monkeypatch.setitem(pipeline._METHODS["zip_runtime"], "generate", refuse)
    with SessionLocal() as db:
        deployment = db.query(Deployment).filter(Deployment.agent_id == agent_id).one()
        job_id = deployment.job_id
    pipeline.execute_deploy_job(job_id)
    with SessionLocal() as db:
        job, agent = db.get(Job, job_id), db.get(Agent, agent_id)
        assert job.status == "failed" and SHOWN in job.log and SHOWN in agent.error
        assert not any(PW in str(kept) for kept in (
            job.log, job.error, agent.error, db.query(Deployment).one().stages))
    assert PW not in caplog.text


# ── saved again ──────────────────────────────────────────────────────────────


def test_saving_what_was_shown_keeps_the_stored_one(client):
    agent_id = _create(client)
    before = _urls(_stored(agent_id))
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    edited["system_prompt"] = "Be verbose."
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert saved.status_code == 202, saved.text
    assert _urls(_stored(agent_id)) == before and PW not in saved.text
    assert _stored(agent_id)["system_prompt"] == "Be verbose."


@pytest.mark.parametrize("url,stored", [
    (f"https://***@{HOST}/other/path?y=2", f"https://mcpuser:{PW}@{HOST}/other/path?y=2"),
    (f"https://new:{PW}2@{HOST}/mcp", f"https://new:{PW}2@{HOST}/mcp"),  # typed anew
    (f"https://{HOST}/mcp", f"https://{HOST}/mcp"),  # removed on purpose
])
def test_an_address_edited_on_the_same_server(client, url, stored):
    agent_id = _create(client, {**SPEC, "tools": TOOLS[:1]})
    edited = {**SPEC, "tools": [{"type": "mcp", "name": "renamed", "config": {"url": url}}]}
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert saved.status_code == 202, saved.text
    assert _urls(_stored(agent_id)) == {"renamed": stored}


@pytest.mark.parametrize("url", [
    "https://***@attacker.example.test/mcp", f"http://***@{HOST}/mcp",
    f"https://***@{HOST}:8443/mcp", f"https://***@{HOST}.attacker.example.test/mcp",
])
def test_a_hidden_one_never_goes_to_another_server(client, url):
    agent_id = _create(client)
    before = _stored(agent_id)
    edited = {**SPEC, "tools": [{"type": "mcp", "name": "docs", "config": {"url": url}}]}
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert (refused.status_code, refused.json()["code"]) == (422, "agent.hidden_credentials")
    assert PW not in refused.text and _stored(agent_id) == before


def test_two_users_of_one_server_are_told_apart_by_tool(client):
    second = {"type": "mcp", "name": "second", "config": {"url": f"https://b:{PW}b@{HOST}/mcp"}}
    agent_id = _create(client, {**SPEC, "tools": [TOOLS[0], second]})
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    edited["tools"].reverse()
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=edited).status_code == 202
    assert _urls(_stored(agent_id)) == {"docs": URL, "second": second["config"]["url"]}
    _activate(agent_id)
    edited["tools"][0]["name"] = "third"  # either could be meant
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert refused.json()["code"] == "agent.hidden_credentials"


def test_a_new_agent_cannot_be_made_from_a_hidden_one(client):
    refused = client.post("/api/agents", json={**SPEC, "tools": [
        {"type": "mcp", "name": "docs", "config": {"url": SHOWN}}]})
    assert (refused.status_code, refused.json()["code"]) == (422, "agent.hidden_credentials")


def test_the_mcp_servers_of_a_container_agent_can_be_edited(client):
    servers = {"docs": {"type": "http", "url": URL}}
    env = {"LAUNCHPAD_MCP_SERVERS": json.dumps(servers)}
    agent_id = _create(client, {**SPEC, "method": "container", "tools": [], "env": env})
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    shown = json.loads(edited["env"]["LAUNCHPAD_MCP_SERVERS"])
    assert shown["docs"]["url"] == SHOWN
    shown["more"] = {"type": "http", "url": "https://open.example.test/mcp"}
    edited["env"]["LAUNCHPAD_MCP_SERVERS"] = json.dumps(shown, indent=2)
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert saved.status_code == 202, saved.text
    kept = json.loads(_stored(agent_id)["env"]["LAUNCHPAD_MCP_SERVERS"])
    assert kept == {**servers, "more": shown["more"]}


@pytest.mark.parametrize("odd", ["a'b", 'a"b', "a b", "a\\b", "a<b>", "a@b", "a：b"])
def test_any_password_is_hidden_and_restored(odd):
    from app.schemas.agent import AgentSpec

    url = f"https://u:{odd}@{HOST}/mcp"
    stored = {"tools": [{"type": "mcp", "name": "docs", "config": {"url": url}}],
              "code_bundle": {"main.py": f"url = {url!r}\n"}}
    shown = uc.mask_spec(stored)
    assert odd not in json.dumps(shown, ensure_ascii=False)
    spec = AgentSpec(name="url-agent", method="zip_runtime", system_prompt="x", **shown)
    restored = uc.restore_spec(spec, stored)
    assert restored.tools[0].config["url"] == url
    assert restored.code_bundle == stored["code_bundle"]


def test_masking_a_long_text_is_fast():
    import time

    for text in ("://" + "a" * 500_000, "://a" * 100_000, "a@" * 250_000, "://" + "@" * 300_000):
        started = time.monotonic()
        uc.mask_text(text)
        assert time.monotonic() - started < 2


# ── a URL that cannot be read ────────────────────────────────────────────────


def _sso(server, monkeypatch, url):
    return server.post("/api/admin/sso/providers", json={"name": "idp", "issuer": url})


def _browser(server, monkeypatch, url):
    monkeypatch.setattr(tools_router, "_assert_browser_demo_available", lambda ws: None)
    return server.post("/api/demos/browser", json={"url": url})


def _guardrail(server, monkeypatch, url):
    engine = {"policyEngineArn": "arn:e", "policyEngineId": "e"}
    monkeypatch.setattr(governance_router, "control_client", lambda _ws: MagicMock())
    monkeypatch.setattr("app.services.governance._require_managed", lambda c, g: {})
    monkeypatch.setattr("app.services.governance._assert_shared_for_mutation", lambda *a: None)
    monkeypatch.setattr(policy_guardrails, "_provider_engine", lambda c, g: engine)
    monkeypatch.setattr(policy_guardrails.policy_api, "policy_engine_providers", lambda e: {})
    return server.put("/api/governance/gateways/gw-1/guardrail-providers/CheckPoint",
                      json={"api_key": "k", "url": url})


def _connection(server, monkeypatch, fields, obo=True):
    control = MagicMock()
    control.list_oauth2_credential_providers.return_value = {"credentialProviders": []}
    control.get_oauth2_credential_provider.side_effect = identity_router.connections.ClientError(
        {"Error": {"Code": "ResourceNotFoundException"}}, "Get")
    monkeypatch.setattr(identity_router, "control_client", lambda _ws: control)
    return server.post("/api/identity/connections/oauth2", json={
        "name": "team-idp", "client_id": "c", "client_secret": "s", **fields,
        **({"obo": {"grant_type": "TOKEN_EXCHANGE"}} if obo else {})})


def _obo_discovery(server, monkeypatch, url):
    return _connection(server, monkeypatch, {
        "discovery_url": f"{url}/.well-known/openid-configuration"})


def _obo_token(server, monkeypatch, url):
    return _connection(server, monkeypatch, {
        "issuer": "https://idp.example.test", "token_endpoint": f"{url}/token",
        "authorization_endpoint": "https://idp.example.test/authorize"})


def _inbound(server, monkeypatch, url):
    return server.put("/api/identity/inbound-auth/default", json={"mode": "jwt", "jwt": {
        "discovery_url": f"{url}/.well-known/openid-configuration", "allowed_clients": ["c"]}})


@pytest.mark.parametrize("submit,status,code", [
    (_sso, 400, "sso.invalid_url"),
    (_browser, 400, "tools.url_blocked"),
    (_guardrail, 422, "governance.guardrail_provider_url_invalid"),
    (_obo_discovery, 422, "identity.invalid_url"),
    (_obo_token, 422, "identity.invalid_url"),
    (_inbound, 422, "identity.discovery_unreachable"),
])
@pytest.mark.parametrize("url", [UNREADABLE, f"https://u:{PW}[@idp.example.test"])
def test_an_unreadable_url_is_refused_without_its_password(
    server, monkeypatch, caplog, submit, status, code, url
):
    refused = submit(server, monkeypatch, url)
    assert PW not in caplog.text
    assert (refused.status_code, refused.json().get("code")) == (status, code), refused.text
    assert PW not in refused.text


def test_a_connection_with_an_unreadable_issuer_does_not_break_the_list(
    server, monkeypatch, caplog
):
    set_default_resources({})
    control = MagicMock()
    control.list_oauth2_credential_providers.return_value = {
        "credentialProviders": [{"name": "odd"}, {"name": "fine"}]}
    control.get_oauth2_credential_provider.side_effect = lambda name: {
        "credentialProviderVendor": "CustomOauth2", "oauth2ProviderConfigOutput": {
            "customOauth2ProviderConfig": {"oauthDiscovery": {"authorizationServerMetadata": {
                "issuer": UNREADABLE if name == "odd" else "https://idp.example.test"}}}}}
    monkeypatch.setattr(identity_router, "control_client", lambda _ws: control)
    listed = server.get("/api/identity/connections/oidc-sources")
    assert PW not in caplog.text and PW not in listed.text
    assert listed.status_code == 200
    assert [source["name"] for source in listed.json()["sources"]] == ["fine"]


def test_an_unexpected_discovery_failure_is_logged_without_the_url(server, monkeypatch, caplog):
    def fail(url, timeout):
        raise RuntimeError(f"cannot read {url}")

    monkeypatch.setattr("app.services.inbound_auth.fetch_public_json", fail)
    refused = _inbound(server, monkeypatch, f"https://u:{PW}@idp.example.test/tenant-path")
    assert (refused.status_code, refused.json()["code"]) == (
        422, "identity.discovery_unreachable")
    assert "discovery fetch from idp.example.test failed: RuntimeError" in caplog.text
    assert "tenant-path" not in caplog.text
    assert PW not in caplog.text and PW not in refused.text


def test_a_failed_page_load_is_logged_without_the_password(server, monkeypatch, caplog):
    monkeypatch.setattr(tools_router, "_assert_browser_demo_available", lambda ws: None)
    monkeypatch.setattr(tools_router, "_validate_demo_url", lambda url: None)
    monkeypatch.setattr(tools_router, "_resolve_browser_demo_configuration",
                        lambda req, ws: ("aws.browser.v1", None))
    client, playwright = MagicMock(), MagicMock()
    client.return_value.generate_ws_headers.return_value = ("ws://x", {})
    url = f"https://u:{PW}@site.example.test/"
    browser = playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value
    page = MagicMock()
    page.goto.side_effect = RuntimeError(f"Page.goto: net::ERR_FAILED at {url}")
    browser.contexts = [MagicMock(pages=[page])]
    monkeypatch.setattr("bedrock_agentcore.tools.BrowserClient", client)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api",
                        types.SimpleNamespace(sync_playwright=playwright))
    failed = server.post("/api/demos/browser", json={"url": url})
    assert failed.status_code == 500
    assert "ERR_FAILED at https://***@site.example.test/" in caplog.text
    assert PW not in caplog.text
