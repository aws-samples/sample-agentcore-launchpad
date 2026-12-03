"""Registry payload builders, upsert/update wrappers, status transitions, search."""

import json
from unittest.mock import MagicMock

import pytest

from app.services.agentcore import registry as reg

RID = "launchpad-registry-x"


def test_a2a_card_and_descriptors():
    card = reg.build_a2a_card(
        name="hr-assistant", description="HR agent", arn="arn:x", version="2", method="harness"
    )
    assert card["name"] == "hr-assistant" and card["version"] == "2"
    desc = reg.build_a2a_descriptors(card)
    inline = json.loads(desc["a2a"]["agentCard"]["inlineContent"])
    assert inline["url"] == "arn:x"
    assert desc["a2a"]["agentCard"]["schemaVersion"] == reg.A2A_SCHEMA_VERSION


def test_mcp_descriptors_server_json():
    desc = reg.build_mcp_descriptors(
        target="hr-database",
        description="d",
        gateway_url="https://gw/mcp",
        tools=[{"name": "get_employee", "description": "x", "inputSchema": {}}],
    )
    server = json.loads(desc["mcp"]["server"]["inlineContent"])
    assert server["name"] == "io.launchpad/hr-database"
    assert server["remotes"] == [{"type": "streamable-http", "url": "https://gw/mcp"}]
    assert desc["mcp"]["server"]["schemaVersion"] == "2025-07-09"
    tools = json.loads(desc["mcp"]["tools"]["inlineContent"])
    assert tools["tools"][0]["name"] == "get_employee"


def test_skills_descriptors():
    desc = reg.build_skills_descriptors(
        skill_md="---\nname: x\n---\n# X", definition={"name": "x", "path": "s3://b/skills/x/"}
    )
    assert desc["agentSkills"]["skillDefinition"]["schemaVersion"] == "0.1.0"
    assert "# X" in desc["agentSkills"]["skillMd"]["inlineContent"]


def test_wrap_descriptors_for_update_nesting():
    create_style = reg.build_mcp_descriptors(
        target="t", description="d", gateway_url="u", tools=[]
    )
    wrapped = reg.wrap_descriptors_for_update(create_style)
    mcp = wrapped["optionalValue"]["mcpServer"]["optionalValue"]
    assert mcp["data"]["optionalValue"]
    assert "tools" in mcp["additionalData"]["optionalValue"]
    a2a_wrapped = reg.wrap_descriptors_for_update(
        {"a2a": {"agentCard": {"inlineContent": "{}", "schemaVersion": "0.3.0"}}}
    )
    a2a = a2a_wrapped["optionalValue"]["a2aAgentCard"]["optionalValue"]
    assert a2a["data"] == {"optionalValue": "{}"}


def test_ga_descriptor_round_trip():
    cases = [
        (
            "A2A",
            reg.build_a2a_descriptors(
                reg.build_a2a_card(
                    name="a", description="d", arn="arn:x", version="1", method="harness"
                )
            ),
        ),
        (
            "MCP",
            reg.build_mcp_descriptors(
                target="m", description="d", gateway_url="https://mcp", tools=[]
            ),
        ),
        (
            "AGENT_SKILLS",
            reg.build_skills_descriptors(
                skill_md="---\nname: abc\n---\n# A",
                definition={"name": "abc", "path": "s3://bucket/abc"},
            ),
        ),
    ]
    for descriptor_type, descriptors in cases:
        aws_type = {"A2A": "AGENT", "MCP": "MCP", "AGENT_SKILLS": "SKILL"}[
            descriptor_type
        ]
        assert reg.from_ga_descriptors(
            aws_type, reg.to_ga_descriptors(descriptor_type, descriptors)
        ) == descriptors


def test_upsert_creates_and_derives_record_id():
    client = MagicMock()
    client.list_registry_records.return_value = {"registryRecords": []}
    client.create_registry_record.return_value = {
        "recordArn": f"arn:aws:agent-registry:us-west-2:1:registry/{RID}/record/abc123",
        "status": "CREATING",
    }
    record, created = reg.upsert_record(
        client,
        RID,
        name="x",
        description="d",
        descriptor_type="MCP",
        descriptors=reg.build_mcp_descriptors(
            target="x", description="d", gateway_url="https://example.test/mcp", tools=None
        ),
    )
    assert created is True and record["recordId"] == "abc123"
    kwargs = client.create_registry_record.call_args.kwargs
    assert kwargs["recordType"] == "MCP"
    assert kwargs["displayName"] == "x"
    assert kwargs["recordVersion"] == "1.0.0-mcp"
    assert "mcpServer" in kwargs["descriptors"]


