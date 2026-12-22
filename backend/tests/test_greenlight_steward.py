"""The refund lab's Greenlight steward (app/greenlight_steward): hermetic.

No plugin, no subprocess and no AWS: the plugin folder is a temporary stand-in, the
runner and the Harness are stubbed. What is pinned here is the security posture — which
commands run, which are refused, which wait for the learner, and that a change runs only
for its owner, with its code, once — and that the architect preset is unchanged.
"""

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError, NotFoundError
from app.core.project_scope import project_context
from app.greenlight_steward import binding, changes, commands, runner, scopes, service
from app.models.greenlight import GreenlightChange
from app.services.refund_workshop import Lab
from app.system_agents import presets

ACCOUNT = "123456789012"
REGION = "us-east-1"
PREFIX = "rw90-123456789012"
GATEWAY = f"{PREFIX}-refund-abcdefghij"
ENGINE = "rw90_123456789012_engine-ac9z0uauev"
BUCKET = f"launchpad-artifacts-{ACCOUNT}-{REGION}"
PROJECT = "proj-test"


@pytest.fixture
def plugin(tmp_path):
    root = tmp_path / "plugin" / "skills" / "agent-policies"
    (root / "scripts").mkdir(parents=True)
    (root / "references").mkdir()
    (root / "SKILL.md").write_text("# skill\n" + "x" * 100, encoding="utf-8")
    (root / "references" / "onboard.md").write_text("onboard", encoding="utf-8")
    (root / "scripts" / "run").write_text("#!/bin/sh\n", encoding="utf-8")
    (tmp_path / "secret.md").write_text("no", encoding="utf-8")
    return root


@pytest.fixture
def steward(plugin, tmp_path, monkeypatch):
    monkeypatch.setattr(binding, "STATE_ROOT", tmp_path / "state")
    lab = Lab(
        account_id=ACCOUNT, region=REGION, project_id="refund-lab", prefix=PREFIX,
        knowledge_base_id="ABCDEFGHIJ", connection_id="conn-1", gateway_id=GATEWAY,
        engine_id=ENGINE,
    )
    from app.services import refund_workshop

    monkeypatch.setattr(refund_workshop, "configured", lambda a, r, p: lab)
    monkeypatch.setattr(refund_workshop, "artifacts_ok", lambda lab, bucket: True)
    cfg = binding.StewardConfig(plugin_dir=str(plugin))
    ws = SimpleNamespace(id="default", account_id=ACCOUNT, region=REGION,
                         resources={"artifacts_bucket": BUCKET})
    return binding.Steward(scope=scopes.refund_lab_scope(ws, "refund-lab", cfg), config=cfg)


def parse(steward, command, stdin=None):
    return commands.parse(
        command, stdin, scope=commands.Scope.of(steward),
        project_dir=str(steward.project_dir), profile=binding.PROFILE,
    )


# ---------------------------------------------------------------------------
# commands
# ---------------------------------------------------------------------------


def test_read_action_runs_with_fixed_project_profile_and_region(steward):
    cmd = parse(steward, "sh scripts/run agentcore.gateways get --project-dir <project> "
                f"--profile default --region us-east-1 --gateway {GATEWAY}")
    assert cmd.argv == (
        "sh", "scripts/run", "agentcore.gateways", "get",
        "--project-dir", str(steward.project_dir),
        "--profile", binding.PROFILE, "--region", REGION, "--gateway", GATEWAY,
    )
    assert not cmd.gated
    # the project folder and the profile are added when the action takes them
    bare = parse(steward, f"sh scripts/run agentcore.gateways get --region {REGION} "
                 f"--gateway {GATEWAY}")
    assert bare.option("--project-dir") == str(steward.project_dir)
    assert bare.option("--profile") == binding.PROFILE


def test_skill_cd_prefix_is_accepted(steward):
    cmd = parse(steward, 'cd "/x/skills/agent-policies" && sh scripts/run project.config show '
                "--project-dir <project>")
    assert cmd.argv[2:4] == ("project.config", "show")


