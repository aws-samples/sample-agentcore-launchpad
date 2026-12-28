"""`scripts/check_skill_lab_sandbox.py` against stand-ins: what it finds, and that nothing stays.

The program it runs in the sandbox is really run here, with a stand-in for boto3 that is
held to the policy the script wrote.
"""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import pickle
import pty
import re
import select
import signal
import sys
import time
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from scripts import check_skill_lab_sandbox as script
from tests.test_skill_lab_isolation import RESOURCES, WORKSPACE, allowed


def _refused(code="AccessDeniedException"):
    return ClientError({"Error": {"Code": code}}, "call")


class AWS:
    """One account: roles, one runtime with its sandboxes, a bucket and a log group."""

    def __init__(self, *, session_key=True, joins=True, deny_works=True, logs=True, fail=None,
                 fail_times=99, ready_after=0, versions=True):
        self.session_key, self.joins, self.deny_works = session_key, joins, deny_works
        self.logs_arrive, self.fail, self.fail_times = logs, fail, fail_times
        self.ready_after, self.versions = ready_after, versions  # looks until it is READY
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
            "s3": {n: getattr(self, n) for n in (
                "put_object", "delete_object", "list_object_versions", "list_objects_v2")},
            "logs": {n: getattr(self, n) for n in (
                "describe_log_streams", "describe_log_groups", "delete_log_group")},
        }[name])

    def _call(self, name):
        self.calls.append(name)
        if name == self.fail and self.calls.count(name) <= self.fail_times:
            raise RuntimeError(name)

    def saved(self):
        """What there is; the bucket keeps versions."""
        return {"roles": sorted(self.roles), "runtimes": sorted(self.runtimes),
                "files": sorted(self.objects), "log groups": sorted(self.log_groups)}

    # s3: a versioned bucket; a delete without a version leaves the file as an old version
    def put_object(self, Bucket, Key, Body):
        self.objects[Key] = Body

    def delete_object(self, Bucket, Key, VersionId=None):
        self._call("delete_object")
        if VersionId or not self.versions:
            self.objects.pop(Key.removesuffix("?old"), None)
        else:
            self.objects[Key + "?old"] = self.objects.pop(Key)

    def list_object_versions(self, Bucket, Prefix):
        self._call("list_object_versions")
        if not self.versions:
            raise _refused("AccessDenied")
        return {"Versions": [{"Key": k, "VersionId": "v1"} for k in self.objects
                             if k.startswith(Prefix)]}

    def list_objects_v2(self, Bucket, Prefix):
        self._call("list_objects_v2")
        return {"Contents": [{"Key": k} for k in self.objects if k.startswith(Prefix)]}

    def describe_log_groups(self, logGroupNamePrefix):
        self._call("describe_log_groups")
        return {"logGroups": [{"logGroupName": n} for n in self.log_groups
                              if n.startswith(logGroupNamePrefix)]}

    def delete_log_group(self, logGroupName):
        self._call("delete_log_group")
        self.log_groups.remove(logGroupName)

    def create_role(self, RoleName, **_kw):
        self._call("create_role")
        self.roles[RoleName] = None
        return {"Role": {"Arn": f"arn:aws:iam::111122223333:role/{RoleName}"}}

    def get_role(self, RoleName):
        if RoleName != "operator" and RoleName not in self.roles:
            raise _refused("NoSuchEntity")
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
    def _look(self):
        for runtime in self.runtimes.values():
            if runtime["status"] == "CREATING":
                self.ready_after -= 1
                if self.ready_after < 0:
                    runtime["status"] = "READY"

    def get_agent_runtime(self, agentRuntimeId):
        self._look()
        return self.runtimes.get(agentRuntimeId) or {
            "agentRuntimeArtifact": {"containerConfiguration": {"containerUri": "repo@sha256:x"}}}

    def create_agent_runtime(self, **params):
        self._call("create_agent_runtime")
        assert params["platformVersion"] == "V2"
        name = params["agentRuntimeName"]
        self.runtimes[f"{name}-abc"] = {
            "agentRuntimeId": f"{name}-abc", "agentRuntimeName": name, "status": "CREATING",
            "agentRuntimeArn": f"arn:aws:bedrock-agentcore:us-west-2:1:runtime/{name}-abc"}
        self.log_groups.add(f"/aws/bedrock-agentcore/runtimes/{name}-abc-DEFAULT")
        return self.runtimes[f"{name}-abc"]

    def list_agent_runtimes(self, **_kw):
        self._look()
        return {"agentRuntimes": list(self.runtimes.values())}

    def delete_agent_runtime(self, agentRuntimeId):
        self._call("delete_agent_runtime")
        if self.runtimes[agentRuntimeId]["status"] == "CREATING":
            raise _refused("ConflictException")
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

    def describe_log_streams(self, **_kw):
        return {"logStreams": [
            {"logStreamName": f"2026/12/28/[runtime-logs-{s}]x", "lastEventTimestamp": 1}
            for s in self.sandboxes] if self.logs_arrive else []}


