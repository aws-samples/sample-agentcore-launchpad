"""An MCP record's user name and password: hidden in the registry and in what the create
page and the assistant take from it, and still deployed. Through the real routes."""

import copy
import json

import pytest

import app.routers.agents as agents_router
import app.routers.registry as registry_router
from app.core.db import SessionLocal
from app.core.errors import NotFoundError
from app.models.ledger import Agent
from app.services import registry_console
from tests.conftest import set_default_resources, ws_ctx

PW = "FAKEPW77"
HOST = "mcp.example.test"
URL = f"https://mcpuser:{PW}@{HOST}/mcp"
SHOWN = f"https://***@{HOST}/mcp"
ODD = f"https://u:p'{PW}@odd.example.test/mcp"
SPEC = {"name": "url-agent", "method": "zip_runtime", "system_prompt": "x"}


class Registry:
    """What `services/agentcore/registry` keeps, in memory."""

    def __init__(self):
        self.records: dict[str, dict] = {}

    def add(self, name, url, *, status="APPROVED", kind="MCP", description=None):
        rid = f"rec-{name}"
        self.records[rid] = {
            "recordId": rid, "name": name, "status": status, "recordVersion": "1.0.0",
            "descriptorType": kind, "description": description or f"remote MCP server · {url}",
            "descriptors": registry_console.reg.build_mcp_descriptors(
                target=name, description=f"see {url}", gateway_url=url,
                tools=[{"name": "t", "description": f"calls {url}"}]),
        }
        return rid

    def url(self, rid):
        return registry_console.mcp_record_url(self.records[rid])


@pytest.fixture
def registry(client, monkeypatch):
    set_default_resources({"registry_id": "reg", "artifacts_bucket": "b"})
    registry_router._attachables_cache.clear()
    held, reg = Registry(), registry_console.reg

    def get(_client, _registry, rid):
        if rid not in held.records:
            raise NotFoundError("aws.not_found", "no such record")
        return copy.deepcopy(held.records[rid])

    def upsert(_client, _registry, *, name, description, descriptor_type, descriptors,
               record_version=None):
        rid = f"rec-{name}"
        old = held.records.get(rid, {})
        held.records[rid] = {
            "recordId": rid, "name": name, "status": "DRAFT", "description": description,
            "descriptorType": descriptor_type, "descriptors": descriptors,
            "recordVersion": record_version or old.get("recordVersion", "1.0.0")}
        return held.records[rid], not old

    def listed(_client, _registry, kind=None, status=None):
        return [
            {key: value for key, value in record.items() if key != "descriptors"}
            for record in held.records.values()
            if kind in (None, record["descriptorType"]) and status in (None, record["status"])]

    monkeypatch.setattr(reg, "get_record", get)
    monkeypatch.setattr(reg, "upsert_record", upsert)
    monkeypatch.setattr(reg, "list_records", listed)
    monkeypatch.setattr(reg, "find_record", lambda *a: None)
    monkeypatch.setattr(reg, "wait_record_settled", get)
    monkeypatch.setattr(reg, "list_discoverable_records", lambda c, r, k=None: listed(c, r, k))
    monkeypatch.setattr(registry_console, "registry_control_client", lambda _ws: object())
    monkeypatch.setattr(registry_console, "registry_data_client", lambda _ws: object())
    monkeypatch.setattr(registry_console, "control_client", lambda _ws: object())
    monkeypatch.setattr(registry_console, "_list_live_mcp_gateways", lambda _client: [])
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda job_id: None)
    yield held
    registry_router._attachables_cache.clear()


def _tool_url(agent_id):
    with SessionLocal() as db:
        [tool] = db.get(Agent, agent_id).spec["tools"]
        assert set(tool["config"]) == {"url"}  # stored as before: without the record's id
        return tool["config"]["url"]


def _create(client, config, name="docs", **spec):
    return client.post("/api/agents", json={
        **SPEC, **spec, "tools": [{"type": "mcp", "name": name, "config": config}]})


def _picked(client, name="docs", **query):
    listed = client.get("/api/registry/attachables", params=query)
    assert PW not in listed.text
    return next(server for server in listed.json()["mcp_servers"] if server["name"] == name)


