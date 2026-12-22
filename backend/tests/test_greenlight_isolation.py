"""The isolated Greenlight plugin (``greenlight_steward.isolation`` and ``admin_only``).

Hermetic: no sudo, no systemd, no AWS. Pinned:

* without the new settings the plugin runs as before;
* the session policy names only the conversation's scope, fits STS, and every action
  it needs is granted by the plugin role's template;
* the backend only ever starts the root-owned launcher, hands it narrowed temporary
  credentials, and refuses — never falling back — when anything is missing;
* the launcher accepts only a project folder under the projects folder and
  ``sh scripts/run``; its unit drops privileges and filters the metadata addresses; the
  preflight starts nothing unless the boundaries hold;
* ``admin_only`` keeps members out of every steward route.
"""

import dataclasses
import io
import json
import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.core.config import DATA_DIR
from app.greenlight_steward import binding, commands, isolation, routers, runner, scopes
from app.greenlight_steward.host import launcher
from tests.conftest import TEST_PROJECT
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
TEMPLATE = Path(__file__).resolve().parents[2] / "infra" / "greenlight" / "plugin-role.yaml"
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
        isolation=binding.IsolationConfig(role_arn=ROLE) if isolated else None)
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
    for name in ("launcher_problem", "narrowed_credentials", "run", "reclaim"):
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


def test_the_session_policy_names_only_the_scope():
    policy = json.loads(isolation.session_policy(SCOPE))
    named = [r for r in _resources(policy) if r != "*"]
    assert named and all(SCOPE.arn_ok(r.removesuffix("*").removesuffix("/").removesuffix(":"))
                         or r.startswith(f"arn:aws:s3:::{BUCKET}/{SCOPE.results_prefix}")
                         for r in named)
    for statement in policy["Statement"]:
        if statement["Resource"] != "*":
            continue
        actions = statement["Action"]
        # only what IAM cannot limit to a resource, none of it a change
        assert actions == ["greenlight:*", "bedrock-agentcore:ListGateways",
                           "logs:DescribeDeliver*", "logs:GetDeliveryDestination"]
    passrole = [s for s in policy["Statement"] if "iam:PassRole" in s["Action"]]
    assert passrole[0]["Resource"] == SCOPE.gateway_role_arn
    assert passrole[0]["Condition"] == {"StringEqualsIfExists": {
        "iam:PassedToService": "bedrock-agentcore.amazonaws.com"}}
    results = [s for s in policy["Statement"] if s["Action"] == "s3:*Object*"]
    assert results[0]["Resource"] == f"arn:aws:s3:::{BUCKET}/greenlight/{GW}/*"


def test_the_session_policy_fits_long_names_and_refuses_what_does_not():
    long_gw = "g" * 48 + "-abcdefghij"
    long = dataclasses.replace(
        SCOPE, key=long_gw, gateway_id=long_gw, engine_id="e" * 48 + "-0123456789",
        results_prefix=f"greenlight/{long_gw}/",
        gateway_role_arn=f"arn:aws:iam::{ACCOUNT}:role/{'r' * 64}")
    assert len(isolation.session_policy(long)) <= isolation.MAX_SESSION_POLICY_CHARS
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
# the backend's side: the launcher or nothing
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """A steward with isolation on, an installed launcher and credentials to hand out;
    every process the runner would start is recorded instead."""
    steward = _steward(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: None)
    monkeypatch.setattr(isolation, "narrowed_credentials", lambda s, context=None: CREDS)

    def execute(argv, *, cwd, env, stdin, timeout):
        started.append(SimpleNamespace(argv=argv, env=env, stdin=stdin, timeout=timeout))
        return runner.Outcome(0, '{"ok": true}', "")

    monkeypatch.setattr(runner, "_execute", execute)
    return SimpleNamespace(steward=steward, started=started)