def test_upsert_updates_with_wrappers():
    client = MagicMock()
    client.list_registry_records.return_value = {
        "registryRecords": [
            {"name": "x", "recordId": "abc123", "recordType": "MCP"}
        ]
    }
    client.update_registry_record.return_value = {
        "recordId": "abc123",
        "recordType": "MCP",
        "status": "DRAFT",
    }
    _, created = reg.upsert_record(
        client, RID, name="x", description="d", descriptor_type="MCP",
        descriptors={"mcp": {"server": {"schemaVersion": "v", "inlineContent": "{}"}}},
    )
    assert created is False
    kwargs = client.update_registry_record.call_args.kwargs
    assert kwargs["description"] == {"optionalValue": "d"}
    assert kwargs["recordType"] == "MCP"
    assert "optionalValue" in kwargs["descriptors"]


def test_upsert_recreates_a_deprecated_record_under_a_new_version():
    """Live 2026-10-16: sync-defaults updated the DEPRECATED office-facts record and
    AWS refused (terminal state); the sync failed for every default."""
    client = MagicMock()
    client.list_registry_records.return_value = {
        "registryRecords": [
            {"name": "x", "recordId": "old1", "recordType": "MCP",
             "status": "DEPRECATED", "recordVersion": "1.0.0-mcp"},
        ]
    }
    client.create_registry_record.return_value = {
        "recordArn": f"arn:aws:agent-registry:us-west-2:1:registry/{RID}/record/new2",
        "status": "CREATING",
    }
    record, created = reg.upsert_record(
        client, RID, name="x", description="d", descriptor_type="MCP",
        descriptors={"mcp": {"server": {"schemaVersion": "v", "inlineContent": "{}"}}},
    )
    assert created is True and record["recordId"] == "new2"
    client.update_registry_record.assert_not_called()
    assert client.create_registry_record.call_args.kwargs["recordVersion"] == "2.0.0-mcp"


def test_upsert_updates_the_live_record_next_to_a_deprecated_one():
    client = MagicMock()
    client.list_registry_records.return_value = {
        "registryRecords": [
            {"name": "x", "recordId": "old1", "recordType": "MCP",
             "status": "DEPRECATED", "recordVersion": "1.0.0-mcp"},
            {"name": "x", "recordId": "live2", "recordType": "MCP",
             "status": "APPROVED", "recordVersion": "2.0.0-mcp"},
        ]
    }
    client.update_registry_record.return_value = {"recordId": "live2", "recordType": "MCP"}
    _, created = reg.upsert_record(
        client, RID, name="x", description="d", descriptor_type="MCP",
        descriptors={"mcp": {"server": {"schemaVersion": "v", "inlineContent": "{}"}}},
    )
    assert created is False
    assert client.update_registry_record.call_args.kwargs["recordId"] == "live2"
    assert reg.find_record(client, RID, "x", "MCP")["recordId"] == "live2"


def test_status_transitions():
    client = MagicMock()
    reg.submit_record(client, RID, "r1")
    client.submit_registry_record_for_approval.assert_called_once_with(
        registryId=RID, recordId="r1"
    )
    reg.approve_record(client, RID, "r1")
    assert client.update_registry_record_status.call_args.kwargs["status"] == "APPROVED"
    reg.disable_record(client, RID, "r1")
    assert client.update_registry_record_status.call_args.kwargs["status"] == "DEPRECATED"


def test_wait_record_settled():
    client = MagicMock()
    client.get_registry_record.side_effect = [
        {"status": "CREATING"},
        {"status": "DRAFT"},
    ]
    record = reg.wait_record_settled(client, RID, "r1", sleeper=lambda _: None)
    assert record["status"] == "DRAFT"


