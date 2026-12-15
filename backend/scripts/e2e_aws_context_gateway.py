"""Read-only AWS Context MCP checks. See docs/aws-context-gateway-validation.md.

Run as a module from backend. With no fixture only initialize and list tools.
The fixture path is for isolated synthetic data only. Never print MCP bodies.
"""

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field

from app.services import aws_context
from app.services.agentcore import client, policy
from app.services.agentcore.context_mcp import (
    MCP,
    SEARCH,
    Denied,
    Failed,
    check,
)
from app.services.agentcore.context_mcp import (
    RETRIEVE as RETRIEVE,
)
from app.services.agentcore.context_mcp import (
    VERSION as VERSION,
)
from app.services.agentcore.context_mcp import (
    reply as reply,
)
from app.services.workspace import WorkspaceContext


def gateway_url(
    ws: WorkspaceContext, gateway_id: str, target_id: str, *, role_control: bool = False
) -> str:
    check(re.fullmatch(r"[a-z0-9-]+", gateway_id), "invalid_gateway_id")
    control = client.control_client(ws)
    gateway = policy.get_gateway(control, gateway_id)
    target = policy.get_gateway_target(control, gateway_id, target_id)
    check(gateway["status"] == target["status"] == "READY", "not_ready")
    check(gateway["authorizerType"] == "AWS_IAM", "wrong_authorizer")
    check(gateway["gatewayArn"] == target["gatewayArn"], "gateway_mismatch")
    route = target["targetConfiguration"].get("http", {}).get("passthrough", {})
    origin = aws_context.mcp_endpoint(ws.region).removesuffix("/mcp")
    check(route.get("protocolType") == "MCP", "not_mcp_passthrough")
    check(route.get("endpoint", "").rstrip("/") == origin, "unexpected_target_origin")
    providers = target.get("credentialProviderConfigurations", [])
    expected = "GATEWAY_IAM_ROLE" if role_control else "CALLER_IAM_CREDENTIALS"
    check(
        [p["credentialProviderType"] for p in providers] == [expected],
        "wrong_outbound_identity",
    )
    signing = providers[0].get("credentialProvider", {}).get("iamCredentialProvider", {})
    if role_control or signing:
        check(
            signing.get("service") == aws_context.MCP_SIGNING_SERVICE
            and signing.get("region", ws.region) == ws.region,
            "wrong_signing_scope",
        )
    base = f"https://{gateway_id}.gateway.bedrock-agentcore.{ws.region}.amazonaws.com"
    check(gateway["gatewayUrl"].rstrip("/") == base, "unexpected_gateway_origin")
    check(re.fullmatch(r"[A-Za-z0-9-]+", target["name"]), "invalid_target_name")
    return f"{base}/{target['name']}/mcp"


class Expected(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    marker: str = Field(min_length=8)
    citations: set[str] = Field(min_length=1)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=4000)
    a: Expected
    b: Expected
    shared: str = Field(min_length=8)


class Fixture(BaseModel):
    model_config = ConfigDict(extra="forbid")
    context_id: str = Field(pattern=r"^ac-[a-z0-9]+$")
    other_context_id: str = Field(pattern=r"^ac-[a-z0-9]+$")
    kb: Case
    glue: Case

    def validate_controls(self) -> None:
        check(self.context_id != self.other_context_id, "identical_contexts")
        markers = []
        for case in (self.kb, self.glue):
            markers.extend([case.shared, case.a.marker, case.b.marker])
            check(all(case.a.citations | case.b.citations), "empty_reference")
        check(self.kb.a.citations != self.kb.b.citations, "identical_document_grants")
        check(len(set(markers)) == len(markers), "duplicate_markers")
        for marker in markers:
            check(
                not any(marker in other for other in markers if marker != other),
                "overlapping_markers",
            )
            check(marker not in self.kb.query and marker not in self.glue.query, "marker_in_query")


def assert_evidence(result: dict, fixture: Fixture, source: str, subject: str) -> None:
    """Require exact synthetic citation sets and check the entire payload for leaks."""
    case = fixture.kb if source == "kb" else fixture.glue
    expected = case.a if subject == "a" else case.b
    raw = json.dumps(result, ensure_ascii=False)
    for other in (fixture.kb, fixture.glue):
        forbidden = other.b if subject == "a" else other.a
        check(forbidden.marker not in raw, "restricted_marker_returned")
    doc = result.get("structuredContent")
    if doc is None:
        blocks = result.get("content", [])
        check(len(blocks) == 1 and blocks[0].get("type") == "text", "unknown_result_shape")
        doc = json.loads(blocks[0]["text"])
    check(not doc.get("authorizationRequired"), "source_authorization_required")
    answer = doc.get("answer")
    check(
        isinstance(answer, str) and expected.marker in answer and case.shared in answer,
        "expected_markers_missing",
    )
    key = "documentId" if source == "kb" else "nodeId"
    refs = {ref[key] for cite in doc["citations"] for ref in cite["references"]}
    check(refs == expected.citations, "citation_mismatch")


def expect_denied(call: Callable[[], dict]) -> None:
    try:
        call()
    except Denied:
        return
    raise Failed("expected_denial_missing")