def test_an_isolated_run_goes_only_through_the_launcher(isolated, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_DATABASE_URL", "sqlite:////secret/db")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "console-secret")
    steward = isolated.steward
    steward.private_dir.mkdir(parents=True)
    (steward.private_dir / "helper.json").write_text("{}")  # from an unisolated run
    command = _command(steward)
    assert runner.run(steward, command).exit_code == 0
    [call] = isolated.started
    assert call.argv == ["/usr/bin/sudo", "-n", "--", steward.config.isolation.launcher, "run"]
    assert set(call.env) == {"PATH", "LANG"}
    request = json.loads(call.stdin)
    assert request["argv"] == list(command.argv)
    assert request["project_dir"] == str(steward.project_dir)
    assert request["credentials"] == {k: CREDS[k] for k in
                                      ("access_key_id", "secret_access_key", "session_token")}
    assert str(DATA_DIR / "launchpad.db") in request["hidden"]
    assert "secret/db" not in json.dumps({k: v for k, v in request.items() if k != "hidden"})
    assert "console-secret" not in call.stdin
    assert call.timeout == runner.ACTION_TIMEOUT_S + isolation.LAUNCHER_MARGIN_S
    # no private config, credential_process or helper settings exist in this mode
    assert not steward.private_dir.exists()


@pytest.mark.parametrize("what", ["launcher", "credentials", "unexpected"])
def test_an_isolated_run_fails_closed(isolated, monkeypatch, what):
    def boom(*a, **k):
        raise (isolation.IsolationError("assume_role_failed", "no role")
               if what == "credentials" else RuntimeError("boom"))

    if what == "launcher":
        monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: "missing")
    else:
        monkeypatch.setattr(isolation, "narrowed_credentials", boom)
    outcome = runner.run(isolated.steward, _command(isolated.steward))
    assert outcome.exit_code == isolation.EXIT_REFUSED
    assert outcome.as_result()["result"]["reason"] == "isolation_failed"
    assert isolated.started == []  # neither the launcher nor the unisolated plugin
    assert not isolated.steward.private_dir.exists()


def test_sudo_refusing_and_a_launcher_timeout_are_reported(isolated, monkeypatch):
    monkeypatch.setattr(runner, "_execute", lambda *a, **k: runner.Outcome(
        1, "", "sudo: a password is required\n"))
    outcome = runner.run(isolated.steward, _command(isolated.steward))
    assert outcome.as_result()["result"]["reason"] == "isolation_failed"
    monkeypatch.setattr(runner, "_execute", lambda *a, **k: runner.Outcome(
        runner.EXIT_TIMEOUT, "", '{"error": "isolation: the run was stopped"}'))
    outcome = runner.run(isolated.steward, _command(isolated.steward))
    assert outcome.timed_out and outcome.as_result()["result"]["reason"] == "timeout"


def test_the_project_paths_are_named_as_the_folder_the_launcher_binds(isolated, tmp_path,
                                                                      monkeypatch):
    real = tmp_path / "real-state"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    monkeypatch.setattr(binding, "STATE_ROOT", tmp_path / "link")
    steward = isolated.steward
    assert runner.run(steward, _command(steward)).exit_code == 0
    request = json.loads(isolated.started[0].stdin)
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


@pytest.mark.parametrize("returncode,stdout,ready", [
    (0, '{"ok": true}', True), (0, "", False), (113, "", False), (112, "", False),
])
def test_the_self_check_is_ready_only_when_the_sandbox_says_so(
        tmp_path, monkeypatch, returncode, stdout, ready):
    steward = _steward(tmp_path, monkeypatch)
    monkeypatch.setattr(isolation, "launcher_problem", lambda path, source=None: None)
    monkeypatch.setattr(isolation.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=returncode, stdout=stdout, stderr='{"error": "isolation: nope"}'))
    assert isolation.self_check(steward.config, REGION)["ready"] is ready


# ---------------------------------------------------------------------------
# the launcher
# ---------------------------------------------------------------------------