WHERE = f"{WORKSPACE.region}/{RESOURCES['artifacts_bucket']}"
ACCOUNT = ("--account", WORKSPACE.account_id)
RUN = ("--run", *ACCOUNT, "--confirm", WHERE)
NOTHING = {"roles": [], "runtimes": [], "files": [], "log groups": []}


def workspace_on(aws, **values):
    return SimpleNamespace(**{
        "account_id": WORKSPACE.account_id, "region": WORKSPACE.region, "partition": "aws",
        "resources": RESOURCES, "role_arn": None, "client": aws.client, **values})


@pytest.fixture
def check(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(script, "RECORDS", tmp_path)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(script, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=None))
    monkeypatch.setattr(script.signal, "signal", lambda *_a: None)
    real = script.Check.__init__

    def later(seconds):
        clock.now += seconds

    monkeypatch.setattr(script.Check, "__init__", lambda self, workspace, check_id: real(
        self, workspace, check_id, later))

    def run(*args, aws=None, where=None, **options):
        aws = aws or AWS(**options)
        ws = workspace_on(aws, **(where or {}))
        monkeypatch.setattr("app.services.workspace.context_for_workspace", lambda _id: ws)
        monkeypatch.setattr("app.services.agentcore.client.control_client", lambda _ws: aws)
        monkeypatch.setattr("app.services.agentcore.client.data_client", aws.data_client)
        try:
            code = script.main([*args])
        except RuntimeError as exc:
            code = exc
        out = capsys.readouterr()
        return SimpleNamespace(aws=aws, code=code, said=out.out, errors=out.err,
                               records=sorted(p.stem for p in tmp_path.glob("*.json")))

    return run


def test_without_an_option_nothing_is_sent(check):
    ran = check()
    assert ran.code == 0 and ran.aws.calls == []
    for told in ("creates", "deletes", "Cost", "0.50 USD", "calls no model"):
        assert told in ran.said


@pytest.mark.parametrize("args", [
    ("--run", "--account", "999988887777", "--confirm", WHERE),
    ("--run", *ACCOUNT),
    ("--run", *ACCOUNT, "--confirm", "us-east-1/bkt"),
    ("--run", "--confirm", WHERE),
])
def test_nothing_is_done_without_the_account_and_the_confirmation(check, monkeypatch, args):
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{WHERE}\n"))  # not a terminal
    ran = check(*args)
    assert ran.code == 2 and ran.aws.calls == [] and "nothing was done" in ran.errors
    if args[1:3] == ACCOUNT:  # it shows where it would run
        for shown in (WORKSPACE.region, "bkt", RESOURCES["skill_lab_worker_runtime_id"]):
            assert shown in ran.said


