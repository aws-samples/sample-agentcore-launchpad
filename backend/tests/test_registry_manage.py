"""Registry registration + lifecycle management endpoints (console mocked —
the real transitions were probed live: DEPRECATED is terminal, REJECTED can
still be approved, delete works from any settled state)."""

import json
from unittest.mock import Mock

import pytest

import app.routers.registry as registry_router
from app.core.errors import AppError
from app.services.agentcore import registry as reg
from tests.conftest import ws_ctx

RECORD = {
    "recordId": "r-new1", "name": "external-search", "descriptorType": "MCP",
    "status": "DRAFT", "recordVersion": "1.0.0", "descriptors": {},
}


def test_register_mcp_record(client, monkeypatch):
    calls = {}

    def fake_register(_ws, name, description, url):
        calls.update(name=name, url=url)
        return RECORD

    monkeypatch.setattr(registry_router.console, "register_mcp_server", fake_register)
    res = client.post("/api/registry/records", json={
        "type": "MCP", "name": "external-search",
        "description": "team search service", "url": "https://mcp.internal/sse",
    })
    assert res.status_code == 201
    assert res.json()["record_id"] == "r-new1"
    assert calls == {"name": "external-search", "url": "https://mcp.internal/sse"}


def test_register_mcp_requires_url(client):
    res = client.post("/api/registry/records",
                      json={"type": "MCP", "name": "no-url-server"})
    assert res.status_code == 400
    assert res.json()["code"] == "registry.invalid_url"


def test_register_skill_requires_md(client):
    res = client.post("/api/registry/records",
                      json={"type": "AGENT_SKILLS", "name": "empty-skill"})
    assert res.status_code == 400
    assert res.json()["code"] == "registry.skill_md_required"


def test_register_rejects_bad_name(client):
    res = client.post("/api/registry/records",
                      json={"type": "MCP", "name": "Bad Name!", "url": "https://x"})
    assert res.status_code == 422  # pydantic pattern → validation envelope


def test_register_skill_routes_to_console(client, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        registry_router.console, "register_skill",
        lambda _ws, name, description, skill_md, editor: seen.update(name=name, md=skill_md)
        or {**RECORD, "descriptorType": "AGENT_SKILLS", "name": name},
    )
    res = client.post("/api/registry/records", json={
        "type": "AGENT_SKILLS", "name": "report-writer",
        "skill_md": "---\nname: report-writer\n---\n# Report writer",
    })
    assert res.status_code == 201
    assert seen["name"] == "report-writer" and "# Report writer" in seen["md"]


def test_delete_record_endpoint(client, monkeypatch):
    deleted = []
    monkeypatch.setattr(
        registry_router.console, "console_delete",
        lambda _ws, rid, editor: deleted.append(rid),
    )
    res = client.delete("/api/registry/records/r-gone")
    assert res.status_code == 200 and res.json()["deleted"] is True
    assert deleted == ["r-gone"]


def test_reject_action_routes(client, monkeypatch):
    actions = []
    monkeypatch.setattr(
        registry_router.console, "console_action",
        # the route now passes the caller's role explicitly (SE-043)
        lambda _ws, rid, act, is_admin=False: actions.append((rid, act)),
    )
    monkeypatch.setattr(
        registry_router.console, "console_get", lambda _ws, rid: RECORD
    )
    res = client.post("/api/registry/records/r-1/action", json={"action": "reject"})
    assert res.status_code == 200
    assert actions == [("r-1", "reject")]


def test_attachables_endpoint_caches_and_returns(client, monkeypatch):
    calls = []

    def fake_attachables(_ws):
        calls.append(1)
        return {"mcp_servers": [{"name": "deepwiki", "url": "https://mcp.deepwiki.com/mcp",
                                 "gateway": False, "description": "", "record_id": "r1"}],
                "skills": [{"name": "meeting-summarizer", "path": "s3://b/skills/meeting-summarizer/",
                            "description": "", "record_id": "r2"}]}

    monkeypatch.setattr(registry_router.console, "attachable_records", fake_attachables)
    registry_router._attachables_cache.clear()
    first = client.get("/api/registry/attachables").json()
    second = client.get("/api/registry/attachables").json()
    assert first == second
    assert first["mcp_servers"][0]["gateway"] is False
    assert first["skills"][0]["path"].startswith("s3://")
    assert calls == [1]  # second hit served from the 60s cache
    registry_router._attachables_cache.clear()


