"""Local tests only. No SDK initialization, network, policy evaluation or cloud calls."""

import importlib.util
import io
import json
import sys
from pathlib import Path
from shutil import copytree
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from botocore.exceptions import ClientError
from check_template import FILES, ROOT, verify_fixture, verify_hashes
from export_template import export_template


class Store:
    def __init__(self):
        self.entries = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None):
        assert Bucket == "fixture"
        if IfNoneMatch == "*" and Key in self.entries:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.entries[Key] = Body.encode()

    def get_object(self, *, Bucket, Key):
        assert Bucket == "fixture"
        return {"Body": io.BytesIO(self.entries[Key])}


@pytest.fixture
def sample(monkeypatch):
    store = Store()
    monkeypatch.setenv("SANDBOX_BUCKET", "fixture")
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda name: store))
    spec = importlib.util.spec_from_file_location("fixture_refund", ROOT / "refund.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.handler, store.entries


def test_same_order_two_invocations_one_entry(sample):
    handler, entries = sample
    payload = {"order_id": "QJ-71A9", "amount_fen": 50000}
    first, second = [handler(payload, SimpleNamespace(aws_request_id=x)) for x in ("a", "b")]
    assert first == {"status": "recorded", "receipt": "a"}
    assert second == {"status": "already_recorded", "receipt": "a"}
    assert set(entries) == {"calls/a.json", "calls/b.json", "ledger/QJ-71A9.json"}
    assert json.loads(entries["ledger/QJ-71A9.json"])["receipt"] == "a"


@pytest.mark.parametrize("amount", [True, 50000.0, "50000", 50001, -1, None])
def test_wrong_amount_has_receipt_but_no_entry(sample, amount):
    handler, entries = sample
    result = handler(
        {"order_id": "QJ-71A9", "amount_fen": amount}, SimpleNamespace(aws_request_id="test")
    )
    assert result["status"] == "invalid"
    assert set(entries) == {"calls/test.json"}


def test_no_local_threshold_can_impersonate_gateway(sample):
    handler, entries = sample
    result = handler(
        {"order_id": "QJ-82B4", "amount_fen": 50001}, SimpleNamespace(aws_request_id="control")
    )
    assert result["status"] == "recorded"
    assert "ledger/QJ-82B4.json" in entries


def test_offline_export_and_clean_rebind(tmp_path: Path):
    archive = tmp_path / "bundle.zip"
    export_template(archive)
    clean = tmp_path / "clean"
    with ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == set(FILES) | {"SHA256SUMS"}
        bundle.extractall(clean)
    verify_hashes(clean)
    verify_fixture(clean)
    other = tmp_path / "second"
    copytree(clean, other)
    for slot in ("region", "connection", "agent_context", "refund_gateway"):
        assert slot in json.loads((other / "template.json").read_text())["resources"]
    # Detached, synthetic bindings exercise the logical mapping only.
    fixture = json.loads((other / "template.json").read_text())
    assigned = {v: f"sample-{k}" for k, v in fixture["resources"].items()}
    slot = fixture["runtime"]["agent_context"]["agent_context_id"]
    assert assigned[slot] == "sample-agent_context"
    source = (other / "runtime_tools.py.tmpl").read_text()
    for key in ("RW_CONTROL_BUCKET", "RW_REFUND_GATEWAY", "RW_ENGINE_ARN"):
        assert key in source
    compile(source, "runtime_tools.py.tmpl", "exec")
    (other / "data/supplement.md").write_text("changed")
    with pytest.raises(ValueError, match="File mismatch"):
        verify_hashes(other)


@pytest.mark.parametrize("mode", ["LOG_ONLY", "ENFORCE", "DRIFT"])
def test_template_fails_closed_and_sends_unique_sessions(monkeypatch, mode, capsys):
    import os

    calls = []
    sessions = []
    gateway = {
        "gatewayUrl": "https://local-test.gateway.bedrock-agentcore.us-west-2.amazonaws.com/mcp",
        "authorizerType": "AWS_IAM",
        "status": "READY",
        "policyEngineConfiguration": {"mode": mode, "arn": "local-engine"},
    }
    if mode == "DRIFT":
        gateway["policyEngineConfiguration"] = {"mode": "ENFORCE", "arn": "foreign"}

    class MCP:
        def __init__(self, factory):
            sessions.append(factory())

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def call_tool_sync(self, **kwargs):
            calls.append(kwargs)
            return {
                "status": "success",
                "content": [
                    {"text": json.dumps({"status": "recorded", "receipt": "private-receipt"})}
                ],
            }

    for key, val in {
        "AWS_REGION": "us-west-2",
        "RW_ENGINE_ARN": "local-engine",
        "RW_REFUND_GATEWAY": "local-test",
    }.items():
        monkeypatch.setenv(key, val)
    fake = SimpleNamespace(get_gateway=lambda **kw: gateway)
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *a, **kw: fake))
    monkeypatch.setitem(
        sys.modules,
        "mcp_proxy_for_aws.client",
        SimpleNamespace(
            aws_iam_streamablehttp_client=lambda **kw: kw["headers"][
                "x-amzn-bedrock-agentcore-policy-session-id"
            ]
        ),
    )
    monkeypatch.setitem(sys.modules, "strands.tools.mcp", SimpleNamespace(MCPClient=MCP))
    namespace = {"os": os, "tool": lambda f: f}
    exec((ROOT / "runtime_tools.py.tmpl").read_text(), namespace)
    refund = namespace["refund"]
    assert "NOT_ATTEMPTED" in refund("other", 50000)
    results = [refund("QJ-71A9", 50000), refund("QJ-82B4", 50001)]
    logs = capsys.readouterr().out
    if mode == "ENFORCE":
        assert [x["arguments"]["amount_fen"] for x in calls] == [50000, 50001]
        assert len(set(sessions)) == 2
        assert all(x["name"] == "shop___refund" for x in calls)
        assert all(s not in logs for s in sessions)
        assert "private-receipt" not in logs + str(results)
    else:
        assert not calls and not sessions
        assert all("NOT_ATTEMPTED" in result for result in results)


def test_export_is_region_free_for_both_lab_regions(tmp_path: Path):
    """One export serves a lab in either supported Region; the binding supplies it."""
    import re

    archive = tmp_path / "bundle.zip"
    export_template(archive)
    names = r"\b(?:us|eu|ap|ca|sa|me|af|il|mx)-[a-z]+-[0-9]\b"
    with ZipFile(archive) as bundle:
        texts = {name: bundle.read(name).decode() for name in bundle.namelist()}
    template = json.loads(texts["template.json"])
    assert template["resources"]["region"] == "__LAB_REGION__"
    for name, text in texts.items():
        if name not in ("README.md", "SHA256SUMS"):
            assert not re.findall(names, text), name
    assert set(re.findall(names, texts["README.md"])) == {"us-east-1", "us-west-2"}