def test_search_defaults_to_hybrid_within_its_page_limit():
    client = MagicMock()
    client.search_discoverable_registry_records.return_value = {
        "registryRecords": [{"name": "a", "recordType": "AGENT"}], "searchType": "HYBRID"
    }
    out = reg.search_records(client, [RID], "expense")
    assert out["records"][0]["descriptorType"] == "A2A"
    assert out["search_type"] == "HYBRID" and out["truncated"] is False
    kwargs = client.search_discoverable_registry_records.call_args.kwargs
    # HYBRID / SEMANTIC refuse maxResults > 20 (ValidationException); KEYWORD takes 50
    assert kwargs["searchType"] == "HYBRID" and kwargs["maxResults"] == 20
    assert "filters" not in kwargs and "nextToken" not in kwargs
    reg.search_records(client, [RID], "x" * 400, search_type="keyword", descriptor_type="MCP")
    kwargs = client.search_discoverable_registry_records.call_args.kwargs
    assert kwargs["searchType"] == "KEYWORD" and kwargs["maxResults"] == 50
    assert len(kwargs["searchQuery"]) == reg.SEARCH_QUERY_MAX_CHARS
    assert kwargs["filters"] == {"recordType": {"$eq": "MCP"}}
    with pytest.raises(ValueError):
        reg.search_records(client, [RID], "q", search_type="FUZZY")
    with pytest.raises(ValueError):
        reg.search_records(client, [RID], "q", descriptor_type="nope")


def _rec(i):
    return {"name": f"r{i}", "recordType": "MCP"}


def test_search_follows_next_token_through_short_pages():
    client = MagicMock()
    client.search_discoverable_registry_records.side_effect = [
        {"registryRecords": [], "nextToken": "t1", "searchType": "SEMANTIC"},
        {"registryRecords": [_rec(1)], "nextToken": "t2", "searchType": "SEMANTIC"},
        {"registryRecords": [_rec(2)], "searchType": "SEMANTIC"},
    ]
    out = reg.search_records(client, [RID], "q", search_type="SEMANTIC")
    assert [r["name"] for r in out["records"]] == ["r1", "r2"] and not out["truncated"]
    calls = [c.kwargs for c in client.search_discoverable_registry_records.call_args_list]
    assert [c.get("nextToken") for c in calls] == [None, "t1", "t2"]
    # the token is bound to the first page's query / type / filters
    assert all({k: v for k, v in c.items() if k != "nextToken"} == calls[0] for c in calls)


def test_search_stops_at_the_cap_and_says_so():
    client = MagicMock()
    client.search_discoverable_registry_records.side_effect = [
        {"registryRecords": [_rec(i) for i in range(50)], "nextToken": f"t{p}"}
        for p in range(5)
    ]
    out = reg.search_records(client, [RID], "", search_type="KEYWORD", max_results=120)
    assert len(out["records"]) == 120 and out["truncated"] is True
    assert client.search_discoverable_registry_records.call_count == 3
    endless = MagicMock()
    endless.search_discoverable_registry_records.return_value = {
        "registryRecords": [], "nextToken": "t"}
    out = reg.search_records(endless, [RID], "q")
    assert out["records"] == [] and out["truncated"] is True
    assert endless.search_discoverable_registry_records.call_count == reg._SEARCH_PAGES_CAP


def test_search_falls_back_to_keyword_where_semantic_search_is_missing():
    from botocore.exceptions import ClientError

    refused = ClientError(
        {"Error": {"Code": "ValidationException", "Message": "not available"},
         "reason": "UnsupportedInRegion"},
        "SearchDiscoverableRegistryRecords",
    )
    client = MagicMock()
    client.search_discoverable_registry_records.side_effect = [
        refused, {"registryRecords": [_rec(1)], "searchType": "KEYWORD"}]
    out = reg.search_records(client, [RID], "q", search_type="HYBRID")
    assert out["search_type"] == "KEYWORD" and out["requested_search_type"] == "HYBRID"
    calls = [c.kwargs for c in client.search_discoverable_registry_records.call_args_list]
    assert [c["searchType"] for c in calls] == ["HYBRID", "KEYWORD"]
    assert calls[1]["maxResults"] == 50
    other = ClientError(
        {"Error": {"Code": "ValidationException", "Message": "bad"},
         "reason": "FieldValidationFailed"},
        "SearchDiscoverableRegistryRecords",
    )
    client.search_discoverable_registry_records.side_effect = [other]
    with pytest.raises(ClientError):
        reg.search_records(client, [RID], "q")


def test_harness_skills_round_trip():
    """Registry skill prefixes land as skills[{s3:{uri}}] in CreateHarness
    params — the `path` member is a filesystem path and never loads from S3."""
    from app.deployer.harness import build_create_params
    from app.schemas.agent import AgentSpec

    spec = AgentSpec(
        name="skill-agent", method="harness", system_prompt="x",
        skills=["s3://bkt/skills/expense-report-writer/"],
    )
    params = build_create_params(spec, "arn:role", None)
    assert params["skills"] == [{"s3": {"uri": "s3://bkt/skills/expense-report-writer/"}}]