@pytest.fixture
def box(tmp_path):
    projects = tmp_path / "projects"
    project = projects / "123-us-east-1-gw-abc"
    project.mkdir(parents=True)
    config = {"protocol": 1, "user": "lp-greenlight", "backend_user": "ubuntu",
              "plugin_dir": "/opt/greenlight/agent-policies", "projects_dir": str(projects),
              "tools_dir": "/opt/launchpad-greenlight/bin",
              "venv": "/opt/launchpad-greenlight/venv",
              "root_dir": "/var/lib/launchpad-greenlight/root",
              "dogwood": "/opt/launchpad-greenlight/bin/dogwood"}
    request = {"protocol": 1, "plugin_dir": config["plugin_dir"], "region": REGION,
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


@pytest.mark.parametrize("change", [{"user": "root"}, {"user": "ubuntu"}, {"protocol": 2},
                                    {"plugin_dir": "relative"}])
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


def test_a_check_has_no_credentials_and_no_project(box):
    command = _unit(box, "check")
    text = " ".join(command)
    assert "AWS_SHARED_CREDENTIALS_FILE" not in text and "/home/ubuntu" not in text
    assert command[-2:] == ["preflight", "/run/greenlight/manifest.json"]


def test_resolvers_never_include_the_metadata_service(tmp_path):
    path = tmp_path / "resolv.conf"
    path.write_text("nameserver 169.254.169.253\nnameserver 169.254.169.254\n"
                    "nameserver fd00:ec2::254\nnameserver 10.0.0.2\nnameserver nonsense\n")
    assert launcher.resolver_addresses(str(path)) == ["169.254.169.253", "10.0.0.2"]


def test_nothing_may_sit_under_the_sandboxes_private_folders():
    with pytest.raises(launcher.Refused, match="/tmp"):
        launcher.tmpfs_tops(["/tmp/projects/x"])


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
    launcher.hand_over(str(project), os.getuid(), os.getgid())
    left = sorted(str(p.relative_to(project)) for p in project.rglob("*"))
    assert left == [".greenlight", ".greenlight/config.json"]
    assert stat.S_IMODE((project / ".greenlight" / "config.json").stat().st_mode) == 0o600
    assert secret.read_text() == "keep"


def test_lending_never_follows_a_symlink_above_the_project_folder(tmp_path):
    (tmp_path / "real" / "project").mkdir(parents=True)
    (tmp_path / "swapped").symlink_to(tmp_path / "real")
    with pytest.raises(OSError):
        launcher.hand_over(str(tmp_path / "swapped" / "project"), os.getuid(), os.getgid())


# ---------------------------------------------------------------------------
# the preflight inside the sandbox
# ---------------------------------------------------------------------------

GOOD_STATUS = ("NoNewPrivs:\t1\nCapEff:\t0000000000000000\nCapPrm:\t0000000000000000\n"
               "CapBnd:\t0000000000000000\nCapAmb:\t0000000000000000\n")


OWN_NAMESPACE = "         0          0          1\n       995        995          1\n"


def _identity(**over):
    return {"uid": os.getuid(), "gid": os.getgid(), "backend_uid": os.getuid() + 1, **over}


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


@pytest.mark.parametrize("reachable", ["127.0.0.1", "169.254.169.254",
                                       "::ffff:169.254.169.254", "fd00:ec2::254"])
def test_the_preflight_refuses_a_reachable_address(monkeypatch, reachable):
    monkeypatch.setattr(launcher, "_connects",
                        lambda family, address, timeout=0.7: address[0] == reachable)
    [problem] = launcher.network_problems()
    assert ("loopback" in problem) if reachable == "127.0.0.1" else (reachable in problem)


def test_the_preflight_refuses_readable_secrets_and_other_projects(tmp_path, box):
    secret = tmp_path / "launchpad.db"
    secret.write_text("x")
    data = {"mode": "run", "hidden": [str(secret), str(tmp_path / "gone")],
            "project_dir": str(box.project), "plugin_dir": str(tmp_path / "no-plugin"),
            "tools_dir": str(tmp_path / "no-tools")}
    (box.projects / "another").mkdir()
    problems = launcher.filesystem_problems(data)
    assert f"{secret} is readable" in problems
    assert not [p for p in problems if "gone" in p]
    assert "other project folders are visible" in problems


def _preflight(tmp_path, monkeypatch, *, problems, mode="run"):
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"mode": mode}))
    started = []
    monkeypatch.setattr(launcher, "identity_problems", lambda data, text, uid_map: [])
    monkeypatch.setattr(launcher, "filesystem_problems", lambda data: [])
    monkeypatch.setattr(launcher, "network_problems", lambda: list(problems))
    monkeypatch.setattr(launcher, "INSIDE_ACK", str(tmp_path / "ack"))
    monkeypatch.setattr(launcher.os, "makedirs", lambda *a, **k: None)
    monkeypatch.setattr(launcher.os, "execvp", lambda *a: started.append(a))
    code = launcher.preflight([str(manifest), "sh", "scripts/run"])
    return code, started, tmp_path / "ack"


def test_the_preflight_starts_the_plugin_only_when_everything_holds(tmp_path, monkeypatch,
                                                                    capsys):
    code, started, ack = _preflight(tmp_path, monkeypatch, problems=["metadata answers"])
    assert code == launcher.EXIT_PREFLIGHT and started == [] and not ack.exists()
    assert json.loads(capsys.readouterr().err)["reason"] == "isolation_failed"
    _, started, ack = _preflight(tmp_path, monkeypatch, problems=[])
    assert started == [("sh", ["sh", "scripts/run"])] and ack.read_text() == "ok"


def test_the_preflight_refuses_when_it_cannot_verify(tmp_path, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(launcher.os, "execvp", lambda *a: started.append(a))
    assert launcher.preflight([str(tmp_path / "missing"), "sh"]) == launcher.EXIT_PREFLIGHT
    assert started == [] and "could not be verified" in capsys.readouterr().err


def test_the_launcher_needs_root(capsys):
    if os.getuid() == 0:
        pytest.skip("running as root")
    assert launcher.main(["run"]) == launcher.EXIT_REFUSED
    assert launcher.main(["shell"]) == launcher.EXIT_REFUSED


def test_an_oversized_or_foreign_request_is_refused():
    with pytest.raises(launcher.Refused):
        launcher.read_request(io.BytesIO(b"x" * (launcher.MAX_REQUEST_BYTES + 1)))
    with pytest.raises(launcher.Refused):
        launcher.read_request(io.BytesIO(b'{"protocol": 99}'))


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
