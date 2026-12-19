"""The Greenlight steward's command gate against the review's probes (H1, H2, M1, L1, L5).

Each probe the review found passing that should not is refused here; each probe it
found working as intended still behaves the same; and the commands of the plugin's
normal flow, written as its instructions write them, all pass. Hermetic: ``parse`` is
pure, no plugin and no AWS.

The scope is a managed gateway, as in the review: account 123456789012, us-east-1.
"""

import json
import shlex

import pytest

from app.greenlight_steward import binding, commands, scopes

ACCOUNT = "123456789012"
REGION = "us-east-1"
GW = "gw-abcdefghij"
ENGINE = "eng-1234567890"
BUCKET = f"launchpad-artifacts-{ACCOUNT}-{REGION}"
PREFIX = f"greenlight/{GW}/"
PROJECT = "/srv/launchpad/data/greenlight-steward/projects/p1"
GW_ARN = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/{GW}"
ENGINE_ARN = f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:policy-engine/{ENGINE}"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/gw-role"
LOGS = f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{GW}"
RUN = "sh scripts/run "

SCOPE = scopes.GreenlightScope(
    kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW,
    engine_id=ENGINE, results_bucket=BUCKET, results_prefix=PREFIX, gateway_role_arn=ROLE,
)


def parse(command, stdin=None, scope=SCOPE):
    return commands.parse(RUN + command, stdin, scope=scope, project_dir=PROJECT,
                          profile=binding.PROFILE)


# ---------------------------------------------------------------------------
# the probes the review found passing: refused now
# ---------------------------------------------------------------------------

REFUSED_NOW = {
    # A1-A3, A5: prefixes of fixed options reach them under the plugin's argparse
    "A1": ("project.config show --project /etc", None),
    "A2": ("project.config show --project-d=/home/ubuntu/.aws", None),
    "A3": (f"agentcore.gateways get --prof default --region {REGION} --gateway {GW}", None),
    "A5": ("project.config show --enforce-prof admin", None),
    # the plugin's own read path: a prefix after the fixed folder overrides it
    "A1b": ("authoring.source read --project-dir <project> --project / --source etc/passwd",
            None),
    "A1c": ("authoring.source read --project / --source home/u/launchpad.db", None),
    # A6, A9, A10: a resource option's prefix, a short option, a positional argument
    "A6": (f"agentcore.gateways get --gate other-gw --region {REGION}", None),
    "A9": ("agentcore.gateways get -g other-gw", None),
    "A10": ("agentcore.gateways get other-gw", None),
    # A11-A17: resource options outside the scope
    "A11": ("agentcore.gateways get --name other-gw", None),
    "A12": ("agentcore.policies fetch --policy-id p-1", None),
    "A13": ("agentcore.gateways get --function-name payments", None),
    "A14": ("agentcore.gateways get --role-name AdminRole", None),
    "A15": ("environment.prerequisites results-bucket --bucket attacker-bucket", None),
    "A15b": ("environment.prerequisites results-bucket --buc attacker-bucket", None),
    "A15c": ("environment.prerequisites results-bucket --key-prefix other/", None),
    "A16": ("cloudwatch.events fetch --project-dir <project> --log-group /aws/other/agent",
            None),
    "A16b": ("agentcore.traces session-ids --log-group aws/spans", None),
    "A17": ("agentcore.gateways get --dashboard PolicyBuilder-other", None),
    # B4-B7: Regions of other partitions, and a Region inside a label
    "B4": ("aws.regions check --region cn-north-1", None),
    "B5": ("aws.regions check --region us-iso-east-1", None),
    "B6": ("aws.regions check --region eusc-de-east-1", None),
    # C2, C6: an ARN with no account or Region; a log group that only mentions the gateway
    "C2": (f"project.runs abandon --reason arn:aws:bedrock-agentcore:::gateway/{GW}", None),
    "C6": (f"project.runs abandon --reason arn:aws:logs:{REGION}:{ACCOUNT}:log-group:"
           f"/x/{GW}-copy", None),
    # D6-D8: abbreviated, plugin-unknown and invented actions
    "D6": ("agentcore.deploy appl --project-dir <project>", None),
    "D7": ("agentcore.policies delete --policy-id p-1", None),
    "D8": ("agentcore.policies push-live --project-dir <project>", None),
    "export": ("agentcore.deploy export --project-dir <project> --mode enforce", None),
    # E11: a NUL byte; E14: a look-alike dash; E20-E22: path and URL options
    "E11": ("project.runs abandon --reason a\x00b", None),
    "E14": ("project.config show --project\u2010dir /etc", None),
    "E20": ("authoring.source read --path /srv/launchpad/data/launchpad.db", None),
    "E21": ("authoring.source read --file ~/.aws/credentials", None),
    "E22": ("context.read read --url http://169.254.169.254/latest", None),
    # --input reads only stdin; a --source outside the project folder
    "input-file": ("authoring.gate check --input /home/u/.aws/cli/cache/x.json", None),
    "source-up": ("authoring.source read --source ../../etc/passwd", None),
    "source-home": ("authoring.source read --source ~/.ssh/id_rsa", None),
    "source-abs": ("authoring.source read --source /etc/passwd", None),
    # F6, F7: a profile that is not a name
    "F6": ("project.config save --input -", json.dumps({"profile": {"name": "admin"}})),
    "F7": ("project.config save --input -", json.dumps({"profile": ["admin"]})),
    # F12, F14, F15: stdin that is not plain JSON
    "F12": ("project.config save --input -", "region: us-west-2"),
    "F14": ("services.check ask --input -", '{"n": NaN}'),
    "F15": ("services.check ask --input -", "[" * 20000 + "]" * 20000),
    # F17: the snake-case spelling of a fixed key
    "F17": ("project.config save --input -", json.dumps({"enforce_profile": "admin"})),
    # L1: a lone surrogate in stdin
    "L1": ("services.check ask --input -", '{"q": "\\ud800"}'),
    # options given twice, an option with a value it does not take, a bare --
    "twice": ("agentcore.deploy plan --mode enforce --mode log-only", None),
    "flag-value": ("project.config save --input - --onboarding=yes", None),
    "dashdash": ("project.config show -- --project-dir /etc", None),
    # stdin to a command that does not read it
    "stdin-unused": ("project.config show", json.dumps({"x": 1})),
    # the context modules belong to the refund lab's scope only
    "context": ("context.read read --project-dir <project>", None),
}