def test_register_stage_log_does_not_claim_a_submit_it_never_made(monkeypatch):
    """Only NEW records are auto-submitted. UpdateRegistryRecord resets an
    existing record to DRAFT and re-approval is a human step, so the refresh
    path must not log "auto-submitted" — that mismatch (log says submitted, AWS
    says DRAFT) reads as a broken status machine to whoever debugs next.
    """
    from types import SimpleNamespace

    import app.deployer.registration as registration

    logs: list[str] = []
    # an ordinary agent: no system_key, so the SE-043 system-skill branch is not taken
    row = SimpleNamespace(id="a1", registry_record_id=None, system_key=None)
    session = MagicMock()
    session.get.return_value = row
    ctx = SimpleNamespace(session=lambda: session, log=logs.append, workspace=object())

    for created, expected in ((True, "auto-submitted"), (False, "DRAFT")):
        logs.clear()
        # Stub arity mirrors the real (agent, workspace) signature — the live
        # us-east-2 deploy failed on exactly this drift going unnoticed.
        monkeypatch.setattr(
            registration, "register_agent_record",
            lambda _row, _ws, created=created: {"record_id": "rec-1", "created": created},
        )
        result = registration.register_stage(ctx, row)
        assert expected in logs[0], logs
        assert ("created" if created else "refreshed") in result.detail
    # the misleading combination must be impossible
    assert "auto-submitted" not in logs[0]


def test_register_stage_skips_only_explicit_registry_unavailability(monkeypatch):
    from types import SimpleNamespace

    import app.deployer.registration as registration
    from app.services.registry_console import RegistryUnavailableError

    logs: list[str] = []
    # an ordinary agent: no system_key, so the SE-043 system-skill branch is not taken
    row = SimpleNamespace(id="a1", registry_record_id=None, system_key=None)
    session = MagicMock()
    session.get.return_value = row
    ctx = SimpleNamespace(session=lambda: session, log=logs.append, workspace=object())
    monkeypatch.setattr(
        registration,
        "register_agent_record",
        lambda _row, _ws: (_ for _ in ()).throw(
            RegistryUnavailableError("blocked by account policy")
        ),
    )

    result = registration.register_stage(ctx, row)

    assert result.skipped is True
    assert "register skipped" in result.detail
    session.commit.assert_not_called()


def test_registry_endpoint_returns_unavailable_envelope(client, monkeypatch):
    import app.services.registry_console as console

    monkeypatch.setattr(
        console,
        "console_list",
        lambda *_args: (_ for _ in ()).throw(
            console.RegistryUnavailableError("blocked by account policy")
        ),
    )

    response = client.get("/api/registry/records")

    assert response.status_code == 503
    assert response.json() == {
        "code": "registry.unavailable",
        "message": "blocked by account policy",
        "detail": {"reason": "blocked by account policy"},
    }


def test_list_records_accepts_ga_type_names():
    """`?type=` takes the platform (`AGENT_SKILLS`) or GA (`skill`) spelling alike."""
    control = MagicMock()
    control.list_registry_records.return_value = {"registryRecords": []}
    for name in ("AGENT_SKILLS", "SKILL", "skill"):
        reg.list_records(control, RID, name)
        assert control.list_registry_records.call_args.kwargs["filters"] == [
            {"name": "recordType", "values": ["SKILL"]}
        ]


def test_list_route_unknown_type_is_422(client, monkeypatch):
    import app.services.registry_console as console

    control = MagicMock()
    monkeypatch.setattr(console, "registry_control_client", lambda _ws: control)
    monkeypatch.setattr(console, "_registry_id", lambda _ws: RID)

    response = client.get("/api/registry/records?type=gadget")

    assert response.status_code == 422
    assert response.json()["code"] == "registry.bad_type"
    control.list_registry_records.assert_not_called()


# ---------- consumer view: ListDiscoverableRegistryRecords ----------

_REGISTRY_ARN = f"arn:aws:agent-registry:us-west-2:111122223333:registry/{RID}"