def probe(direct: MCP, gateway: MCP, fixture: Fixture, subject: str, report: dict) -> None:
    context = fixture.context_id
    if subject == "workload":
        report["stage"] = "missing_user"
        expect_denied(lambda: gateway.retrieve(context, fixture.kb.query))
        report["stage"] = "workload_denied"
        return
    for source, case in (("kb", fixture.kb), ("glue", fixture.glue)):
        for route, endpoint in (("direct", direct), ("gateway", gateway)):
            report["stage"] = f"{route}_{source}"
            result = endpoint.retrieve(context, case.query)
            assert_evidence(result, fixture, source, subject)
            report[report["stage"]] = "matched"
    report["stage"] = "context_substitution"
    expect_denied(lambda: gateway.retrieve(fixture.other_context_id, fixture.kb.query))
    report["stage"] = "forbidden_search"
    expect_denied(
        lambda: gateway.call(
            "tools/call",
            name=SEARCH,
            arguments={
                "agentContextId": context,
                "query": "synthetic-control",
                "searchType": "AUTO",
            },
        )
    )
    report["stage"] = "subject_checks_passed"


def compare(reports: list[dict]) -> None:
    """Reject incomplete or mixed runs. STS session IDs alone do not establish TIP."""
    check(
        len(reports) == 3 and {r["subject"] for r in reports} == {"a", "b", "workload"},
        "incomplete_subjects",
    )
    for field in ("account", "region", "gateway_id", "target_id", "fixture_sha256"):
        check(
            reports[0][field] and all(r[field] == reports[0][field] for r in reports),
            "different_experiments",
        )
    check(len({r["principal_sha256"] for r in reports}) == 3, "reused_session")
    for report in reports:
        check("failure" not in report and report["principal_sha256"], "incomplete_report")
        if report["subject"] == "workload":
            check(report["stage"] == "workload_denied", "missing_workload_denial")
        else:
            check(report["stage"] == "subject_checks_passed", "incomplete_probes")
            for route in ("direct", "gateway"):
                for source in ("kb", "glue"):
                    check(report[f"{route}_{source}"] == "matched", "unverified_source")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account")
    parser.add_argument("--region")
    parser.add_argument("--gateway-id")
    parser.add_argument("--target-id")
    parser.add_argument(
        "--role-control",
        action="store_true",
        help="Discovery only. Require an explicit Gateway role target instead of caller IAM.",
    )
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--subject", choices=["a", "b", "workload"])
    parser.add_argument("--confirm-synthetic", action="store_true")
    parser.add_argument("--compare", nargs=3, type=Path)
    args = parser.parse_args()
    report: dict[str, Any] = {}
    try:
        if args.compare:
            check(not any(v for k, v in vars(args).items() if k != "compare"), "compare_is_offline")
            compare([json.loads(path.read_bytes()) for path in args.compare])
            print(json.dumps({"stage": "synthetic_checks_passed", "source_audit_required": True}))
            return 0
        check(re.fullmatch(r"[0-9]{12}", args.account or ""), "invalid_account")
        check(re.fullmatch(r"[a-z]{2}-[a-z]+-\d", args.region or ""), "invalid_region")
        report["region"] = args.region
        check(bool(args.gateway_id) == bool(args.target_id), "supply_both_ids")
        if args.role_control:
            check(
                args.gateway_id and not (args.fixture or args.subject or args.confirm_synthetic),
                "role_control_is_discovery_only",
            )
        fixture = None
        if args.fixture or args.subject or args.confirm_synthetic:
            check(
                args.fixture and args.gateway_id and args.subject and args.confirm_synthetic,
                "incomplete_probe_arguments",
            )
            contents = args.fixture.read_bytes()
            fixture = Fixture.model_validate_json(contents)
            fixture.validate_controls()
            report.update(subject=args.subject, fixture_sha256=hashlib.sha256(contents).hexdigest())
        ws = WorkspaceContext(account_id=args.account, region=args.region)
        caller = ws.client("sts").get_caller_identity()
        check(caller["Account"] == args.account, "wrong_account")
        if fixture:
            report["principal_sha256"] = hashlib.sha256(caller["UserId"].encode()).hexdigest()
            report["account"] = caller["Account"]
            report["gateway_id"] = args.gateway_id
            report["target_id"] = args.target_id
        with httpx.Client(
            timeout=aws_context.STREAM_READ_TIMEOUT_S, follow_redirects=False
        ) as http:
            report["stage"] = "direct"
            direct = MCP(
                ws, http, aws_context.mcp_endpoint(ws.region), aws_context.MCP_SIGNING_SERVICE
            )
            report["direct"] = direct.discover()
            if args.gateway_id:
                report["stage"] = "route"
                url = gateway_url(
                    ws, args.gateway_id, args.target_id, role_control=args.role_control
                )
                report["outbound"] = (
                    "GATEWAY_IAM_ROLE" if args.role_control else "CALLER_IAM_CREDENTIALS"
                )
                report["stage"] = "gateway"
                gateway = MCP(ws, http, url, "bedrock-agentcore")
                report["gateway"] = gateway.discover()
                if fixture:
                    probe(direct, gateway, fixture, args.subject, report)
        if not fixture:
            report["stage"] = "discovery_only"
    except (
        Failed,
        ClientError,
        BotoCoreError,
        httpx.HTTPError,
        ValueError,
        KeyError,
        AttributeError,
        TypeError,
        OSError,
    ) as exc:
        report["failure"] = str(exc) if isinstance(exc, Failed) else type(exc).__name__
    print(json.dumps(report))
    return int("failure" in report)


if __name__ == "__main__":
    sys.exit(main())