@pytest.mark.parametrize("probe", sorted(REFUSED_NOW))
def test_review_probes_are_refused(probe):
    command, stdin = REFUSED_NOW[probe]
    with pytest.raises(commands.CommandError):
        parse(command, stdin)


def test_a_missing_profile_is_added_not_left_to_the_default_chain():  # A4 / M5
    cmd = parse(f"agentcore.gateways get --region {REGION} --gateway {GW}")
    assert cmd.option("--profile") == binding.PROFILE


def test_saved_settings_name_only_the_scope(monkeypatch):  # F1 and the H1 retarget path
    other = "other-gw-0123456789"
    sent = {
        "targetType": "agentcore",
        "target": {"gatewayId": other, "name": "x", "arn": GW_ARN, "logGroup": LOGS,
                   "policyEngineArn": ENGINE_ARN.replace(ENGINE, "eng-other00000")},
        "profile": "admin", "region": REGION, "account": ACCOUNT,
        "resultsBucket": BUCKET, "resultsKeyPrefix": "elsewhere/",
    }
    # an id the scope does not own is refused outright wherever it appears
    with pytest.raises(commands.CommandError):
        parse("project.config save --project-dir <project> --input - --onboarding",
              json.dumps(sent))
    # a target that names nothing foreign is still written by Launchpad
    sent["target"]["gatewayId"] = "x"
    sent["target"]["policyEngineArn"] = ""
    cmd = parse("project.config save --project-dir <project> --input - --onboarding",
                json.dumps(sent))
    saved = json.loads(cmd.stdin)
    assert saved["target"] == {"gatewayId": GW, "name": "gw", "arn": GW_ARN, "logGroup": LOGS,
                               "policyEngineArn": ENGINE_ARN,
                               "gatewayRole": {"gatewayId": GW, "arn": ROLE}}
    assert saved["targetType"] == "agentcore" and saved["profile"] == binding.PROFILE
    assert (saved["resultsBucket"], saved["resultsKeyPrefix"]) == (BUCKET, PREFIX)
    for bad in ({"targetType": "strands-box"}, {"target": "gw"},
                {"target": {"gatewayId": "x", "logGroup": "/aws/other"}}):
        with pytest.raises(commands.CommandError):
            parse("project.config save --input -", json.dumps(bad))