def test_everything_as_expected(check):
    ran = check(*RUN, ready_after=3)
    assert ran.code == 0, ran.said
    assert "WRONG" not in ran.said and "GETS into the running sandbox" in ran.said
    assert ran.aws.saved() == NOTHING and ran.records == []


@pytest.mark.parametrize(("options", "wrong"), [
    ({"session_key": False}, "write its own file: refused"),
    ({"deny_works": False}, "another agent, with the Deny"),
    ({"logs": False}, "the session has a log stream with lines"),
])
def test_what_is_not_as_expected_is_said(check, options, wrong):
    ran = check(*RUN, **options)
    assert ran.code == 1 and f"WRONG {wrong}" in ran.said, ran.said
    assert ran.aws.saved() == NOTHING


@pytest.mark.parametrize("fail", ["create_agent_runtime", "create_role"])
def test_a_failure_leaves_nothing_behind(check, fail):
    ran = check(*RUN, fail=fail)
    assert isinstance(ran.code, RuntimeError) and ran.aws.saved() == NOTHING


@pytest.mark.parametrize(("fail", "what"), [
    ("delete_role", "role lp-sandbox-check-"),
    ("delete_agent_runtime", "runtime launchpad_sandbox_check_"),
    ("delete_log_group", "log group /aws/bedrock-agentcore/runtimes/launchpad_sandbox_check_"),
    ("delete_object", "s3://bkt/skill-lab/exec-jobs/lp-sandbox-check-"),
    ("describe_log_groups", "could not look for the log group"),
    ("list_object_versions", "could not look for the files"),
])
def test_what_is_left_is_listed_and_deleted_later(check, fail, what):
    """By name: also what the first run did delete a part of, or could not see."""
    ran = check(*RUN, fail=fail)
    assert ran.code == 1 and f"LEFT BEHIND: {what}" in ran.said, ran.said
    (check_id,) = ran.records
    assert f"--cleanup {check_id}" in ran.said
    assert f"NOT CLEANED UP: check {check_id} in {WORKSPACE.region}" in check().said
    again = check("--cleanup", check_id, *ACCOUNT, aws=ran.aws)
    assert again.code == 1 and f"LEFT BEHIND: {what}" in again.said  # still says so
    ran.aws.fail = None
    done = check("--cleanup", check_id, *ACCOUNT, aws=ran.aws)
    assert done.code == 0 and ran.aws.saved() == NOTHING and done.records == []


def test_a_passing_error_is_tried_again(check):
    ran = check(*RUN, fail="delete_log_group", fail_times=2)
    assert ran.code == 0 and ran.aws.saved() == NOTHING


def test_without_the_right_to_list_versions_that_is_said(check):
    ran = check(*RUN, versions=False)
    assert ran.code == 0 and ran.aws.objects == {} and "old versions" in ran.said


def test_a_cleanup_only_touches_its_own_check(check):
    aws = AWS()
    aws.roles = {"lp-sandbox-check-0123abce-worker": {}, "launchpad-skill-lab-worker": {}}
    aws.objects = {"skill-lab/exec-jobs/lp-sandbox-check-0123abce-1/probe": b"",
                   "skill-lab/exec-jobs/skillopt-exec-1/in.tar.gz": b""}
    aws.log_groups = {"/aws/bedrock-agentcore/runtimes/launchpad_sandbox_check_0123abce-a-DEFAULT"}
    before = aws.saved()
    assert check("--cleanup", "0123abcd", *ACCOUNT, aws=aws).code == 0
    assert aws.saved() == before
    for bad in ("0123abc", "", "0123abcde", "*", "0123ABCE"):
        with pytest.raises(SystemExit) if bad else contextlib.nullcontext():
            check("--cleanup", bad, *ACCOUNT, aws=aws)
    assert aws.saved() == before
    assert check("--cleanup", "0123abce", *ACCOUNT, aws=aws).code == 0
    assert aws.saved() == {**NOTHING, "roles": ["launchpad-skill-lab-worker"],
                           "files": ["skill-lab/exec-jobs/skillopt-exec-1/in.tar.gz"]}


