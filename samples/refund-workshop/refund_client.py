"""SigV4-signed MCP client for one refund case against the workshop's AWS_IAM Gateway.

One run opens one new MCP session (initialize, notifications/initialized) and sends
exactly one tools/call with a new policy session ID. Nothing is retried and redirects
are never followed. A run that cannot tell whether the tools/call reached the Gateway
reports UNKNOWN and stops: check the evidence read-only and never send the case again.
`--list-tools` sends tools/list instead and never calls a tool.

Requires Python 3.10+ and botocore. Credentials come from the default AWS credential
chain only; they are never read into the output, printed or stored.
"""

import argparse
import hashlib
import http.client
import json
import re
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
# cases.json in the sample directory; in the learner kit, the recipe's identical copy.
CASES = (HERE / "cases.json", HERE / "refund-recipe.json")
SERVICE = "bedrock-agentcore"
TOOL = "shop___refund"
PROTOCOL = "2025-03-26"
POLICY_SESSION_HEADER = "x-amzn-bedrock-agentcore-policy-session-id"
POLICY_DENIED = -32002
HOST = re.compile(r"[a-z0-9][a-z0-9-]*\.gateway\.bedrock-agentcore\.([a-z0-9-]+)\.amazonaws\.com")
# Response header -> output key. The request ID is the `request_id` of the Gateway's
# application log events; the trace ID is printed only if the Gateway sends one.
SHOWN_HEADERS = {
    "x-amzn-requestid": "request_id",
    "x-amzn-trace-id": "trace_id",
    "x-amzn-errortype": "error_type",
}

EXIT_ALLOWED = 0
EXIT_DENIED = 3
EXIT_ERROR = 4
EXIT_UNKNOWN = 5


class Stop(Exception):
    """A failure before tools/call was sent. Nothing reached the tool."""


def ref(value: str) -> str:
    """The 16-character reference the workshop's evidence record uses."""
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def now() -> str:
    stamp = datetime.now(timezone.utc)  # noqa: UP017 (datetime.UTC needs Python 3.11)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def show(key: str, value) -> None:
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    print(f"{key}={value}", flush=True)


def load_case(name: str, paths: tuple = CASES) -> dict:
    path = next((p for p in paths if p.is_file()), None)
    if path is None:
        raise Stop("cases.json or refund-recipe.json must be next to this client")
    data = json.loads(path.read_text(encoding="utf-8"))
    if path.name == "refund-recipe.json":
        data = data["cases"]
    for case in data["refund_tests"]:
        if case["case"] == name:
            order, amount = case["order_id"], case["amount_fen"]
            if not isinstance(order, str) or type(amount) is not int:
                raise Stop("cases.json has a malformed refund case")
            return {"order_id": order, "amount_fen": amount}
    raise Stop(f"cases.json has no refund case named {name}")


def endpoint(url: str | None, gateway_id: str | None, region: str | None) -> tuple[str, str]:
    """The Gateway MCP URL and its region. Only an AgentCore Gateway host is accepted."""
    if url and gateway_id:
        raise Stop("give either --gateway-url or --gateway-id, not both")
    if gateway_id:
        if not region:
            raise Stop("--gateway-id needs --region")
        url = f"https://{gateway_id}.gateway.bedrock-agentcore.{region}.amazonaws.com/mcp"
    if not url:
        raise Stop("give --gateway-url or --gateway-id with --region")
    parts = urlsplit(url)
    host = parts.hostname or ""
    match = HOST.fullmatch(host)
    if (
        parts.scheme != "https"
        or not match
        or parts.port not in (None, 443)
        or parts.path != "/mcp"
        or parts.query
        or parts.fragment
        or parts.username
        or parts.password
    ):
        raise Stop("the endpoint must be https://<gateway-id>.gateway.bedrock-agentcore."
                   "<region>.amazonaws.com/mcp")
    if region and region != match.group(1):
        raise Stop("--region does not match the Gateway endpoint")
    return "https://" + host + "/mcp", match.group(1)


