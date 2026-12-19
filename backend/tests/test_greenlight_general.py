"""Greenlight as a general Launchpad feature (app/greenlight_steward): hermetic.

A conversation's scope can be any MCP Gateway the workspace manages in Launchpad with a
policy engine attached. Pinned here: what qualifies a gateway (read through a stub
AgentCore control client), that commands are checked against that gateway's scope and
not the refund lab's prefixes, the results location, the preview availability check
(no AWS call), that a conversation refuses a gateway whose engine changed, and that the
plugin's credentials follow the workspace (a spoke's assumed role included).
"""

import json
from types import SimpleNamespace

import pytest

from app.core.errors import AppError, NotFoundError
from app.greenlight_steward import binding, commands, scopes, service
from app.services import aws_clients

ACCOUNT = "111122223333"
REGION = "us-east-1"
GW = "orders-gw-abcdefghij"
ENGINE = "orders_engine-0123456789"
BUCKET = f"launchpad-artifacts-{ACCOUNT}-{REGION}"
GW_ARN = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{GW}"
ENGINE_ARN = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:policy-engine/{ENGINE}"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/orders-gateway-role"
FN = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:orders-tool"


class NotFound(Exception):
    pass


class FakeControl:
    exceptions = SimpleNamespace(ResourceNotFoundException=NotFound)

    def __init__(self, *, gateway=None, tags=None, targets=None):
        self.gateway = gateway
        self.tags = tags if tags is not None else {
            "agentcore-launchpad:managed": "true",
            "agentcore-launchpad:managed-by": "agentcore-launchpad",
        }
        self.targets = targets if targets is not None else [{
            "targetId": "t1",
            "targetConfiguration": {"mcp": {"lambda": {"lambdaArn": FN + ":live"}}},
        }]

    def get_gateway(self, gatewayIdentifier):
        if self.gateway is None:
            raise NotFound()
        return self.gateway

    def list_tags_for_resource(self, resourceArn):
        return {"tags": self.tags}

    def list_gateway_targets(self, gatewayIdentifier, maxResults, **kw):
        return {"items": [{"targetId": t["targetId"]} for t in self.targets]}

    def get_gateway_target(self, gatewayIdentifier, targetId):
        return next(t for t in self.targets if t["targetId"] == targetId)


def gateway(**over):
    return {
        "gatewayId": GW, "gatewayArn": GW_ARN, "protocolType": "MCP", "roleArn": ROLE,
        "policyEngineConfiguration": {"arn": ENGINE_ARN, "mode": "LOG_ONLY"},
        **over,
    }


WS = SimpleNamespace(id="ws1", account_id=ACCOUNT, region=REGION,
                     resources={"artifacts_bucket": BUCKET})
CFG = binding.StewardConfig(plugin_dir="/opt/greenlight/skills/agent-policies")


def scope(control=None, cfg=CFG, ws=WS):
    return scopes.gateway_scope(ws, GW, cfg, control or FakeControl(gateway=gateway()))


def test_a_managed_gateway_with_an_engine_is_a_scope():
    s = scope()
    assert (s.kind, s.key, s.gateway_id, s.engine_id) == ("gateway", GW, GW, ENGINE)
    assert s.gateway_arn == GW_ARN and s.engine_arn == ENGINE_ARN
    assert s.gateway_role_arn == ROLE
    assert s.target_function_arns == (FN,)  # the alias names the same function
    assert (s.results_bucket, s.results_prefix) == (BUCKET, f"greenlight/{GW}/")
    assert s.dashboard == f"PolicyBuilder-{GW}"
    assert not s.resource_prefixes and not s.context_read


@pytest.mark.parametrize("control,code,status", [
    (FakeControl(gateway=None), "gateway_not_found", 404),
    (FakeControl(gateway=gateway(protocolType="A2A")), "gateway_unsupported", 409),
    (FakeControl(gateway=gateway(), tags={}), "gateway_not_managed", 409),
    (FakeControl(gateway=gateway(policyEngineConfiguration=None)), "no_policy_engine", 409),
    (FakeControl(gateway=gateway(
        gatewayArn=f"arn:aws:bedrock-agentcore:us-west-2:{ACCOUNT}:gateway/{GW}")),
     "gateway_unsupported", 409),
])
def test_a_gateway_that_does_not_qualify_says_why(control, code, status):
    with pytest.raises(AppError) as err:
        scope(control)
    assert err.value.code == f"greenlight_steward.{code}"
    assert err.value.status_code == status


def test_results_location_is_configurable():
    cfg = binding.StewardConfig(plugin_dir="/p", results_bucket="team-greenlight-results",
                                results_prefix="policies/{scope}")
    s = scope(cfg=cfg)
    assert (s.results_bucket, s.results_prefix) == ("team-greenlight-results", f"policies/{GW}/")
    with pytest.raises(AppError) as err:
        scope(ws=SimpleNamespace(id="ws1", account_id=ACCOUNT, region=REGION, resources={}))
    assert err.value.code == "greenlight_steward.no_results_bucket"


