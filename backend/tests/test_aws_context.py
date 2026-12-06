"""AWS Context console reads and the streaming playground — hermetic.

Event and response shapes pinned here were read from live AgenticRetrieveStream /
GetAgentContext calls on the dev account (us-west-2, 2026-12-05, `anycompany-hr`):
trace events arrive first, then ``responseEvent`` chunks (sometimes none — the answer
may come only in ``result``), and the stream ends with one ``result`` holding the
answer, citations and the ranked retrieved context.
"""

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.errors import AppError
from app.services import aws_context
from tests.conftest import client_error, ws_ctx

AC = "ac-ffe7d5132756480e9cd58ac3e1b0d6b2"
T0 = datetime(2026, 12, 3, 7, 59, tzinfo=UTC)
T1 = datetime(2026, 12, 5, 13, 37, tzinfo=UTC)


class Paginator:
    def __init__(self, pages):
        self.pages = pages

    def paginate(self):
        return iter(self.pages)


class Stream:
    def __init__(self, events, fail_after=None):
        self.events = events
        self.fail_after = fail_after
        self.closed = False

    def __iter__(self):
        for i, event in enumerate(self.events):
            if self.fail_after is not None and i == self.fail_after:
                raise client_error("InternalServerException", "boom")
            yield event

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, *, events=None, fail=None, connection_error=None):
        self.calls: list[tuple[str, dict]] = []
        self.events = events or []
        self.fail = fail
        self.connection_error = connection_error
        self.stream = Stream(self.events)

    def get_paginator(self, name):
        assert name == "list_agent_contexts"
        return Paginator([
            {"items": [{"id": "ac-old", "arn": "arn:old", "name": "anycompany-hr",
                        "description": "HR", "status": "ACTIVE", "createdAt": T0,
                        "updatedAt": T0}]},
            {"items": [{"id": "ac-new", "status": "CREATING", "createdAt": T1,
                        "updatedAt": T1}]},
        ])

    def get_agent_context(self, **params):
        self.calls.append(("get_agent_context", params))
        if self.fail:
            raise self.fail
        return {
            "id": AC, "arn": f"arn:aws:context:us-west-2:111122223333:agent-context/{AC}",
            "name": "anycompany-hr", "status": "ACTIVE", "createdAt": T0, "updatedAt": T1,
            "encryptionConfig": {"encryptionMode": "AWS_OWNED"},
            "entityResolutionConfig": {"status": "ENABLED"},
            "connectionMappings": [
                {"connectionId": "arn:conn/glue", "type": "GLUE_DATA_CATALOG",
                 "ontologyMappings": [{"ontologyId": "arn:ontology/data"}],
                 "pathSegments": [{"level": "glueDatabase", "id": "anyhr"}]},
                {"connectionId": "arn:conn/kb", "type": "BEDROCK_KNOWLEDGE_BASE",
                 "ontologyMappings": []},
            ],
        }

    def get_connection(self, **params):
        self.calls.append(("get_connection", params))
        if params["connectionId"] == "arn:conn/kb" and self.connection_error:
            raise self.connection_error
        return {"name": "anyhr-glue", "status": "ACTIVE",
                "dataSource": {"type": "GLUE_DATA_CATALOG",
                               "location": {"arn": "arn:aws:glue:us-west-2:1:database/anyhr"}}}

    def agentic_retrieve_stream(self, **params):
        self.calls.append(("agentic_retrieve_stream", params))
        if self.fail:
            raise self.fail
        return {"stream": self.stream}


@pytest.fixture
def fake(monkeypatch):
    holder: dict[str, FakeContext] = {"client": FakeContext()}
    monkeypatch.setattr(aws_context, "_client", lambda ctx, streaming=False: holder["client"])
    return holder


# ── reads ────────────────────────────────────────────────────────────────────


def test_list_projects_every_page_newest_first(fake):
    items = aws_context.list_agent_contexts(ws_ctx())
    assert [i["id"] for i in items] == ["ac-new", "ac-old"]
    assert items[0]["name"] == "ac-new"  # no name: the id stands in
    assert items[1] == {
        "id": "ac-old", "arn": "arn:old", "name": "anycompany-hr", "description": "HR",
        "status": "ACTIVE", "created_at": T0.isoformat(), "updated_at": T0.isoformat(),
    }