def _summary(record_id: str, name: str, record_type: str = "MCP", status: str = "APPROVED"):
    """A data-plane summary — identity/status only, never `descriptors`."""
    return {
        "recordId": record_id,
        "recordArn": f"{_REGISTRY_ARN}/record/{record_id}",
        "registryArn": _REGISTRY_ARN,
        "name": name,
        "displayName": name.replace("-", " ").title(),
        "description": f"{name} description",
        "recordType": record_type,
        "descriptorTypes": ["mcpServer"] if record_type == "MCP" else ["a2aCard"],
        "recordVersion": "1.0.0-mcp",
        "status": status,
        "createdAt": "2026-09-01T00:00:00Z",
        "updatedAt": "2026-09-05T00:00:00Z",
    }


def test_list_discoverable_paginates_and_normalizes():
    data_client = MagicMock()
    data_client.list_discoverable_registry_records.side_effect = [
        {"registryRecords": [_summary("r1", "hr-database")], "nextToken": "page-2"},
        {"registryRecords": [_summary("r2", "aurora-faq-a2a", "AGENT")]},
    ]

    out = reg.list_discoverable_records(data_client, RID)

    assert [r["recordId"] for r in out] == ["r1", "r2"]
    calls = data_client.list_discoverable_registry_records.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs == {"registryId": RID, "maxResults": 100}
    assert calls[1].kwargs == {"registryId": RID, "maxResults": 100, "nextToken": "page-2"}
    # normalize_record ran: platform type present, no descriptors invented
    assert out[0]["descriptorType"] == "MCP" and out[1]["descriptorType"] == "A2A"
    assert "descriptors" not in out[0] and "descriptors" not in out[1]


def test_list_discoverable_type_filter_uses_ga_record_type():
    data_client = MagicMock()
    data_client.list_discoverable_registry_records.return_value = {"registryRecords": []}

    reg.list_discoverable_records(data_client, RID, "mcp")
    assert data_client.list_discoverable_registry_records.call_args.kwargs["filters"] == [
        {"name": "recordType", "values": ["MCP"]}
    ]

    reg.list_discoverable_records(data_client, RID, "A2A")
    assert data_client.list_discoverable_registry_records.call_args.kwargs["filters"] == [
        {"name": "recordType", "values": ["AGENT"]}
    ]

    reg.list_discoverable_records(data_client, RID, "AGENT_SKILLS")
    assert data_client.list_discoverable_registry_records.call_args.kwargs["filters"] == [
        {"name": "recordType", "values": ["SKILL"]}
    ]


def test_ga_record_type_rejects_unknown():
    import pytest

    with pytest.raises(ValueError):
        reg.ga_record_type("gadget")


def _stub_registry_data_client(monkeypatch, data_client) -> None:
    import app.services.registry_console as console
    from tests.conftest import set_default_resources

    set_default_resources({"registry_id": RID})
    monkeypatch.setattr(console, "registry_data_client", lambda _ws: data_client)


def test_discoverable_route_concatenates_pages_for_workspace_registry(client, monkeypatch):
    data_client = MagicMock()
    data_client.list_discoverable_registry_records.side_effect = [
        {"registryRecords": [_summary("r1", "hr-database")], "nextToken": "t"},
        {"registryRecords": [_summary("r2", "aurora-faq-a2a", "AGENT")]},
    ]
    _stub_registry_data_client(monkeypatch, data_client)

    response = client.get("/api/registry/records/discoverable")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 2 and len(body["records"]) == 2
    calls = data_client.list_discoverable_registry_records.call_args_list
    assert all(c.kwargs["registryId"] == RID for c in calls)
    assert "filters" not in calls[0].kwargs  # no ?type → no filters
    first = body["records"][0]
    assert first["record_id"] == "r1" and first["type"] == "MCP" and first["status"] == "APPROVED"
    assert first["display_name"] == "Hr Database"
    assert first["descriptor_types"] == ["mcpServer"]
    assert first["version"] == "1.0.0-mcp"
    assert "descriptors" not in first  # summaries never carry a payload
    assert body["records"][1]["type"] == "A2A"


def test_discoverable_route_type_filter(client, monkeypatch):
    data_client = MagicMock()
    data_client.list_discoverable_registry_records.return_value = {"registryRecords": []}
    _stub_registry_data_client(monkeypatch, data_client)

    response = client.get("/api/registry/records/discoverable?type=mcp")

    assert response.status_code == 200
    assert response.json() == {"records": [], "count": 0}
    assert data_client.list_discoverable_registry_records.call_args.kwargs["filters"] == [
        {"name": "recordType", "values": ["MCP"]}
    ]