def test_a_cleanup_in_another_installation_is_refused(check):
    ran = check(*RUN, fail="delete_role")
    (check_id,) = ran.records
    other = check("--cleanup", check_id, *ACCOUNT, where={"region": "us-east-1"})
    assert other.code == 2 and "ran elsewhere" in other.errors and other.aws.calls == []


# ── in a real terminal, with real signals ─────────────────────────────────────

TERMINAL = '''
import json, os, pathlib, pickle, sys, time
sys.path[:0] = [os.getcwd()]
from scripts import check_skill_lab_sandbox as script
from tests import test_check_skill_lab_sandbox as stand_in

here, hold, args = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3:]
aws = pickle.loads((here / "aws").read_bytes()) if (here / "aws").exists() else stand_in.AWS()
if hold == "creating":
    aws.ready_after = 12

def save():
    (here / "new").write_bytes(pickle.dumps(aws))
    (here / "new").rename(here / "aws")

def watched(name):
    call = getattr(stand_in.AWS, name)
    def run(*args, **kwargs):
        time.sleep(0.02)
        try:
            return call(aws, *args, **kwargs)
        finally:
            save()
    return run

class Watched:
    def __init__(self, methods): self.__dict__.update(methods)

own = ("client", "saved", "boto3_in", "data_client", "command")
seen = {n: watched(n) for n in dir(stand_in.AWS) if not n.startswith("_") and n not in own}

def command(**kwargs):
    if hold == "checking":
        (here / "held").touch()
        time.sleep(0.05)
        raise RuntimeError("not yet")
    return aws.command(**kwargs)

def data_client(ws, **kwargs):
    client = aws.data_client(ws, **kwargs)
    client.invoke_agent_runtime_command = command
    return client

class Client:
    def __init__(self, name):
        if name == "sts":
            self.get_caller_identity = aws.client("sts").get_caller_identity
    def __getattr__(self, name): return seen[name]

def looking(**kwargs):
    if hold == "creating" and any(r["status"] == "CREATING" for r in aws.runtimes.values()):
        (here / "held").touch()
    return watched("get_agent_runtime")(**kwargs)

seen["get_agent_runtime"] = looking
import app.services.workspace as workspace, app.services.agentcore.client as client
import app.services.agentcore.runtime as runtime
real_wait = runtime.wait_runtime_ready
runtime.wait_runtime_ready = lambda c, i, **k: real_wait(c, i, interval_s=0.1, **k)
workspace.context_for_workspace = lambda _id: stand_in.workspace_on(aws, client=Client)
client.control_client = lambda _ws: Watched(seen)
client.data_client = data_client
script.RECORDS = here / "records"
script.INTERVAL_S, script.ROUND_S = 0.1, 0.1
sys.exit(script.main(args))
'''


class Terminal:
    """The script in a terminal of its own, which can be closed."""

    def __init__(self, here, hold, *args):
        (here / "program.py").write_text(TERMINAL)
        self.here, self.said = here, b""
        env = {**os.environ, "PYTHONPATH": os.getcwd()}
        self.pid, self.terminal = pty.fork()
        if self.pid == 0:
            os.execve(sys.executable, [
                sys.executable, str(here / "program.py"), str(here), hold, *args], env)

    def read(self):
        while self.terminal is not None and select.select([self.terminal], [], [], 0)[0]:
            try:
                self.said += os.read(self.terminal, 65536)
            except OSError:  # it has ended
                return

    def until(self, true, timeout=40.0):
        deadline = time.monotonic() + timeout
        while not true():
            self.read()
            assert time.monotonic() < deadline, self.said.decode()
            time.sleep(0.02)

    def close(self):
        os.close(self.terminal)
        self.terminal = None

    def end(self):
        ended = []

        def over():
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            ended.append(status) if pid else None
            return pid
        try:
            self.until(over)
        except AssertionError:
            os.kill(self.pid, signal.SIGKILL)
            os.waitpid(self.pid, 0)
            raise
        self.read()
        return os.waitstatus_to_exitcode(ended[-1])

    def aws(self):
        return pickle.loads((self.here / "aws").read_bytes())


