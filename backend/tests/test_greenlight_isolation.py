"""The isolated Greenlight plugin (``greenlight_steward.isolation`` and ``admin_only``).

Hermetic: no sudo, no systemd, no AWS. Pinned:

* without the new settings the plugin runs as before;
* the session policy names only the conversation's scope, fits STS, and every action
  it needs is granted by the plugin role's template;
* the backend gains no privilege: it asks the root-owned launcher over a Unix socket,
  hands it narrowed temporary credentials, and refuses — never falling back — when
  anything is missing;
* the launcher answers only the backend's user, accepts only a project folder under the
  projects folder and ``sh scripts/run``, and stops the sandbox at the time and output
  limits and when the caller goes away; its unit drops privileges and filters the
  metadata addresses; the preflight starts nothing unless the boundaries hold;
* ``admin_only`` keeps members out of every steward route.
"""

import contextlib
import dataclasses
import importlib.util
import json
import os
import pwd
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.assistant.sessions import PrivateSessions
from app.core.config import DATA_DIR
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.greenlight_steward import binding, commands, isolation, routers, runner, scopes
from app.greenlight_steward.host import launcher
from app.models.greenlight import GreenlightConversation
from app.models.ledger import Agent, ApiKey
from app.routers import observability as observability_router
from app.services import agent_access, visibility
from app.services import observability as observability_service
from tests.conftest import TEST_PROJECT
from tests.test_greenlight_general import ENGINE_ARN, FakeControl, NotFound, gateway
from tests.test_greenlight_general import GW as GENERAL_GW
from tests.test_greenlight_general import scope as general_scope
from tests.test_project_gateway import _member_role
from tests.test_route_policy import admin_session, gated_app, member_session  # noqa: F401

ACCOUNT = "123456789012"
REGION = "us-east-1"
GW = "orders-gw-abcdefghij"
ENGINE = "orders_engine-0123456789"
BUCKET = f"launchpad-artifacts-{ACCOUNT}-{REGION}"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/launchpad-greenlight-plugin"
SCOPE = scopes.GreenlightScope(
    kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW, engine_id=ENGINE,
    results_bucket=BUCKET, results_prefix=f"greenlight/{GW}/",
    gateway_role_arn=f"arn:aws:iam::{ACCOUNT}:role/launchpad-gateway-role",
)
REPO = Path(__file__).resolve().parents[2]
TEMPLATE = REPO / "infra" / "greenlight" / "plugin-role.yaml"
SETUP = REPO / "scripts" / "greenlight_isolation.py"
CREDS = {"access_key_id": "ASIAEXAMPLEEXAMPLE12", "secret_access_key": "s" * 40,
         "session_token": "t" * 200, "expiration": datetime.now(UTC),
         "packed_policy_percent": 30}


@pytest.fixture(autouse=True)
def fresh():
    isolation.reset_for_tests()
    yield
    isolation.reset_for_tests()


def _steward(tmp_path, monkeypatch, *, isolated=True, scope=SCOPE):
    monkeypatch.setattr(binding, "STATE_ROOT", tmp_path / "state")
    plugin = tmp_path / "plugin"
    (plugin / "scripts").mkdir(parents=True, exist_ok=True)
    (plugin / "SKILL.md").write_text("# skill", encoding="utf-8")
    (plugin / "scripts" / "run").write_text("#!/bin/sh\necho '{\"ran\": true}'\n")
    cfg = binding.StewardConfig(
        plugin_dir=str(plugin),
        **({"isolation": binding.IsolationConfig(role_arn=ROLE)} if isolated else {}))
    return binding.Steward(scope=scope, config=cfg, workspace_id="default", owner="user:1")


def _command(steward, text="project.config show --project-dir <project>"):
    return commands.parse("sh scripts/run " + text, None, scope=steward.scope,
                          project_dir=str(steward.project_dir), profile=binding.PROFILE)


# ---------------------------------------------------------------------------
# settings: absent means as before
# ---------------------------------------------------------------------------


def test_without_the_new_settings_nothing_changes(tmp_path, monkeypatch):
    cfg = binding.StewardConfig(plugin_dir="/opt/greenlight")
    assert cfg.isolation is None and cfg.admin_only is False
    steward = _steward(tmp_path, monkeypatch, isolated=False)
    for name in ("launcher_problem", "narrowed_credentials", "run", "reclaim", "socket_problem"):
        monkeypatch.setattr(isolation, name,
                            lambda *a, **k: pytest.fail("isolation ran while off"))
    outcome = runner.run(steward, _command(steward))
    assert outcome.exit_code == 0 and outcome.as_result()["result"] == {"ran": True}
    assert (steward.private_dir / "helper.json").is_file()
    assert isolation.state(steward.config, REGION) == {"configured": False}


@pytest.mark.parametrize("bad", [{}, {"role_arn": "not-a-role"},
                                 {"role_arn": ROLE, "sudo": "no"}])
def test_an_invalid_isolation_setting_turns_greenlight_off_not_isolation(bad, monkeypatch):
    monkeypatch.setattr(binding, "get_settings", lambda: SimpleNamespace(
        greenlight_steward={"plugin_dir": "/opt/greenlight", "isolation": bad}))
    assert binding.config() is None and not binding.enabled()


# ---------------------------------------------------------------------------
# narrowed credentials
# ---------------------------------------------------------------------------


def _resources(policy):
    out = []
    for statement in policy["Statement"]:
        value = statement["Resource"]
        out += [value] if isinstance(value, str) else value
    return out


def _actions(policy):
    out = []
    for statement in policy["Statement"]:
        value = statement["Action"]
        out += [value] if isinstance(value, str) else value
    return out


WRITES = ("bedrock-agentcore:CreatePolicy", "bedrock-agentcore:UpdatePolicy",
          "bedrock-agentcore:DeletePolicy", "bedrock-agentcore:UpdateGateway",
          "bedrock-agentcore:InvokeGateway", "bedrock-agentcore:ManageResourceScopedPolicy",
          "cloudwatch:PutDashboard", "iam:PassRole")


@pytest.mark.parametrize("write", [False, True])
def test_the_session_policy_names_only_the_scope(write):
    policy = json.loads(isolation.session_policy(SCOPE, write=write))
    named = [r for r in _resources(policy) if r != "*"]
    assert named and all(SCOPE.arn_ok(r.removesuffix("*").removesuffix("/").removesuffix(":"))
                         or r.startswith(f"arn:aws:s3:::{BUCKET}") for r in named)
    assert f"arn:aws:s3:::{BUCKET}/greenlight/{GW}/*" in named
    [everywhere] = [s for s in policy["Statement"] if s["Resource"] == "*"]
    # only what IAM cannot limit to a resource, none of it a change
    assert everywhere["Action"] == ["greenlight:*", "bedrock-agentcore:ListGateways",
                                    "logs:DescribeDeliver*", "logs:GetDeliveryDestination"]
    [role] = [s for s in policy["Statement"] if s["Resource"] == SCOPE.gateway_role_arn]
    assert role["Condition"] == {"StringEqualsIfExists": {
        "iam:PassedToService": "bedrock-agentcore.amazonaws.com"}}
    actions = _actions(policy)
    # the review's F5: only a confirmed change can write anything
    assert [a for a in WRITES if a in actions] == (list(WRITES) if write else [])
    assert not [a for a in actions if a in ("*", "bedrock-agentcore:*")]


@pytest.mark.parametrize("confirmed,text,write", [
    (False, "project.config show --project-dir <project>", False),
    (True, "project.runs complete --project-dir <project>", False),
    (False, "agentcore.deploy apply --project-dir <project> --deployment d1", False),
    (True, "agentcore.deploy apply --project-dir <project> --deployment d1", True),
    (True, "agentcore.deploy accept --project-dir <project> --answer a", True),
    (True, "project.approval approve --project-dir <project> --answer a", False),
])
def test_only_a_confirmed_change_gets_write_credentials(isolated, confirmed, text, write):
    command = _command(isolated.steward, text)
    assert runner.run(isolated.steward, command, confirmed=confirmed).exit_code == 0
    assert isolated.writes == [write]


def test_the_session_policy_fits_long_names_and_refuses_what_does_not():
    long_gw = "g" * 48 + "-abcdefghij"
    long = dataclasses.replace(
        SCOPE, key=long_gw, gateway_id=long_gw, engine_id="e" * 48 + "-0123456789",
        results_prefix=f"greenlight/{long_gw}/",
        gateway_role_arn=f"arn:aws:iam::{ACCOUNT}:role/{'r' * 64}")
    assert len(isolation.session_policy(long, write=True)) <= isolation.MAX_SESSION_POLICY_CHARS
    many = dataclasses.replace(long, extra_log_groups=tuple(
        f"/aws/vendedlogs/delivery-{n}/{'x' * 60}" for n in range(12)))
    with pytest.raises(isolation.IsolationError) as err:
        isolation.session_policy(many)
    assert err.value.code == "policy_too_large"


class _Cfn(yaml.SafeLoader):
    pass


for _tag in ("!Ref", "!Sub", "!GetAtt"):
    _Cfn.add_constructor(_tag, lambda loader, node: loader.construct_scalar(node))


def _role_template():
    return yaml.load(TEMPLATE.read_text(encoding="utf-8"), Loader=_Cfn)  # noqa: S506


def _template_actions():
    document = _role_template()["Resources"]["PluginRole"]["Properties"]["Policies"][0]
    out = []
    for statement in document["PolicyDocument"]["Statement"]:
        actions = statement["Action"]
        out += [actions] if isinstance(actions, str) else actions
    return out