def https(host: str, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(host, 443, timeout=timeout)


class Session:
    """One MCP session over single HTTP POSTs. http.client neither retries nor redirects."""

    def __init__(self, url, region, credentials, policy_session, timeout, connect=https):
        self.url, self.region, self.credentials = url, region, credentials
        self.host = urlsplit(url).hostname
        self.timeout, self.connect = timeout, connect
        self.headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            POLICY_SESSION_HEADER: policy_session,
            "MCP-Protocol-Version": PROTOCOL,
        }
        self.mcp_session = None
        self.seq = 0

    def signed(self, body: bytes) -> dict:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest

        request = AWSRequest(method="POST", url=self.url, data=body, headers=dict(self.headers))
        SigV4Auth(self.credentials, SERVICE, self.region).add_auth(request)
        return dict(request.headers.items())

    def post(self, message: dict, *, sent: list | None = None):
        """Send one POST. `sent` gets True once the connection is open and bytes may leave."""
        body = json.dumps(message, separators=(",", ":")).encode()
        headers = self.signed(body)
        conn = self.connect(self.host, self.timeout)
        try:
            conn.connect()
            if sent is not None:
                sent.append(True)
            conn.request("POST", "/mcp", body=body, headers=headers)
            response = conn.getresponse()
            data = response.read()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, data
        finally:
            conn.close()

    def request(self, method: str, params: dict, *, sent: list | None = None):
        self.seq += 1
        status, headers, data = self.post(
            {"jsonrpc": "2.0", "id": self.seq, "method": method, "params": params}, sent=sent
        )
        return status, headers, reply(headers, data, self.seq)

    def open(self) -> dict:
        status, headers, message = self.request(
            "initialize",
            {
                "protocolVersion": PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "refund-workshop-client", "version": "1"},
            },
        )
        show("initialize_http_status", str(status))
        result = (message or {}).get("result")
        if status != 200 or not isinstance(result, dict):
            error = (message or {}).get("error") or headers.get("x-amzn-errortype", "")
            show("initialize_error", error)
            raise Stop("initialize was not accepted; no tools/call was sent")
        version = result.get("protocolVersion")
        if not isinstance(version, str) or not version:
            raise Stop("initialize returned no protocol version; no tools/call was sent")
        self.headers["MCP-Protocol-Version"] = version
        self.mcp_session = headers.get("mcp-session-id")
        if self.mcp_session:
            self.headers["Mcp-Session-Id"] = self.mcp_session
        show("protocol_version", version)
        show("mcp_session_id", self.mcp_session or "none")
        status, _, _ = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        show("initialized_http_status", str(status))
        if status not in (200, 202, 204):
            raise Stop("notifications/initialized was not accepted; no tools/call was sent")
        return result


def reply(headers: dict, data: bytes, rpc_id: int) -> dict | None:
    """The JSON-RPC message answering `rpc_id`, from a JSON or SSE body, or None."""
    text = data.decode("utf-8", "replace")
    if "text/event-stream" in headers.get("content-type", ""):
        payloads = []
        for event in text.replace("\r\n", "\n").split("\n\n"):
            lines = [line[5:].lstrip() for line in event.splitlines() if line.startswith("data:")]
            if lines:
                payloads.append("\n".join(lines))
    else:
        payloads = [text]
    for payload in payloads:
        try:
            message = json.loads(payload)
        except ValueError:
            continue
        for item in message if isinstance(message, list) else [message]:
            if isinstance(item, dict) and item.get("id") == rpc_id and item.get("jsonrpc") == "2.0":
                return item
    return None


def show_headers(headers: dict) -> None:
    for name, key in SHOWN_HEADERS.items():
        if name in headers:
            show(key, headers[name])
            if key != "error_type":
                show(key.replace("_id", "_ref"), ref(headers[name]))