def _close(terminal):
    terminal.close()


def _keys(*pauses):
    def act(terminal):
        for pause in pauses:
            os.write(terminal.terminal, b"\x03")
            time.sleep(pause)
    return act


def _signals(*numbers):
    def act(terminal):
        for number in numbers:
            os.kill(terminal.pid, number)
            time.sleep(0.1)
    return act


def _close_and(number):
    def act(terminal):
        terminal.close()
        time.sleep(0.05)
        os.kill(terminal.pid, number)
    return act


@pytest.mark.parametrize("hold", ["creating", "checking"])
@pytest.mark.parametrize("act", [
    _close, _keys(0), _keys(0.05, 0.3, 0), _signals(signal.SIGTERM),
    _signals(signal.SIGHUP, signal.SIGHUP), _signals(signal.SIGTERM, signal.SIGTERM, signal.SIGINT),
    _close_and(signal.SIGHUP), _close_and(signal.SIGTERM),
], ids=["terminal closed", "ctrl-c", "ctrl-c three times", "term", "hup twice", "term term int",
        "closed and hup", "closed and term"])
def test_an_interrupted_check_deletes_everything(tmp_path, hold, act):
    terminal = Terminal(tmp_path, hold, *RUN)
    terminal.until((tmp_path / "held").exists)
    assert terminal.aws().saved()["runtimes"]
    act(terminal)
    assert terminal.end() != 0
    aws = terminal.aws()
    assert aws.saved() == NOTHING
    assert aws.calls.count("delete_agent_runtime") == 1  # not before it was ready
    assert list((tmp_path / "records").glob("*.json")) == []
    (log,) = (tmp_path / "records").glob("*.log")  # what nobody could read in the terminal
    assert "STOPPED" in log.read_text() and "is left in" in log.read_text()


def test_the_next_signal_is_ignored_from_the_first_on():
    """Not only from where the first one is caught."""
    before = {number: signal.getsignal(number) for number in script.SIGNALS}
    try:
        with pytest.raises(SystemExit, match="SIGTERM"):
            script._stop(signal.SIGTERM, None)
        assert {signal.getsignal(number) for number in script.SIGNALS} == {signal.SIG_IGN}
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


@pytest.mark.parametrize("hold", ["creating", "checking"])
def test_after_a_kill_the_record_and_cleanup_find_everything(tmp_path, hold):
    terminal = Terminal(tmp_path, hold, *RUN)
    terminal.until((tmp_path / "held").exists)
    os.kill(terminal.pid, signal.SIGKILL)
    assert terminal.end() == -signal.SIGKILL
    assert terminal.aws().saved() != NOTHING
    (record,) = (tmp_path / "records").glob("*.json")
    again = Terminal(tmp_path, "nothing", "--cleanup", record.stem, *ACCOUNT)
    assert again.end() == 0, again.said.decode()
    assert again.aws().saved() == NOTHING and not record.exists()


@pytest.mark.parametrize(("typed", "code"), [(WHERE, 0), ("yes", 2)])
def test_the_question_is_asked_in_a_terminal(tmp_path, typed, code):
    terminal = Terminal(tmp_path, "nothing", "--run", *ACCOUNT)
    terminal.until(lambda: b"to go on:" in terminal.said)
    assert not (tmp_path / "aws").exists()
    os.write(terminal.terminal, f"{typed}\n".encode())
    assert terminal.end() == code, terminal.said.decode()
    assert (tmp_path / "aws").exists() is (code == 0)