def test_the_plugin_role_grants_the_actions_and_no_wildcard():
    actions = _template_actions()
    assert not [a for a in actions if "*" in a]
    for needed in (
        "bedrock-agentcore:GetGateway", "bedrock-agentcore:ListGatewayTargets",
        "bedrock-agentcore:GetGatewayTarget", "bedrock-agentcore:ListPolicies",
        "bedrock-agentcore:CreatePolicy", "bedrock-agentcore:UpdatePolicy",
        "bedrock-agentcore:DeletePolicy", "bedrock-agentcore:UpdateGateway",
        "bedrock-agentcore:InvokeGateway", "bedrock-agentcore:ManageResourceScopedPolicy",
        "bedrock-agentcore:ListGateways", "greenlight:AnalyzePolicies",
        "greenlight:CheckAction", "greenlight:SimulatePolicies", "cloudwatch:PutDashboard",
        "logs:FilterLogEvents", "s3:PutObject", "s3:GetObject", "s3:ListBucket",
        "iam:PassRole", "iam:GetRole",
    ):
        assert needed in actions, needed
    for never in ("bedrock-agentcore:CreateGateway", "bedrock-agentcore:ManageAdminPolicy",
                  "iam:PutRolePolicy", "sts:AssumeRole"):
        assert never not in actions


def test_the_plugin_role_trusts_only_the_console_role():
    trust = _role_template()["Resources"]["PluginRole"]["Properties"]["AssumeRolePolicyDocument"]
    assert trust["Statement"] == [{"Effect": "Allow", "Principal": {"AWS": "ConsoleRoleArn"},
                                   "Action": "sts:AssumeRole"}]


def test_the_role_is_assumed_with_the_scopes_policy_within_the_chaining_limit(
        tmp_path, monkeypatch):
    from app.services import aws_clients

    calls = []

    class Sts:
        def assume_role(self, **kwargs):
            calls.append(kwargs)
            return {"Credentials": {"AccessKeyId": "A", "SecretAccessKey": "B",
                                    "SessionToken": "C", "Expiration": datetime.now(UTC)},
                    "PackedPolicySize": 40}

    monkeypatch.setattr(aws_clients, "client", lambda service, ctx, **cfg: Sts())
    steward = _steward(tmp_path, monkeypatch)
    ctx = SimpleNamespace(account_id=ACCOUNT, region=REGION)
    creds = isolation.narrowed_credentials(steward, ctx)
    assert creds["session_token"] == "C"
    sent = calls[0]
    assert sent["RoleArn"] == ROLE
    assert sent["Policy"] == isolation.session_policy(SCOPE)
    # longer than the 15-minute run limit, at most the 1-hour role-chaining limit
    assert runner.ACTION_TIMEOUT_S + 300 <= sent["DurationSeconds"] <= 3600
    assert len(sent["RoleSessionName"]) <= 64

    with pytest.raises(isolation.IsolationError, match="account and Region"):
        isolation.narrowed_credentials(steward, SimpleNamespace(
            account_id=ACCOUNT, region="eu-west-1"))
    other = dataclasses.replace(SCOPE, account="999999999999")
    with pytest.raises(isolation.IsolationError, match="not in the workspace's account"):
        isolation.narrowed_credentials(
            _steward(tmp_path, monkeypatch, scope=other),
            SimpleNamespace(account_id="999999999999", region=REGION))


# ---------------------------------------------------------------------------
# the backend's side: the launcher's socket or nothing
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """A steward with isolation on, a launcher to talk to and credentials to hand out;
    every request is recorded and no process may start."""
    steward = _steward(tmp_path, monkeypatch)
    sent = []
    answers = [(0, b'{"ok": true}', b"")]
    monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: None)
    monkeypatch.setattr(isolation, "socket_problem", lambda path: None)
    writes = []
    monkeypatch.setattr(isolation, "narrowed_credentials",
                        lambda s, context=None, *, write=False: writes.append(write) or CREDS)
    monkeypatch.setattr(runner, "_execute",
                        lambda *a, **k: pytest.fail("a process was started"))

    def call(path, request, *, deadline_s):
        sent.append(SimpleNamespace(path=path, request=request, deadline_s=deadline_s))
        return answers[0]

    monkeypatch.setattr(launcher, "call", call)
    return SimpleNamespace(steward=steward, sent=sent, answers=answers, writes=writes)


def test_an_isolated_run_goes_only_through_the_socket(isolated, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_DATABASE_URL", "sqlite:////secret/db")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "console-secret")
    steward = isolated.steward
    steward.private_dir.mkdir(parents=True)
    (steward.private_dir / "helper.json").write_text("{}")  # from an unisolated run
    command = _command(steward)
    outcome = runner.run(steward, command)
    assert outcome.exit_code == 0 and outcome.as_result()["result"] == {"ok": True}
    [sent] = isolated.sent
    assert sent.path == steward.config.isolation.socket
    assert sent.deadline_s == runner.ACTION_TIMEOUT_S + isolation.LAUNCHER_MARGIN_S
    request = sent.request
    assert request["mode"] == "run" and request["protocol"] == launcher.PROTOCOL
    assert request["argv"] == list(command.argv)
    assert request["project_dir"] == str(steward.project_dir)
    assert request["credentials"] == {k: CREDS[k] for k in
                                      ("access_key_id", "secret_access_key", "session_token")}
    assert str(DATA_DIR / "launchpad.db") in request["hidden"]
    text = json.dumps({k: v for k, v in request.items() if k != "hidden"})
    assert "secret/db" not in text and "console-secret" not in text
    # no private config, credential_process or helper settings exist in this mode
    assert not steward.private_dir.exists()


def test_the_launchers_limits_read_as_the_backends_own(isolated):
    command = _command(isolated.steward)
    isolated.answers[0] = (launcher.EXIT_TIMEOUT, b"", b"")
    outcome = runner.run(isolated.steward, command)
    assert outcome.timed_out and outcome.as_result()["result"]["reason"] == "timeout"
    isolated.answers[0] = (launcher.EXIT_TOO_LARGE, b"partial", b"")
    outcome = runner.run(isolated.steward, command)
    assert outcome.timed_out and outcome.as_result()["result"]["reason"] == "output_too_large"
    # stopped or lost mid-run: not a clean failure, what it changed is not known
    isolated.answers[0] = (launcher.EXIT_STOPPED, b"", b"")
    outcome = runner.run(isolated.steward, command)
    assert outcome.timed_out and outcome.as_result()["result"]["reason"] == "interrupted"


@pytest.mark.parametrize("what", ["launcher", "socket", "credentials", "unreachable",
                                  "unexpected"])
def test_an_isolated_run_fails_closed(isolated, monkeypatch, what):
    failure = {
        "credentials": isolation.IsolationError("assume_role_failed", "no role"),
        "unreachable": launcher.Unreachable("nothing listens"),
        "unexpected": RuntimeError("boom"),
    }.get(what)

    def boom(*a, **k):
        raise failure

    if what == "launcher":
        monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: "missing")
    elif what == "socket":
        monkeypatch.setattr(isolation, "socket_problem", lambda path: "no socket")
    elif what == "credentials":
        monkeypatch.setattr(isolation, "narrowed_credentials", boom)
    else:
        monkeypatch.setattr(launcher, "call", boom)
    outcome = runner.run(isolated.steward, _command(isolated.steward))
    assert outcome.exit_code == isolation.EXIT_REFUSED
    assert outcome.as_result()["result"]["reason"] == "isolation_failed"
    assert isolated.sent == []  # nothing was sent, and the unisolated plugin never ran
    assert not isolated.steward.private_dir.exists()


def test_the_project_paths_are_named_as_the_folder_the_launcher_binds(isolated, tmp_path,
                                                                      monkeypatch):
    real = tmp_path / "real-state"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    monkeypatch.setattr(binding, "STATE_ROOT", tmp_path / "link")
    steward = isolated.steward
    assert runner.run(steward, _command(steward)).exit_code == 0
    request = isolated.sent[0].request
    assert request["project_dir"].startswith(str(real))
    assert request["project_dir"] in request["argv"]


def test_an_installed_launcher_must_be_roots_and_this_releases(tmp_path, monkeypatch):
    source = tmp_path / "source.py"
    source.write_text("print(1)\n")
    installed = tmp_path / "libexec" / "launcher"
    installed.parent.mkdir()
    installed.write_text("print(1)\n")
    assert "not installed" in isolation.launcher_problem(str(tmp_path / "no"), source)
    assert "owned and writable by root" in isolation.launcher_problem(str(installed), source)

    real = Path.lstat

    def as_root(self):
        info = real(self)
        return os.stat_result((info.st_mode & ~0o022, *tuple(info)[1:4], 0, 0, *tuple(info)[6:]))

    monkeypatch.setattr(Path, "lstat", as_root)
    assert isolation.launcher_problem(str(installed), source) is None
    installed.write_text("print(2)\n")
    assert "differs" in isolation.launcher_problem(str(installed), source)
    assert "not absolute" in isolation.launcher_problem("launcher", source)


def test_the_state_reports_the_self_check_and_caches_it(tmp_path, monkeypatch):
    steward = _steward(tmp_path, monkeypatch)
    checks = []
    monkeypatch.setattr(isolation, "self_check", lambda cfg, region: checks.append(region) or {
        "ready": False, "reason": "no sandbox"})
    info = isolation.state(steward.config, REGION)
    assert info == {"configured": True, "credentials": "unknown", "ready": False,
                    "reason": "no sandbox"}
    isolation.state(steward.config, REGION)
    assert checks == [REGION]
    with pytest.raises(Exception) as err:
        isolation.require_ready(steward.config, REGION)
    assert err.value.code == "greenlight_steward.isolation_unavailable"
    assert err.value.status_code == 409


