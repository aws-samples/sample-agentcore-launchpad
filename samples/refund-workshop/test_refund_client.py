"""Offline tests for refund_client.py against a loopback stub. No AWS calls."""

import http.client
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import refund_client
from botocore.credentials import Credentials

GATEWAY = "https://local-test.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp"
SECRET = "stub-secret-key-value"
TOKEN = "stub-session-token-value"


class Creds:
    def get_credentials(self):
        return Credentials("AKIDSTUBEXAMPLE", SECRET, TOKEN)


class Stub:
    """A loopback MCP server. `answer` maps a JSON-RPC method to its behaviour."""

    def __init__(self):
        self.requests = []
        self.answer = {}
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append(
                    {"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()},
                     "body": body}
                )
                method = body.get("method")
                if method == "notifications/initialized":
                    return self.send(202, b"", "application/json")
                spec = stub.answer.get(method)
                if spec is None and method == "initialize":
                    spec = {"result": {"protocolVersion": "2025-03-26", "capabilities": {}}}
                if callable(spec):
                    spec = spec(self, body)
                    if spec is None:
                        return
                status = spec.get("status", 200)
                if "raw" in spec:
                    return self.send(status, spec["raw"], spec.get("type", "text/plain"),
                                     spec.get("headers", {}))
                message = {"jsonrpc": "2.0", "id": body["id"]}
                message.update({k: v for k, v in spec.items() if k in ("result", "error")})
                data = json.dumps(message).encode()
                if spec.get("sse"):
                    data = b"event: message\ndata: " + data + b"\n\n"
                self.send(status, data, "text/event-stream" if spec.get("sse") else
                          "application/json", spec.get("headers", {}))

            def send(self, status, data, kind, headers=None):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("x-amzn-RequestId", "req-stub-1")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def connect(self, host, timeout):
        assert host == "local-test.gateway.bedrock-agentcore.us-west-2.amazonaws.com"
        return http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=timeout)

    def calls(self):
        return [r for r in self.requests if r["body"].get("method") == "tools/call"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def stub():
    s = Stub()
    yield s
    s.close()


def run(stub, *args):
    return refund_client.main(
        ["--gateway-url", GATEWAY, *args], session=Creds(), connect=stub.connect
    )


def refund_result(status, receipt):
    text = json.dumps({"status": status, "receipt": receipt})
    return {"result": {"content": [{"type": "text", "text": text}], "isError": False}}


def assert_clean(out):
    for secret in (SECRET, TOKEN, "AWS4-HMAC-SHA256", "Signature=", "Credential=",
                   "authorization", "Authorization", "X-Amz-Security-Token"):
        assert secret not in out


def test_signed_single_call_in_one_new_session(stub, capsys):
    stub.answer["tools/call"] = refund_result("recorded", "receipt-1")
    assert run(stub, "--case", "first") == refund_client.EXIT_ALLOWED
    out, err = capsys.readouterr()
    methods = [r["body"]["method"] for r in stub.requests]
    assert methods == ["initialize", "notifications/initialized", "tools/call"]
    sessions = {r["headers"][refund_client.POLICY_SESSION_HEADER] for r in stub.requests}
    assert len(sessions) == 1
    for r in stub.requests:
        auth = r["headers"]["authorization"]
        assert r["path"] == "/mcp"
        assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDSTUBEXAMPLE/")
        assert "/us-west-2/bedrock-agentcore/aws4_request" in auth
        assert "Signature=" in auth and "x-amz-date" in r["headers"]
        assert r["headers"]["x-amz-security-token"] == TOKEN
    call = stub.calls()[0]["body"]["params"]
    assert call == {"name": "shop___refund",
                    "arguments": {"order_id": "QJ-71A9", "amount_fen": 50000}}
    assert stub.calls()[0]["headers"]["mcp-protocol-version"] == "2025-03-26"
    lines = dict(line.split("=", 1) for line in out.splitlines())
    assert lines["outcome"] == "ALLOWED" and lines["tool_status"] == "recorded"
    assert lines["tools_call_http_status"] == "200"
    assert lines["request_id"] == "req-stub-1"
    assert lines["request_ref"] == refund_client.ref("req-stub-1")
    assert lines["receipt_ref"] == refund_client.ref("receipt-1")
    assert lines["policy_session_id"] in sessions
    assert lines["session_ref"] == refund_client.ref(lines["policy_session_id"])
    assert lines["endpoint_host"] == "local-test.gateway.bedrock-agentcore.us-west-2.amazonaws.com"
    assert lines["arguments"] == '{"order_id":"QJ-71A9","amount_fen":50000}'
    assert lines["utc_start"].endswith("Z") and lines["tools_call_utc"].endswith("Z")
    assert_clean(out + err)


def test_mcp_session_header_is_reused(stub, capsys):
    stub.answer["initialize"] = {
        "result": {"protocolVersion": "2025-06-18"}, "headers": {"Mcp-Session-Id": "mcp-s-1"}
    }
    stub.answer["tools/call"] = refund_result("already_recorded", "receipt-1")
    assert run(stub, "--case", "retry") == 0
    assert [r["headers"].get("mcp-session-id") for r in stub.requests] == [
        None, "mcp-s-1", "mcp-s-1"]
    assert stub.calls()[0]["headers"]["mcp-protocol-version"] == "2025-06-18"
    assert "mcp_session_id=mcp-s-1" in capsys.readouterr().out


def test_each_run_uses_a_new_policy_session(stub, capsys):
    stub.answer["tools/call"] = refund_result("recorded", "r")
    run(stub, "--case", "first")
    run(stub, "--case", "retry")
    sessions = {c["headers"][refund_client.POLICY_SESSION_HEADER] for c in stub.calls()}
    assert len(stub.calls()) == 2 and len(sessions) == 2


def test_policy_denial_is_its_own_exit_code(stub, capsys):
    stub.answer["tools/call"] = {"error": {"code": -32002, "message": "Tool Execution Denied"}}
    assert run(stub, "--case", "above") == refund_client.EXIT_DENIED
    out = capsys.readouterr().out
    assert "outcome=DENIED" in out and "jsonrpc_error_code=-32002" in out
    assert "jsonrpc_error_message=Tool Execution Denied" in out
    assert stub.calls()[0]["body"]["params"]["arguments"] == {
        "order_id": "QJ-82B4", "amount_fen": 50001}


def test_sse_denial_is_parsed(stub, capsys):
    stub.answer["tools/call"] = {"error": {"code": -32002, "message": "denied"}, "sse": True}
    assert run(stub, "--case", "above") == refund_client.EXIT_DENIED


def test_other_rpc_error_and_tool_error(stub, capsys):
    stub.answer["tools/call"] = {"error": {"code": -32602, "message": "bad params"}}
    assert run(stub, "--case", "first") == refund_client.EXIT_ERROR
    stub.answer["tools/call"] = {"result": {"content": [], "isError": True}}
    assert run(stub, "--case", "first") == refund_client.EXIT_ERROR
    assert len(stub.calls()) == 2


def test_redirect_is_not_followed(stub, capsys):
    other = Stub()
    try:
        location = f"http://127.0.0.1:{other.server.server_port}/mcp"
        stub.answer["tools/call"] = {"status": 307, "raw": b"", "headers": {"Location": location}}
        assert run(stub, "--case", "first") == refund_client.EXIT_UNKNOWN
        assert other.requests == []
        assert len(stub.calls()) == 1
        assert "outcome=UNKNOWN" in capsys.readouterr().out
    finally:
        other.close()


def test_timeout_is_unknown_and_not_resent(stub, capsys):
    def slow(handler, body):
        time.sleep(1.5)
        return refund_result("recorded", "late")

    stub.answer["tools/call"] = slow
    assert run(stub, "--case", "first", "--timeout", "0.5") == refund_client.EXIT_UNKNOWN
    time.sleep(1.2)
    out, err = capsys.readouterr()
    assert len(stub.calls()) == 1
    assert "outcome=UNKNOWN" in out and "transport_error=TimeoutError" in out
    assert "Do not send this case again" in err


@pytest.mark.parametrize("status", [500, 502, 200])
def test_no_json_rpc_answer_is_unknown(stub, capsys, status):
    stub.answer["tools/call"] = {"status": status, "raw": b"not json"}
    assert run(stub, "--case", "first") == refund_client.EXIT_UNKNOWN
    assert len(stub.calls()) == 1


def test_http_403_is_an_error(stub, capsys):
    stub.answer["tools/call"] = {"status": 403, "raw": b"{}", "type": "application/json",
                                 "headers": {"x-amzn-ErrorType": "AccessDeniedException"}}
    assert run(stub, "--case", "first") == refund_client.EXIT_ERROR
    assert "error_type=AccessDeniedException" in capsys.readouterr().out


def test_failed_initialize_sends_no_call(stub, capsys):
    stub.answer["initialize"] = {"status": 403, "raw": b"{}", "type": "application/json"}
    assert run(stub, "--case", "first") == refund_client.EXIT_ERROR
    assert stub.calls() == [] and "outcome=NOT_SENT" in capsys.readouterr().out


def test_unreachable_gateway_sends_nothing(capsys):
    def refused(host, timeout):
        return http.client.HTTPConnection("127.0.0.1", 9, timeout=timeout)

    code = refund_client.main(["--gateway-url", GATEWAY, "--case", "first"],
                              session=Creds(), connect=refused)
    assert code == refund_client.EXIT_ERROR
    assert "outcome=NOT_SENT" in capsys.readouterr().out


def test_list_tools_never_calls(stub, capsys):
    stub.answer["tools/list"] = {"result": {"tools": [{"name": "shop___refund"}]}}
    assert run(stub, "--list-tools") == 0
    assert [r["body"]["method"] for r in stub.requests] == [
        "initialize", "notifications/initialized", "tools/list"]
    assert 'tools=["shop___refund"]' in capsys.readouterr().out


@pytest.mark.parametrize(
    "args",
    [
        ["--gateway-url", "https://127.0.0.1/mcp"],
        ["--gateway-url", "http://local-test.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp"],
        ["--gateway-url", GATEWAY + "?x=1"],
        ["--gateway-url", GATEWAY, "--region", "us-east-1"],
        ["--gateway-id", "local-test"],
        ["--gateway-id", "local-test", "--gateway-url", GATEWAY, "--region", "us-west-2"],
    ],
)
def test_endpoint_must_be_an_agentcore_gateway(args, capsys):
    def never(host, timeout):
        raise AssertionError("no connection expected")

    assert refund_client.main([*args, "--case", "first"], session=Creds(),
                              connect=never) == refund_client.EXIT_ERROR


def test_gateway_id_and_region_build_the_url():
    assert refund_client.endpoint(None, "local-test", "us-west-2") == (GATEWAY, "us-west-2")


def test_cases_come_from_cases_json():
    assert refund_client.load_case("first") == {"order_id": "QJ-71A9", "amount_fen": 50000}
    assert refund_client.load_case("retry") == {"order_id": "QJ-71A9", "amount_fen": 50000}
    assert refund_client.load_case("above") == {"order_id": "QJ-82B4", "amount_fen": 50001}


def test_cases_fall_back_to_the_learner_kit_recipe(tmp_path):
    cases = json.loads(refund_client.CASES[0].read_text(encoding="utf-8"))
    (tmp_path / "refund-recipe.json").write_text(json.dumps({"cases": cases}))
    paths = (tmp_path / "cases.json", tmp_path / "refund-recipe.json")
    assert refund_client.load_case("above", paths) == {"order_id": "QJ-82B4", "amount_fen": 50001}
    with pytest.raises(refund_client.Stop):
        refund_client.load_case("first", (tmp_path / "missing.json",))