def parse(s, command, stdin=None):
    return commands.parse(command, stdin, scope=s, project_dir="/state/x",
                          profile=binding.PROFILE)


def test_commands_are_checked_against_the_gateway_scope():
    s = scope()
    ok = [
        GW_ARN, f"{GW_ARN}/target/t1", ENGINE_ARN, f"{ENGINE_ARN}/policy/pb_1", ROLE, FN,
        f"arn:aws:cloudwatch::{ACCOUNT}:dashboard/PolicyBuilder-{GW}",
        f"arn:aws:s3:::{BUCKET}/greenlight/{GW}/simulations/x.json",
        f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:"
        f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{GW}:*",
    ]
    for arn in ok:
        parse(s, f"sh scripts/run project.runs abandon --reason {arn}")
    refused = [
        f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/other-gw-abcdefghij",
        f"arn:aws:iam::{ACCOUNT}:role/rw90-{ACCOUNT}-gateway",  # the lab's prefix: not here
        f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:payments-tool",
        f"arn:aws:cloudwatch::{ACCOUNT}:dashboard/PolicyBuilder-other",
        f"arn:aws:context:{REGION}:{ACCOUNT}:agent-context/ac1",
        f"arn:aws:s3:::rw90-{ACCOUNT}-evidence/calls/x",
        # a log group that only mentions the gateway, and a gateway ARN with no account
        f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/x/{GW}-copy",
        f"arn:aws:bedrock-agentcore:::gateway/{GW}",
    ]
    for arn in refused:
        with pytest.raises(commands.CommandError):
            parse(s, f"sh scripts/run project.runs abandon --reason {arn}")
    parse(s, f"sh scripts/run agentcore.gateways get --gateway {GW}")
    # a bucket member names the scope's results bucket or nothing
    with pytest.raises(commands.CommandError):
        parse(s, "sh scripts/run project.config save --input -",
              json.dumps({"resultsBucket": "greenlight-results-x"}))
    saved = parse(s, "sh scripts/run project.config save --input -", json.dumps({}))
    assert json.loads(saved.stdin)["resultsBucket"] == BUCKET


def test_availability_needs_no_aws_call(monkeypatch):
    binding.reset_access_for_tests()
    try:
        info = binding.availability(ACCOUNT, "us-west-2", CFG)
        assert info["region_supported"] is False and info["usable"] is False
        assert info["regions"] == ["us-east-1"]
        assert binding.availability(ACCOUNT, REGION, CFG)["usable"] is True
        listed = binding.StewardConfig(plugin_dir="/p", accounts=["999999999999"],
                                       regions=["us-east-1", "us-west-2"])
        assert binding.availability(ACCOUNT, "us-west-2", listed)["account_allowlisted"] is False
        with pytest.raises(AppError) as err:
            binding.require_usable(ACCOUNT, "us-west-2", CFG)
        assert err.value.code == "greenlight_steward.preview_unavailable"
        # the first refused Greenlight call is remembered: later requests say so up front
        steward = binding.Steward(scope=scope(), config=CFG, workspace_id="ws1")
        cmd = parse(steward.scope, "sh scripts/run project.checks run --project-dir <project>")
        service.note_access(steward, cmd, {"exitCode": 1,
                                           "result": {"error": "x", "reason": "access_denied"}})
        assert binding.availability(ACCOUNT, REGION, CFG)["access"] == "denied"
        with pytest.raises(AppError):
            binding.require_usable(ACCOUNT, REGION, CFG)
        # a local-only action never decides it
        binding.reset_access_for_tests()
        cfg_cmd = parse(steward.scope, "sh scripts/run project.config show --project-dir <project>")
        denied = {"exitCode": 1, "result": {"reason": "access_denied"}}
        service.note_access(steward, cfg_cmd, denied)
        assert binding.availability(ACCOUNT, REGION, CFG)["access"] == "unknown"
    finally:
        binding.reset_access_for_tests()


def test_config_reads_lists_from_the_env_json():
    cfg = binding.StewardConfig.model_validate(json.loads(json.dumps({
        "plugin_dir": "/p", "regions": ["us-east-1"], "accounts": [ACCOUNT],
        "results_bucket": "b-results", "results_prefix": "gl/{scope}/",
    })))
    assert cfg.regions == ["us-east-1"] and cfg.accounts == [ACCOUNT]