def test_get_resolves_connections_and_keeps_an_unreadable_one(fake):
    fake["client"] = FakeContext(connection_error=client_error("AccessDeniedException"))
    detail = aws_context.get_agent_context(ws_ctx(), AC)
    assert detail["mcp_server_url"] == "https://context-mcp.us-west-2.api.aws/mcp"
    assert detail["entity_resolution"] == "ENABLED"
    glue, kb = detail["connections"]
    assert glue["name"] == "anyhr-glue" and glue["path"] == ["glueDatabase:anyhr"]
    assert glue["ontology_ids"] == ["arn:ontology/data"]
    assert glue["source_arn"].endswith(":database/anyhr")
    assert kb["type"] == "BEDROCK_KNOWLEDGE_BASE" and kb["error"] == "AccessDeniedException"


@pytest.mark.parametrize(("code", "expected", "status"), [
    ("ResourceNotFoundException", "aws_context.not_found", 404),
    ("AccessDeniedException", "aws_context.access_denied", 403),
    ("ThrottlingException", "aws_context.unavailable", 502),
])
def test_get_maps_aws_errors(fake, code, expected, status):
    fake["client"] = FakeContext(fail=client_error(code))
    with pytest.raises(AppError) as exc:
        aws_context.get_agent_context(ws_ctx(), AC)
    assert exc.value.code == expected
    assert exc.value.status_code == status


def test_routes_list_and_get(client, fake):
    res = client.get("/api/aws-context")
    assert res.status_code == 200, res.text
    body = res.json()
    assert [i["id"] for i in body["agent_contexts"]] == ["ac-new", "ac-old"]
    assert body["mcp_endpoint"].startswith("https://context-mcp.")
    res = client.get(f"/api/aws-context/{AC}")
    assert res.status_code == 200, res.text
    assert res.json()["agent_context"]["id"] == AC


def test_route_refuses_a_malformed_id_and_answers_404_for_a_missing_one(client, fake):
    assert client.get("/api/aws-context/Not_An_Id").status_code == 422
    fake["client"] = FakeContext(fail=client_error("ResourceNotFoundException"))
    res = client.get(f"/api/aws-context/{AC}")
    assert res.status_code == 404
    assert res.json()["code"] == "aws_context.not_found"


# ── playground ───────────────────────────────────────────────────────────────

TRACE = {"traceEvent": {"id": "t1", "occurredAt": T0, "attributes": {
    "step": "Planning", "status": "SUCCEEDED", "message": "Agent planning completed",
    "actions": [{"inputQuery": "员工 在职 部门", "sourceRetrievers": [{"identifier": "arn:ac"}]}],
}}}
RESULT = {"result": {
    "answer": "在职共 54 人。",
    "citations": [{"startIndex": 0, "endIndex": 8, "references": [
        {"documentId": "s3://bucket/handbook/hr-lv-001.md"},
        {"nodeId": "glueTable:employees"},
        {"edgeId": {"from": "a", "to": "b"}},
    ]}],
    "retrievedContext": [
        {"entityType": "DOCUMENT", "documentId": "s3://bucket/handbook/hr-lv-001.md",
         "content": {"mimeType": "text/plain", "text": "年假政策" * 200}},
        {"entityType": "DOCUMENT", "documentId": "s3://bucket/handbook/hr-lv-001.md",
         "content": {"text": "duplicate"}},
        {"entityType": "NODE", "nodeId": "glueTable:employees",
         "properties": {"description": {"stringValue": "员工主数据"},
                        "name": {"stringValue": "employees"}}},
    ],
}}


