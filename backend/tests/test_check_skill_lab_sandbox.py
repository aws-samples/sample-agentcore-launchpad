"""`scripts/check_skill_lab_sandbox.py` against stand-ins: what it finds, and that nothing stays.

The program it runs in the sandbox is really run here, with a stand-in for boto3 that is
held to the policy the script wrote.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import re
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from scripts import check_skill_lab_sandbox as script
from tests.test_skill_lab_isolation import RESOURCES, WORKSPACE, allowed


def _refused(code="AccessDeniedException"):
    return ClientError({"Error": {"Code": code}}, "call")


class AWS:
    """One account: roles, one runtime with its sandboxes, a bucket and a log group."""

    def __init__(self, *, session_key=True, joins=True, deny_works=True, logs=True, fail=None):
        self.session_key, self.joins, self.deny_works = session_key, joins, deny_works
        self.logs_arrive, self.fail = logs, fail
        self.roles: dict[str, dict | None] = {}
        self.runtimes: dict[str, dict] = {}
        self.objects: dict[str, bytes] = {}
        self.sandboxes: dict[str, set[str]] = {}
        self.pinned: dict[str, str] = {}
        self.log_groups: set[str] = set()
        self.calls: list[str] = []

    def client(self, name, **_kw):
        return SimpleNamespace(**{
            "iam": {n: getattr(self, n) for n in (
                "create_role", "put_role_policy", "get_role", "delete_role_policy",
                "delete_role")},
            "sts": {"get_caller_identity": lambda: {
                "Account": WORKSPACE.account_id,
                "Arn": "arn:aws:sts::111122223333:assumed-role/operator/me"}},
            "s3": {"put_object": lambda Bucket, Key, Body: self.objects.update({Key: Body}),
                   "delete_object": lambda Bucket, Key: self.objects.pop(Key, None)},
            "logs": {"describe_log_streams": self.streams,
                     "delete_log_group": lambda logGroupName: self.log_groups.remove(
                         logGroupName)},
        }[name])

    def _call(self, name):
        self.calls.append(name)
        if name == self.fail:
            raise RuntimeError(name)

    def create_role(self, RoleName, **_kw):
        self._call("create_role")
        self.roles[RoleName] = None
        return {"Role": {"Arn": f"arn:aws:iam::111122223333:role/{RoleName}"}}

    def get_role(self, RoleName):
        return {"Role": {"Arn": f"arn:aws:iam::111122223333:role/{RoleName}"}}

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.roles[RoleName] = json.loads(PolicyDocument)

    def delete_role_policy(self, RoleName, PolicyName):
        if RoleName not in self.roles:
            raise _refused("NoSuchEntity")

    def delete_role(self, RoleName):
        self._call("delete_role")
        if self.roles.pop(RoleName, "none") == "none":
            raise _refused("NoSuchEntity")

    # control plane
    def get_agent_runtime(self, agentRuntimeId):
        return self.runtimes.get(agentRuntimeId) or {
            "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": "repo@sha256:x"}}}

    def create_agent_runtime(self, **params):
        self._call("create_agent_runtime")
        assert params["platformVersion"] == "V2"
        name = params["agentRuntimeName"]
        self.runtimes[f"{name}-abc"] = {
            "agentRuntimeId": f"{name}-abc", "agentRuntimeName": name, "status": "READY",
            "agentRuntimeArn": f"arn:aws:bedrock-agentcore:us-west-2:1:runtime/{name}-abc"}
        self.log_groups.add(f"/aws/bedrock-agentcore/runtimes/{name}-abc-DEFAULT")
        return self.runtimes[f"{name}-abc"]

    def list_agent_runtimes(self, **_kw):
        return {"agentRuntimes": list(self.runtimes.values())}

    def delete_agent_runtime(self, agentRuntimeId):
        self._call("delete_agent_runtime")
        del self.runtimes[agentRuntimeId]

    # data plane
    def data_client(self, ws, **_kw):
        agent = ws.role_arn is not None

        def invoke(runtimeSessionId, payload, runtimeUserId=None, **_params):
            grant = next(p for n, p in self.roles.items() if n.endswith("-agent"))
            if agent and self.deny_works and any(
                    s["Effect"] == "Deny" for s in grant["Statement"]):
                raise _refused()
            if self.pinned.get(runtimeSessionId, runtimeUserId) != runtimeUserId:
                raise _refused()
            if runtimeUserId:
                self.pinned[runtimeSessionId] = runtimeUserId
            made = self.sandboxes.setdefault(runtimeSessionId, set())
            body = json.loads(payload)
            if body["action"] == "exec" and (not agent or self.joins):
                made.add(f"/tmp/exec/{runtimeSessionId}")
            return {"response": io.BytesIO(json.dumps({"ok": self.session_key}).encode())}

        return SimpleNamespace(
            invoke_agent_runtime=invoke, invoke_agent_runtime_command=self.command,
            stop_runtime_session=lambda runtimeSessionId, **_k: self.sandboxes.pop(
                runtimeSessionId, None))

    def command(self, runtimeSessionId, body, **_kw):
        made = self.sandboxes.setdefault(runtimeSessionId, set())
        if body["command"].startswith("ls "):
            out = "\n".join(sorted(made))
        else:
            program = base64.b64decode(re.search(r"b64decode\('(.+?)'\)", body["command"])[1])
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                exec(program.decode().replace("import boto3, json", "import json"),
                     {"boto3": self.boto3_in(runtimeSessionId)})
            out = printed.getvalue()
        half = len(out) // 2
        return {"stream": [{"chunk": {"contentStart": {}}},
                           {"chunk": {"contentDelta": {"stdout": out[:half]}}},
                           {"chunk": {"contentDelta": {"stdout": out[half:]}}},
                           {"chunk": {"contentStop": {"exitCode": 0, "status": "COMPLETED"}}}]}

    def boto3_in(self, session_id):
        policy = next(p for n, p in self.roles.items() if n.endswith("-worker"))
        sid = session_id if self.session_key else None

        def ask(action, key=None):
            if not allowed(policy, sid, action, key):
                raise _refused("AccessDenied")

        def get_object(Bucket, Key):
            ask("s3:GetObject", Key)
            return self.objects[Key]

        def put_object(Bucket, Key, Body):
            ask("s3:PutObject", Key)
            self.objects[Key] = Body

        return SimpleNamespace(Session=lambda: SimpleNamespace(
            client=lambda name, **_kw: SimpleNamespace(
                get_object=get_object, put_object=put_object,
                list_objects_v2=lambda **_k: ask("s3:ListBucket"),
                describe_log_streams=lambda **_k: ask("logs:DescribeLogStreams"))))

    def streams(self, **_kw):
        return {"logStreams": [
            {"logStreamName": f"2026/12/28/[runtime-logs-{s}]x", "lastEventTimestamp": 1}
            for s in self.sandboxes] if self.logs_arrive else []}


@pytest.fixture
def check(monkeypatch, capsys):
    def run(*args, **options):
        aws = AWS(**options)
        ws = SimpleNamespace(
            account_id=WORKSPACE.account_id, region=WORKSPACE.region, partition="aws",
            resources=RESOURCES, role_arn=None, client=aws.client)
        monkeypatch.setattr("app.services.workspace.context_for_workspace", lambda _id: ws)
        monkeypatch.setattr("app.services.agentcore.client.control_client", lambda _ws: aws)
        monkeypatch.setattr("app.services.agentcore.client.data_client", aws.data_client)
        clock = SimpleNamespace(now=0.0)
        monkeypatch.setattr(script, "time", SimpleNamespace(
            monotonic=lambda: clock.now, sleep=None))
        monkeypatch.setattr(script.signal, "signal", lambda *_a: None)

        def later(_self, seconds):
            clock.now += seconds

        monkeypatch.setattr(script.Check, "sleep", later, raising=False)
        real = script.Check.__init__
        monkeypatch.setattr(script.Check, "__init__", lambda self, workspace, check_id: real(
            self, workspace, check_id, lambda seconds: later(self, seconds)))
        try:
            code = script.main([*args])
        except RuntimeError as exc:
            code = exc
        return SimpleNamespace(aws=aws, code=code, said=capsys.readouterr().out)

    return run


RUN = ("--run", "--account", WORKSPACE.account_id)


def _nothing_left(aws):
    return not (aws.roles or aws.runtimes or aws.objects or aws.log_groups)


def test_without_an_option_nothing_is_sent(check, monkeypatch):
    ran = check()
    assert ran.code == 0 and ran.aws.calls == []
    for told in ("creates", "deletes", "Cost", "0.50 USD", "calls no model"):
        assert told in ran.said


def test_another_account_is_refused(check):
    ran = check("--run", "--account", "999988887777")
    assert ran.code == 2 and ran.aws.calls == []


def test_everything_as_expected(check):
    ran = check(*RUN)
    assert ran.code == 0, ran.said
    assert "WRONG" not in ran.said and "GETS into the running sandbox" in ran.said
    assert _nothing_left(ran.aws)


@pytest.mark.parametrize(("options", "wrong"), [
    ({"session_key": False}, "write its own file: refused"),
    ({"deny_works": False}, "another agent, with the Deny"),
    ({"logs": False}, "log stream with lines"),
])
def test_what_is_not_as_expected_is_said(check, options, wrong):
    ran = check(*RUN, **options)
    assert ran.code == 1 and f"WRONG {wrong}" in ran.said.replace(
        "WRONG the session has a ", "WRONG "), ran.said
    assert _nothing_left(ran.aws)


@pytest.mark.parametrize("fail", ["create_agent_runtime", "create_role"])
def test_a_failure_leaves_nothing_behind(check, fail):
    ran = check(*RUN, fail=fail)
    assert isinstance(ran.code, RuntimeError) and _nothing_left(ran.aws)


def test_what_could_not_be_deleted_is_listed(check):
    ran = check(*RUN, fail="delete_role")
    assert ran.code == 1 and ran.said.count("LEFT BEHIND: role lp-sandbox-check-") == 2
    assert "try again with --cleanup" in ran.said