def test_attachables_parsing_splits_gateway_and_remote(monkeypatch):
    """APPROVED-only sourcing + gateway/remote split on the server URL."""
    import app.services.registry_console as console_mod

    gw_url = "https://gw.example/mcp"
    records = {
        "g1": {"recordId": "g1", "name": "hr-database", "description": "gw target",
               "descriptors": {"mcp": {"server": {"inlineContent":
                   json.dumps({"remotes": [{"url": gw_url}]})}}}},
        "x1": {"recordId": "x1", "name": "deepwiki", "description": "public docs",
               "descriptors": {"mcp": {"server": {"inlineContent":
                   json.dumps({"remotes": [{"url": "https://mcp.deepwiki.com/mcp"}]})}}}},
        "s1": {"recordId": "s1", "name": "meeting-summarizer", "description": "",
               "descriptors": {"agentSkills": {"skillDefinition": {"inlineContent":
                   json.dumps({"path": "s3://b/skills/meeting-summarizer/",
                               "description": "summarize"})}}}},
        "bad": {"recordId": "bad", "name": "broken", "descriptors": {}},
    }
    summaries = [
        {"recordId": rid, "descriptorType": "AGENT_SKILLS" if rid == "s1" else "MCP"}
        for rid in records
    ]
    monkeypatch.setattr(console_mod, "control_client", lambda _ws=None: object())
    monkeypatch.setattr(console_mod, "_registry_id", lambda _ws: "reg")
    monkeypatch.setattr(console_mod.reg, "list_records",
                        lambda c, r, t, s: summaries if s == "APPROVED" else [])
    monkeypatch.setattr(console_mod.reg, "get_record",
                        lambda c, r, rid: records[rid])

    out = console_mod.attachable_records(
        ws_ctx({"gateway_url": gw_url}),
        gateways=[
            {
                "gatewayId": "gw-1",
                "gatewayArn": "arn:gw-1",
                "gatewayUrl": gw_url,
                "name": "launchpad-gw",
                "protocolType": "MCP",
                "authorizerType": "CUSTOM_JWT",
            }
        ]
    )
    by_name = {m["name"]: m for m in out["mcp_servers"]}
    assert by_name["hr-database"]["gateway"] is True
    assert by_name["hr-database"]["gateway_id"] == "gw-1"
    assert by_name["deepwiki"]["gateway"] is False
    assert out["skills"][0]["name"] == "meeting-summarizer"
    assert "broken" not in by_name  # malformed descriptor skipped


def test_mcp_descriptors_without_tools():
    """External servers register without a tool listing — the tools descriptor
    must be omitted entirely, not sent as an empty list."""
    desc = reg.build_mcp_descriptors(
        target="external-search", description="d",
        gateway_url="https://mcp.internal/sse", tools=None,
    )
    assert "tools" not in desc["mcp"]
    server = json.loads(desc["mcp"]["server"]["inlineContent"])
    assert server["remotes"][0]["url"] == "https://mcp.internal/sse"


@pytest.mark.parametrize("failure", [None, "missing", "ambiguous", "unavailable", "external"])
def test_legacy_gateway_catalog_uses_verified_names_without_widening(monkeypatch, failure):
    from copy import deepcopy

    from app.services import registry_console as console

    url = "https://shared.example/mcp"
    records = {
        target: {
            "recordId": target, "name": target, "description": f"Gateway target {target}",
            "descriptors": reg.build_mcp_descriptors(
                target=target, description="", gateway_url=url,
                tools=[{"name": "read"}, {"name": f"{target}___lookup"}],
            ),
        }
        for target in ("hr", "office")
    }
    original = deepcopy(records)
    monkeypatch.setattr(console.reg, "list_records", lambda *args: [
        {"recordId": key, "descriptorType": "MCP"} for key in records
    ])
    monkeypatch.setattr(console.reg, "get_record", lambda c, r, key: records[key])
    names = ["hr___read", "hr___lookup", "office___read", "office___lookup", "secret___write"]
    if failure == "missing":
        names.remove("hr___read")
    if failure == "ambiguous":
        names.append("read")
    discover = Mock(return_value=[{"name": name} for name in names])
    if failure == "unavailable":
        discover.side_effect = AppError("gateway.unauthorized", "denied", status_code=403)
    monkeypatch.setattr(console.mcp_client, "tools_list", discover)
    gateway = {
        "gatewayId": "shared", "gatewayArn": "arn:gateway:shared", "gatewayUrl": url,
        "name": "launchpad-gw", "protocolType": "MCP", "authorizerType": "NONE",
    }
    result = console.attachable_records(
        ws_ctx({"gateway_url": "https://other.example/mcp" if failure == "external" else url}),
        registry_client=object(), registry_id="r", gateways=[gateway],
    )
    by_name = {item["name"]: item for item in result["mcp_servers"]}
    assert all(item["attachable"] for item in by_name.values())
    if failure:
        assert by_name["hr"]["runtime_tools"] is None
    else:
        assert by_name["hr"]["runtime_tools"] == ["hr___lookup", "hr___read"]
        assert by_name["office"]["runtime_tools"] == ["office___lookup", "office___read"]
    if failure == "external":
        discover.assert_not_called()
    else:
        assert discover.call_count == 1
    assert records == original  # read-only normalization, no Registry rewrite
    assert all("secret___write" not in (item["runtime_tools"] or []) for item in by_name.values())


def test_gateway_catalog_preserves_full_names_without_legacy_discovery(monkeypatch):
    from app.services import registry_console as console

    names = ["hr___read", "office___lookup", "x_amz_bedrock_agentcore_search"]
    record = {
        "recordId": "r", "name": "whole-gateway",
        "descriptors": reg.build_mcp_descriptors(
            target="whole-gateway", description="", gateway_url="https://gateway.example/mcp",
            tools=[{"name": name} for name in names],
        ),
    }
    monkeypatch.setattr(console.reg, "list_records", lambda *args: [
        {"recordId": "r", "descriptorType": "MCP"},
    ])
    monkeypatch.setattr(console.reg, "get_record", lambda *args: record)
    discover = Mock(side_effect=AssertionError("fully qualified catalog needs no legacy lookup"))
    monkeypatch.setattr(console.mcp_client, "tools_list", discover)
    result = console.attachable_records(
        ws_ctx(), registry_client=object(), registry_id="registry",
        gateways=[{"gatewayId": "g", "gatewayArn": "arn:g",
                   "gatewayUrl": "https://gateway.example/mcp", "name": "gateway",
                   "protocolType": "MCP", "authorizerType": "NONE"}],
    )
    assert result["mcp_servers"][0]["runtime_tools"] == names
    discover.assert_not_called()