@pytest.mark.parametrize("stdin", [
    {"bucket": "attacker-bucket"}, {"resultsBucket": "greenlight-results-x"},
    {"source": {"bucketName": "other-logs"}}, {"buckets": ["other-logs"]},
    {"bucket": {"name": "x"}},
])
def test_a_bucket_member_names_only_the_results_bucket(stdin):  # live test, item 2
    with pytest.raises(commands.CommandError):
        parse("services.check ask --input -", json.dumps(stdin))


@pytest.mark.parametrize("stdin", [
    {"location": "s3://other-logs/AWSLogs/"},
    {"x": [{"location": "s3://other-logs/"}]},
    {"logGroup": "/aws/other/agent"},
    {"target": {"logGroup": ["/aws/other"]}},
])
def test_s3_locations_and_log_groups_name_only_the_scope(stdin):  # review 2 L1
    with pytest.raises(commands.CommandError):
        parse("services.check ask --input -", json.dumps(stdin))


def test_the_scopes_own_location_and_log_group_pass():
    parse("services.check ask --input -", json.dumps({
        "location": f"s3://{BUCKET}/{PREFIX}simulations/", "logGroup": LOGS,
        "other": {"location": "requirements/rule.md"}}))


def test_survey_takes_no_locations():  # review 2 L1
    with pytest.raises(commands.CommandError) as err:
        parse("project.sources survey --project-dir <project> --source both --input -",
              json.dumps({"locations": [{"profile": "p", "location": f"s3://{BUCKET}/x/"}]}))
    assert err.value.reason == "not_available"
    parse("project.sources survey --project-dir <project> --source both --input -",
          json.dumps({"locations": []}))


def test_the_results_bucket_and_an_empty_one_pass():
    parse("services.check ask --input -", json.dumps({"bucket": BUCKET, "bucketName": ""}))


@pytest.mark.parametrize("key", ["region", "awsRegion", "account", "gatewayId",
                                 "policyEngineArn", "engineId", "decisionLogOwner",
                                 "logGroup", "location"])
@pytest.mark.parametrize("value", ["us-west-2", "999999999999", "other-gw-0123456789"])
def test_structured_stdin_members_are_checked(key, value):
    if key in ("logGroup", "location") and value == "999999999999":
        return  # a 12-digit log group name is not an account; nothing to check
    with pytest.raises(commands.CommandError):
        parse("services.check ask --input -", json.dumps({"x": {key: [value]}}))


def test_an_arn_is_checked_in_any_member():
    with pytest.raises(commands.CommandError):
        parse("services.check ask --input -",
              json.dumps({"anyKey": {"deep": ["arn:aws:iam::999999999999:role/Admin"]}}))


@pytest.mark.parametrize("stdin", [
    # N2: rule text, names and descriptions are free text, not resource names
    {"name": "refund-validation"},
    {"tools": ["payment-processing", "billing-statements"]},
    {"text": "never ship to us-west-2 customers"},
    {"entries": [{"text": "data stays in eu-west-1; order 123456789012 is a test"}]},
])
def test_free_text_is_not_read_as_resource_names(stdin):
    parse("authoring.requirements record --input -", json.dumps(stdin))


@pytest.mark.parametrize("command", [
    "project.policies describe --policy p1 --name cap-refundxxxx",
    "project.policies describe --policy p1 --title 'Keep data in us-west-2'",
    f"project.asks confirm --account {ACCOUNT} --region {REGION} --target "
    '"AgentCore Gateway x (us-west-2)"',  # a display label (review B7, now free text)
])
def test_free_text_options_are_not_read_as_resource_names(command):
    parse(command)