def test_discoverable_route_unknown_type_is_422(client, monkeypatch):
    data_client = MagicMock()
    _stub_registry_data_client(monkeypatch, data_client)

    response = client.get("/api/registry/records/discoverable?type=gadget")

    assert response.status_code == 422
    assert response.json()["code"] == "registry.bad_type"
    data_client.list_discoverable_registry_records.assert_not_called()


def test_discoverable_route_access_denied_is_4xx_envelope(client, monkeypatch):
    from botocore.exceptions import ClientError

    data_client = MagicMock()
    data_client.list_discoverable_registry_records.side_effect = ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "no data-plane access"}},
        "ListDiscoverableRegistryRecords",
    )
    _stub_registry_data_client(monkeypatch, data_client)

    response = client.get("/api/registry/records/discoverable")

    assert response.status_code == 403
    body = response.json()
    assert body["code"] == "aws.access_denied"
    assert "no data-plane access" in body["message"]


def test_discoverable_route_registry_unavailable_is_503(client, monkeypatch):
    from tests.conftest import set_default_resources

    set_default_resources({"registry_unavailable_reason": "blocked by account policy"})

    response = client.get("/api/registry/records/discoverable")

    assert response.status_code == 503
    assert response.json()["code"] == "registry.unavailable"


def test_submitting_a_record_retries_the_services_own_concurrent_conflict(monkeypatch):
    """`SubmitRegistryRecordForApproval` answers ConflictException "Concurrent update
    detected. Please retry." while it settles — observed failing a whole deploy at the
    register stage, which is why this retries instead of surfacing it."""
    from app.services.agentcore import registry as reg

    monkeypatch.setattr(reg.time, "sleep", lambda s: None)
    calls = {"n": 0}

    class _Client:
        def submit_registry_record_for_approval(self, **kw):
            calls["n"] += 1
            if calls["n"] < 3:
                raise type("ConflictException", (Exception,), {})(
                    "Concurrent update detected. Please retry."
                )
            return {"recordId": kw["recordId"], "status": "PENDING_APPROVAL"}

    out = reg.submit_record(_Client(), "reg-1", "rec-1")
    assert out["status"] == "PENDING_APPROVAL" and calls["n"] == 3


def test_a_different_conflict_is_not_retried(monkeypatch):
    """Only AWS's own "retry" wording is retried — a real state conflict must surface."""
    from app.services.agentcore import registry as reg

    monkeypatch.setattr(reg.time, "sleep", lambda s: None)
    calls = {"n": 0}

    class _Client:
        def submit_registry_record_for_approval(self, **kw):
            calls["n"] += 1
            raise type("ConflictException", (Exception,), {})(
                "Record is already PENDING_APPROVAL"
            )

    with pytest.raises(Exception, match="already PENDING_APPROVAL"):
        reg.submit_record(_Client(), "reg-1", "rec-1")
    assert calls["n"] == 1


def test_search_route_passes_the_ranking_and_type_through(client, monkeypatch):
    import app.services.registry_console as console_mod

    data = MagicMock()
    data.search_discoverable_registry_records.return_value = {
        "registryRecords": [{"recordId": "r1", "name": "a", "recordType": "AGENT"}],
        "searchType": "SEMANTIC",
    }
    monkeypatch.setattr(console_mod, "registry_data_client", lambda _ws: data)
    monkeypatch.setattr(console_mod, "_registry_id", lambda _ws: "reg")
    body = client.get("/api/registry/records/search?q=hr&search_type=SEMANTIC&type=A2A").json()
    assert [r["record_id"] for r in body["records"]] == ["r1"]
    assert body["search_type"] == "SEMANTIC" and body["truncated"] is False
    kwargs = data.search_discoverable_registry_records.call_args.kwargs
    assert kwargs["searchType"] == "SEMANTIC"
    assert kwargs["filters"] == {"recordType": {"$eq": "AGENT"}}
    client.get("/api/registry/records/search?q=hr")
    assert data.search_discoverable_registry_records.call_args.kwargs["searchType"] == "HYBRID"
    assert client.get("/api/registry/records/search?q=hr&search_type=FUZZY").status_code == 422
    res = client.get("/api/registry/records/search?q=hr&type=nope")
    assert res.status_code == 422 and res.json()["code"] == "registry.bad_type"