@pytest.mark.parametrize("answer,ready", [
    ((0, b'{"ok": true}', b""), True), ((0, b"", b""), False),
    ((113, b"", b'{"error": "isolation: nope"}'), False), ((112, b"", b""), False),
])
def test_the_self_check_is_ready_only_when_the_sandbox_says_so(
        tmp_path, monkeypatch, answer, ready):
    steward = _steward(tmp_path, monkeypatch)
    monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: None)
    monkeypatch.setattr(isolation, "socket_problem", lambda path: None)
    sent = []
    monkeypatch.setattr(launcher, "call",
                        lambda path, request, *, deadline_s: sent.append(request) or answer)
    assert isolation.self_check(steward.config, REGION)["ready"] is ready
    assert sent[0]["mode"] == "check" and "credentials" not in sent[0]


def test_the_self_check_says_why_the_launcher_cannot_be_reached(tmp_path, monkeypatch):
    steward = _steward(tmp_path, monkeypatch)
    monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: None)
    monkeypatch.setattr(isolation, "socket_problem", lambda path: None)

    def unreachable(*a, **k):
        raise launcher.Unreachable("uid 1000 may not open the socket")

    monkeypatch.setattr(launcher, "call", unreachable)
    assert isolation.self_check(steward.config, REGION) == {
        "ready": False, "reason": "uid 1000 may not open the socket"}


def test_the_socket_must_sit_in_folders_only_root_writes(tmp_path):
    assert "root only" in isolation.socket_problem(str(tmp_path / "launcher.sock"))
    assert "does not exist" in isolation.socket_problem("/run/no-such-folder/launcher.sock")
    assert "not absolute" in isolation.socket_problem("launcher.sock")


def test_no_sudo_is_left():
    for path in (isolation.LAUNCHER_SOURCE, Path(isolation.__file__), SETUP):
        code = path.read_text(encoding="utf-8")
        assert "/usr/bin/sudo" not in code and "NOPASSWD" not in code, path


# ---------------------------------------------------------------------------
# the launcher
# ---------------------------------------------------------------------------


@pytest.fixture
def box(tmp_path):
    projects = tmp_path / "projects"
    project = projects / "123-us-east-1-gw-abc"
    project.mkdir(parents=True)
    config = {"protocol": launcher.PROTOCOL, "user": "lp-greenlight", "backend_user": "ubuntu",
              "plugin_dir": "/opt/greenlight/agent-policies", "projects_dir": str(projects),
              "tools_dir": "/opt/launchpad-greenlight/bin",
              "venv": "/opt/launchpad-greenlight/venv",
              "root_dir": "/var/lib/launchpad-greenlight/root",
              "dogwood": "/opt/launchpad-greenlight/bin/dogwood"}
    request = {"protocol": launcher.PROTOCOL, "mode": "run", "plugin_dir": config["plugin_dir"],
               "region": REGION,
               "hidden": ["/home/ubuntu/app/data/launchpad.db"], "project_dir": str(project),
               "argv": ["sh", "scripts/run", "project.config", "show"], "stdin": None,
               "timeout": 900, "profile": binding.PROFILE,
               "credentials": {"access_key_id": "ASIAEXAMPLEEXAMPLE12",
                               "secret_access_key": "SECRET+KEY/" * 4,
                               "session_token": "TOKEN" * 40}}
    return SimpleNamespace(config=config, request=request, project=project, projects=projects)


def test_the_launcher_takes_the_backends_request(box):
    checked = launcher.check_request(launcher.check_config(box.config), box.request, "run")
    assert checked["argv"] == box.request["argv"]


@pytest.mark.parametrize("change", [
    {"argv": ["sh", "-c", "id", "x"]},
    {"argv": ["bash", "scripts/run", "a", "b"]},
    {"project_dir": "/etc"},
    {"project_dir": "{projects}/../projects/123-us-east-1-gw-abc"},
    {"project_dir": "{projects}/archive"},
    {"plugin_dir": "/tmp/evil"},
    {"region": "us-east-1; rm -rf /"},
    {"timeout": 3600},
    {"profile": "a]\n[default"},
    # long-term keys (no session token) never enter the sandbox
    {"credentials": {"access_key_id": "AKIAEXAMPLEEXAMPLE12",
                     "secret_access_key": "S" * 40}},
    {"credentials": {"access_key_id": "ASIAEXAMPLEEXAMPLE12", "secret_access_key": "S" * 40,
                     "session_token": "x\ncredential_process = id"}},
])
def test_the_launcher_refuses_what_is_not_a_plugin_run(box, change):
    change = {k: v.format(projects=box.projects) if isinstance(v, str) else v
              for k, v in change.items()}
    if change.get("project_dir", "").endswith("archive"):
        (box.projects / "archive").mkdir()
    with pytest.raises(launcher.Refused):
        launcher.check_request(box.config, {**box.request, **change}, "run")


def test_a_project_folder_that_is_a_symlink_is_refused(box, tmp_path):
    link = box.projects / "linked"
    link.symlink_to(tmp_path)
    with pytest.raises(launcher.Refused):
        launcher.project_folder(box.config, str(link))


@pytest.mark.parametrize("change", [{"user": "root"}, {"user": "ubuntu"}, {"protocol": 1},
                                    {"plugin_dir": "relative"},
                                    {"projects_dir": "/srv/a b/projects"},
                                    {"plugin_dir": "/opt/a:b"}, {"dogwood": "bin/dogwood"}])
def test_the_launcher_refuses_a_bad_configuration(box, change):
    with pytest.raises(launcher.Refused):
        launcher.check_config({**box.config, **change})


def test_the_configuration_must_be_roots(tmp_path, box):
    path = tmp_path / "sandbox.json"
    path.write_text(json.dumps(box.config))
    if os.getuid() != 0:
        with pytest.raises(launcher.Refused, match="root"):
            launcher.load_config(str(path))


PROJECT_ON_HOST = "/home/ubuntu/app/data/greenlight-steward/projects/123-us-east-1-gw-abc"


def _unit(box, mode="run"):
    request = launcher.check_request(box.config, box.request, mode)
    if mode == "run":
        # a path as a real host has it (the test's own folders are under /tmp)
        request["project_dir"] = PROJECT_ON_HOST
    return launcher.unit_command(
        box.config, request, unit="launchpad-greenlight-x", run_dir="/run/launchpad-greenlight/x",
        launcher="/usr/local/libexec/launchpad-greenlight/launcher",
        resolv="/run/systemd/resolve/stub-resolv.conf", addresses=["10.0.0.5"],
        nameservers=["127.0.0.53"])


def test_the_unit_drops_privileges_and_filters_metadata(box):
    command = _unit(box)
    properties = [a.removeprefix("--property=") for a in command if a.startswith("--property=")]
    for wanted in ("User=lp-greenlight", "NoNewPrivileges=yes", "CapabilityBoundingSet=",
                   "ProtectProc=invisible", "PrivateUsers=yes",
                   "PrivateTmp=yes", "PrivateDevices=yes",
                   "RestrictNamespaces=yes",
                   "RestrictAddressFamilies=AF_INET AF_INET6 AF_NETLINK",
                   "TemporaryFileSystem=/home:ro", "TemporaryFileSystem=/etc:ro",
                   f"BindPaths={PROJECT_ON_HOST}"):
        assert wanted in properties, wanted
    deny = next(p for p in properties if p.startswith("IPAddressDeny=")).split("=", 1)[1]
    for network in ("169.254.0.0/16", "fd00:ec2::/32", "127.0.0.0/8", "::1/128", "10.0.0.5"):
        assert network in deny.split()
    assert "IPAddressAllow=127.0.0.53" in properties
    bound = [p for p in properties if p.startswith("Bind")]
    # of the backend's home, only this conversation's project folder
    assert [p for p in bound if "/home/ubuntu" in p] == [f"BindPaths={PROJECT_ON_HOST}"]
    assert not [p for p in bound if ".aws" in p]
    # certificates, never the host's TLS keys
    assert not [p for p in bound if p.endswith("=/etc/ssl:/etc/ssl") or "/etc/ssl/private" in p]
    # secrets travel in root-written files, never on a command line or in the unit
    text = " ".join(command)
    assert "SECRET+KEY" not in text and "TOKENTOKEN" not in text
    assert command[-6:] == ["preflight", "/run/greenlight/manifest.json", "sh", "scripts/run",
                            "project.config", "show"]


def test_the_plugins_arguments_are_not_rewritten_by_systemd(box):
    box.request["argv"] = [*box.request["argv"], "--title", "Refunds over ${LIMIT}"]
    command = _unit(box)
    assert "--expand-environment=no" in command[:command.index("--")]
    assert command[-1] == "Refunds over ${LIMIT}"


def test_a_check_has_no_credentials_and_no_project(box):
    command = _unit(box, "check")
    text = " ".join(command)
    assert "AWS_SHARED_CREDENTIALS_FILE" not in text and "/home/ubuntu" not in text
    assert command[-2:] == ["preflight", "/run/greenlight/manifest.json"]


def test_an_allowed_resolver_is_never_this_host(tmp_path):
    stub = tmp_path / "stub"
    stub.write_text("nameserver 127.0.0.53\noptions edns0 trust-ad\n")
    upstream = tmp_path / "upstream"
    upstream.write_text(
        "nameserver 127.0.0.1\nnameserver 0.0.0.0\nnameserver ::1\nnameserver ::\n"
        "nameserver ::ffff:127.0.0.53\nnameserver 10.0.0.5\nnameserver 169.254.169.254\n"
        "nameserver fd00:ec2::254\nnameserver fe80::1%ens5\nnameserver nonsense\n"
        "nameserver 169.254.169.253\nnameserver 10.0.0.2\n")
    paths = (str(stub), str(upstream))
    # the stub alone names nothing usable: the upstream file behind it is read
    assert launcher.resolver_addresses(["10.0.0.5"], paths) == ["169.254.169.253", "10.0.0.2"]
    assert launcher.resolver_addresses([], (str(stub),)) == []
    assert launcher.resolver_addresses([], (str(tmp_path / "absent"),)) == []