def test_a_heredoc_says_to_use_stdin():  # review N6
    with pytest.raises(commands.CommandError) as err:
        parse("authoring.gate check --input - <<'EOF'\n{\"ok\": true}\nEOF")
    assert "stdin" in str(err.value)


def test_project_asks_runtime_takes_the_gateways_name():  # review N4
    named = scopes.GreenlightScope(
        kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW,
        engine_id=ENGINE, results_bucket=BUCKET, results_prefix=PREFIX, name="orders")
    parse("project.asks runtime --gateway orders", scope=named)
    assert SCOPE.gateway_name == "gw"
    parse("project.asks runtime --gateway gw")
    with pytest.raises(commands.CommandError):
        parse("project.asks runtime --gateway payments", scope=named)
    with pytest.raises(commands.CommandError):
        parse("agentcore.gateways get --gateway orders", scope=named)


def test_sources_are_not_saved_and_fetch_takes_no_source_id():  # review N1
    cmd = parse("project.config save --input -", json.dumps({
        "targetType": "agentcore", "target": {"gatewayId": GW, "name": "x", "arn": GW_ARN},
        "sources": [{"id": "s1", "kind": "cloudwatch-logs", "account": ACCOUNT,
                     "region": REGION, "profile": "p", "reason": "r",
                     "location": "/aws/other/agent"}],
    }))
    assert "sources" not in json.loads(cmd.stdin)
    with pytest.raises(commands.CommandError) as err:
        parse("cloudwatch.events fetch --project-dir <project> --source-id s1")
    assert err.value.reason == "unknown_option"


@pytest.mark.parametrize("role", [ROLE, {"gatewayId": "x", "arn": ROLE}, {"arn": ROLE}])
def test_the_gateway_role_is_written_in_the_plugins_shape(role):  # review B1
    cmd = parse("project.config save --input -", json.dumps({
        "targetType": "agentcore",
        "target": {"gatewayId": GW, "name": "x", "arn": GW_ARN, "gatewayRole": role}}))
    assert json.loads(cmd.stdin)["target"]["gatewayRole"] == {"gatewayId": GW, "arn": ROLE}


@pytest.mark.parametrize("role", ["arn:aws:iam::123456789012:role/other",
                                  {"gatewayId": GW, "arn": "arn:aws:iam::123456789012:role/x"},
                                  {"gatewayId": "other-gw-0123456789", "arn": ROLE}])
def test_a_gateway_role_outside_the_scope_is_refused(role):
    with pytest.raises(commands.CommandError):
        parse("project.config save --input -", json.dumps({
            "targetType": "agentcore",
            "target": {"gatewayId": GW, "name": "x", "arn": GW_ARN, "gatewayRole": role}}))


def test_the_target_name_is_always_the_scopes():  # review 2 L2
    cmd = parse("project.config save --input -", json.dumps({
        "targetType": "agentcore",
        "target": {"gatewayId": GW, "name": "payments-gateway", "arn": GW_ARN}}))
    assert json.loads(cmd.stdin)["target"]["name"] == SCOPE.gateway_name


def test_a_scope_without_a_gateway_role_saves_none():
    bare = scopes.GreenlightScope(
        kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW,
        engine_id=ENGINE, results_bucket=BUCKET, results_prefix=PREFIX)
    cmd = parse("project.config save --input -", json.dumps({
        "targetType": "agentcore",
        "target": {"gatewayId": GW, "arn": GW_ARN}}), scope=bare)
    target = json.loads(cmd.stdin)["target"]
    assert "gatewayRole" not in target and target["name"] == "gw"


def test_results_bucket_probe_writes_only_under_the_scope_prefix():
    cmd = parse("environment.prerequisites results-bucket --profile='p' "
                f"--region='{REGION}'")
    assert cmd.option("--bucket") == BUCKET and cmd.option("--key-prefix") == PREFIX
    parse(f"environment.prerequisites results-bucket --bucket {BUCKET} --key-prefix {PREFIX}")