def call(mcp: Session, tool: str, arguments: dict) -> int:
    sent: list = []
    show("tools_call_utc", now())
    started = time.monotonic()
    try:
        status, headers, message = mcp.request(
            "tools/call", {"name": tool, "arguments": arguments}, sent=sent
        )
    except Exception as exc:
        show("tools_call_elapsed_ms", str(round((time.monotonic() - started) * 1000)))
        show("transport_error", type(exc).__name__)
        if not sent:
            show("outcome", "NOT_SENT")
            print("The connection did not open, so tools/call was not sent.", file=sys.stderr)
            return EXIT_ERROR
        show("outcome", "UNKNOWN")
        print("Result unknown. Check the logs, receipts and ledger read-only. "
              "Do not send this case again.", file=sys.stderr)
        return EXIT_UNKNOWN
    show("tools_call_elapsed_ms", str(round((time.monotonic() - started) * 1000)))
    show("tools_call_http_status", str(status))
    show_headers(headers)
    if message is None:
        show("outcome", "UNKNOWN" if status < 400 or status >= 500 else "ERROR")
        if 400 <= status < 500:
            print("The Gateway rejected the HTTP request without a JSON-RPC answer.",
                  file=sys.stderr)
            return EXIT_ERROR
        print("No JSON-RPC answer. Result unknown. Check the evidence read-only and do not "
              "send this case again.", file=sys.stderr)
        return EXIT_UNKNOWN
    if "error" in message:
        error = message["error"] if isinstance(message["error"], dict) else {}
        show("jsonrpc_error_code", str(error.get("code")))
        show("jsonrpc_error_message", str(error.get("message", "")))
        if error.get("code") == POLICY_DENIED:
            show("outcome", "DENIED")
            print("The Gateway refused the call with -32002. Confirm in the Gateway logs "
                  "which policy decided it.", file=sys.stderr)
            return EXIT_DENIED
        show("outcome", "ERROR")
        return EXIT_ERROR
    result = message.get("result")
    show("jsonrpc_result", result)
    payload = {}
    if isinstance(result, dict):
        for item in result.get("content") or []:
            if isinstance(item, dict) and item.get("type", "text") == "text":
                try:
                    payload = json.loads(item.get("text", ""))
                except ValueError:
                    payload = {}
                break
    if isinstance(payload, dict) and isinstance(payload.get("status"), str):
        show("tool_status", payload["status"])
    if isinstance(payload, dict) and isinstance(payload.get("receipt"), str):
        show("receipt_ref", ref(payload["receipt"]))
    if not isinstance(result, dict) or result.get("isError"):
        show("outcome", "ERROR")
        print("The tool answered with an error. It may have run; check the receipts read-only "
              "and do not send this case again.", file=sys.stderr)
        return EXIT_ERROR
    show("outcome", "ALLOWED")
    return EXIT_ALLOWED


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    where = parser.add_argument_group("Gateway")
    where.add_argument("--gateway-url", help="https://<gateway-id>.gateway.bedrock-agentcore."
                       "<region>.amazonaws.com/mcp")
    where.add_argument("--gateway-id")
    where.add_argument("--region", help="the Gateway's region (required with --gateway-id)")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--case", choices=("first", "retry", "above"),
                      help="the refund_tests case in cases.json to send once")
    what.add_argument("--list-tools", action="store_true",
                      help="initialize and tools/list only; never calls a tool")
    parser.add_argument("--tool", default=TOOL)
    parser.add_argument("--timeout", type=float, default=60.0,
                        help="seconds per HTTP request (default 60)")
    return parser.parse_args(argv)


def main(argv=None, *, session=None, connect=https) -> int:
    """`session` is any object with get_credentials(), e.g. a boto3 or botocore session."""
    args = parse(argv)
    try:
        url, region = endpoint(args.gateway_url, args.gateway_id, args.region)
        arguments = None if args.list_tools else load_case(args.case)
        if args.timeout <= 0:
            raise Stop("--timeout must be positive")
        if session is None:
            import botocore.session

            session = botocore.session.get_session()
        credentials = session.get_credentials()
        if credentials is None:
            raise Stop("no AWS credentials in the default chain")
        credentials = credentials.get_frozen_credentials()
        policy_session = str(uuid.uuid4())
        show("utc_start", now())
        show("endpoint_host", urlsplit(url).hostname)
        show("region", region)
        show("tool", args.tool)
        if arguments is not None:
            show("case", args.case)
            show("arguments", arguments)
        show("policy_session_id", policy_session)
        show("session_ref", ref(policy_session))
        mcp = Session(url, region, credentials, policy_session, args.timeout, connect)
        try:
            mcp.open()
            if arguments is None:
                status, headers, message = mcp.request("tools/list", {})
                show("tools_list_http_status", str(status))
                show_headers(headers)
                result = (message or {}).get("result")
                if status != 200 or not isinstance(result, dict):
                    show("jsonrpc_error", (message or {}).get("error"))
                    raise Stop("tools/list failed")
                names = [t.get("name") for t in result.get("tools") or [] if isinstance(t, dict)]
                show("tools", names)
                show("next_cursor", "yes" if result.get("nextCursor") else "no")
                show("outcome", "LISTED" if args.tool in names else "TOOL_MISSING")
                return EXIT_ALLOWED if args.tool in names else EXIT_ERROR
            return call(mcp, args.tool, arguments)
        except (OSError, http.client.HTTPException) as exc:
            show("transport_error", type(exc).__name__)
            raise Stop("the MCP session did not open; no tools/call was sent") from None
    except Stop as exc:
        show("outcome", "NOT_SENT")
        print(f"Stopped: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        print(f"utc_end={now()}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