def test_the_preflight_is_given_every_way_to_this_hosts_services():
    probes = dict(launcher.probe_addresses(["127.0.0.1", "10.0.0.5", "fe80::1",
                                            "2001:db8::5"]))
    assert {"127.0.0.1", "127.0.0.53", "127.0.0.54", "0.0.0.0", "::1", "::", "10.0.0.5",
            "2001:db8::5"} <= set(probes)
    assert "fe80::1" not in probes
    assert not {"0.0.0.0", "::"} & set(probes.values())  # nothing listens on a wildcard
    assert probes["0.0.0.0"] == "127.0.0.1" and probes["::"] == "::1"
    assert probes["10.0.0.5"] == "10.0.0.5"


def test_the_canary_listens_outside_and_records_what_answers():
    with launcher.canary(launcher.host_addresses()) as probes:
        reached = {host for host, _ in probes}
        # resolved's stubs have their own listener; 0.0.0.0 arrives at loopback's
        assert {"127.0.0.1", "127.0.0.53", "0.0.0.0"} <= reached


def test_without_a_resolver_elsewhere_the_run_is_refused(box, monkeypatch, tmp_path):
    _accounts(monkeypatch)
    monkeypatch.setattr(launcher, "systemd_version", lambda: 259)
    monkeypatch.setattr(launcher, "host_addresses", lambda: ["10.0.0.5"])
    monkeypatch.setattr(launcher, "resolver_addresses", lambda own: [])
    request = launcher.check_request(box.config, box.request, "run")
    with pytest.raises(launcher.Refused, match="no DNS server"):
        launcher.execute(box.config, request, None, service="s", run_dir=str(tmp_path))


def test_nothing_may_sit_under_the_sandboxes_private_folders():
    with pytest.raises(launcher.Refused, match="/tmp"):
        launcher.tmpfs_tops(["/tmp/projects/x"])


def _lend(path, **over):
    """``hand_over`` as these tests can run it: everyone is the caller."""
    uid, gid = os.getuid(), os.getgid()
    launcher.hand_over(str(path), uid, gid, **{"owners": {uid}, "keeper": (uid, gid), **over})


def test_lending_the_project_folder_drops_links_and_special_files(tmp_path):
    project = tmp_path / "project"
    (project / ".greenlight").mkdir(parents=True)
    (project / ".greenlight" / "config.json").write_text("{}")
    secret = tmp_path / "secret"
    secret.write_text("keep")
    (project / ".greenlight" / "out").symlink_to(secret)
    (project / "linkdir").symlink_to(tmp_path)
    os.link(secret, project / "hard")
    os.mkfifo(project / "pipe")
    (project / ".greenlight" / "config.json").chmod(0o4777)
    _lend(project)
    left = sorted(str(p.relative_to(project)) for p in project.rglob("*"))
    assert left == [".greenlight", ".greenlight/config.json"]
    assert stat.S_IMODE((project / ".greenlight" / "config.json").stat().st_mode) == 0o600
    assert secret.read_text() == "keep"


def test_lending_never_follows_a_symlink_above_the_project_folder(tmp_path):
    (tmp_path / "real" / "project").mkdir(parents=True)
    (tmp_path / "swapped").symlink_to(tmp_path / "real")
    with pytest.raises(OSError):
        _lend(tmp_path / "swapped" / "project")


def test_a_tree_nested_past_the_depth_limit_is_cut_and_the_folder_stays_usable(tmp_path):
    """The review's F2: 1500 nested folders broke the hand-back for good."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "kept").write_text("x")
    here = os.open(project, os.O_RDONLY)
    for _ in range(1500):
        os.mkdir("d", dir_fd=here)
        deeper = os.open("d", os.O_RDONLY, dir_fd=here)
        os.close(here)
        here = deeper
    os.close(os.open("deep-file", os.O_WRONLY | os.O_CREAT, dir_fd=here))
    os.close(here)
    _lend(project)
    _lend(project)  # and again, as the next run would
    depth, path = 0, project
    while (path / "d").is_dir():
        path, depth = path / "d", depth + 1
    assert depth == launcher.MAX_DEPTH - 1
    assert (project / "kept").read_text() == "x"
    assert not [p for p in project.iterdir() if p.name.startswith(".lp-removing")]


def test_nothing_is_handed_over_from_a_tree_holding_someone_elses_file(tmp_path, monkeypatch):
    """The review's F6: root must not give away what neither user owns."""
    project = tmp_path / "project"
    (project / "moved-in").mkdir(parents=True)
    (project / "moved-in" / "root-only").write_text("secret")
    (project / "link").symlink_to(tmp_path)
    (project / "moved-in" / "root-only").chmod(0o640)
    real = launcher._require_ours

    def foreign(info, owners, device, name):
        real(info, owners if name != "root-only" else set(), device, name)

    monkeypatch.setattr(launcher, "_require_ours", foreign)
    with pytest.raises(launcher.Refused, match="root-only"):
        _lend(project)
    # refused before anything changed: not even the link was removed
    assert (project / "link").is_symlink()
    assert stat.S_IMODE((project / "moved-in" / "root-only").stat().st_mode) == 0o640


def test_a_folder_of_someone_else_is_refused(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with pytest.raises(launcher.Refused, match="belongs to uid"):
        _lend(project, owners={os.getuid() + 1}, keeper=(os.getuid() + 1, 0))


def test_the_folder_is_root_only_while_it_is_handed_over(tmp_path, monkeypatch):
    """The review's F7: closed first, given to its new owner last."""
    project = tmp_path / "project"
    (project / "sub").mkdir(parents=True)
    (project / "file").write_text("x")
    top = project.stat().st_ino
    keeper, owner = (0, 4321), (os.getuid(), os.getgid())
    chowns = []
    real = os.fstat
    monkeypatch.setattr(launcher.os, "fchown",
                        lambda fd, uid, gid: chowns.append((real(fd).st_ino, (uid, gid))))
    launcher.hand_over(str(project), *owner, owners={os.getuid()}, keeper=keeper)
    assert chowns[0] == (top, keeper) and chowns[-1] == (top, owner)
    assert [c for c in chowns[1:-1] if c[0] == top] == []


# ---------------------------------------------------------------------------
# the preflight inside the sandbox
# ---------------------------------------------------------------------------

GOOD_STATUS = ("NoNewPrivs:\t1\nCapEff:\t0000000000000000\nCapPrm:\t0000000000000000\n"
               "CapBnd:\t0000000000000000\nCapAmb:\t0000000000000000\n")


OWN_NAMESPACE = "         0          0          1\n       995        995          1\n"


def _identity(**over):
    return {"uid": os.getuid(), "gid": os.getgid(), "backend_uid": os.getuid() + 1,
            "pid_namespace": False, **over}


def test_the_preflight_holds_the_identity(monkeypatch):
    monkeypatch.setattr(os, "getgroups", lambda: [os.getgid()])
    assert launcher.identity_problems(_identity(), GOOD_STATUS, OWN_NAMESPACE) == []
    host = "         0          0 4294967295\n"
    assert launcher.identity_problems(_identity(), GOOD_STATUS, host)
    assert launcher.identity_problems(_identity(uid=os.getuid() + 7), GOOD_STATUS, OWN_NAMESPACE)
    assert launcher.identity_problems(
        _identity(backend_uid=os.getuid()), GOOD_STATUS, OWN_NAMESPACE)
    assert launcher.identity_problems(
        _identity(), GOOD_STATUS.replace("s:\t1", "s:\t0"), OWN_NAMESPACE)
    assert launcher.identity_problems(
        _identity(), GOOD_STATUS.replace("CapBnd:\t0000000000000000", "CapBnd:\t00000000a80425fb"),
        OWN_NAMESPACE)
    monkeypatch.setattr(os, "getgroups", lambda: [os.getgid(), 27])
    assert launcher.identity_problems(_identity(), GOOD_STATUS, OWN_NAMESPACE)
    monkeypatch.setattr(os, "getgroups", lambda: [os.getgid()])
    # where PrivatePIDs applies, the preflight is its namespace's first process
    [shared] = launcher.identity_problems(_identity(pid_namespace=True), GOOD_STATUS,
                                          OWN_NAMESPACE)
    assert "another run could be signalled" in shared
    monkeypatch.setattr(os, "getpid", lambda: 1)
    assert launcher.identity_problems(_identity(pid_namespace=True), GOOD_STATUS,
                                      OWN_NAMESPACE) == []


PROBES = [["127.0.0.1", 5001], ["127.0.0.53", 5001], ["10.0.0.5", 5001], ["::1", 5002]]


@pytest.mark.parametrize("reachable", ["127.0.0.53", "127.0.0.1", "10.0.0.5", "::1",
                                       "169.254.169.254", "::ffff:169.254.169.254",
                                       "fd00:ec2::254"])
def test_the_preflight_refuses_a_reachable_address(monkeypatch, reachable):
    monkeypatch.setattr(launcher, "_connects",
                        lambda family, address, timeout=0.7: address[0] == reachable)
    monkeypatch.setattr(launcher, "_takes", lambda family, address, *, listen: False)
    [problem] = launcher.network_problems(PROBES, bind_filtered=True)
    assert problem.endswith(reachable)


def test_the_preflight_refuses_a_listening_sandbox_and_no_probes(monkeypatch):
    monkeypatch.setattr(launcher, "_connects", lambda family, address, timeout=0.7: False)
    allowed = {"listen": True, "bind": True}
    monkeypatch.setattr(launcher, "_takes", lambda family, address, *, listen:
                        family == socket.AF_INET and allowed["listen" if listen else "bind"])
    listens, holds = launcher.network_problems(PROBES, bind_filtered=True)
    assert "may listen" in listens and "may hold a port" in holds
    # a systemd without BPF cannot refuse a bind (Ubuntu 24.04's): listening still is
    allowed["listen"] = False
    assert launcher.network_problems(PROBES, bind_filtered=False) == []
    [problem] = launcher.network_problems(PROBES, bind_filtered=True)
    assert "may hold a port" in problem
    allowed["bind"] = False
    assert launcher.network_problems(PROBES, bind_filtered=True) == []
    assert launcher.network_problems([], bind_filtered=True) == [
        "the address filter was not checked (no probe)"]


@pytest.mark.parametrize(("flags", "filtered"), [("+SECCOMP +BPF_FRAMEWORK", True),
                                                 ("+SECCOMP -BPF_FRAMEWORK", False)])
def test_whether_systemd_can_refuse_a_bind(monkeypatch, flags, filtered):
    out = f"systemd 255 (255.4-1ubuntu8)\n+PAM {flags} default-hierarchy=unified\n"
    monkeypatch.setattr(launcher.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=out))
    assert launcher.binds_are_filtered() is filtered
    assert launcher.systemd_version() == 255