def collect(gen) -> list[tuple[str, Any]]:
    async def run():
        return [chunk async for chunk in gen]

    frames = []
    for chunk in asyncio.run(run()):
        if chunk.startswith(":"):
            frames.append(("comment", chunk.strip()))
            continue
        head, data = chunk.strip().split("\n", 1)
        frames.append((head.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return frames


def test_playground_streams_steps_tokens_and_one_done(fake):
    fake["client"] = FakeContext(events=[
        TRACE, {"responseEvent": {"text": "在职"}}, {"responseEvent": {"text": ""}},
        {"responseEvent": {"text": "共 54 人。"}}, RESULT,
    ])
    frames = collect(aws_context.stream(
        ws_ctx(), agent_context_id=AC, query="研发部在职多少人？",
        history=[{"role": "user", "content": "你好"}, {"role": "assistant", "content": "您好"},
                 {"role": "user", "content": "  "}],
        session_id="pg-1",
    ))
    assert [name for name, _ in frames] == ["step", "token", "token", "done"]
    step = frames[0][1]
    assert step["step"] == "Planning" and step["actions"][0]["sources"] == ["arn:ac"]
    done = frames[-1][1]
    assert done["answer"] == "在职共 54 人。"
    assert [r["kind"] for r in done["citations"][0]["references"]] == ["document", "node", "edge"]
    assert done["source_count"] == 2  # the duplicate document is folded
    doc, node = done["sources"]
    assert doc["label"] == "hr-lv-001.md" and len(doc["snippet"]) == aws_context.SNIPPET_MAX
    assert node == {"kind": "node", "id": "glueTable:employees", "label": "employees",
                    "snippet": "员工主数据"}
    (_, params), = [c for c in fake["client"].calls if c[0] == "agentic_retrieve_stream"]
    assert params["sessionId"] == "pg-1"
    assert params["messages"] == [
        {"role": "USER", "content": "你好"}, {"role": "ASSISTANT", "content": "您好"},
        {"role": "USER", "content": "研发部在职多少人？"},
    ]
    assert fake["client"].stream.closed


def test_playground_turns_a_refusal_or_a_mid_stream_failure_into_one_error(fake):
    fake["client"] = FakeContext(fail=client_error("AccessDeniedException", "no"))
    frames = collect(aws_context.stream(ws_ctx(), agent_context_id=AC, query="q"))
    assert frames == [("error", {"code": "aws_context.access_denied",
                                 "message": "AWS Context refused the workspace's credentials: no"})]
    fake["client"] = FakeContext(events=[TRACE, RESULT])
    fake["client"].stream = Stream([TRACE, RESULT], fail_after=1)
    frames = collect(aws_context.stream(ws_ctx(), agent_context_id=AC, query="q"))
    assert [name for name, _ in frames] == ["step", "error"]
    assert frames[-1][1]["code"] == "aws_context.unavailable"


def test_playground_reports_a_modelled_stream_exception_and_an_incomplete_stream(fake):
    fake["client"] = FakeContext(events=[{"resourceNotFoundException": {"message": "gone"}}])
    frames = collect(aws_context.stream(ws_ctx(), agent_context_id=AC, query="q"))
    assert frames == [("error", {"code": "aws_context.not_found", "message": "gone"})]
    fake["client"] = FakeContext(events=[TRACE])
    frames = collect(aws_context.stream(ws_ctx(), agent_context_id=AC, query="q"))
    assert frames[-1] == ("error", {"code": "aws_context.incomplete",
                                    "message": "AWS Context ended the stream without a result"})


def test_playground_sends_keep_alives_while_aws_context_is_silent(fake):
    class Slow(Stream):
        def __iter__(self):
            time.sleep(0.25)
            yield RESULT

    fake["client"] = FakeContext()
    fake["client"].stream = Slow([])
    frames = collect(aws_context.stream(ws_ctx(), agent_context_id=AC, query="q",
                                        heartbeat_s=0.05))
    assert ("comment", ": keep-alive") in frames
    assert frames[-1][0] == "done"


def test_playground_route_streams_sse(client, fake):
    fake["client"] = FakeContext(events=[TRACE, RESULT])
    res = client.post(f"/api/aws-context/{AC}/playground",
                      json={"query": "研发部在职多少人？", "history": [], "session_id": "pg-1"})
    assert res.status_code == 200, res.text
    assert res.headers["content-type"].startswith("text/event-stream")
    assert "event: step" in res.text and "event: done" in res.text
    bad = client.post(f"/api/aws-context/{AC}/playground", json={"query": ""})
    assert bad.status_code == 422


def test_messages_keep_the_last_hundred_turns():
    history = [{"role": "user", "content": f"q{i}"} for i in range(150)]
    out = aws_context.messages_for("last", history)
    assert len(out) == aws_context.MAX_MESSAGES
    assert out[-1] == {"role": "USER", "content": "last"}