def test_a_conversation_refuses_a_gateway_whose_engine_changed(monkeypatch):
    steward = binding.Steward(scope=scope(), config=CFG, workspace_id="ws1")
    monkeypatch.setattr(binding, "resolve_scope", lambda *a, **k: steward)
    row = SimpleNamespace(scope_kind="gateway", scope_ref=GW, scope_engine="old-engine",
                          owner_principal="user:7")
    with pytest.raises(AppError) as err:
        service.conversation_steward(WS, None, row)
    assert err.value.code == "greenlight_steward.scope_changed"
    row.scope_engine = ENGINE
    got = service.conversation_steward(WS, None, row)
    assert got.scope == steward.scope and got.owner == "user:7"


def test_the_project_folder_is_per_scope_and_owner():
    a = binding.Steward(scope=scope(), config=CFG, workspace_id="ws1", owner="user:1")
    b = binding.Steward(scope=scope(), config=CFG, workspace_id="ws1", owner="user:2")
    assert a.project_dir.name.startswith(f"{ACCOUNT}-{REGION}-{GW}-")
    assert a.project_dir != b.project_dir and a.project_dir.parent == b.project_dir.parent
    # the private AWS config lives outside every project folder
    assert a.project_dir not in a.private_dir.parents and a.private_dir != a.project_dir


def test_plugin_credentials_follow_the_workspace(monkeypatch):
    seen = {}

    class Creds:
        _expiry_time = None

        def get_frozen_credentials(self):
            return SimpleNamespace(access_key="AK", secret_key="SK", token="TK")

    def fake_session(account, region, role_arn=None, external_id=None):
        seen["args"] = (account, region, role_arn, external_id)
        return SimpleNamespace(get_credentials=lambda: Creds())

    monkeypatch.setattr(aws_clients, "get_session", fake_session)
    ctx = SimpleNamespace(account_id=ACCOUNT, region=REGION,
                          role_arn=f"arn:aws:iam::{ACCOUNT}:role/launchpad-workspace",
                          external_id="x")
    out = aws_clients.credential_process_output(ctx)
    assert seen["args"][2].endswith("role/launchpad-workspace")
    assert out == {"Version": 1, "AccessKeyId": "AK", "SecretAccessKey": "SK", "SessionToken": "TK"}


def test_credential_helper_refuses_another_account(monkeypatch, tmp_path):
    from app.greenlight_steward import credentials
    from app.services import workspace

    monkeypatch.setattr(workspace, "context_for_workspace",
                        lambda wid: SimpleNamespace(account_id="999999999999", region=REGION))
    settings = tmp_path / "helper.json"
    settings.write_text(json.dumps({"env": {}, "workspace_id": "ws1", "account": ACCOUNT,
                                    "region": REGION}))
    settings.chmod(0o600)
    assert credentials.main([str(settings)]) == 3


def verified(monkeypatch):
    check = {"installed": True, "version": binding.PLUGIN_VERSION, "verified": True,
             "usable": True, "reason": None}
    monkeypatch.setattr(binding, "plugin_check", lambda cfg: dict(check))


def test_routes_are_off_without_the_plugin(client):
    assert client.get("/api/greenlight-steward").json() == {"enabled": False}
    r = client.post("/api/greenlight-steward/conversations",
                    json={"scope": {"kind": "gateway", "gateway_id": GW}})
    assert r.status_code == 404
    assert client.get(f"/api/greenlight-steward/gateways/{GW}").status_code == 404


def test_status_reports_the_preview_without_calling_aws(client, monkeypatch):
    monkeypatch.setattr(binding, "config", lambda: CFG)
    verified(monkeypatch)
    body = client.get("/api/greenlight-steward").json()
    assert body["enabled"] is True and body["installed"] is False
    assert body["refund_lab"] is None
    assert set(body["preview"]) >= {"region", "region_supported", "account_allowlisted", "access"}


def test_a_gateway_conversation_needs_the_installed_preset(client, monkeypatch):
    monkeypatch.setattr(binding, "config", lambda: CFG)
    verified(monkeypatch)
    steward = binding.Steward(scope=scope(), config=CFG)
    monkeypatch.setattr(binding, "resolve_gateway", lambda ws, gid, control: steward)
    import app.services.agentcore.client as agentcore_client

    monkeypatch.setattr(agentcore_client, "control_client", lambda ctx: object())
    r = client.post("/api/greenlight-steward/conversations",
                    json={"scope": {"kind": "gateway", "gateway_id": GW}})
    assert r.status_code == 409 and r.json()["code"] == "greenlight_steward.not_installed"
    r = client.post("/api/greenlight-steward/conversations",
                    json={"scope": {"kind": "gateway", "gateway_id": "bad id"}})
    assert r.status_code == 422


def test_unknown_change_is_404_for_everyone(client, monkeypatch):
    monkeypatch.setattr(binding, "config", lambda: CFG)
    verified(monkeypatch)
    r = client.post("/api/greenlight-steward/changes/nope/confirm", json={"code": "ABCDEF"})
    assert r.status_code == 404
    assert isinstance(NotFoundError("x", "y"), AppError)