def test_the_preflight_refuses_readable_secrets_and_other_projects(tmp_path, box):
    secret = tmp_path / "launchpad.db"
    secret.write_text("x")
    data = {"mode": "run", "hidden": [str(secret), str(tmp_path / "gone")],
            "project_dir": str(box.project), "plugin_dir": str(tmp_path / "no-plugin"),
            "project_id": launcher.folder_identity(str(box.project)),
            "tools_dir": str(tmp_path / "no-tools")}
    (box.projects / "another").mkdir()
    problems = launcher.filesystem_problems(data)
    assert f"{secret} is readable" in problems
    assert not [p for p in problems if "gone" in p]
    assert "other project folders are visible" in problems
    assert "the project folder is not the one that was lent" not in problems
    swapped = launcher.filesystem_problems({**data, "project_id": [0, 0]})
    assert "the project folder is not the one that was lent" in swapped


def _preflight(tmp_path, monkeypatch, *, problems, mode="run"):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"mode": mode, "probes": [], "mark": "m1",
                                    "bind_filtered": True}))
    started = []
    written = []
    monkeypatch.setattr(launcher, "identity_problems", lambda data, text, uid_map: [])
    monkeypatch.setattr(launcher, "filesystem_problems", lambda data: [])
    monkeypatch.setattr(launcher, "network_problems",
                        lambda probes, *, bind_filtered: list(problems))
    monkeypatch.setattr(launcher.os, "write", lambda fd, data: written.append((fd, data)))
    monkeypatch.setattr(launcher.os, "makedirs", lambda *a, **k: None)
    monkeypatch.setattr(launcher.os, "execvp", lambda *a: started.append(a))
    code = launcher.preflight([str(manifest), "sh", "scripts/run"])
    return code, started, written


def test_the_preflight_starts_the_plugin_only_when_everything_holds(tmp_path, monkeypatch,
                                                                    capsys):
    code, started, written = _preflight(tmp_path, monkeypatch, problems=["metadata answers"])
    assert code == launcher.EXIT_PREFLIGHT and started == [] and written == []
    assert json.loads(capsys.readouterr().err)["reason"] == "isolation_failed"
    _, started, written = _preflight(tmp_path, monkeypatch, problems=[])
    assert started == [("sh", ["sh", "scripts/run"])]
    # its first bytes on stdout, before the plugin's
    assert written == [(1, launcher.STARTED_MARK + b"m1\n")]


