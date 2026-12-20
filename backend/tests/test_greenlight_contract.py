"""Contract: what the gate writes for ``project.config save`` is settings the plugin
accepts (review B1).

``settings_problem`` is Launchpad's own reading of the plugin's published settings
format for an AgentCore gateway target (release 0.2.2: the top-level keys it takes,
the target's required fields, ``gatewayRole`` as ``{"gatewayId", "arn"}`` for the
target's own gateway, a policy engine ARN in the project's account and Region, a log
group name, a results bucket and key prefix). It is written here from that format,
not from the plugin's code. Hermetic.
"""

import json
import re

import pytest

from app.greenlight_steward import binding, commands, scopes

ACCOUNT = "123456789012"
REGION = "us-east-1"
TOP_KEYS = {
    "profile", "enforceProfile", "account", "region", "resultsBucket", "resultsKeyPrefix",
    "context", "fetchMaxBytes", "fetchSessionAgeHours", "runtimeArn", "targetType",
    "target", "sources", "targetTraces",
}
ENGINE_ARN = re.compile(
    r"arn:aws:bedrock-agentcore:([a-z0-9-]+):([0-9]{12}):policy-engine/[A-Za-z0-9_-]+")
GATEWAY_ARN = re.compile(
    r"arn:aws:bedrock-agentcore:([a-z0-9-]+):([0-9]{12}):gateway/[A-Za-z0-9_-]+")
ROLE_ARN = re.compile(r"arn:aws:iam::([0-9]{12}):role/[A-Za-z0-9+=,.@_/-]+")
LOG_GROUP = re.compile(r"[A-Za-z0-9_./#-]{1,512}")
BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")


def settings_problem(settings) -> str | None:
    if not isinstance(settings, dict):
        return "not an object"
    if set(settings) - TOP_KEYS:
        return f"unknown keys {sorted(set(settings) - TOP_KEYS)}"
    missing = [k for k in ("profile", "account", "region")
               if not (isinstance(settings.get(k), str) and settings.get(k))]
    if missing:
        return f"{missing[0]} missing"
    if "agentcore" != settings.get("targetType"):
        return "targetType"
    target = settings.get("target")
    if not isinstance(target, dict):
        return "target"
    for key in ("gatewayId", "name", "arn"):
        if not isinstance(target.get(key), str) or not target[key]:
            return f"target.{key}"
    found = GATEWAY_ARN.fullmatch(target["arn"])
    if not found or found.groups() != (settings["region"], settings["account"]):
        return "target.arn"
    if "gatewayRole" in target:
        role = target["gatewayRole"]
        if not (isinstance(role, dict) and sorted(role) == ["arn", "gatewayId"]):
            return "gatewayRole shape"
        if role["gatewayId"] != target["gatewayId"]:
            return "gatewayRole gateway"
        found = ROLE_ARN.fullmatch(str(role["arn"]))
        if not found or found.group(1) != settings["account"] or "*" in role["arn"]:
            return "gatewayRole arn"
    if "policyEngineArn" in target:
        found = ENGINE_ARN.fullmatch(str(target["policyEngineArn"]))
        if not found or found.groups() != (settings["region"], settings["account"]):
            return "policyEngineArn"
    group = target.get("logGroup")
    if group is not None and not (isinstance(group, str) and LOG_GROUP.fullmatch(group)):
        return "logGroup"
    if "resultsBucket" in settings:
        if not BUCKET.fullmatch(str(settings["resultsBucket"])):
            return "resultsBucket"
        prefix = settings.get("resultsKeyPrefix", "greenlight/")
        if not isinstance(prefix, str) or prefix.startswith("/") or "//" in prefix \
                or ".." in prefix or "*" in prefix or "?" in prefix:
            return "resultsKeyPrefix"
    elif "resultsKeyPrefix" in settings:
        return "resultsKeyPrefix needs resultsBucket"
    return None


GW = "orders-gw-abcdefghij"
GATEWAY = scopes.GreenlightScope(
    kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW,
    engine_id="orders_engine-0123456789",
    results_bucket=f"launchpad-artifacts-{ACCOUNT}-{REGION}",
    results_prefix=f"greenlight/{GW}/", gateway_role_arn=f"arn:aws:iam::{ACCOUNT}:role/gw-role",
    name="orders-gw",
)
LAB_PREFIX = f"rw90-{ACCOUNT}"
LAB = scopes.GreenlightScope(
    kind="refund_lab", key=LAB_PREFIX, account=ACCOUNT, region=REGION,
    gateway_id=f"{LAB_PREFIX}-refund-abcdefghij", engine_id="rw90_engine-ac9z0uauev",
    results_bucket=f"launchpad-artifacts-{ACCOUNT}-{REGION}",
    results_prefix=f"greenlight/{LAB_PREFIX}/",
    gateway_role_arn=f"arn:aws:iam::{ACCOUNT}:role/{LAB_PREFIX}-gateway",
    resource_prefixes=(LAB_PREFIX,),
    extra_log_groups=(f"{scopes.VENDED_GATEWAY_LOGS}{LAB_PREFIX}",),
    name=f"{LAB_PREFIX}-refund",
)
NO_ROLE = scopes.GreenlightScope(
    kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW,
    engine_id="orders_engine-0123456789",
    results_bucket=f"launchpad-artifacts-{ACCOUNT}-{REGION}", results_prefix=f"greenlight/{GW}/",
)


def saves(scope):
    """What a model might send for onboarding's save, as the skill describes it."""
    full = {
        "profile": "default", "account": scope.account, "region": scope.region,
        "resultsBucket": scope.results_bucket, "resultsKeyPrefix": scope.results_prefix,
        "targetType": "agentcore", "targetTraces": True,
        "target": {"gatewayId": scope.gateway_id, "name": scope.gateway_name,
                   "arn": scope.gateway_arn, "policyEngineArn": scope.engine_arn,
                   "logGroup": scope.log_groups[0]},
    }
    yield full
    yield {**full, "target": {**full["target"], "gatewayRole": scope.gateway_role_arn}}
    yield {**full, "target": {"gatewayId": scope.gateway_id, "arn": scope.gateway_arn}}
    yield {"profile": "x", "account": scope.account, "region": scope.region,
           "targetType": "agentcore", "target": {"gatewayId": "x", "arn": scope.gateway_arn,
                                                 "logGroup": ""}}
    yield {**full, "sources": [{"id": "s1", "kind": "cloudwatch-logs", "account": scope.account,
                                "region": scope.region, "profile": "p", "reason": "r",
                                "location": scope.log_groups[0]}]}


@pytest.mark.parametrize("scope", [GATEWAY, LAB, NO_ROLE], ids=["gateway", "lab", "no-role"])
def test_the_gates_save_satisfies_the_plugins_settings_format(scope):
    for sent in saves(scope):
        cmd = commands.parse(
            "sh scripts/run project.config save --project-dir <project> --input - --onboarding",
            json.dumps(sent), scope=scope, project_dir="/p", profile=binding.PROFILE)
        saved = json.loads(cmd.stdin)
        assert settings_problem(saved) is None, (sent, saved)
        assert "sources" not in saved


def test_the_validator_catches_the_review_b1_shape():
    bad = {"profile": "p", "account": ACCOUNT, "region": REGION, "targetType": "agentcore",
           "target": {"gatewayId": GW, "name": "x", "arn": GATEWAY.gateway_arn,
                      "gatewayRole": GATEWAY.gateway_role_arn}}
    assert settings_problem(bad) == "gatewayRole shape"