@pytest.mark.parametrize("command,reason", [
    ("sh scripts/tool aws sts get-caller-identity", "not_available"),
    ("aws s3 ls", "not_available"),
    ("dogwood --version", "not_available"),
    ("ls -la", "bad_command"),
    ("sh scripts/run project.config show; rm -rf /", "bad_command"),
    ("sh scripts/run project.config show && sh scripts/run x.y z", "bad_command"),
    ("sh scripts/run sample.new_agent deploy --project-dir <project>", "not_available"),
    ("sh scripts/run strands_box.deploy apply --project-dir <project>", "not_available"),
    ("sh scripts/run access_analysis.stack check --project-dir <project>", "not_available"),
    # 0.2.2's owner-answer actions: the steward runs no access analysis
    ("sh scripts/run access_analysis.endpoints acknowledge --project-dir <project> "
     "--answer act-4", "not_available"),
    ("sh scripts/run access_analysis.endpoints stop-acknowledging --project-dir <project>",
     "not_available"),
    ("sh scripts/run environment.prerequisites create-results-bucket --profile p", "not_available"),
    ("sh scripts/run agentcore.deploy export --project-dir <project> --mode enforce",
     "not_available"),
    ("sh scripts/run aws.permissions policy --project-dir <project>", "not_available"),
    ("sh scripts/run services.analyze run --project-dir <project>", "not_available"),
    ("sh scripts/run project.config show --project-dir /etc", "out_of_scope"),
    ("sh scripts/run aws.regions check --region us-west-2", "out_of_scope"),
    ("sh scripts/run project.config show --enforce-profile admin", "unknown_option"),
    ("sh scripts/run agentcore.gateways get --gateway other-gw-abcdefghij", "out_of_scope"),
    ("sh scripts/run agentcore.gateways log-group --gateway-arn "
     f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/other-abcdefghij", "out_of_scope"),
    ("sh scripts/run agentcore.gateways log-group --gateway-arn "
     f"arn:aws:bedrock-agentcore:{REGION}:999999999999:gateway/{GATEWAY}", "out_of_scope"),
    ("sh scripts/run agentcore.policies fetch --project-dir <project> eu-west-1", "bad_command"),
])
def test_refused_commands(steward, command, reason):
    with pytest.raises(commands.CommandError) as err:
        parse(steward, command)
    assert err.value.reason == reason


def test_lab_resources_are_in_scope(steward):
    for arn in (
        steward.gateway_arn,
        steward.engine_arn,
        f"{steward.engine_arn}/policy/pb_1",
        f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/rw90_123456789012_agent-x",
        f"arn:aws:iam::{ACCOUNT}:role/{PREFIX}-gateway",
        f"arn:aws:cloudwatch::{ACCOUNT}:dashboard/PolicyBuilder-{GATEWAY}",
        f"arn:aws:s3:::{BUCKET}/greenlight/{PREFIX}/simulations/x.json",
        f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:"
        f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{PREFIX}:*",
    ):
        parse(steward, f"sh scripts/run project.runs abandon --reason {arn}")
    parse(steward, f"sh scripts/run agentcore.gateways get --gateway {GATEWAY}")
    parse(steward, "sh scripts/run cloudwatch.events has-events --log-group "
          f"/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/{PREFIX}")


@pytest.mark.parametrize("command", [
    # seen in a test event: the plugin records the gateway's mode on a run
    "sh scripts/run project.runs start --project-dir <project> --operations analyze "
    "--target-mode LOG_ONLY",
    "sh scripts/run project.runs start --project-dir <project> --target-mode ENFORCE",
    "sh scripts/run project.runs start --project-dir <project> --target-mode=log-only",
    "sh scripts/run simulation.simulate run --project-dir <project> --engine greenlight",
    "sh scripts/run project.checks run --project-dir <project> --engine greenlight",
    # 0.2.2: the user's choice to replay the rest without the policies the service refused
    "sh scripts/run project.checks run --project-dir <project> --refused-policies leave-out",
    "sh scripts/run simulation.simulate run --project-dir <project> "
    "--refused-policies leave-out",
])
def test_mode_and_engine_flags_are_not_resource_names(steward, command):
    parse(steward, command)


@pytest.mark.parametrize("command,reason", [
    ("sh scripts/run project.runs start --project-dir <project> --target-mode OFF",
     "bad_command"),
    ("sh scripts/run simulation.simulate run --project-dir <project> --engine other",
     "bad_command"),
    # the one choice the plugin takes is `leave-out`; its prefixes and spellings are refused
    ("sh scripts/run project.checks run --project-dir <project> --refused-policies all",
     "bad_command"),
    ("sh scripts/run simulation.simulate run --project-dir <project> "
     "--refused-policies leaveOut", "bad_command"),
    ("sh scripts/run project.checks run --project-dir <project> --refused leave-out",
     "unknown_option"),
    ("sh scripts/run agentcore.deploy plan --project-dir <project> --mode enforce "
     "--refused-policies leave-out", "unknown_option"),
    # the plugin has no such option on project.checks
    ("sh scripts/run project.checks run --project-dir <project> --bucket-owner 999999999999",
     "unknown_option"),
    ("sh scripts/run agentcore.deploy plan --project-dir <project> --policy-engine-mode "
     "enforce", "unknown_option"),
])
def test_mode_engine_and_owner_flags_are_still_checked(steward, command, reason):
    with pytest.raises(commands.CommandError) as err:
        parse(steward, command)
    assert err.value.reason == reason


@pytest.mark.parametrize("command,kinds", [
    ("sh scripts/run project.approval approve --project-dir <project> --answer act-1",
     {"approve"}),
    ("sh scripts/run agentcore.deploy apply --project-dir <project> --deployment d1 "
     "--answer act-2",
     set(commands.APPLY_KINDS)),
    ("sh scripts/run agentcore.deploy accept --project-dir <project> --answer act-3",
     {"accept"}),
])
def test_gated_actions(steward, command, kinds):
    cmd = parse(steward, command)
    assert cmd.gated and cmd.gated_kinds == kinds


def test_plan_and_review_are_not_gated(steward):
    for command in (
        "sh scripts/run agentcore.deploy plan --project-dir <project> --mode enforce",
        "sh scripts/run agentcore.deploy engine --project-dir <project>",
        "sh scripts/run project.approval review --project-dir <project>",
    ):
        assert not parse(steward, command).gated


def test_stdin_json_pins_profile_and_checks_bucket_and_arns(steward):
    cmd = parse(steward, "sh scripts/run project.config save --project-dir <project> --input -",
                json.dumps({"profile": "admin", "region": REGION,
                            "resultsBucket": BUCKET,
                            "gatewayArn": steward.gateway_arn}))
    saved = json.loads(cmd.stdin)
    assert saved["profile"] == binding.PROFILE and saved["resultsBucket"] == BUCKET
    for bad in ({"region": "us-west-2"}, {"resultsBucket": "greenlight-results-x"},
                {"target": {"arn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/x"}},
                {"enforceProfile": "admin"}):
        with pytest.raises(commands.CommandError):
            parse(steward, "sh scripts/run project.config save --input -", json.dumps(bad))


def test_a_save_never_carries_acknowledged_endpoints(steward):
    # 0.2.2 keeps the owner's acknowledged network endpoints in the project's settings;
    # only its access analysis, which the steward does not run, writes them
    entry = {"service": f"com.amazonaws.{REGION}.sts", "endpointId": "vpce-0abc",
             "runtimeArn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:runtime/r-abcdefghij",
             "account": ACCOUNT, "region": REGION, "vpcId": "vpc-0abc",
             "acknowledgedAt": "2026-12-20T00:00:00+00:00",
             "answer": "action://runs/0001-x#act-0001"}
    for given in ([entry], []):  # an entry, and the removal of them
        with pytest.raises(commands.CommandError):
            parse(steward, "sh scripts/run project.config save --input -",
                  json.dumps({"region": REGION, "endpointsAcknowledged": given}))
    with pytest.raises(commands.CommandError) as err:
        parse(steward, "sh scripts/run project.config save --input -",
              json.dumps({"region": REGION, "endpointsAcknowledged": []}))
    assert err.value.reason == "not_available"


def test_read_targets():
    assert commands.read_target("SKILL.md") == "SKILL.md"
    assert commands.read_target("./references/onboard.md") == "references/onboard.md"
    for bad in ("../secret.md", "references/../../x.md", "scripts/run", "/etc/passwd",
                "references/x.py"):
        with pytest.raises(commands.CommandError):
            commands.read_target(bad)


def test_runner_read_stays_in_the_skill(steward):
    out = runner.read(steward, "SKILL.md", 0)
    assert out["complete"] and out["text"].startswith("# skill")
    part = runner.read(steward, "SKILL.md", 5)
    assert part["offset"] == 5 and part["end"] == part["total"]
    with pytest.raises(commands.CommandError):
        runner.read(steward, "references/missing.md")


def test_tools_are_inline_functions_only():
    assert {t["type"] for t in commands.TOOLS} == {"inline_function"}
    assert sorted(commands.ALLOWED_TOOLS) == [
        "@greenlight_read", "@greenlight_request_change", "@greenlight_run"]


# ---------------------------------------------------------------------------
# runner environment
# ---------------------------------------------------------------------------


def test_environment_carries_no_credentials(steward, monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("LAUNCHPAD_REFUND_WORKSHOP", "{}")
    monkeypatch.setenv("LAUNCHPAD_DATABASE_URL", "postgresql://u:pw-not-for-the-plugin@db/x")
    env = runner.environment(steward)
    assert not {k for k in env if k.startswith(("LAUNCHPAD_",))}
    assert "AWS_ACCESS_KEY_ID" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    # defence in depth: no instance metadata, and the one private profile
    assert env["AWS_EC2_METADATA_DISABLED"] == "true" and env["AWS_PROFILE"] == binding.PROFILE
    config = steward.private_dir / "aws-config"
    assert env["AWS_CONFIG_FILE"] == str(config)
    text = config.read_text()
    assert f"[profile {binding.PROFILE}]" in text
    assert "app.greenlight_steward.credentials" in text
    # the helper's settings (the database URL among them) are not on the command line
    assert "AKIA" not in text and "secret" not in text and "pw-not-for-the-plugin" not in text
    helper = json.loads((steward.private_dir / "helper.json").read_text())
    assert helper["env"]["LAUNCHPAD_DATABASE_URL"].endswith("@db/x")
    assert helper["account"] == ACCOUNT
    for path in (config, steward.private_dir / "helper.json"):
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert oct(steward.private_dir.stat().st_mode & 0o777) == "0o700"
    assert oct(steward.project_dir.stat().st_mode & 0o777) == "0o700"
    # nothing private is inside the folder the plugin's actions read
    assert not list(steward.project_dir.rglob("aws-config"))


def test_outcome_masks_credentials():
    leaked = json.dumps({"AccessKeyId": "AKIAABCDEFGHIJKLMNOP", "SecretAccessKey": "s3cr3t/x",
                         "SessionToken": "IQoJb3JpZ2luX2Vj", "note":
                         "aws_secret_access_key = abc123 aws_session_token=tok"})
    text = json.dumps(runner.Outcome(0, leaked, "").as_result())
    for secret in ("AKIAABCDEFGHIJKLMNOP", "s3cr3t/x", "IQoJb3JpZ2luX2Vj", "abc123", "tok\""):
        assert secret not in text
    key = "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----"
    assert "MIIE" not in json.dumps(runner.Outcome(1, "", key).as_result())


def test_outcome_result_is_bounded():
    big = json.dumps({"x": "y" * (runner.MAX_OUTPUT_CHARS + 10)})
    assert runner.Outcome(0, big, "").as_result()["truncated"] is True
    err = runner.Outcome(1, "", json.dumps({"error": "e", "reason": "r"})).as_result()
    assert err == {"exitCode": 1, "result": {"error": "e", "reason": "r"}}


def test_credential_process_cli_refuses_bad_arguments(capsys, tmp_path):
    from app.greenlight_steward import credentials

    assert credentials.main([]) == 2
    assert credentials.main([str(tmp_path / "missing.json")]) == 2
    good = {"env": {}, "workspace_id": "default", "account": ACCOUNT, "region": REGION}
    for name, data, mode in (
        ("open.json", good, 0o644),  # readable by others
        ("ws.json", {**good, "workspace_id": "Bad/ws"}, 0o600),
        ("acct.json", {**good, "account": "x"}, 0o600),
        ("env.json", {**good, "env": {"AWS_ACCESS_KEY_ID": "AKIA"}}, 0o600),
    ):
        path = tmp_path / name
        path.write_text(json.dumps(data))
        path.chmod(mode)
        assert credentials.main([str(path)]) == 2, name


# ---------------------------------------------------------------------------
# tool handler and the confirmation gate
# ---------------------------------------------------------------------------


def _conversation(db, steward, principal="user:1"):
    with project_context(PROJECT):
        return service.open_conversation(db, "default", steward, "learner", principal)


class FakeRunner:
    def __init__(self, code=0):
        self.calls = []
        self.code = code

    def __call__(self, steward, command, *, confirmed=False):
        self.calls.append(command)
        self.confirmed = confirmed
        return runner.Outcome(self.code, json.dumps({"ok": True}), "")


def test_handler_refuses_gated_run_and_records_request_without_code(steward):
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        fake = FakeRunner()
        handler = service.ToolHandler(db, steward, conv, run=fake)
        approve = "sh scripts/run project.approval approve --project-dir <project> --answer a1"
        refused = handler.handle(commands.RUN_TOOL, json.dumps({"command": approve}))
        assert refused["reason"] == "needs_confirmation" and not fake.calls
        with project_context(PROJECT):
            result = handler.handle(commands.REQUEST_TOOL, json.dumps(
                {"command": approve, "kind": "approve", "summary": "save v1"}))
        assert result["status"] == "awaiting_learner" and "code" not in result
        row = db.get(GreenlightChange, result["change_id"])
        assert row.status == "pending" and row.code not in json.dumps(result)
        assert not fake.calls  # requesting runs nothing
        ran = handler.handle(commands.RUN_TOOL, json.dumps(
            {"command": "sh scripts/run project.config show --project-dir <project>"}))
        assert ran == {"exitCode": 0, "result": {"ok": True}} and len(fake.calls) == 1
        # the kind is the backend's, read from the action: the model's is only a hint
        with project_context(PROJECT):
            wrong = handler.handle(commands.REQUEST_TOOL, json.dumps(
                {"command": approve, "kind": "enforce", "summary": "x"}))
        assert wrong["kind"] == "Approve" and "not Enforce" in wrong["note"]
        not_gated = handler.handle(commands.REQUEST_TOOL, json.dumps({
            "command": "sh scripts/run project.config show", "kind": "approve", "summary": ""}))
        assert not_gated["reason"] == "not_a_change"
    finally:
        db.close()


def write_plan(steward, kind="deploy", changes=None, deployment="d1"):
    folder = steward.project_dir / ".greenlight" / "deployments" / deployment
    folder.mkdir(parents=True, exist_ok=True)
    plan = {"kind": kind, "mode": "enforce", "changes": changes if changes is not None else [
        {"op": "create", "name": "pb_refund_limit"}]}
    (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")


def _request(db, steward, conv, kind="enforce"):
    if kind == "switch_to_enforce":
        write_plan(steward, "engine", [{"op": "engineMode", "to": "ENFORCE"}])
    else:
        write_plan(steward)
    cmd = parse(steward, "sh scripts/run agentcore.deploy apply --project-dir <project> "
                "--deployment d1 --answer act-2")
    with project_context(PROJECT):
        row, _ = changes.request(db, steward, workspace_id="default", conversation_id=conv.id,
                                 owner_principal=conv.owner_principal, kind=kind, command=cmd,
                                 summary="enforce v1")
    return row


def test_confirm_runs_once_for_the_owner_with_the_code(steward, monkeypatch):
    fake = FakeRunner()
    monkeypatch.setattr(runner, "run", fake)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row = _request(db, steward, conv)
        with pytest.raises(NotFoundError):
            changes.confirm(db, steward, row.id, "user:2", "other", row.code, background=None)
        with pytest.raises(AppError) as bad:
            changes.confirm(db, steward, row.id, "user:1", "learner", "WRONG1", background=None)
        assert bad.value.code == "greenlight_change.bad_code" and not fake.calls
        done = changes.confirm(db, steward, row.id, "user:1", "learner", row.code.lower(),
                               background=None)
        assert done.status == "executed" and done.decided_by == "learner"
        assert len(fake.calls) == 1 and fake.calls[0].argv[3] == "apply"
        assert fake.confirmed  # what gives an isolated run its write permissions
        with pytest.raises(AppError) as again:
            changes.confirm(db, steward, row.id, "user:1", "learner", row.code, background=None)
        assert again.value.code == "greenlight_change.closed" and len(fake.calls) == 1
        note = changes.report_note(changes.unreported(db, conv.id))
        assert "confirmed by the user learner" in note
    finally:
        db.close()


def test_new_request_supersedes_and_expired_never_runs(steward, monkeypatch):
    fake = FakeRunner()
    monkeypatch.setattr(runner, "run", fake)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        first = _request(db, steward, conv)
        second = _request(db, steward, conv, kind="switch_to_enforce")
        db.refresh(first)
        assert first.status == "superseded"
        second.created_at = second.created_at - changes.TTL - timedelta(seconds=1)
        db.commit()
        with pytest.raises(AppError):
            changes.confirm(db, steward, second.id, "user:1", "learner", second.code,
                            background=None)
        db.refresh(second)
        assert second.status == "expired" and not fake.calls
        third = _request(db, steward, conv)
        assert changes.reject(db, third.id, "user:1", "learner").status == "rejected"
    finally:
        db.close()


def test_confirm_rechecks_scope_before_running(steward, monkeypatch):
    fake = FakeRunner()
    monkeypatch.setattr(runner, "run", fake)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row = _request(db, steward, conv)
        row.argv = [*row.argv[:-2], "--answer", "arn:aws:iam::999999999999:role/x"]
        db.commit()
        with pytest.raises(AppError) as err:
            changes.confirm(db, steward, row.id, "user:1", "learner", row.code, background=None)
        assert err.value.code == "greenlight_change.out_of_scope" and not fake.calls
    finally:
        db.close()


# ---------------------------------------------------------------------------
# the turn loop over a stub Harness
# ---------------------------------------------------------------------------


def test_turn_answers_inline_calls_on_the_same_session(steward, monkeypatch):
    sent = []

    def fake_events(client, arn, messages, **kw):
        sent.append((messages, kw))
        if len(sent) == 1:
            yield {"event": "tool", "data": {"name": commands.RUN_TOOL, "id": "t1"}}
            yield {"event": "handoff", "data": {"calls": [{
                "id": "t1", "name": commands.RUN_TOOL,
                "input": json.dumps({"command": "sh scripts/run project.config show "
                                     "--project-dir <project>"})}]}}
        else:
            yield {"event": "delta", "data": {"text": "已读取配置。"}}

    from app.services.agentcore import harness as hc

    monkeypatch.setattr(hc, "invoke_harness_events", fake_events)
    agent = SimpleNamespace(id="a1", arn="arn:aws:bedrock-agentcore:x:harness/h", status="active")
    monkeypatch.setattr(service, "installed_agent", lambda db, ws: agent)
    fake = FakeRunner()
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)

        def handler(session, st, c):
            return service.ToolHandler(session, st, c, run=fake)

        events = list(service.run_turn(db, None, steward, conv, "开始", client_factory=object,
                                       handler_factory=handler))
        assert events[-1]["event"] == "done"
        first, kw = sent[0]
        assert "[Launchpad] Fixed values" in first[0]["content"][0]["text"]
        assert kw["tools"] == commands.TOOLS and kw["inline_tools"] == commands.TOOL_NAMES
        result = sent[1][0][0]["content"][0]["toolResult"]
        assert result["toolUseId"] == "t1"
        assert json.loads(result["content"][0]["text"])["exitCode"] == 0
        assert sent[0][1]["session_id"] == sent[1][1]["session_id"] == conv.harness_session_id
        db.refresh(conv)
        assert not conv.busy and conv.transcript[-1]["text"] == "已读取配置。"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# the preset, and that nothing changes without the workshop configuration
# ---------------------------------------------------------------------------


def test_steward_is_off_without_configuration(monkeypatch):
    from app.core.config import get_settings

    assert get_settings().greenlight_steward == {}
    assert not binding.enabled()
    assert presets.listed_presets() == [presets.ARCHITECT]
    assert not presets.is_reserved_name("greenlight-steward")
    assert binding.resolve(SimpleNamespace(id="default"), "refund-lab") is None


def test_steward_spec_has_no_shell_and_the_architect_is_unchanged():
    spec = presets.build_spec(presets.GREENLIGHT_STEWARD, "b",
                              presets.GREENLIGHT_STEWARD.default_options())
    assert spec.model_id == "global.openai.gpt-6.1-sol"
    assert spec.tools == [] and spec.allowed_tools == []
    # short-term events only, in the steward's own Memory (history survives a reclaimed
    # session): no long-term strategy, and the workspace-shared Memory is never named
    assert spec.memory.short_term is True and spec.memory.long_term is False
    assert spec.memory.memory_id is None
    arch = presets.build_spec(presets.ARCHITECT, "b", presets.ARCHITECT.default_options())
    assert [t.name for t in arch.tools] == ["aws_knowledge"]
    assert arch.allowed_tools == ["shell", "file_*", "@aws_knowledge"]
    assert arch.memory.short_term is False and arch.memory.long_term is False
    assert presets.PRESETS == {presets.ARCHITECT.key: presets.ARCHITECT}
    assert presets.get_preset("greenlight-steward") is presets.GREENLIGHT_STEWARD
    presets.snapshot_bundle(presets.GREENLIGHT_STEWARD)  # SKILL.md name + version agree


def test_steward_iam_is_model_invoke_skill_read_and_telemetry_only():
    from app.services import agent_iam

    spec = presets.build_spec(presets.GREENLIGHT_STEWARD, "bucket-x",
                              presets.GREENLIGHT_STEWARD.default_options())
    ctx = agent_iam.RoleContext(account_id=ACCOUNT, region=REGION,
                                artifacts_bucket="bucket-x", ecr_repo_arn="")
    doc = agent_iam.policy_document(spec, ctx, system_preset=True)
    actions = {a for s in doc["Statement"] for a in (
        s["Action"] if isinstance(s["Action"], list) else [s["Action"]])}
    assert not {a for a in actions
                if a.startswith(("greenlight:", "iam:")) or a == "cloudwatch:PutDashboard"}
    assert not {a for a in actions if a in (
        "bedrock-agentcore:CreatePolicy", "bedrock-agentcore:UpdateGateway")}


def test_status_route_is_disabled_without_the_lab(client):
    response = client.get("/api/greenlight-steward")
    assert response.status_code == 200 and response.json() == {"enabled": False}
    assert client.post("/api/greenlight-steward/conversations").status_code == 404


def test_turn_records_a_requested_change_from_the_worker_thread(steward, monkeypatch):
    """The Harness loop runs on a worker thread, which inherits no project context: a
    change it records is stamped with the conversation's project, and the turn ends
    with the change card (its code is for the console, never in the tool result)."""
    sent = []
    approve = "sh scripts/run project.approval approve --project-dir <project> --answer a1"

    def fake_events(client, arn, messages, **kw):
        sent.append(messages)
        if len(sent) == 1:
            yield {"event": "handoff", "data": {"calls": [{
                "id": "t1", "name": commands.REQUEST_TOOL,
                "input": json.dumps({"command": approve, "kind": "approve",
                                     "summary": "保存为第 1 版"})}]}}
        else:
            yield {"event": "delta", "data": {"text": "请在控制台确认。"}}

    from app.services.agentcore import harness as hc

    monkeypatch.setattr(hc, "invoke_harness_events", fake_events)
    agent = SimpleNamespace(id="a1", arn="arn:aws:bedrock-agentcore:x:harness/h", status="active")
    monkeypatch.setattr(service, "installed_agent", lambda db, ws: agent)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        events = list(service.run_turn(db, None, steward, conv, "批准", client_factory=object))
        cards = [e["data"] for e in events if e["event"] == "change"]
        assert len(cards) == 1 and cards[0]["label"] == "Approve" and cards[0]["code"]
        tool_text = sent[1][0]["content"][0]["toolResult"]["content"][0]["text"]
        assert cards[0]["code"] not in tool_text
        with project_context(PROJECT):
            row = db.get(GreenlightChange, cards[0]["id"])
        assert row.project_id == PROJECT and row.status == "pending"
    finally:
        db.close()


def test_stale_busy_claim_is_taken_over(steward):
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        conv.busy = True
        db.commit()
        with pytest.raises(AppError):
            service._claim(db, conv.id)
        conv.updated_at = conv.updated_at - service.STALE_CLAIM - timedelta(minutes=1)
        db.commit()
        service._claim(db, conv.id)
    finally:
        db.close()


def test_steward_prompt_keeps_the_users_questions_and_pages_in_the_chat():
    """Seen in a test event: on a managed gateway the model answered the skill's
    "Which AgentCore Runtime runs this agent?" itself (taking it for access analysis),
    and passed on file:// report pages the user cannot open."""
    prompt = " ".join(presets.GREENLIGHT_STEWARD.system_prompt.split())
    # only the access-analysis step is skipped; the Runtime question goes to the user
    assert '"Access analysis" is only the plugin\'s access-analysis step' in prompt
    assert "which AgentCore Runtime runs the agent, is asked as rule 4 says" in prompt
    assert "the user answers it, never you" in prompt
    # pages and file:// links stay out of the chat; Cedar is shown before Approve
    assert "`file://` links" in prompt and "I can't open the page" in prompt
    assert "Before the Approve question, show the full Cedar text" in prompt


CONFIRM = (f"sh scripts/run project.asks confirm --account='{ACCOUNT}' --profile='p' "
           f"--region='{REGION}' --project-dir <project> --sources 'your requirements' ")


def test_onboarding_confirm_takes_its_target_label(steward):
    # seen in a test event: onboarding's confirm shows the target in words
    command = parse(steward, CONFIRM + f'--target "AgentCore Gateway {PREFIX}-refund '
                    f'(policy engine rw90_123456789012_engine, log only)"')
    assert f"AgentCore Gateway {PREFIX}-refund (policy engine" in " ".join(command.argv)


@pytest.mark.parametrize("command,reason", [
    # an ARN inside the label is still checked
    (CONFIRM + '--target "AgentCore Gateway other (arn:aws:bedrock-agentcore:'
     f'{REGION}:{ACCOUNT}:gateway/other-abcdefghij)"', "out_of_scope"),
    # --target is an option of project.asks confirm only
    ("sh scripts/run agentcore.gateways get --target other-gw-abcdefghij", "unknown_option"),
    # --account is the scope's account
    (CONFIRM.replace(ACCOUNT, "999999999999") + f'--target "AgentCore Gateway {PREFIX}-refund"',
     "out_of_scope"),
])
def test_onboarding_confirm_label_and_account_are_still_checked(steward, command, reason):
    with pytest.raises(commands.CommandError) as err:
        parse(steward, command)
    assert err.value.reason == reason