def test_the_preflight_refuses_when_it_cannot_verify(tmp_path, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(launcher.os, "execvp", lambda *a: started.append(a))
    assert launcher.preflight([str(tmp_path / "missing"), "sh"]) == launcher.EXIT_PREFLIGHT
    assert started == [] and "could not be verified" in capsys.readouterr().err


def test_the_command_line_takes_no_request(capsys):
    for argv in ([], ["run"], ["check"], ["reclaim"], ["shell"]):
        assert launcher.main(argv) == launcher.EXIT_REFUSED


# ---------------------------------------------------------------------------
# the socket: one request per connection
# ---------------------------------------------------------------------------


def _frames(conn):
    """Every frame of an answer until the exit frame."""
    conn.settimeout(10)
    out = []
    while True:
        kind, size = struct.unpack(">cI", launcher.receive(conn, 5))
        out.append((kind, launcher.receive(conn, size)))
        if kind == launcher.EXIT:
            return out


def _send(conn, request):
    payload = json.dumps(request).encode()
    conn.sendall(struct.pack(">I", len(payload)) + payload)


@pytest.fixture
def pair():
    server, client = socket.socketpair()
    yield server, client
    server.close()
    client.close()


def _me():
    return pwd.getpwuid(os.getuid())


def _accounts(monkeypatch, backend_uid=None):
    backend = SimpleNamespace(pw_uid=os.getuid() if backend_uid is None else backend_uid,
                              pw_gid=os.getgid(), pw_dir=_me().pw_dir)
    sandbox = SimpleNamespace(pw_uid=64999, pw_gid=64999)
    monkeypatch.setattr(launcher, "_accounts", lambda config: (sandbox, backend))


def test_only_the_backends_user_is_answered(pair, box, monkeypatch):
    server, client = pair
    _accounts(monkeypatch, backend_uid=os.getuid() + 1)
    monkeypatch.setattr(launcher, "read_request",
                        lambda conn: pytest.fail("read a stranger's request"))
    assert launcher.peer_uid(server) == os.getuid()
    with pytest.raises(launcher.Refused, match="is not the user"):
        launcher.answer(server, box.config, service="s", run_dir="/nowhere")


@pytest.mark.parametrize("request_", [
    b"x" * 3, {"protocol": 99, "mode": "run"}, {"protocol": launcher.PROTOCOL, "mode": "sh"},
    [1], None,
])
def test_a_request_that_is_not_one_is_refused(pair, request_):
    server, client = pair
    if isinstance(request_, bytes):
        client.sendall(struct.pack(">I", 100) + request_)
        client.shutdown(socket.SHUT_WR)
    elif request_ is None:
        client.sendall(struct.pack(">I", launcher.MAX_REQUEST_BYTES + 1))
    else:
        _send(client, request_)
    with pytest.raises((launcher.Refused, ConnectionError)):
        launcher.read_request(server)


MARK = launcher.STARTED_MARK + b"nonce\n"


@pytest.fixture
def relay(monkeypatch, pair):
    """The relay around an ordinary process instead of a unit: stopping the "unit" kills
    it, and records that it did."""
    server, client = pair
    ended = []

    def end(proc, unit):
        ended.append(unit)
        proc.kill()
        proc.wait(timeout=5)

    monkeypatch.setattr(launcher, "_end_unit", end)

    started = []

    def run(code, *, stdin=None, timeout=10.0, marked=True):
        server.settimeout(5)
        if marked:  # the preflight's line, then the plugin
            code = f"import os; os.write(1, {MARK!r}); " + code
        return launcher._relay([sys.executable, "-c", code], "unit", stdin, timeout, server,
                               MARK, started)

    return SimpleNamespace(run=run, ended=ended, client=client, server=server,
                           started=started)


def test_the_relay_streams_both_outputs_and_the_exit_code(relay):
    code = ("import sys; print(sys.stdin.read().upper(), end=''); "
            "print('warn', file=sys.stderr, end=''); sys.exit(3)")
    assert relay.run(code, stdin="hello") == 3
    launcher.send_frame(relay.server, launcher.EXIT, b"{}")
    frames = _frames(relay.client)
    assert b"".join(p for k, p in frames if k == launcher.STDOUT) == b"HELLO"
    assert b"".join(p for k, p in frames if k == launcher.STDERR) == b"warn"
    assert relay.ended == [] and relay.started == [True]


@pytest.mark.parametrize("output", ["", "x", "\\0launchpad", "no mark at all, a long line"])
def test_without_the_preflights_mark_nothing_counts_as_started(relay, output):
    assert relay.run(f"print('{output}', end='')", marked=False) == 0
    launcher.send_frame(relay.server, launcher.EXIT, b"{}")
    out = b"".join(p for k, p in _frames(relay.client) if k == launcher.STDOUT)
    assert relay.started == [] and out == output.replace("\\0", "\0").encode()


def test_the_relay_stops_the_unit_at_the_time_limit(relay):
    assert relay.run("import time; time.sleep(30)", timeout=0.5) == launcher.EXIT_TIMEOUT
    assert relay.ended == ["unit"]


def test_the_relay_stops_the_unit_past_the_output_limit(relay, monkeypatch):
    monkeypatch.setattr(launcher, "MAX_OUTPUT_BYTES", 1000)
    code = "import sys, time; sys.stdout.write('x' * 100000); sys.stdout.flush(); time.sleep(30)"
    assert relay.run(code) == launcher.EXIT_TOO_LARGE
    assert relay.ended == ["unit"]


def test_the_relay_stops_the_unit_when_the_caller_goes_away(relay):
    timer = threading.Timer(0.5, relay.client.close)
    timer.start()
    started = time.monotonic()
    assert relay.run("import time; time.sleep(30)") == launcher.EXIT_STOPPED
    assert time.monotonic() - started < 8 and relay.ended == ["unit"]


def test_a_stopped_service_instance_stops_its_unit(relay, monkeypatch):
    class Selector:
        def __enter__(self):
            raise launcher.Stopped

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(launcher.selectors, "DefaultSelector", Selector)
    with pytest.raises(launcher.Stopped):
        relay.run("import time; time.sleep(30)")
    assert relay.ended == ["unit"]


def _listener(tmp_path, monkeypatch, handle):
    """A socket answered by ``handle(conn, request)``; the caller takes it for root's."""
    path = str(tmp_path / "l.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(1)
    monkeypatch.setattr(launcher, "peer_uid", lambda conn: 0)

    def serve():
        conn, _ = server.accept()
        with conn:
            handle(conn, launcher.read_request(conn))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return path, thread, server


def test_a_call_collects_the_answer(tmp_path, monkeypatch):
    def handle(conn, request):
        launcher.send_frame(conn, launcher.STDOUT, b"out")
        launcher.send_frame(conn, launcher.STDERR, b"err")
        launcher.send_frame(conn, launcher.EXIT, b'{"exit": 7}')

    path, _, server = _listener(tmp_path, monkeypatch, handle)
    request = {"protocol": launcher.PROTOCOL, "mode": "check"}
    assert launcher.call(path, request, deadline_s=5) == (7, b"out", b"err")
    server.close()


def test_a_call_gives_up_at_its_deadline_and_closes_the_connection(tmp_path, monkeypatch):
    seen = []

    def handle(conn, request):
        conn.settimeout(5)
        seen.append(conn.recv(1))  # the caller closing is all that ever arrives

    path, thread, server = _listener(tmp_path, monkeypatch, handle)
    request = {"protocol": launcher.PROTOCOL, "mode": "check"}
    assert launcher.call(path, request, deadline_s=0.3)[0] == launcher.EXIT_TIMEOUT
    thread.join(timeout=5)
    assert seen == [b""]
    server.close()


def test_a_dropped_connection_is_not_an_answer(tmp_path, monkeypatch):
    path, _, server = _listener(tmp_path, monkeypatch, lambda conn, request: None)
    with pytest.raises(launcher.Unreachable, match="without an answer"):
        launcher.call(path, {"protocol": launcher.PROTOCOL, "mode": "check"}, deadline_s=5)
    server.close()


def test_an_answer_lost_after_the_sandbox_started_is_not_a_clean_failure(tmp_path,
                                                                         monkeypatch):
    def handle(conn, request):
        launcher.send_frame(conn, launcher.STARTED, b"")
        launcher.send_frame(conn, launcher.STDOUT, b"half")

    path, _, server = _listener(tmp_path, monkeypatch, handle)
    request = {"protocol": launcher.PROTOCOL, "mode": "check"}
    assert launcher.call(path, request, deadline_s=5) == (launcher.EXIT_STOPPED, b"half", b"")
    server.close()


def test_the_self_checks_are_kept_per_launcher_and_socket(tmp_path, monkeypatch):
    steward = _steward(tmp_path, monkeypatch)
    other = binding.StewardConfig(plugin_dir=steward.config.plugin_dir,
                                  isolation=binding.IsolationConfig(role_arn=ROLE,
                                                                    launcher="/opt/other"))
    monkeypatch.setattr(isolation, "self_check",
                        lambda cfg, region: {"ready": False,
                                             "reason": cfg.isolation.launcher})
    assert isolation.state(steward.config, REGION)["reason"] != "/opt/other"
    assert isolation.state(other, REGION)["reason"] == "/opt/other"


def test_credentials_are_sent_only_to_roots_socket(tmp_path):
    if os.getuid() == 0:
        pytest.skip("running as root")
    path = str(tmp_path / "l.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(path)
        server.listen(1)
        with pytest.raises(launcher.Unreachable, match="not served by root"):
            launcher.connect(path)


@pytest.mark.skipif(os.getuid() == 0, reason="root may open anything")
def test_each_way_of_not_reaching_the_launcher_is_named(tmp_path):
    with pytest.raises(launcher.Unreachable, match="socket unit|not active"):
        launcher.connect(str(tmp_path / "absent.sock"))
    path = str(tmp_path / "l.sock")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(path)
        with pytest.raises(launcher.Unreachable, match="nothing listens"):
            launcher.connect(path)
        server.listen(1)
        os.chmod(path, 0)
        with pytest.raises(launcher.Unreachable, match="may not open"):
            launcher.connect(path)


# ---------------------------------------------------------------------------
# the installer: the units it writes and what it says about the backend's unit
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def setup_script():
    spec = importlib.util.spec_from_file_location("greenlight_isolation_setup", SETUP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_socket_is_the_backend_users_and_the_service_is_held(setup_script):
    unit = setup_script.socket_unit("ubuntu", "ubuntu").splitlines()
    for line in ("SocketUser=ubuntu", "SocketMode=0600", "Accept=yes",
                 f"ListenStream={launcher.SOCKET_PATH}"):
        assert line in unit
    service = setup_script.service_unit("/home/u/app/data/greenlight-steward/projects")
    for line in ("StandardInput=socket", "StandardOutput=journal", "StandardError=journal",
                 "NoNewPrivileges=yes", "ProtectSystem=strict",
                 "ExecStart=/usr/bin/python3 -I /usr/local/libexec/launchpad-greenlight/"
                 "launcher serve %n"):
        assert line in service.splitlines()
    # the launcher listens for the preflight's canary: an address filter would blind it
    assert not [line for line in service.splitlines() if line.startswith("IPAddress")]
    assert setup_script.PROTOCOL == launcher.PROTOCOL
    assert setup_script.PID_NAMESPACE_SYSTEMD == launcher.PID_NAMESPACE_SYSTEMD
    with pytest.raises(SystemExit):
        setup_script.service_unit('/srv/a"b')


def test_a_hardened_backend_unit_is_fine(setup_script):
    hardened = {"LoadState": "loaded", "User": "ubuntu", "NoNewPrivileges": "yes",
                "ProtectSystem": "full", "PrivateTmp": "yes"}
    assert setup_script.backend_problems(hardened, "ubuntu") == []
    command = setup_script.probe_command(hardened, "ubuntu")
    for wanted in ("--property=User=ubuntu", "--property=NoNewPrivileges=yes",
                   "--property=ProtectSystem=full", "--property=PrivateTmp=yes"):
        assert wanted in command
    assert command[-2:] == ["probe", launcher.SOCKET_PATH]


@pytest.mark.parametrize("values,words", [
    ({"User": "other"}, "--backend-user other"),
    ({"User": ""}, "runs as root"),
    ({"User": "ubuntu", "DynamicUser": "yes"}, "--backend-user"),
    ({"User": "ubuntu", "RestrictAddressFamilies": "AF_INET AF_INET6"}, "AF_UNIX"),
    ({"User": "ubuntu", "RestrictAddressFamilies": "~AF_UNIX AF_PACKET"}, "AF_UNIX"),
    ({"User": "ubuntu", "InaccessiblePaths": "-/run"}, "hides"),
    ({"User": "ubuntu", "TemporaryFileSystem": "/run/launchpad-greenlight:ro"}, "hides"),
])
def test_verify_names_what_in_the_backend_unit_stops_it(setup_script, values, words):
    [problem] = setup_script.backend_problems(values, "ubuntu")
    assert words in problem


@pytest.mark.parametrize("families", ["", "AF_UNIX AF_INET", "~AF_PACKET AF_NETLINK"])
def test_a_family_list_that_allows_unix_sockets_is_fine(setup_script, families):
    values = {"User": "ubuntu", "RestrictAddressFamilies": families}
    assert setup_script.backend_problems(values, "ubuntu") == []


# ---------------------------------------------------------------------------
# admin_only
# ---------------------------------------------------------------------------


def _greenlight(monkeypatch, *, admin_only):
    cfg = binding.StewardConfig(plugin_dir="/opt/greenlight", admin_only=admin_only)
    monkeypatch.setattr(binding, "config", lambda: cfg)
    monkeypatch.setattr(binding, "enabled", lambda: True)
    monkeypatch.setattr(binding, "plugin_check", lambda c: {
        "installed": True, "version": binding.PLUGIN_VERSION, "verified": True,
        "usable": True, "reason": None})


def _steward_routes():
    for route in routers.router.routes:
        for method in route.methods:
            path = route.path.replace("{gateway_id}", GW).replace(
                "{conversation_id}", "c1").replace("{change_id}", "x1")
            yield method, path, route.path


def _call(client, method, path):
    body = {"message": "hi"} if path.endswith("turns") else (
        {"code": "ABCDEF"} if path.endswith("confirm") else None)
    return client.request(method, path, json=body, headers={"X-Project": TEST_PROJECT},
                          params={"gateway_id": GW, "kind": "gateway"})


def test_admin_only_keeps_members_out_of_every_route(member_session, monkeypatch):  # noqa: F811
    _member_role(TEST_PROJECT)  # project.use and project.write: still not an administrator
    _greenlight(monkeypatch, admin_only=True)
    checked = 0
    for method, path, template in _steward_routes():
        r = _call(member_session, method, path)
        if template == "/api/greenlight-steward":
            assert r.json() == {"enabled": True, "restricted": True}
            continue
        assert (r.status_code, r.json()["code"]) == (403, "greenlight_steward.admin_only"), (
            method, template, r.text)
        checked += 1
    assert checked == 10


def test_admin_only_lets_an_administrator_in_and_off_keeps_members(
        admin_session, monkeypatch):  # noqa: F811
    _greenlight(monkeypatch, admin_only=True)
    r = _call(admin_session, "GET", "/api/greenlight-steward/conversations")
    assert r.status_code == 200, r.text
    status = _call(admin_session, "GET", "/api/greenlight-steward").json()
    assert status["admin_only"] is True and status["isolation"] == {"configured": False}


def test_without_admin_only_a_member_is_in_as_before(member_session, monkeypatch):  # noqa: F811
    _member_role(TEST_PROJECT)
    _greenlight(monkeypatch, admin_only=False)
    r = _call(member_session, "GET", "/api/greenlight-steward/conversations")
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------------------
# F2, F3, F7: what the launcher does around a run, without root
# ---------------------------------------------------------------------------


@pytest.fixture
def rootless(box, tmp_path, monkeypatch):
    """``execute`` with everything that needs root replaced and recorded."""
    _accounts(monkeypatch)
    log = SimpleNamespace(lent=[], taken=[], frames=[], units=[], systemd=259,
                          relay=lambda started: started.append(True) or 0, take=lambda: None,
                          lend=lambda: None)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (tmp_path / "root").mkdir()
    monkeypatch.setattr(launcher, "RUN_ROOT", str(tmp_path / "root"))
    monkeypatch.setattr(launcher, "systemd_version", lambda: log.systemd)
    monkeypatch.setattr(launcher, "binds_are_filtered", lambda: True)
    monkeypatch.setattr(launcher, "host_addresses", lambda: ["10.0.0.5"])
    monkeypatch.setattr(launcher, "resolver_addresses", lambda own: ["10.0.0.2"])

    @contextlib.contextmanager
    def canary(own):
        yield [["127.0.0.53", 1]]

    monkeypatch.setattr(launcher, "canary", canary)
    monkeypatch.setattr(launcher.os, "chown", lambda *a: None)
    monkeypatch.setattr(launcher, "_write",
                        lambda path, text, uid, gid, mode: Path(path).write_text(text))
    monkeypatch.setattr(launcher, "unit_command",
                        lambda config, request, **kw: log.units.append(kw) or ["unit"])
    monkeypatch.setattr(launcher, "hand_over",
                        lambda path, uid, gid, **kw: log.lend() or log.lent.append(uid))
    monkeypatch.setattr(launcher, "take_back",
                        lambda unit, project, sandbox, backend: log.take() or
                        log.taken.append(project))
    monkeypatch.setattr(launcher, "_relay", lambda command, unit, stdin, timeout, conn, mark,
                        started: log.relay(started))
    monkeypatch.setattr(launcher, "send_frame",
                        lambda conn, kind, payload: log.frames.append(kind))

    def execute():
        for name in ("manifest.json", "resolv.conf", "aws-config", "aws-credentials"):
            (run_dir / name).unlink(missing_ok=True)
        request = launcher.check_request(box.config, box.request, "run")
        return launcher.execute(box.config, request, None, service="s", run_dir=str(run_dir))

    log.execute, log.run_dir = execute, run_dir
    return log


def _raise(exc):
    def inner(*a):
        raise exc

    return inner


def test_a_run_lends_takes_back_and_gives_the_sandbox_the_upstream_resolver(rootless, box):
    assert rootless.execute() == 0
    assert rootless.lent == [64999] and rootless.taken == [str(box.project)]
    assert (rootless.run_dir / "resolv.conf").read_text() == "nameserver 10.0.0.2\n"
    assert rootless.units[0]["nameservers"] == ["10.0.0.2"]
    assert rootless.units[0]["pid_namespace"] is True
    manifest = json.loads((rootless.run_dir / "manifest.json").read_text())
    assert manifest["probes"] == [["127.0.0.53", 1]] and manifest["pid_namespace"] is True


@pytest.mark.parametrize("fails", ["take", "relay"])
def test_nothing_that_fails_after_the_start_reads_as_not_run(rootless, fails):
    """The review's F2: a hand-back that failed answered "not started"."""
    if fails == "take":
        rootless.take = _raise(RecursionError())
    else:
        rootless.relay = _raise(OSError(24, "too many open files"))
    with pytest.raises(launcher.Interrupted):
        rootless.execute()


def test_a_failed_lending_starts_nothing_and_still_takes_the_folder_back(rootless, box):
    """The review's F7: lending sits inside the block that hands back."""
    rootless.lend = _raise(launcher.Refused("not yours"))
    with pytest.raises(launcher.Refused, match="not yours"):
        rootless.execute()
    assert rootless.taken == [str(box.project)] and rootless.frames == []


def test_a_unit_that_never_started_the_plugin_is_a_refusal(rootless):
    rootless.relay = lambda started: 1
    assert rootless.execute() == launcher.EXIT_REFUSED
    rootless.relay = lambda started: launcher.EXIT_PREFLIGHT
    assert rootless.execute() == launcher.EXIT_PREFLIGHT


def test_on_an_older_systemd_the_host_runs_one_action_at_a_time(rootless, monkeypatch):
    """The review's F3, without PrivatePIDs=."""
    rootless.systemd = 255
    monkeypatch.setattr(launcher, "SERIAL_WAIT_S", 0)
    assert rootless.execute() == 0 and rootless.units[0]["pid_namespace"] is False
    with launcher.one_at_a_time(), pytest.raises(launcher.Refused, match="one at a time"):
        rootless.execute()
    rootless.systemd = 259  # each run in its own PID namespace: no waiting
    with launcher.one_at_a_time():
        assert rootless.execute() == 0


@pytest.mark.parametrize("states,handed", [(["inactive"], True), (["active", "inactive"], True),
                                           (["active", "active"], False)])
def test_the_folder_goes_back_only_once_the_unit_is_gone(monkeypatch, states, handed):
    calls = []
    seen = iter(states)
    monkeypatch.setattr(launcher.subprocess, "run", lambda argv, **kw: SimpleNamespace(
        returncode=0, stdout=(next(seen) + "\n") if "show" in argv else ""))
    monkeypatch.setattr(launcher, "_stop_unit", lambda unit, name: calls.append(name))
    monkeypatch.setattr(launcher, "hand_over",
                        lambda path, uid, gid, **kw: calls.append(("hand", uid, kw["keeper"])))
    monkeypatch.setattr(launcher, "keep_closed",
                        lambda path, keeper: calls.append(("closed", keeper)))
    sandbox = SimpleNamespace(pw_uid=2, pw_gid=3)
    backend = SimpleNamespace(pw_uid=1, pw_gid=1)
    if handed:
        launcher.take_back("u", "/p", sandbox, backend)
        assert calls[-1] == ("hand", 1, (0, 3))
    else:
        with pytest.raises(launcher.Refused, match="did not stop"):
            launcher.take_back("u", "/p", sandbox, backend)
        assert calls[-1] == ("closed", (0, 3))


def test_an_interrupted_run_is_answered_as_stopped(monkeypatch, pair, tmp_path):
    server, client = pair
    monkeypatch.setattr(launcher.signal, "signal", lambda *a: None)
    monkeypatch.setattr(launcher.os, "umask", lambda mask: 0)
    monkeypatch.setattr(launcher.os, "geteuid", lambda: 0)
    monkeypatch.setattr(launcher.os, "dup", lambda fd, real=os.dup: real(server.fileno()))
    monkeypatch.setattr(launcher, "load_config", lambda: {})
    monkeypatch.setattr(launcher, "answer",
                        _raise_kw(launcher.Interrupted("the folder was not taken back")))
    monkeypatch.setenv("RUNTIME_DIRECTORY", str(tmp_path))
    launcher.serve("unit")
    frames = _frames(client)
    assert frames[-1] == (launcher.EXIT, json.dumps({"exit": launcher.EXIT_STOPPED}).encode())
    assert b"not taken back" in frames[0][1]


def _raise_kw(exc):
    def inner(*a, **k):
        raise exc

    return inner


def test_the_unit_keeps_runs_apart_and_listens_nowhere(box):
    command = _unit(box)
    assert "--property=PrivatePIDs=yes" in command
    assert "--property=SocketBindDeny=any" in command
    # after the allow list, so it takes listen() out of it: works without systemd's BPF
    assert (command.index("--property=SystemCallFilter=~listen:EPERM")
            > command.index("--property=SystemCallFilter=@system-service"))
    assert not [a for a in command if "greenlight-ack" in a]  # F8: nothing to write into
    request = launcher.check_request(box.config, box.request, "run")
    request["project_dir"] = PROJECT_ON_HOST
    older = launcher.unit_command(
        box.config, request, unit="u", run_dir="/run/x", launcher="/l", resolv="/run/x/resolv.conf",
        addresses=[], nameservers=["10.0.0.2"], pid_namespace=False)
    assert "--property=PrivatePIDs=yes" not in older
    assert "--property=BindReadOnlyPaths=/run/x/resolv.conf:/etc/resolv.conf" in older


# ---------------------------------------------------------------------------
# F4: one engine, one gateway
# ---------------------------------------------------------------------------


class _Engines(FakeControl):
    def __init__(self, others, **kw):
        super().__init__(gateway=gateway(), **kw)
        self.others = others
        self.listed = 0

    def list_gateways(self, maxResults=None, **kw):
        self.listed += 1
        return {"items": [{"gatewayId": i} for i in (GENERAL_GW, *self.others)]}

    def get_gateway(self, gatewayIdentifier):
        if gatewayIdentifier == GENERAL_GW:
            return self.gateway
        other = self.others[gatewayIdentifier]
        if isinstance(other, Exception):
            raise other
        return {"policyEngineConfiguration": {"arn": other}} if other else {}


def _isolated_cfg():
    return binding.StewardConfig(plugin_dir="/p",
                                 isolation=binding.IsolationConfig(role_arn=ROLE))


def test_isolated_a_shared_engine_is_refused_and_named():
    control = _Engines({"other-gw-0000000000": ENGINE_ARN, "free-gw-0000000000": "",
                        "gone-gw-0000000000": NotFound()})
    with pytest.raises(AppError) as err:
        general_scope(control, cfg=_isolated_cfg())
    assert err.value.code == "greenlight_steward.engine_shared" and err.value.status_code == 409
    assert "other-gw-0000000000" in err.value.message
    assert "free-gw" not in err.value.message
    alone = _Engines({"other-gw-0000000000": ENGINE_ARN.replace("engine/", "engine/x")})
    assert general_scope(alone, cfg=_isolated_cfg()).gateway_id == GENERAL_GW


def test_isolated_a_gateway_that_cannot_be_read_fails_closed():
    with pytest.raises(RuntimeError):
        general_scope(_Engines({"x-gw-0000000000": RuntimeError("throttled")}),
                      cfg=_isolated_cfg())


def test_without_isolation_a_shared_engine_is_as_before():
    control = _Engines({"other-gw-0000000000": ENGINE_ARN})
    assert general_scope(control).gateway_id == GENERAL_GW and control.listed == 0


# ---------------------------------------------------------------------------
# F9, F10, F11
# ---------------------------------------------------------------------------


def test_the_locked_packages_are_installed_from_wheels_only(setup_script):
    code = SETUP.read_text(encoding="utf-8")
    assert '"--no-build"' in code


def test_the_installer_names_what_root_trusts_that_others_can_change(setup_script, tmp_path):
    if os.getuid() == 0:
        pytest.skip("running as root")
    (tmp_path / "uv").write_text("x")
    [found] = setup_script.not_roots([tmp_path / "uv"])
    assert str(tmp_path / "uv") in found
    assert setup_script.not_roots([Path("/usr/bin/env")]) == []


def test_a_failed_install_leaves_the_user_on_record(setup_script, tmp_path, monkeypatch):
    """The review's F10: the config is written right after the user, before anything that
    can fail, and the socket is stopped while the environment is rebuilt."""
    steps = []

    class Host:
        def __init__(self, dry_run):
            self.dry_run = dry_run

        def __getattr__(self, name):
            return lambda *a, **k: steps.append((name, str(a[0]) if a else ""))

    monkeypatch.setattr(setup_script, "Host", Host)
    monkeypatch.setattr(setup_script, "require_root", lambda dry: None)
    monkeypatch.setattr(setup_script, "existing_config", lambda: {})
    monkeypatch.setattr(setup_script, "user_exists", lambda name: False)
    monkeypatch.setattr(setup_script, "tool", lambda name: name)
    monkeypatch.setattr(setup_script, "not_roots", lambda paths: [])
    monkeypatch.setattr(setup_script, "check_inputs", lambda args: {
        "plugin": tmp_path, "backend": "ubuntu", "uv": tmp_path, "dogwood": None,
        "projects": tmp_path / "data" / "greenlight-steward" / "projects"})
    monkeypatch.setattr(setup_script, "build_venv", _raise_kw(OSError("PyPI is unreachable")))
    args = SimpleNamespace(dry_run=False, user="lp-greenlight", allow_existing_user=False,
                           deny=[])
    with pytest.raises(OSError):
        setup_script.install(args)
    words = [f"{name} {arg}" for name, arg in steps]
    useradd = next(i for i, w in enumerate(words) if w.startswith("run ['useradd'"))
    config = next(i for i, w in enumerate(words) if w == f"write {setup_script.CONFIG}")
    stop = next(i for i, w in enumerate(words) if "launchpad-greenlight@*.service" in w)
    assert useradd < config < stop
    assert not [w for w in words if "enable" in w]


def test_uninstall_hands_back_what_the_sandbox_user_still_holds(setup_script, tmp_path,
                                                                monkeypatch):
    projects = tmp_path / "projects"
    for name in ("held", "clean", "archive/old-held", "broken"):
        (projects / name).mkdir(parents=True)
    users = {"lp-greenlight": SimpleNamespace(pw_uid=900, pw_gid=900),
             "ubuntu": SimpleNamespace(pw_uid=1000, pw_gid=1000)}
    monkeypatch.setattr(setup_script, "user_exists", lambda name: name in users)
    monkeypatch.setattr(setup_script.pwd, "getpwnam", lambda name: users[name])
    monkeypatch.setattr(setup_script, "holds", lambda folder, uid, gid: folder.name != "clean")
    handed = []

    def hand_over(path, uid, gid, **kw):
        if path.endswith("broken"):
            raise launcher.Refused("someone else's file")
        handed.append((Path(path).name, uid, kw["owners"]))

    monkeypatch.setattr(setup_script, "launcher_module",
                        lambda: SimpleNamespace(hand_over=hand_over))
    config = {"user": "lp-greenlight", "backend_user": "ubuntu",
              "projects_dir": str(projects)}
    left = setup_script.hand_back(setup_script.Host(False), config)
    assert sorted(handed) == [("held", 1000, {1000, 900}), ("old-held", 1000, {1000, 900})]
    assert len(left) == 1 and "broken" in left[0]


def test_a_folder_the_sandbox_left_very_deep_is_still_seen_as_held(setup_script, tmp_path):
    folder = tmp_path / "deep"
    folder.mkdir()
    fd = os.open(folder, os.O_RDONLY)
    for _ in range(3000):  # past both PATH_MAX and Python's recursion limit
        os.mkdir("d", dir_fd=fd)
        below = os.open("d", os.O_RDONLY, dir_fd=fd)
        os.close(fd)
        fd = below
    os.close(fd)
    try:
        assert setup_script.holds(folder, os.getuid(), os.getgid())
        assert not setup_script.holds(folder, os.getuid() + 1, os.getgid() + 1)
    finally:
        subprocess.run(["rm", "-rf", str(folder)], check=True)


@pytest.mark.parametrize("block", [None])
def test_an_emptied_isolation_block_turns_greenlight_off(monkeypatch, block):
    monkeypatch.setattr(binding, "get_settings", lambda: SimpleNamespace(
        greenlight_steward={"plugin_dir": "/opt/greenlight", "isolation": block}))
    assert binding.config() is None and not binding.enabled()


# ---------------------------------------------------------------------------
# admin_only outside the steward's own routes
# ---------------------------------------------------------------------------


STEWARD_SESSION = "steward-session-" + "7" * 30


@pytest.fixture
def preset(monkeypatch):
    """An installed steward preset and one administrator conversation with it."""
    db = SessionLocal()
    try:
        with project_context(None):
            agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="greenlight-steward",
                          method="harness", status="active", spec={"name": "greenlight-steward"},
                          system_key="greenlight-steward",
                          arn=f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:harness/g")
            db.add(agent)
            db.add(GreenlightConversation(
                workspace_id=DEFAULT_WORKSPACE_ID, owner="admin", owner_principal="builtin",
                harness_session_id=STEWARD_SESSION, transcript=[], scope_kind="gateway",
                scope_ref=GW))
            db.commit()
            return agent.id
    finally:
        db.close()


def _rows_of_the_steward(monkeypatch):
    row = {"session_id": STEWARD_SESSION, "service": "harness_greenlight_steward.DEFAULT",
           "agent": "greenlight-steward", "trace_id": "a" * 32, "status": "ok",
           "project_id": TEST_PROJECT}
    monkeypatch.setattr(observability_service, "list_sessions",
                        lambda *a, **k: {"sessions": [row], "count": 1})
    monkeypatch.setattr(observability_service, "list_traces",
                        lambda *a, **k: {"traces": [row], "count": 1})
    monkeypatch.setattr(observability_router, "_project", lambda *a: SimpleNamespace(
        keep_rows=lambda rows: rows))


def _listed(client):
    agents = client.get("/api/agents", headers={"X-Project": TEST_PROJECT}).json()["agents"]
    sessions = client.get("/api/observability/sessions",
                          headers={"X-Project": TEST_PROJECT}).json()["sessions"]
    traces = client.get("/api/observability/traces",
                        headers={"X-Project": TEST_PROJECT}).json()["traces"]
    return ([a["name"] for a in agents], [s["session_id"] for s in sessions],
            [t["session_id"] for t in traces])


def test_admin_only_hides_the_preset_and_its_sessions_from_members(
        member_session, preset, monkeypatch):  # noqa: F811
    _member_role(TEST_PROJECT)
    _greenlight(monkeypatch, admin_only=True)
    _rows_of_the_steward(monkeypatch)
    assert _listed(member_session) == ([], [], [])
    headers = {"X-Project": TEST_PROJECT}
    for path, body in (
        (f"/api/chat/{preset}", {"prompt": "what did the admin ask?",
                                 "session_id": STEWARD_SESSION}),
        (f"/api/agents/{preset}/invoke", {"prompt": "x", "session_id": STEWARD_SESSION}),
    ):
        r = member_session.post(path, json=body, headers=headers)
        assert (r.status_code, r.json()["code"]) == (404, "agent.not_found"), (path, r.text)
    r = member_session.get(f"/api/observability/sessions/{STEWARD_SESSION}", headers=headers)
    assert r.status_code == 404, r.text
    r = member_session.get(f"/api/observability/sessions/{STEWARD_SESSION}/transcript",
                           headers=headers, params={"agent_id": preset})
    assert r.status_code == 404, r.text


def test_admin_only_hides_nothing_from_an_administrator(admin_session, preset,  # noqa: F811
                                                        monkeypatch):  # noqa: F811
    _greenlight(monkeypatch, admin_only=True)
    _rows_of_the_steward(monkeypatch)
    names, sessions, traces = _listed(admin_session)
    assert names == ["greenlight-steward"]
    assert sessions == traces == [STEWARD_SESSION]


def test_without_admin_only_members_see_the_preset_as_before(member_session, preset,  # noqa: F811
                                                             monkeypatch):  # noqa: F811
    _member_role(TEST_PROJECT)
    _greenlight(monkeypatch, admin_only=False)
    _rows_of_the_steward(monkeypatch)
    assert _listed(member_session) == (
        ["greenlight-steward"], [STEWARD_SESSION], [STEWARD_SESSION])


def test_admin_only_hides_the_preset_from_a_members_api_key(preset, monkeypatch):
    _greenlight(monkeypatch, admin_only=True)
    db = SessionLocal()
    try:
        key = ApiKey(workspace_id=DEFAULT_WORKSPACE_ID, project_id=None, created_by="m1")
        viewer = visibility.scope_for_key(db, key)
        assert viewer.withheld == {"greenlight-steward"} and viewer.restricts
        assert agent_access.agent_in(db, DEFAULT_WORKSPACE_ID, preset, viewer=viewer) is None
        hidden = agent_access.HiddenAgents(db, viewer, DEFAULT_WORKSPACE_ID)
        assert hidden.hides(preset) and hidden.hides_session(STEWARD_SESSION)
        private = PrivateSessions(db, DEFAULT_WORKSPACE_ID, "m1", admin=False)
        assert not private.visible(STEWARD_SESSION)
        assert PrivateSessions(db, DEFAULT_WORKSPACE_ID, "a").visible(STEWARD_SESSION)
    finally:
        db.close()
