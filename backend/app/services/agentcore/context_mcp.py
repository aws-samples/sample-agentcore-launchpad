"""SigV4 Context and Gateway MCP sessions with bounded, paginated discovery."""

import json
from typing import Any

import httpx
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from app.services import aws_context
from app.services.workspace import WorkspaceContext

VERSION = "2025-06-18"
RETRIEVE = "context___AgenticRetrieveStream"
SEARCH = "context___SearchAgentContext"


class Failed(Exception):
    """Only fixed diagnostic labels may appear in output."""


class Denied(Failed):
    pass


def check(condition: object, reason: str) -> None:
    if not condition:
        raise Failed(reason)


def reply(response: httpx.Response, rpc_id: int) -> dict:
    if response.status_code == 403:
        code = response.headers.get("x-amzn-errortype", "").split(":")[0]
        if code in {"AccessDenied", "AccessDeniedException"}:
            raise Denied("access_denied")
    check(response.status_code == 200, f"http_{response.status_code}")
    if "text/event-stream" in response.headers.get("content-type", ""):
        events = response.text.replace("\r\n", "\n").split("\n\n")
        payloads = [
            "\n".join(line[5:].lstrip() for line in event.splitlines() if line.startswith("data:"))
            for event in events
        ]
        messages = [json.loads(value) for value in payloads if value and value != "[DONE]"]
    else:
        messages = [response.json()]
    matched = [msg for msg in messages if msg.get("id") == rpc_id]
    check(len(matched) == 1 and matched[0].get("jsonrpc") == "2.0", "missing_rpc_reply")
    msg = matched[0]
    if "error" in msg:
        check("result" not in msg, "ambiguous_rpc_reply")
        data = msg["error"].get("data") or {}
        if isinstance(data, dict) and data.get("code") in {"AccessDenied", "AccessDeniedException"}:
            raise Denied("access_denied")
        raise Failed("rpc_error")
    result = msg.get("result")
    check(isinstance(result, dict) and not result.get("isError"), "tool_error")
    return result


class MCP:
    def __init__(self, ws: WorkspaceContext, http: httpx.Client, url: str, service: str):
        self.ws, self.http, self.url, self.service = ws, http, url, service
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self.seq = 0

    def call(self, method: str, **params: Any) -> dict:
        self.seq += 1
        notification = method == "notifications/initialized"
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            msg["id"] = self.seq
        body = json.dumps(msg).encode()
        req = AWSRequest(method="POST", url=self.url, data=body, headers=self.headers)
        SigV4Auth(self.ws.credentials(), self.service, self.ws.region).add_auth(req)
        response = self.http.post(self.url, content=body, headers=dict(req.headers))
        if notification:
            check(response.status_code in (200, 202, 204), "initialized_rejected")
            return {}
        result = reply(response, self.seq)
        if method == "initialize":
            check(result.get("protocolVersion") == VERSION, "protocol_mismatch")
            self.headers["MCP-Protocol-Version"] = VERSION
            if session := response.headers.get("mcp-session-id"):
                self.headers["Mcp-Session-Id"] = session
        return result

    def catalog(self) -> dict[str, dict]:
        self.call(
            "initialize",
            protocolVersion=VERSION,
            capabilities={},
            clientInfo={"name": "launchpad-context-probe", "version": "1"},
        )
        self.call("notifications/initialized")
        catalog, cursors = {}, set()
        params = {}
        for page in range(1, 33):
            result = self.call("tools/list", **params)
            for tool in result["tools"]:
                check(tool["name"] not in catalog, "duplicate_tool")
                catalog[tool["name"]] = tool
            cursor = result.get("nextCursor")
            if not cursor:
                self.pages = page
                return catalog
            check(cursor not in cursors, "cursor_loop")
            cursors.add(cursor)
            params = {"cursor": cursor}
        raise Failed("too_many_pages")

    def discover(self) -> dict:
        names = self.catalog()
        check(RETRIEVE in names, "retrieval_tool_missing")
        return {"pages": self.pages, "tools": len(names), "stream": True, "search": SEARCH in names}

    def retrieve(self, context_id: str, query: str) -> dict:
        return self.call(
            "tools/call",
            name=RETRIEVE,
            arguments={
                "agentContextId": context_id,
                "messages": aws_context.messages_for(query, []),
            },
        )