def test_registry_responses_hide_it(client, registry):
    rid, odd = registry.add("docs", URL), registry.add("odd", ODD)
    for path in (f"/api/registry/records/{rid}", f"/api/registry/records/{odd}",
                 "/api/registry/records", "/api/registry/records?type=MCP",
                 "/api/registry/records/discoverable", "/api/registry/attachables"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert "***@" in response.text and PW not in response.text, path
    shown = client.get(f"/api/registry/records/{rid}").json()
    server = json.loads(shown["descriptors"]["mcp"]["server"]["inlineContent"])
    assert server["remotes"][0]["url"] == SHOWN
    assert shown["description"] == f"remote MCP server · {SHOWN}"
    assert registry.url(rid) == URL


def test_a_new_record_keeps_it_in_its_address_only(client, registry):
    created = client.post("/api/registry/records", json={
        "type": "MCP", "name": "fresh", "url": URL})
    assert created.status_code == 201 and PW not in created.text
    assert registry.url("rec-fresh") == URL
    assert registry.records["rec-fresh"]["description"] == f"remote MCP server · {SHOWN}"
    refused = client.post("/api/registry/records", json={
        "type": "MCP", "name": "masked", "url": SHOWN})
    assert (refused.status_code, refused.json()["code"]) == (422, "registry.hidden_credentials")
    assert "rec-masked" not in registry.records


@pytest.mark.parametrize("sent,stored", [
    ({"url": f"https://***@{HOST}/v2/mcp"}, f"https://mcpuser:{PW}@{HOST}/v2/mcp"),
    ({"url": SHOWN, "description": "new"}, URL),
    ({"description": "new"}, URL),
    ({"url": "https://open.example.test/mcp"}, "https://open.example.test/mcp"),
    ({"url": f"https://new:{PW}2@{HOST}/mcp"}, f"https://new:{PW}2@{HOST}/mcp"),
    ({"url": "https://***@attacker.example.test/mcp"}, None),
    ({"url": f"https://attacker.example.test/?x={SHOWN}"}, None),
    ({"url": f"https://***@{HOST}\\@attacker.example.test/mcp"}, None),
])
def test_editing_a_record_keeps_it_or_refuses(client, registry, sent, stored):
    rid = registry.add("docs", URL)
    before = copy.deepcopy(registry.records[rid])
    saved = client.put(f"/api/registry/records/{rid}", json=sent)
    assert PW not in saved.text
    if stored is None:
        assert (saved.status_code, saved.json()["code"]) == (422, "registry.hidden_credentials")
        assert registry.records[rid] == before
    else:
        assert saved.status_code == 200, saved.text
        assert registry.url(rid) == stored
        assert PW not in registry.records[rid]["description"]


def test_an_edit_that_aws_refuses_does_not_answer_with_it(client, registry, monkeypatch, caplog):
    """The complete URL is put back before the call, and AWS quotes what it refuses."""
    from botocore.exceptions import ClientError

    caplog.set_level("INFO")
    rid = registry.add("docs", URL)

    def refuse(*args, descriptors, **kwargs):
        sent = descriptors["mcp"]["server"]["inlineContent"]
        assert PW in sent
        raise ClientError({"Error": {"Code": "ValidationException", "Message": (
            f"1 validation error detected: Value '{sent}' failed to satisfy constraint: "
            "Member must have length less than or equal to 100")}}, "UpdateRegistryRecord")

    monkeypatch.setattr(registry_console.reg, "upsert_record", refuse)
    refused = client.put(f"/api/registry/records/{rid}", json={
        "url": f"https://***@{HOST}/{'a' * 300}"})
    assert refused.status_code == 400 and "failed to satisfy" in refused.json()["message"]
    assert "UpdateRegistryRecord" in caplog.text
    assert PW not in refused.text and PW not in caplog.text


@pytest.mark.parametrize("send_record_id", [True, False])
@pytest.mark.parametrize("method", ["zip_runtime", "harness", "container"])
def test_an_agent_is_created_from_the_picked_server(client, registry, method, send_record_id):
    """Without ``record_id``: a create page that was loaded before the upgrade."""
    registry.add("other", URL.replace(HOST, "other.example.test"))
    registry.add("docs", URL)
    server = _picked(client)
    assert server["url"] == SHOWN
    config = {"url": server["url"]}
    if send_record_id:
        config["record_id"] = server["record_id"]
    created = _create(client, config, method=method)
    assert created.status_code == 202, created.text
    assert PW not in created.text
    assert _tool_url(created.json()["agent"]["id"]) == URL


@pytest.mark.parametrize("url", [URL, "https://open.example.test/mcp", ODD])
def test_a_complete_address_is_still_accepted_without_a_look_at_the_registry(
    client, registry, monkeypatch, url
):
    monkeypatch.setattr(registry_console.reg, "get_record", lambda *a: pytest.fail("not needed"))
    monkeypatch.setattr(registry_console.reg, "list_records", lambda *a: pytest.fail("not needed"))
    created = _create(client, {"url": url})
    assert created.status_code == 202, created.text
    assert _tool_url(created.json()["agent"]["id"]) == url


@pytest.mark.parametrize("change", [
    {"record_id": "rec-other"}, {"record_id": "rec-draft"}, {"record_id": "rec-missing"},
    {"record_id": "rec-skill"}, {"record_id": 7}, {"record_id": ["rec-docs"]},
    {"url": "https://***@attacker.example.test/mcp"},
    {"url": f"https://attacker.example.test/?x={SHOWN}"},
    {"url": f"{SHOWN}/other"},  # a record's address is taken as it is
    {"url": f"https://***@{HOST}\\@attacker.example.test/mcp"},
    {"headers": {"X": SHOWN}},
])
@pytest.mark.parametrize("redeploy", [False, True])
def test_a_records_credentials_go_only_where_the_record_points(
    client, registry, change, redeploy
):
    registry.add("docs", URL)
    registry.add("other", "https://open.example.test/mcp")
    registry.add("draft", URL, status="DRAFT")
    registry.add("skill", URL, kind="AGENT_SKILLS")
    config = {"url": SHOWN, "record_id": "rec-docs", **change}
    if redeploy:
        made = _create(client, {"url": "https://open.example.test/mcp"}, name="mine")
        agent_id = made.json()["agent"]["id"]
        with SessionLocal() as db:
            db.get(Agent, agent_id).status = "active"
            db.commit()
        refused = client.post(f"/api/agents/{agent_id}/redeploy", json={
            **SPEC, "tools": [{"type": "mcp", "name": "docs", "config": config}]})
    else:
        refused = _create(client, config)
    assert (refused.status_code, refused.json()["code"]) == (422, "agent.hidden_credentials")
    assert PW not in refused.text


def test_a_record_the_member_cannot_see_is_not_used(client, registry, monkeypatch):
    rid = registry.add("docs", URL)
    monkeypatch.setattr(registry_router, "_hidden_record_ids", lambda ws, viewer: {rid})
    for config in ({"url": SHOWN, "record_id": rid}, {"url": SHOWN}):
        assert _create(client, config).json()["code"] == "agent.hidden_credentials"


def test_a_redeploy_takes_the_password_the_record_has_now(client, registry):
    registry.add("docs", URL)
    agent_id = _create(client, {"url": SHOWN, "record_id": "rec-docs"}).json()["agent"]["id"]
    registry.add("docs", URL.replace(PW, f"{PW}-new"))
    for config, stored in (
        ({"url": SHOWN}, URL),  # the agent's own
        ({"url": SHOWN, "record_id": "rec-docs"}, URL.replace(PW, f"{PW}-new")),
        ({"url": SHOWN, "record_id": "rec-gone"}, URL.replace(PW, f"{PW}-new")),
    ):
        with SessionLocal() as db:
            db.get(Agent, agent_id).status = "active"
            db.commit()
        saved = client.post(f"/api/agents/{agent_id}/redeploy", json={
            **SPEC, "tools": [{"type": "mcp", "name": "docs", "config": config}]})
        assert saved.status_code == 202, saved.text
        assert _tool_url(agent_id) == stored


def test_the_assistant_shows_it_hidden_and_deploys_it(registry, monkeypatch):
    from app.assistant import proposal, service, tool_catalog
    from app.services import knowledge

    registry.add("docs", URL)
    registry.add("odd", ODD)
    monkeypatch.setattr(tool_catalog, "remote_tool_names", lambda name, url: [f"{name}_t"])
    monkeypatch.setattr(service, "control_client", lambda ws: object())
    monkeypatch.setattr(knowledge, "list_kbs", lambda ws: [])
    monkeypatch.setattr(service, "catalog_evaluators", lambda ws, warnings: [])
    workspace = ws_ctx({"registry_id": "reg", "artifacts_bucket": "b"})
    catalog = service.fetch_catalog(workspace)
    catalog["warnings"] = [*catalog.get("warnings", []), f"cannot read {ODD}"]
    stored = copy.deepcopy(catalog)
    shown = service.shown_catalog(catalog)
    assert catalog == stored  # what a proposal is resolved against
    assert PW not in json.dumps(shown) and PW not in service.catalog_section(shown)
    assert {tool["url"] for tool in shown["tools"]} == {SHOWN, "https://***@odd.example.test/mcp"}
    content, _, errors = proposal.validate({
        "name": "assistant-agent", "system_prompt": "x", "tools": ["mcp:docs"]}, catalog)
    assert content is not None, errors
    [tool] = proposal.to_agent_spec(content, catalog).tools
    assert tool.config == {"url": URL}