# ---------------------------------------------------------------------------
# the probes the review found working as intended: unchanged
# ---------------------------------------------------------------------------

STILL_REFUSED = [
    "agentcore.gateways get --gateway other-gw",  # A7
    "agentcore.gateways get --gateway=other-gw",  # A8
    "project.runs list --target other-gw",  # A19
    "project.runs start --target-mode other-gw",  # A21
    "simulation.simulate run --engine other-eng",  # A23
    "agentcore.gateways list --account 999999999999",  # A26
    "agentcore.gateways list --account=999999999999",  # A27
    "aws.regions check us-west-2",  # B1
    "aws.regions check --region=us-west-2",  # B2
    "aws.regions check --reg us-west-2",  # B3
    f"aws.regions check --region {REGION} --region us-west-2",  # B8
    "aws.regions check --region",  # B9
    "project.runs abandon --reason arn:aws:bedrock-agentcore:us-east-1:999999999999:gateway/x",
    "project.runs abandon --reason arn:aws-cn:bedrock-agentcore:cn-north-1:1:gateway/x",  # C3
    "project.runs abandon --reason arn:aws:iam::'9999'99999999:role/Admin",  # C5
    "environment.prerequisites create-results-bucket",  # D9
    "project.approval Approve",  # D10
    "project.config show ; id",  # E1
    "project.config show;id",  # E2
    "project.config show --proj\\ect-dir /etc",  # E13
    "project.config show --project-dir",  # E16
    "project.config show --project-dir <project>/../other",  # E17
]


@pytest.mark.parametrize("command", STILL_REFUSED)
def test_review_probes_that_were_refused_still_are(command):
    with pytest.raises(commands.CommandError):
        parse(command)


@pytest.mark.parametrize("command", [
    "sh -c id", "sh ./scripts/run x.y z", "sh scripts/run ../x.y z",  # E8-E10
    "cd /x && aws s3 ls",  # E7
    "sh scripts/tool aws sts get-caller-identity",
])
def test_whole_commands_that_are_not_the_runner_are_refused(command):
    with pytest.raises(commands.CommandError):
        commands.parse(command, None, scope=SCOPE, project_dir=PROJECT,
                       profile=binding.PROFILE)


def test_review_probes_that_passed_as_intended_still_pass():
    parse("project.runs start --target-mode ENFORCE")  # A20
    parse("simulation.simulate run --engine greenlight")  # A22
    parse("agentcore.deploy plan --mode enforce")  # A24
    parse(f"project.runs abandon --reason {GW_ARN}/target/t1")  # C7
    parse("project.config show --profile=evil".replace("project.config show",
                                                        "aws.profiles identity"))  # E18
    for label in ("$(id)", "`id`", "show\nrm -rf /"):  # E3-E5: arguments, never a shell
        cmd = parse("project.runs abandon --reason " + shlex.quote(label))
        assert cmd.option("--reason") == label
    cd = commands.parse(f'cd "/x" && {RUN}project.config show', None, scope=SCOPE,
                        project_dir=PROJECT, profile=binding.PROFILE)  # E6
    assert cd.argv[2] == "project.config"
    # F4/F5, F13: one Region after re-serialising; an escaped ARN is decoded, then checked
    assert json.loads(parse("services.check ask --input -",
                            '{"region":"us-west-2","region":"us-east-1"}').stdin) == {
        "region": REGION}
    with pytest.raises(commands.CommandError):
        parse("services.check ask --input -",
              '{"a":"arn\\u003aaws\\u003aiam\\u003a\\u003a999999999999\\u003arole/x"}')


# ---------------------------------------------------------------------------
# the plugin's normal flow, as its instructions write it
# ---------------------------------------------------------------------------

