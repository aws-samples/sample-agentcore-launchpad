"""Offline controls for the read-only Context Gateway technical proof."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from botocore.credentials import ReadOnlyCredentials

from scripts import e2e_aws_context_gateway as probe


def controls():
    def case(name):
        return {
            "query": f"List all allowed {name} test labels",
            "shared": name + "-shared-only",
            "a": {"marker": name + "-alpha-only", "citations": ["shared", "alpha"]},
            "b": {"marker": name + "-bravo-only", "citations": ["shared", "bravo"]},
        }

    return probe.Fixture(
        context_id="ac-test01",
        other_context_id="ac-test02",
        kb=case("kb"),
        glue=case("glue"),
    )


def result(case, who, ref):
    allowed = getattr(case, who)
    return {
        "structuredContent": {
            "answer": f"{case.shared} {allowed.marker}",
            "citations": [{"references": [{ref: key} for key in allowed.citations]}],
        }
    }


def test_signed_discovery_paginates_and_preserves_session():
    seen = []

    def post(request):
        body = json.loads(request.content)
        assert "/us-east-1/context-mcp/aws4_request" in request.headers["authorization"]
        seen.append(body["method"])
        if body["method"] == "initialize":
            data = {"protocolVersion": probe.VERSION}
        else:
            assert request.headers["mcp-session-id"] == "session"
            if body["method"] == "notifications/initialized":
                assert "id" not in body
                return httpx.Response(202)
            if len(seen) == 3:
                data = {"tools": [{"name": probe.SEARCH}], "nextCursor": "more"}
            else:
                assert body["params"] == {"cursor": "more"}
                data = {"tools": [{"name": probe.RETRIEVE}]}
        return httpx.Response(
            200,
            headers={"mcp-session-id": "session"},
            json={"jsonrpc": "2.0", "id": body["id"], "result": data},
        )

    ws = SimpleNamespace(
        region="us-east-1", credentials=lambda: ReadOnlyCredentials("key", "secret", "token")
    )
    with httpx.Client(transport=httpx.MockTransport(post)) as http:
        direct = probe.MCP(ws, http, "https://example.invalid/mcp", "context-mcp")
        assert direct.discover() == {"pages": 2, "tools": 2, "stream": True, "search": True}
    assert seen == ["initialize", "notifications/initialized", "tools/list", "tools/list"]


def test_sse_requires_matching_id_and_rejects_duplicate_finals():
    def response(times):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            text='data: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n'
            + 'data: {"jsonrpc":"2.0","id":7,"result":{"ok":true}}\r\n\r\n' * times,
        )

    assert probe.reply(response(1), 7) == {"ok": True}
    for times in (0, 2):
        with pytest.raises(probe.Failed, match="missing_rpc_reply"):
            probe.reply(response(times), 7)


@pytest.mark.parametrize("code", [200, 401, 403, 404, 429, 500])
def test_generic_errors_are_not_proof_of_denial(code):
    response = httpx.Response(
        code,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"message": "sensitive failure"},
        },
    )
    with pytest.raises(probe.Failed) as exc:
        probe.expect_denied(lambda: probe.reply(response, 1))
    assert "sensitive" not in str(exc.value)


def test_explicit_denial_only():
    denied = httpx.Response(403, headers={"x-amzn-errortype": "AccessDeniedException"})
    probe.expect_denied(lambda: probe.reply(denied, 1))
    with pytest.raises(probe.Failed, match="expected_denial_missing"):
        probe.expect_denied(lambda: {"items": []})


def test_route_pins_target_and_signer(monkeypatch):
    control = Mock()
    monkeypatch.setattr(probe.client, "control_client", lambda ws: control)
    ws = SimpleNamespace(region="us-east-1")
    base = "https://test-gw.gateway.bedrock-agentcore.us-east-1.amazonaws.com"
    common = {"gatewayArn": "gw-arn", "status": "READY"}
    control.get_gateway.return_value = {**common, "authorizerType": "AWS_IAM", "gatewayUrl": base}
    target = control.get_gateway_target.return_value = {
        **common,
        "name": "bound",
        "targetConfiguration": {
            "http": {
                "passthrough": {
                    "endpoint": "https://context-mcp.us-east-1.api.aws",
                    "protocolType": "MCP",
                }
            }
        },
        "credentialProviderConfigurations": [{"credentialProviderType": "CALLER_IAM_CREDENTIALS"}],
    }
    assert probe.gateway_url(ws, "test-gw", "target") == base + "/bound/mcp"
    with pytest.raises(probe.Failed, match="wrong_outbound_identity"):
        probe.gateway_url(ws, "test-gw", "target", role_control=True)
    target["credentialProviderConfigurations"][0]["credentialProviderType"] = "GATEWAY_IAM_ROLE"
    with pytest.raises(probe.Failed, match="wrong_outbound_identity"):
        probe.gateway_url(ws, "test-gw", "target")
    with pytest.raises(probe.Failed, match="wrong_signing_scope"):
        probe.gateway_url(ws, "test-gw", "target", role_control=True)
    target["credentialProviderConfigurations"][0]["credentialProvider"] = {
        "iamCredentialProvider": {"service": "context-mcp", "region": "us-east-1"}
    }
    assert probe.gateway_url(ws, "test-gw", "target", role_control=True) == base + "/bound/mcp"
    target["targetConfiguration"]["http"]["passthrough"]["endpoint"] = "https://example.invalid"
    with pytest.raises(probe.Failed, match="unexpected_target_origin"):
        probe.gateway_url(ws, "test-gw", "target")


@pytest.mark.parametrize(
    "unsafe", [["--fixture", "hr.json"], ["--subject", "a"], ["--confirm-synthetic"]]
)
def test_role_control_never_runs_a_retrieval(monkeypatch, capsys, unsafe):
    monkeypatch.setattr(
        probe.sys,
        "argv",
        [
            "probe",
            "--account",
            "123456789012",
            "--region",
            "us-east-1",
            "--gateway-id",
            "gw",
            "--target-id",
            "t",
            "--role-control",
            *unsafe,
        ],
    )
    monkeypatch.setattr(probe, "WorkspaceContext", lambda **kw: pytest.fail("attempted AWS call"))
    assert probe.main() == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "role_control_is_discovery_only"


@pytest.mark.parametrize("subject", ["a", "b"])
def test_both_routes_and_sources_and_negative_probes(subject):
    fixture = controls()
    fixture.validate_controls()
    responses = [result(fixture.kb, subject, "documentId"), result(fixture.glue, subject, "nodeId")]
    direct, gateway = Mock(), Mock()
    direct.retrieve.side_effect = responses
    gateway.retrieve.side_effect = [*responses, probe.Denied("access_denied")]
    gateway.call.side_effect = probe.Denied("access_denied")
    report = {}
    probe.probe(direct, gateway, fixture, subject, report)
    assert report["stage"] == "subject_checks_passed"
    assert gateway.retrieve.call_args.args[0] == fixture.other_context_id
    assert gateway.call.call_args.kwargs["name"] == probe.SEARCH
    assert "alpha" not in json.dumps(report)


def test_workload_must_be_denied():
    direct, gateway = Mock(), Mock()
    gateway.retrieve.return_value = {}
    with pytest.raises(probe.Failed, match="expected_denial_missing"):
        probe.probe(direct, gateway, controls(), "workload", {})
    direct.retrieve.assert_not_called()


@pytest.mark.parametrize("problem", ["missing", "other_user", "citation", "extra_content"])
def test_no_false_positive_on_empty_or_leaked_results(problem):
    fixture = controls()
    response = result(fixture.kb, "a", "documentId")
    doc = response["structuredContent"]
    if problem == "missing":
        doc["answer"] = ""
    elif problem == "other_user":
        response = result(fixture.kb, "b", "documentId")
    elif problem == "citation":
        doc["citations"] = []
    else:
        doc["retrievedContext"] = [fixture.glue.b.marker]
    with pytest.raises(probe.Failed):
        probe.assert_evidence(response, fixture, "kb", "a")


def test_invalid_controls():
    fixture = controls()
    fixture.glue.query = fixture.kb.a.marker
    with pytest.raises(probe.Failed, match="marker_in_query"):
        fixture.validate_controls()


def test_refuse_fixture_before_creating_clients(monkeypatch, capsys):
    monkeypatch.setattr(
        probe.sys,
        "argv",
        [
            "probe",
            "--account",
            "123456789012",
            "--region",
            "us-east-1",
            "--fixture",
            "missing.json",
        ],
    )
    monkeypatch.setattr(probe, "WorkspaceContext", lambda **kw: pytest.fail("attempted AWS call"))
    assert probe.main() == 1
    assert json.loads(capsys.readouterr().out)["failure"] == "incomplete_probe_arguments"


def test_comparison_requires_same_route_different_sessions_and_all_checks():
    def report(subject):
        return {
            "subject": subject,
            "principal_sha256": f"caller-{subject}",
            "account": "test",
            "fixture_sha256": "fixture",
            "region": "us-east-1",
            "gateway_id": "gw",
            "target_id": "target",
            "direct_kb": "matched",
            "gateway_kb": "matched",
            "direct_glue": "matched",
            "gateway_glue": "matched",
            "stage": "workload_denied" if subject == "workload" else "subject_checks_passed",
        }

    a, b, workload = [report(key) for key in ("a", "b", "workload")]
    probe.compare([a, b, workload])
    for bad in (
        [a, b],
        [a, a, workload],
        [a, b, {**workload, "stage": "discovery_only"}],
        [a, {**b, "region": "us-west-2"}, workload],
        [a, {**b, "failure": "timeout"}, workload],
        [a, {**b, "principal_sha256": a["principal_sha256"]}, workload],
        [a, {**b, "direct_glue": "missing"}, workload],
    ):
        with pytest.raises(probe.Failed):
            probe.compare(bad)


def test_no_credential_or_response_leaks(monkeypatch, capsys):
    monkeypatch.setattr(
        probe.sys, "argv", ["probe", "--account", "123456789012", "--region", "us-east-1"]
    )
    ws = Mock()
    ws.client.return_value.get_caller_identity.return_value = {"Account": "123456789012"}
    monkeypatch.setattr(probe, "WorkspaceContext", lambda **kw: ws)
    monkeypatch.setattr(probe.MCP, "discover", Mock(side_effect=ValueError("private-response")))
    assert probe.main() == 1
    assert json.loads(capsys.readouterr().out) == {
        "region": "us-east-1",
        "stage": "direct",
        "failure": "ValueError",
    }