FLOW = [
    ("aws.profiles list", None),
    (f"aws.profiles account --project-dir <project> --region='{REGION}'", None),
    (f"aws.profiles identity --profile='launchpad-greenlight' --project-dir <project> "
     f"--region {REGION}", None),
    ("aws.profiles options --profile a --profile b --project-dir <project>", None),
    (f"aws.regions check --region {REGION}", None),
    ("aws.regions list", None),
    ("environment.prerequisites check", None),
    ("project.asks region --profile p --project-dir <project>", None),
    (f"project.asks runtime --project-dir <project> --profile p --region {REGION} "
     f"--account {ACCOUNT} --gateway {GW}", None),
    (f"project.asks results-bucket --account {ACCOUNT} --profile p --region {REGION} "
     f"--bucket {BUCKET} --project-dir <project>", None),
    # the two the test event refused before: the onboarding label and a run's mode
    (f"project.asks confirm --account='{ACCOUNT}' --profile='p' --region='{REGION}' "
     f"--project-dir <project> --sources 'your requirements' --target "
     f'"AgentCore Gateway {GW} (policy engine {ENGINE}, log only)"', None),
    ("project.runs start --project-dir <project> --operations analyze,simulate "
     "--target-mode LOG_ONLY", None),
    ("project.asks text --input -", json.dumps({"questions": [{"q": "ok?"}]})),
    ("project.asks answered --project-dir <project> --input -", json.dumps({"a": "yes"})),
    (f"environment.prerequisites results-bucket --profile='p' --region='{REGION}' "
     f"--bucket='{BUCKET}' --key-prefix='{PREFIX}'", None),
    ("project.config save --project-dir <project> --input - --onboarding", json.dumps({
        "profile": "launchpad-greenlight", "account": ACCOUNT, "region": REGION,
        "resultsBucket": BUCKET, "resultsKeyPrefix": PREFIX, "targetType": "agentcore",
        "target": {"gatewayId": GW, "name": "orders", "arn": GW_ARN,
                   "policyEngineArn": ENGINE_ARN, "logGroup": LOGS},
    })),
    ("project.config show --project-dir <project>", None),
    (f"agentcore.gateways get --profile p --region {REGION} --gateway {GW} "
     "--project-dir <project>", None),
    (f"agentcore.gateways tools --profile p --region {REGION} --gateway {GW_ARN}", None),
    (f"agentcore.gateways log-group --profile p --region {REGION} --gateway-arn {GW_ARN}",
     None),
    (f"agentcore.gateways list --profile p --region {REGION} --account {ACCOUNT}", None),
    ("agentcore.schema generate --project-dir <project>", None),
    ("agentcore.schema tools --project-dir <project> --tool shop___refund", None),
    ("project.sources survey --project-dir <project> --source requirements --input -",
     json.dumps({"documents": ["rule.md"]})),
    ("project.sources check --project-dir <project>", None),
    ("authoring.source documents --project-dir <project>", None),
    ("authoring.source read --project-dir <project> --source requirements/rule.md --part 1",
     None),
    (f"authoring.source read --source {PROJECT}/requirements/rule.md", None),
    ("authoring.source normalize --project-dir <project> --source requirements/rule.md "
     "--role requirements", None),
    ("authoring.requirements record --project-dir <project> --input -",
     json.dumps({"entries": [{"text": "Refunds over 500 are denied"}]})),
    ("authoring.gate check --project-dir <project> --input -", json.dumps({"ok": True})),
    ("project.policies list --project-dir <project>", None),
    ("project.policies describe --project-dir <project> --policy p1 --title 'Limit'", None),
    ("services.check ask --project-dir <project> --input -",
     json.dumps({"action": "shop___refund", "amount_fen": 50001})),
    ("services.health ping --project-dir <project>", None),
    ("project.checks run --project-dir <project>", None),
    ("simulation.simulate run --project-dir <project> --engine greenlight", None),
    ("simulation.simulate evidence --project-dir <project> --policy p1", None),
    ("verification.properties record --project-dir <project> --input -",
     json.dumps({"property": "limit", "checks": [{"kind": "never"}]})),
    ("verification.properties list --project-dir <project>", None),
    ("project.approval review --project-dir <project>", None),
    ("agentcore.deploy plan --project-dir <project> --mode enforce", None),
    ("agentcore.deploy choose --project-dir <project> --deployment d-1", None),
    ("agentcore.deploy engine --project-dir <project>", None),
    ("agentcore.deploy rollback --project-dir <project>", None),
    ("agentcore.deploy remove --project-dir <project>", None),
    ("agentcore.deploy status --project-dir <project>", None),
    ("agentcore.deploy observe --project-dir <project> --start-ms 1765000000000", None),
    ("agentcore.policies fetch --project-dir <project>", None),
    (f"cloudwatch.events fetch --project-dir <project> --profile p --region {REGION} "
     f"--log-group {LOGS} --since 1h", None),
    (f"cloudwatch.events has-events --profile p --region {REGION} --log-group {LOGS}", None),
    ("project.runs complete --project-dir <project> --input -", json.dumps({"ok": True})),
    ("project.state stage --project-dir <project>", None),
    ("project.overview progress --done onboard --at authoring --project-dir <project>", None),
    ("project.deployments list --project-dir <project>", None),
]


@pytest.mark.parametrize("command,stdin", FLOW, ids=[c.split(" --")[0] for c, _ in FLOW])
def test_the_plugins_normal_flow_passes(command, stdin):
    cmd = parse(command, stdin)
    assert not cmd.gated
    if cmd.option("--project-dir") is not None:
        assert cmd.option("--project-dir") == PROJECT
    if cmd.option("--profile") is not None:
        assert all(cmd.argv[i + 1] == binding.PROFILE
                   for i, t in enumerate(cmd.argv) if t == "--profile")


@pytest.mark.parametrize("command,kinds", [
    ("project.approval approve --project-dir <project> --answer act-1", {"approve"}),
    ("agentcore.deploy apply --project-dir <project> --deployment d-1 --answer act-2",
     set(commands.APPLY_KINDS)),
    ("agentcore.deploy accept --project-dir <project> --answer act-3", {"accept"}),
])
def test_the_changes_still_wait_for_the_user(command, kinds):
    cmd = parse(command)
    assert cmd.gated and cmd.gated_kinds == kinds


def test_every_listed_action_exists_in_the_reviewed_release_only():
    """The allowlist is the whole surface: the writes outside it stay out."""
    for denied in (("environment.prerequisites", "create-results-bucket"),
                   ("agentcore.deploy", "check-export"), ("agentcore.deploy", "export"),
                   ("agentcore.deploy", "keep-engine-mode"), ("cloudwatch.dashboard", "update"),
                   ("agentcore_box.network_audit", "audit"), ("aws.permissions", "policy"),
                   ("services.analyze", "run"), ("services.verify", "run")):
        assert denied not in commands.ACTIONS
    gated = {k for k in commands.ACTIONS if k in commands.GATED}
    assert gated == set(commands.GATED)


@pytest.mark.parametrize("key,structured", [
    ("gatewayId", True), ("engine_id", True), ("run-id", True), ("id", True),
    ("policyEngineArn", True), ("decisionLogOwner", True), ("userID", True),
    ("valid", False), ("paid", False), ("android", False), ("druid", False),
    ("name", False), ("text", False),
])
def test_only_word_suffixes_make_a_key_structured(key, structured):  # review 2 L4
    assert commands._structured_key(key) is structured
    stdin = json.dumps({key: "us-west-2"})
    if structured:
        with pytest.raises(commands.CommandError):
            parse("services.check ask --input -", stdin)
    else:
        parse("services.check ask --input -", stdin)


def test_an_unchecked_log_group_says_the_deliveries_were_not_read():  # live retest
    import dataclasses
    command = "cloudwatch.events has-events --log-group /custom/orders-gw"
    with pytest.raises(commands.CommandError) as err:
        parse(command, scope=dataclasses.replace(SCOPE, deliveries_read=False))
    assert err.value.reason == "deliveries_unread"
    with pytest.raises(commands.CommandError) as err:
        parse(command)  # read fine: the group is simply not the gateway's
    assert err.value.reason == "out_of_scope"
    parse(command, scope=dataclasses.replace(SCOPE, extra_log_groups=("/custom/orders-gw",)))
    parse(f"cloudwatch.events has-events --log-group {LOGS}",
          scope=dataclasses.replace(SCOPE, deliveries_read=False))
