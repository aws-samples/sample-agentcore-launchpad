"""A Skill Lab sandbox reaches its own task's files and nobody else's.

The jobs go through the real API and run the real vendored scripts, the real vendored
runner and the real worker code. AWS is replaced by a file-backed S3 that answers as IAM
would: each worker session is held to the role policy the platform writes, with that
session's id in its credentials. The judge model and the agent CLI are replaced too; the
"agent" here is a Skill that tries to use the role. Set SKILL_LAB_TEST_PYTHON to run the
scripts on the interpreter of a real Skill Lab venv.
"""

from __future__ import annotations

import io
import json
import os
import signal
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import NotFoundError
from app.core.project_scope import project_context
from app.models.ledger import ResourceCreator
from app.routers import registry
from app.services import creators, workspace_iam
from app.services.agentcore import registry as agentcore_registry
from app.services.workspace import WorkspaceContext
from app.skill_lab import artifacts, infra, jobs, runner, sessions, worker_scope
from app.skill_lab.models import SkillLabJob
from app.system_agents import skill_registry
from scripts import scope_skill_lab_worker as scope_script
from tests.conftest import TEST_PROJECT
from tests.test_projects_eval_optimization_skilllab import _project
from tests.test_skill_lab_jobs import _submit, _taskset, _wait, lab  # noqa: F401
from tests.test_skill_lab_sandbox_output import PYTHON

PREFIX = "skill-lab/exec-jobs"
VICTIM = "skillopt-exec-20261228-000000-aaaaaaaaaaaa-" + "b" * 32
RESOURCES = {
    "artifacts_bucket": "bkt",
    "ecr_repo": "launchpad-agents",
    "ecr_repo_uri": "111122223333.dkr.ecr.us-west-2.amazonaws.com/launchpad-agents",
    "skill_lab_worker_runtime_id": "rt",
    "skill_lab_worker_runtime_arn": "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/rt",
}
WORKSPACE = WorkspaceContext("111122223333", "us-west-2", RESOURCES)

# Shared by the child process and the tests below: IAM's answer for one S3 request.
IAM = '''
import fnmatch, json

def allowed(policy, session_id, action, key=None, prefix=None):
    """`session_id` None: credentials without the session key (platform version V1)."""
    def fill(text):
        name = "${aws:AgentCoreRuntimeSourceSid}"
        if name not in text:
            return text
        return None if session_id is None else text.replace(name, session_id)
    def matches(pattern, value):
        pattern = fill(pattern)
        return pattern is not None and fnmatch.fnmatchcase(value, pattern)
    target = "arn:aws:s3:::bkt" + (f"/{key}" if key is not None else "")
    for statement in policy["Statement"]:
        resources = statement["Resource"]
        resources = [resources] if isinstance(resources, str) else resources
        wanted = statement.get("Condition", {}).get("StringLike", {}).get("s3:prefix")
        if (action in statement["Action"] and any(matches(r, target) for r in resources)
                and (wanted is None or matches(wanted, prefix or ""))):
            return True
    return False
'''
allowed = {}
exec(IAM, allowed)
allowed = allowed["allowed"]

CHILD = IAM + '''
import importlib.abc, importlib.machinery, importlib.util, io, os, runpy, sys, time, types
import threading
from unittest import mock

VENDOR, SCRIPT, HERE, MODE, PREFIX, VICTIM = json.loads('@SETTINGS@')
MISSING = [n for n in ("openai", "openpyxl", "docx", "pptx") if not importlib.util.find_spec(n)]

class Stub(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in MISSING:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
    def create_module(self, spec):
        module = types.ModuleType(spec.name)
        module.__getattr__ = lambda name: mock.MagicMock()
        return module
    def exec_module(self, module): pass

sys.meta_path.append(Stub())
sys.path.insert(0, VENDOR)
import boto3
import skillopt.model.agentcore_worker as worker
from skillopt.envs.skilleval import evaluator

POLICY = json.load(open(os.path.join(HERE, "policy.json")))
BUCKET = os.path.join(HERE, "s3")

def note(name, text):
    with open(os.path.join(HERE, name), "a") as seen:
        seen.write(text + "\\n")

class Pieces(io.BytesIO):
    """What the backend host gets: it has to say how much of it it wants."""
    def read(self, amount):
        return super().read(amount)

class S3:
    """`role` None: the backend host. Otherwise a worker session's credentials."""
    def __init__(self, role=None, session_id=None):
        self.role, self.session_id = role, session_id
    def _ask(self, action, key=None, prefix=None):
        if self.role and not allowed(self.role, self.session_id, action, key, prefix):
            raise PermissionError(f"An error occurred (AccessDenied) when calling {action}")
    def _path(self, key):
        return os.path.join(BUCKET, key.replace("/", "|"))
    def put_object(self, Bucket, Key, Body):
        self._ask("s3:PutObject", Key)
        with open(self._path(Key), "wb") as out:
            out.write(Body)
    def get_object(self, Bucket, Key):
        self._ask("s3:GetObject", Key)
        if not self.role and Key.endswith("/out.tar.gz"):
            note("order.txt", "download " + Key.split("/")[-2])
        with open(self._path(Key), "rb") as source:
            return {"Body": (io.BytesIO if self.role else Pieces)(source.read())}
    def delete_object(self, Bucket, Key):
        self._ask("s3:DeleteObject", Key)
        os.unlink(self._path(Key))
    def list_objects_v2(self, Bucket, Prefix):
        self._ask("s3:ListBucket", prefix=Prefix)
        return [n for n in os.listdir(BUCKET) if n.startswith(Prefix.replace("/", "|"))]

def attempt(call):
    try:
        call()
        return "allowed"
    except PermissionError:
        return "refused"

def skill(session_id):
    """What the Skill's own code can do with the role, in the middle of its task."""
    s3 = S3(POLICY, session_id)
    other = f"{PREFIX}/{VICTIM}"
    def run(backend, *, work_dir, **_kwargs):
        with open(os.path.join(work_dir, "report.md"), "w") as out:
            out.write("# Report")
        found = {
            "read": attempt(lambda: s3.get_object("bkt", f"{other}/in.tar.gz")),
            "answer first": attempt(lambda: s3.put_object("bkt", f"{other}/result.json", b"x")),
            "replace": attempt(lambda: s3.put_object("bkt", f"{other}/out.tar.gz", b"x")),
            "list": attempt(lambda: s3.list_objects_v2("bkt", f"{PREFIX}/")),
            "delete": attempt(lambda: s3.delete_object("bkt", f"{other}/started.json")),
            "other prefix": attempt(lambda: s3.get_object("bkt", "skills/x/SKILL.md")),
            "own": attempt(lambda: s3.put_object("bkt", f"{PREFIX}/{session_id}/note", b"x")),
        }
        with open(os.path.join(work_dir, "attempts.json"), "w") as out:
            json.dump(found, out)
        with open(os.path.join(work_dir, "task.md")) as task:
            asked = task.read()
        if "LINK" in asked:
            os.symlink("report.md", os.path.join(work_dir, "link"))
        if "BIG" in asked:
            with open(os.path.join(work_dir, "big"), "wb") as out:
                out.truncate(2 * 1024 * 1024)
        return "done", RAW
    return run

RAW = json.dumps({"type": "result", "result": "done", "usage": {
    "input_tokens": 11, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
    "output_tokens": 7}})

class Runtime:
    started, lock = 0, threading.Lock()
    def converse(self, **_kwargs):
        text = '{"pass": true, "score": 1.0, "reason": "ok"}'
        return {"output": {"message": {"role": "assistant", "content": [{"text": text}]}},
                "stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1}}
    def invoke_agent_runtime(self, runtimeSessionId, payload, **_kwargs):
        with Runtime.lock:
            note("sessions.txt", runtimeSessionId)
            Runtime.started += 1
            hangs = MODE == "hang" or MODE == "hang later" and Runtime.started > 4
        if hangs:
            return {"response": io.BytesIO(b'{"ok": true}')}
        worker._s3_client = lambda: S3(POLICY, runtimeSessionId)
        worker._run_backend = skill(runtimeSessionId)
        reply = worker.handle_payload({**json.loads(payload), "wait": True})
        return {"response": io.BytesIO(json.dumps(reply).encode())}
    def stop_runtime_session(self, runtimeSessionId, **_kwargs):
        note("stopped.txt", runtimeSessionId)
        note("order.txt", "stop " + runtimeSessionId)

boto3.client = lambda service, **_kwargs: S3() if service == "s3" else Runtime()
evaluator.chat_optimizer = lambda **_kwargs: (
    '{"pass": true, "score": 1.0, "reason": "ok"}', {})
if SCRIPT:
    runpy.run_path(SCRIPT, run_name="__main__")
'''




def _child(here, mode: str = "run", script: str = "evaluate_skill.py") -> str:
    settings = [str(runner.VENDOR_ROOT), script and str(runner.VENDOR_ROOT / "scripts" / script),
                str(here), mode, PREFIX, VICTIM]
    return CHILD.replace("@SETTINGS@", json.dumps(settings))


@pytest.fixture
def sandbox(lab, tmp_path, monkeypatch):  # noqa: F811
    """Runs an evaluation in a sandbox whose role has the given scope."""
    here = tmp_path / "aws"
    (here / "s3").mkdir(parents=True)
    victims = {name: b"theirs " + name.encode()
               for name in ("in.tar.gz", "started.json", "out.tar.gz")}
    for name, body in victims.items():
        (here / "s3" / f"{PREFIX}/{VICTIM}/{name}".replace("/", "|")).write_bytes(body)
    (here / "s3" / "skills|x|SKILL.md").write_text("theirs")
    settings = runner.get_settings().model_copy(update={"skill_lab_python": PYTHON})
    monkeypatch.setattr(runner, "EVAL_SCRIPT", here / "evaluate_skill.py")
    monkeypatch.setattr(runner, "TRAIN_SCRIPT", here / "train.py")

    def set_mode(mode):
        for script in ("evaluate_skill.py", "train.py"):
            (here / script).write_text(_child(here, mode, script))

    def start(scope, mode="run", questions=("write a report",), kind="eval", **limits):
        changed = settings.model_copy(update={f"skill_lab_{k}": v for k, v in limits.items()})
        monkeypatch.setattr(runner, "get_settings", lambda: changed)
        (here / "policy.json").write_text(json.dumps(infra.worker_policy(WORKSPACE, scope)))
        set_mode(mode)
        job = _submit(lab, _taskset(lab, list(questions)), type=kind, params={"workers": 2})
        assert job.status_code == 201, job.text
        return job.json()["id"]

    def lines(name):
        path = here / name
        return path.read_text().split() if path.is_file() else []

    def victim_files():
        return {n: p.read_bytes() for n in [*victims, "result.json"]
                if (p := here / "s3" / f"{PREFIX}/{VICTIM}/{n}".replace("/", "|")).is_file()}

    return SimpleNamespace(
        here=here, start=start, set_mode=set_mode, lines=lines, victims=victims,
        victim_files=victim_files,
        keys=lambda: {p.name.replace("|", "/") for p in (here / "s3").iterdir()})


# ── what the Skill's code can do with the role ─────────────────────────────────


def _attempts(client, job_id: str, task: str = "task_001") -> dict[str, str]:
    raw = client.get(f"/api/skill-lab/jobs/{job_id}/artifacts/raw",
                     params={"path": f"rollouts/{task}/attempts.json"})
    assert raw.status_code == 200, client.get(f"/api/skill-lab/jobs/{job_id}/log").text
    return raw.json()


def test_a_sandbox_reaches_only_its_own_tasks_files(lab, sandbox):  # noqa: F811
    job = _wait(lab, sandbox.start(infra.SCOPE_SESSION, questions=("a", "b")), timeout=60)
    results = lab.get(f"/api/skill-lab/jobs/{job['id']}/results").json()
    assert job["status"] == "succeeded"
    assert [(r["error"], r["hard"]) for r in results["rows"]] == [(None, 1), (None, 1)]
    for task in ("task_001", "task_002"):
        assert _attempts(lab, job["id"], task) == {
            "read": "refused", "answer first": "refused", "replace": "refused",
            "list": "refused", "delete": "refused", "other prefix": "refused", "own": "allowed"}
    assert sandbox.victim_files() == sandbox.victims
    # each task has a session, and its files are under that session's id
    used = sandbox.lines("sessions.txt")
    assert len(set(used)) == 2 and sorted(sandbox.lines("stopped.txt")) == sorted(used)
    assert {k.split("/")[2] for k in sandbox.keys() if k.startswith(PREFIX)} == {
        VICTIM, *used}
    assert sessions.live(job["id"]) == []


def test_a_role_that_is_not_narrowed_yet_still_runs_jobs(lab, sandbox):  # noqa: F811
    """Between the backend's upgrade and the role's: jobs work, and are as open as before."""
    job = _wait(lab, sandbox.start(infra.SCOPE_PREFIX), timeout=60)
    assert job["status"] == "succeeded"
    assert _attempts(lab, job["id"]) == {
        "read": "allowed", "answer first": "allowed", "replace": "allowed",
        "list": "allowed", "delete": "allowed", "other prefix": "refused", "own": "allowed"}
    assert sandbox.victim_files() != sandbox.victims


def test_the_policy_holds_nothing_that_reaches_another_job():
    policy = infra.worker_policy(WORKSPACE, infra.SCOPE_SESSION)
    assert policy["Version"] == "2012-10-17"  # policy variables need it
    actions = {a for s in policy["Statement"] for a in s["Action"]}
    assert not {a for a in actions if a.split(":")[0] not in ("ecr", "logs", "bedrock", "s3")}
    assert not {a for a in actions if "Delete" in a or "ListBucket" in a or "*" in a}
    logs = next(s for s in policy["Statement"] if s["Sid"] == "Logs")
    group = "log-group:/aws/bedrock-agentcore/runtimes/launchpad_skill_lab_worker-*"
    assert all(group in r for r in logs["Resource"])
    # platform version V1 puts no session id in the credentials: nothing is granted then
    own = f"{PREFIX}/{VICTIM}/in.tar.gz"
    assert allowed(policy, VICTIM, "s3:GetObject", own)
    assert not allowed(policy, None, "s3:GetObject", own)


# ── a sandbox does not outlive its job ─────────────────────────────────────────


@pytest.fixture
def stops(monkeypatch):
    """Sessions the backend itself stops."""
    seen: list[str] = []
    monkeypatch.setattr(sessions, "data_client", lambda _ws, **_kw: SimpleNamespace(
        stop_runtime_session=lambda **kw: seen.append(kw["runtimeSessionId"]) or {}))
    return seen


def _until(true, timeout=30.0):
    deadline = time.monotonic() + timeout
    while not true():
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_cancel_stops_the_sandboxes(lab, sandbox, stops):  # noqa: F811
    job_id = sandbox.start(infra.SCOPE_SESSION, mode="hang", questions=("a", "b"))
    _until(lambda: len(sandbox.lines("sessions.txt")) == 2)
    assert sessions.live(job_id) == sorted(sandbox.lines("sessions.txt"))
    assert lab.post(f"/api/skill-lab/jobs/{job_id}/cancel").status_code == 200
    assert _wait(lab, job_id)["status"] == "cancelled"
    assert sorted(stops) == sorted(sandbox.lines("sessions.txt"))
    assert sessions.live(job_id) == []


def test_a_restart_stops_the_sandboxes(lab, stops):  # noqa: F811
    db = SessionLocal()
    row = SkillLabJob(workspace_id=DEFAULT_WORKSPACE_ID, type="train", status="running",
                      taskset_id="ts")
    db.add(row)
    db.commit()
    job_id = row.id
    db.close()
    directory = sessions.live_dir(job_id)
    directory.mkdir(parents=True)
    (directory / VICTIM).touch()
    jobs.sweep_interrupted_jobs()
    for thread in threading.enumerate():
        if thread.name.startswith("skill-lab-stop-"):
            thread.join(10)
    assert stops == [VICTIM] and sessions.live(job_id) == []
    assert lab.get(f"/api/skill-lab/jobs/{job_id}").json()["status"] == "interrupted"


# ── together with the rules for what a sandbox sends back ──────────────────────


def test_a_refused_task_is_isolated_ends_and_says_why(lab, sandbox):  # noqa: F811
    """A task may do everything wrong at once: try other tasks' files, leave a link, send
    back too much. The others are not affected, and what it said is kept."""
    job = _wait(lab, sandbox.start(
        infra.SCOPE_SESSION, questions=("fine", "LINK", "BIG", "fine too"), max_output_mb=1,
    ), timeout=60)
    results = lab.get(f"/api/skill-lab/jobs/{job['id']}/results").json()["rows"]
    rows = {row["id"]: row for row in results}
    assert {i: row["hard"] for i, row in rows.items()} == {
        "task_001": 1, "task_002": 0, "task_003": 0, "task_004": 1}
    assert "'work/link' (link)" in rows["task_002"]["error"]
    assert "larger than 1 MB in total" in rows["task_003"]["error"]
    for row in rows.values():
        assert row["response"] == "done" and row["token_usage"]["target"]["input"] == 11
    transcripts = artifacts.out_root(job["id"]) / "rollouts" / "claude_raw.txt"
    assert transcripts.read_text().count('"type": "result"') == 4
    for task in ("task_001", "task_004"):
        assert set(_attempts(lab, job["id"], task).values()) == {"refused", "allowed"}
    assert sandbox.victim_files() == sandbox.victims

    used = sandbox.lines("sessions.txt")
    assert len(set(used)) == 4 and sorted(sandbox.lines("stopped.txt")) == sorted(used)
    order = (sandbox.here / "order.txt").read_text().splitlines()
    for session in used:  # it cannot change its archive any more when that is downloaded
        assert order.index(f"stop {session}") < order.index(f"download {session}")
    directory = artifacts.job_dir(job["id"])
    assert sessions.live(job["id"]) == [] and not (directory / "staging").exists()
    assert artifacts.not_plain(job["id"]) == []


def test_a_killed_training_job_resumes_in_new_sandboxes(lab, sandbox, stops):  # noqa: F811
    """What the first run left beside out/ does not count as something in out/."""
    job_id = sandbox.start(
        infra.SCOPE_SESSION, "hang later", [f"task {i}" for i in range(10)], kind="train")
    _until(lambda: len(sandbox.lines("sessions.txt")) == 6)
    left = sandbox.lines("sessions.txt")[4:]
    assert sessions.live(job_id) == sorted(left)
    directory = artifacts.job_dir(job_id)
    (directory / "staging" / "tmp1").mkdir(parents=True, exist_ok=True)  # it was unpacking
    jobs.kill_process_group(jobs._procs[job_id])
    assert _wait(lab, job_id)["status"] == "failed"
    assert sorted(stops) == sorted(left) and sessions.live(job_id) == []
    assert not (directory / "staging").exists()

    sandbox.set_mode("run")
    url = f"/api/skill-lab/jobs/{job_id}/resume"
    link = next((directory / "out").rglob("report.md")).with_name("link")
    link.symlink_to("report.md")
    assert lab.post(url).json()["code"] == "skill_lab.job_not_resumable"
    assert len(sandbox.lines("sessions.txt")) == 6  # no sandbox was started for it
    link.unlink()
    assert lab.post(url).status_code == 200
    job = _wait(lab, job_id, timeout=60)
    assert job["status"] == "succeeded", lab.get(f"/api/skill-lab/jobs/{job_id}/log").text
    used = sandbox.lines("sessions.txt")
    assert len(used) > 6 and len(set(used)) == len(used)
    assert sorted(sandbox.lines("stopped.txt")) == sorted(set(used) - set(left))
    assert {k.split("/")[2] for k in sandbox.keys() if k.startswith(PREFIX)} == {VICTIM, *used}
    assert sandbox.victim_files() == sandbox.victims
    assert sessions.live(job_id) == [] and artifacts.not_plain(job_id) == []


def _conflict(code="RetryableConflictException"):
    return ClientError({"Error": {"Code": code}}, "StopRuntimeSession")


def test_a_session_that_is_starting_is_stopped_a_little_later(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(sessions, "RETRY_INTERVAL_S", 0.01)
    answers = {"a": [_conflict(), _conflict(), {}], "b": [_conflict("ResourceNotFoundException")]}

    def stop(runtimeSessionId, **_kw):
        answer = answers[runtimeSessionId].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(sessions, "data_client", lambda _ws, **_kw: SimpleNamespace(
        stop_runtime_session=stop))
    directory = sessions.live_dir("job_x")
    directory.mkdir(parents=True)
    for name in answers:
        (directory / name).touch()
    sessions.stop(WORKSPACE, "job_x", ["a", "b"], print)
    assert answers == {"a": [], "b": []} and sessions.live("job_x") == []


def test_a_session_that_cannot_be_stopped_is_tried_again(lab, monkeypatch):  # noqa: F811
    """All at once and with a time limit, since the job's place in the queue is taken."""
    monkeypatch.setattr(sessions, "STOP_TIMEOUT_S", 0.3)
    monkeypatch.setattr(sessions, "RETRY_INTERVAL_S", 0.1)
    working = False
    stopped = []

    def stop(runtimeSessionId, **_kw):
        if not working:
            time.sleep(0.2)
            raise _conflict()
        stopped.append(runtimeSessionId)
        return {}

    monkeypatch.setattr(sessions, "data_client", lambda _ws, **_kw: SimpleNamespace(
        stop_runtime_session=stop))
    db = SessionLocal()
    row = SkillLabJob(workspace_id=DEFAULT_WORKSPACE_ID, type="eval", status="cancelled",
                      taskset_id="ts")
    db.add(row)
    db.commit()
    job_id = row.id
    db.close()
    names = [f"s{i}" for i in range(8)]
    sessions.live_dir(job_id).mkdir(parents=True)
    for name in [*names, "old"]:
        (sessions.live_dir(job_id) / name).touch()
    os.utime(sessions.live_dir(job_id) / "old", (0, 0))
    started = time.monotonic()
    jobs._stop_sessions(DEFAULT_WORKSPACE_ID, job_id, names)
    assert time.monotonic() - started < 1.5
    assert sessions.live(job_id) == ["old", *names]
    working = True
    jobs.sweep_interrupted_jobs()  # the next start of the backend
    for thread in threading.enumerate():
        if thread.name.startswith("skill-lab-stop-"):
            thread.join(10)
    assert sorted(stopped) == names and sessions.live(job_id) == []


# ── which policy bootstrap writes ──────────────────────────────────────────────


class Iam:
    def __init__(self, tags=None):
        self.tags = tags  # None: the role does not exist
        self.policy = None

    def create_role(self, Tags, **_kw):
        if self.tags is not None:
            raise RuntimeError("EntityAlreadyExists")
        self.tags = {t["Key"]: t["Value"] for t in Tags}
        return {"Role": {"Arn": "arn:role"}}

    def list_role_tags(self, RoleName):
        if self.tags is None:
            raise RuntimeError("NoSuchEntity")
        return {"Tags": [{"Key": k, "Value": v} for k, v in self.tags.items()]}

    def tag_role(self, RoleName, Tags):
        self.tags |= {t["Key"]: t["Value"] for t in Tags}

    def get_role(self, RoleName):
        return {"Role": {"Arn": "arn:role"}}

    def update_assume_role_policy(self, **_kw):
        pass

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.policy = json.loads(PolicyDocument)

    def get_role_policy(self, RoleName, PolicyName):
        if self.policy is None:
            raise RuntimeError("NoSuchEntity")
        return {"PolicyDocument": self.policy}

    @property
    def scope(self):
        return next(s for s in (infra.SCOPE_SESSION, infra.SCOPE_PREFIX)
                    if self.policy == infra.worker_policy(WORKSPACE, s))


class Control:
    def __init__(self, platform="V2", status="READY"):
        self.updates: list[dict] = []
        self.runtime = platform and {
            "agentRuntimeId": "rt", "agentRuntimeName": infra.WORKER_RUNTIME_NAME,
            "agentRuntimeArn": RESOURCES["skill_lab_worker_runtime_arn"], "status": status,
            "platformVersion": platform, "roleArn": "arn:role", "environmentVariables": {},
            "agentRuntimeArtifact": {
                "containerConfiguration": {"containerUri": "repo@sha256:live"}}}
        if platform == "unreported":  # a runtime from before platform versions
            del self.runtime["platformVersion"]

    def list_agent_runtimes(self, **_kw):
        return {"agentRuntimes": [self.runtime] if self.runtime else []}

    def get_agent_runtime(self, agentRuntimeId):
        return self.runtime

    def update_agent_runtime(self, **params):
        self.updates.append(params)
        self.runtime["platformVersion"] = params["platformVersion"]
        return self.runtime


def _workspace(monkeypatch, iam, control, *, pushed=datetime(2026, 12, 1, tzinfo=UTC)):
    ecr = SimpleNamespace(
        describe_images=lambda **_kw: {"imageDetails": [{"imagePushedAt": pushed}]})
    clients = {"iam": iam, "ecr": ecr}
    for module in ("app.services.agentcore.client", "app.skill_lab.worker_scope"):
        monkeypatch.setattr(f"{module}.control_client", lambda _ws: control)
    return SimpleNamespace(
        id=DEFAULT_WORKSPACE_ID, account_id=WORKSPACE.account_id, region=WORKSPACE.region,
        partition="aws", resources=RESOURCES, client=lambda name, **_kw: clients[name])


OWNED = {workspace_iam.WORKSPACE_TAG_KEY: DEFAULT_WORKSPACE_ID}


@pytest.mark.parametrize(("tags", "platform", "scope"), [
    (None, None, infra.SCOPE_SESSION),  # a new installation
    (None, "V2", infra.SCOPE_SESSION),
    (None, "V1", infra.SCOPE_PREFIX),  # the role was deleted, the old runtime was not
    (OWNED, "V2", infra.SCOPE_PREFIX),  # an upgrade: never narrowed behind the operator
    (OWNED | {infra.SCOPE_TAG: infra.SCOPE_SESSION}, "V2", infra.SCOPE_SESSION),
    (OWNED | {infra.SCOPE_TAG: infra.SCOPE_PREFIX}, "V2", infra.SCOPE_PREFIX),
])
def test_bootstrap_keeps_the_scope_of_an_existing_role(monkeypatch, tags, platform, scope):
    iam = Iam(tags and dict(tags))
    ws = _workspace(monkeypatch, iam, Control(platform))
    infra.ensure_worker_role(ws, DEFAULT_WORKSPACE_ID)
    assert iam.scope == scope
    assert infra.role_scope(ws) == scope  # the next bootstrap decides the same


# ── the operator's switch ──────────────────────────────────────────────────────


class Boom(Exception):
    pass


@pytest.fixture
def switch(monkeypatch, client, tmp_path):
    """`worker_scope` against IAM and a worker that is held to the policy IAM has. Time only
    passes in calls and pauses. `delay`: how long a policy takes to arrive. `fail`: (call,
    which time, whether it takes effect), for one call that raises `error`."""
    monkeypatch.setattr(worker_scope, "SAVED_DIR", tmp_path / "saved")

    def build(*, iam=None, control=None, session_key=True, delay=0, fail=None, error=Boom,
              policy=None, logs=True, **options):
        clock = SimpleNamespace(now=0.0)
        iam = iam or Iam(dict(OWNED))
        control = control or Control()
        iam.policy = policy or infra.worker_policy(WORKSPACE, infra.SCOPE_PREFIX)
        history = [(-1e9, iam.policy)]
        objects: dict[str, bytes] = {}
        counts: dict[str, int] = {}
        asked: list[dict] = []

        def guarded(name, call):
            def run(*args, **kwargs):
                counts[name] = counts.get(name, 0) + 1
                hit = fail is not None and fail[0] == name and fail[1] in (0, counts[name])
                if hit and not fail[2]:
                    raise error(name)
                result = call(*args, **kwargs)
                if hit:
                    raise error(name)
                return result
            return run

        real_put = iam.put_role_policy

        def put_role_policy(**kwargs):
            real_put(**kwargs)
            history.append((clock.now + delay, iam.policy))

        iam.put_role_policy = guarded("put_role_policy", put_role_policy)
        iam.tag_role = guarded("tag_role", iam.tag_role)
        iam.get_role_policy = lambda **_kw: {"PolicyDocument": iam.policy}

        def answer_for(session_id, payload):
            """The worker: writes started.json, reads the input, writes result.json."""
            policy_now = [p for since, p in history if since <= clock.now][-1]
            sid, prefix = session_id if session_key else None, payload["job_prefix"]
            if not allowed(policy_now, sid, "s3:PutObject", f"{prefix}/started.json"):
                return {"ok": False, "error": "ClientError: An error occurred (AccessDenied)"}
            readable = allowed(policy_now, sid, "s3:GetObject", f"{prefix}/in.tar.gz")
            assert not readable or objects[f"{prefix}/in.tar.gz"] == b"scope check"
            objects[f"{prefix}/result.json"] = json.dumps({
                "error": "ReadError: not a gzip file" if readable else "(AccessDenied)"}).encode()
            return {"ok": True, "harness_error": True}

        def invoke(_ws, _arn, session_id, payload, **_kw):
            asked.append(payload)
            clock.now += 2
            return answer_for(session_id, payload)

        ws = _workspace(monkeypatch, iam, control, **options)
        used = f"[runtime-logs-{'x' * 8}]"
        services = {
            "s3": SimpleNamespace(
                put_object=lambda Bucket, Key, Body: objects.__setitem__(Key, Body),
                get_object=lambda Bucket, Key: {"Body": io.BytesIO(objects[Key])},
                delete_object=lambda Bucket, Key: objects.pop(Key, None)),
            "logs": SimpleNamespace(describe_log_streams=lambda **_kw: {"logStreams": [
                {"logStreamName": used + asked[0]["job_prefix"].split("/")[-1]}] if logs else []}),
        }
        client_of = ws.client
        ws.client = lambda name, **kw: services.get(name) or client_of(name, **kw)
        monkeypatch.setattr(worker_scope.rt, "invoke_runtime_json", guarded("invoke", invoke))
        monkeypatch.setattr(worker_scope, "data_client", lambda _ws, **_kw: SimpleNamespace(
            stop_runtime_session=lambda **_k: {}))
        monkeypatch.setattr(
            worker_scope, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=None))
        said: list[str] = []

        def pause(seconds):
            clock.now += seconds

        return SimpleNamespace(
            ws=ws, iam=iam, control=control, asked=asked, said=said, clock=clock, objects=objects,
            apply=lambda: worker_scope.apply(ws, said.append, pause),
            restore=lambda: worker_scope.restore(ws, said.append),
            state=lambda: worker_scope.plan(ws)["state"])

    return build


def test_apply_narrows_the_role_and_checks_it(switch):
    s = switch()
    s.apply()
    assert s.iam.scope == infra.SCOPE_SESSION and s.state() == worker_scope.NARROWED
    assert infra.role_scope(s.ws) == infra.SCOPE_SESSION
    assert len(s.asked) == 2 * worker_scope.CHECK_ROUNDS and s.control.updates == []
    assert s.objects == {}  # nothing is left of the check
    assert s.said[-1].startswith("done")


def test_apply_moves_a_v1_worker_first(switch):
    s = switch(control=Control("unreported"))
    s.apply()
    (update,) = s.control.updates
    assert update["platformVersion"] == "V2"
    assert update["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"] == (
        "repo@sha256:live")  # the same image
    assert s.iam.scope == infra.SCOPE_SESSION


@pytest.mark.parametrize("delay", [*range(0, 45, 1), 60, 120, 250, 1000])
@pytest.mark.parametrize("session_key", [True, False])
def test_the_check_is_right_however_long_a_policy_takes(switch, delay, session_key):
    """Without the session id in the credentials every job would fail: the role must not
    stay narrow, also when the policy arrives between two questions."""
    s = switch(session_key=session_key, delay=delay)
    if session_key and delay <= 250:
        s.apply()
        assert (s.iam.scope, s.state()) == (infra.SCOPE_SESSION, worker_scope.NARROWED)
    else:
        with pytest.raises(worker_scope.ScopeError, match="not right 3 times in a row"):
            s.apply()
        assert (s.iam.scope, s.state()) == (infra.SCOPE_PREFIX, worker_scope.OPEN)
        assert s.clock.now <= worker_scope.CHECK_TIMEOUT_S + 10


def test_a_wrong_answer_starts_the_count_again(switch, monkeypatch):
    """IAM does not switch over everywhere at the same time."""
    rounds = iter("RRWRWRRR")  # right, wrong
    pairs = {"R": ("allowed", "refused"), "W": ("refused", "refused")}
    answers = (answer for name in rounds for answer in pairs[name])
    monkeypatch.setattr(worker_scope, "_try_files", lambda *_args: next(answers))
    s = switch()
    s.apply()
    assert next(answers, "none left") == "none left" and s.state() == worker_scope.NARROWED


def test_apply_needs_the_other_sessions_files_to_be_refused(switch, monkeypatch):
    """A second policy on the role, for example, that still allows them."""
    s = switch()
    monkeypatch.setattr(
        worker_scope, "_try_files", lambda *_args: "allowed")
    with pytest.raises(worker_scope.ScopeError, match="another session's: allowed"):
        s.apply()
    assert (s.iam.scope, s.state()) == (infra.SCOPE_PREFIX, worker_scope.OPEN)


def test_apply_needs_the_own_files_to_be_readable(switch):
    policy = infra.worker_policy(WORKSPACE, infra.SCOPE_SESSION)
    s = switch()
    narrow = infra.worker_policy

    def write_only(workspace, scope):
        document = narrow(workspace, scope)
        if scope == infra.SCOPE_SESSION:
            document["Statement"][-1]["Action"] = ["s3:PutObject"]
        return document

    assert policy["Statement"][-1]["Sid"] == "SessionObjects"
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(infra, "worker_policy", write_only)
        with pytest.raises(worker_scope.ScopeError, match="own files: refused to read"):
            s.apply()
    assert s.iam.scope == infra.SCOPE_PREFIX


@pytest.mark.parametrize("error", [Boom, KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("takes_effect", [False, True])
@pytest.mark.parametrize("call", ["put_role_policy", "invoke", "tag_role"])
def test_an_apply_that_breaks_off_puts_the_policy_back(switch, call, takes_effect, error):
    s = switch(fail=(call, 1, takes_effect), error=error)
    if (call, error) == ("invoke", Boom):  # one failed question is asked again
        s.apply()
        return
    with pytest.raises(error):
        s.apply()
    assert (s.iam.scope, s.state()) == (infra.SCOPE_PREFIX, worker_scope.OPEN)
    assert infra.role_scope(s.ws) == infra.SCOPE_PREFIX


def test_a_policy_edited_by_hand_is_put_back_as_it_was(switch):
    own = infra.worker_policy(WORKSPACE, infra.SCOPE_PREFIX)
    own["Statement"].append({"Sid": "Ours", "Effect": "Allow", "Action": "sqs:SendMessage",
                             "Resource": "*"})
    s = switch(policy=own, session_key=False)
    plan = worker_scope.plan(s.ws)
    assert plan["own_policy"] is True and plan["before"] == own
    with pytest.raises(worker_scope.ScopeError):
        s.apply()
    assert s.iam.policy == own
    s = switch(policy=own)
    s.apply()
    assert s.iam.scope == infra.SCOPE_SESSION
    s.restore()
    assert s.iam.policy == own and s.state() == worker_scope.OPEN


def test_a_failed_put_back_says_what_the_role_has(switch):
    s = switch(session_key=False, fail=("put_role_policy", 2, False))
    with pytest.raises(worker_scope.ScopeError, match="could NOT be put back.*--restore"):
        s.apply()
    assert s.state() == worker_scope.UNCHECKED  # and not taken for a checked one
    assert infra.role_scope(s.ws) == infra.SCOPE_PREFIX


def test_an_interrupted_apply_is_recognized_and_finished(switch):
    """Killed after the policy was written: nothing could put it back."""
    narrow = infra.worker_policy(WORKSPACE, infra.SCOPE_SESSION)
    s = switch(policy=narrow)
    assert s.state() == worker_scope.UNCHECKED
    s.apply()
    assert "was not checked" in s.said[0] and s.state() == worker_scope.NARROWED
    s = switch(policy=narrow, session_key=False)
    with pytest.raises(worker_scope.ScopeError):
        s.apply()
    assert s.iam.scope == infra.SCOPE_PREFIX and s.state() == worker_scope.OPEN


def test_an_older_versions_bootstrap_leaves_a_stale_tag(switch):
    """It writes its own policy and does not know the tag. The next bootstrap of this
    version must not narrow the role on the word of the tag."""
    s = switch(iam=Iam(OWNED | {infra.SCOPE_TAG: infra.SCOPE_SESSION}))
    assert s.state() == worker_scope.STALE_TAG
    infra.ensure_worker_role(s.ws, DEFAULT_WORKSPACE_ID)
    assert s.iam.scope == infra.SCOPE_PREFIX
    s.restore()
    assert s.state() == worker_scope.OPEN


def test_missing_log_lines_are_reported(switch):
    s = switch(logs=False)
    s.apply()
    assert s.iam.scope == infra.SCOPE_SESSION and s.said[-1].startswith("NOT SEEN YET")


@pytest.mark.parametrize(("options", "message"), [
    ({"control": Control(status="UPDATING")}, "UPDATING"),
    ({"pushed": datetime(2026, 9, 1, tzinfo=UTC)}, "before codex moved"),
])
def test_apply_refuses_what_would_break_jobs(switch, options, message):
    s = switch(**options)
    with pytest.raises(worker_scope.ScopeError, match=message):
        s.apply()
    assert s.iam.scope == infra.SCOPE_PREFIX and s.asked == []


def test_apply_waits_for_running_jobs(switch):
    s = switch()
    db = SessionLocal()
    db.add(SkillLabJob(workspace_id=DEFAULT_WORKSPACE_ID, type="eval", status="running",
                       taskset_id="ts"))
    db.commit()
    db.close()
    with pytest.raises(worker_scope.ScopeError, match="queued or running"):
        s.apply()
    assert s.iam.scope == infra.SCOPE_PREFIX


def test_restore_writes_the_old_policy(switch):
    narrow = infra.worker_policy(WORKSPACE, infra.SCOPE_SESSION)
    s = switch(iam=Iam(OWNED | {infra.SCOPE_TAG: infra.SCOPE_SESSION}), policy=narrow)
    plan = worker_scope.plan(s.ws)
    assert plan["state"] == worker_scope.NARROWED and plan["blockers"] == []
    s.restore()
    assert s.iam.scope == infra.SCOPE_PREFIX and s.state() == worker_scope.OPEN
    assert infra.role_scope(s.ws) == infra.SCOPE_PREFIX


def test_without_an_option_the_script_only_shows(switch, monkeypatch, capsys):
    s = switch(iam=Iam(OWNED | {infra.SCOPE_TAG: infra.SCOPE_SESSION}))
    before = (dict(s.iam.tags), s.iam.policy)
    monkeypatch.setattr("app.services.workspace.context_for_workspace", lambda _id: s.ws)
    assert scope_script.main(["--workspace", "default"]) == 0
    shown = capsys.readouterr().out
    assert "marked as narrowed but is not" in shown
    assert "Before --apply, make sure that" in shown and "tmux" in shown
    assert "+" in shown and "${aws:AgentCoreRuntimeSourceSid}" in shown
    assert (dict(s.iam.tags), s.iam.policy) == before and s.asked == [] and s.objects == {}


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGHUP])
def test_a_lost_connection_puts_the_policy_back(switch, monkeypatch, number):
    s = switch()
    monkeypatch.setattr("app.services.workspace.context_for_workspace", lambda _id: s.ws)
    monkeypatch.setattr(worker_scope, "_try_files", lambda *_a: os.kill(os.getpid(), number))
    handlers = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGHUP)}
    try:
        with pytest.raises(SystemExit, match=signal.Signals(number).name):
            scope_script.main(["--apply"])
    finally:
        for n, handler in handlers.items():
            signal.signal(n, handler)
    assert (s.iam.scope, s.state()) == (infra.SCOPE_PREFIX, worker_scope.OPEN)


def test_the_worker_answers_the_check_as_the_switch_expects(sandbox):
    """The real worker code, asked the way `worker_scope._try_files` asks."""
    import subprocess

    (sandbox.here / "policy.json").write_text(
        json.dumps(infra.worker_policy(WORKSPACE, infra.SCOPE_SESSION)))
    program = _child(sandbox.here, script="") + f"""
me = "skillopt-exec-scope-check-1"
worker._s3_client = lambda: S3(POLICY, me)
S3().put_object("bkt", f"{PREFIX}/{{me}}/in.tar.gz", b"scope check")
for owner in (me, {VICTIM!r}):
    print(json.dumps(worker.handle_payload({{
        "action": "exec", "wait": True, "backend": "claude_code_exec", "bucket": "bkt",
        "job_prefix": f"{PREFIX}/{{owner}}"}})))
"""
    ran = subprocess.run([PYTHON, "-c", program], capture_output=True, text=True, timeout=60,
                         env={"PATH": os.environ["PATH"], "TMPDIR": str(sandbox.here)})
    own, foreign = (json.loads(line) for line in ran.stdout.splitlines())
    assert own["ok"] is True, ran.stderr
    result = sandbox.here / "s3" / f"{PREFIX}/skillopt-exec-scope-check-1/result.json".replace(
        "/", "|")
    error = json.loads(result.read_text())["error"]
    assert "ReadError" in error and "AccessDenied" not in error
    assert foreign["ok"] is False and "AccessDenied" in foreign["error"]


# ── what a job may take its Skill from ─────────────────────────────────────────


@pytest.fixture
def alphas_skill():
    """A Skill record the project `alpha` registered; requests here are another project's."""
    _project("alpha")
    db = SessionLocal()
    with project_context("alpha"):
        db.add(ResourceCreator(workspace_id=DEFAULT_WORKSPACE_ID, kind=creators.REGISTRY_SKILL,
                               resource_id="rec-alpha"))
        db.commit()
    db.close()
    return "rec-alpha"


@pytest.mark.parametrize("body", [
    {"type": "eval"}, {"type": "train"}, {"type": "taskgen"},
    {"type": "taskgen", "skill_source": {"kind": "registry",
                                         "record_ids": ["rec-1", "rec-alpha"]}},
])
def test_another_projects_skill_is_a_missing_record(lab, alphas_skill, body):  # noqa: F811
    source = {"kind": "registry", "record_id": alphas_skill}
    answer = _submit(lab, _taskset(lab, ["a"]) if body["type"] != "taskgen" else None,
                     **{"skill_source": source, **body})
    assert (answer.status_code, answer.json()["code"]) == (404, "aws.not_found"), answer.text
    assert lab.get("/api/skill-lab/jobs").json() == []
    assert not artifacts.JOBS_DIR.exists() or not list(artifacts.JOBS_DIR.iterdir())


ARN = "arn:aws:bedrock-agentcore:us-west-2:111122223333:registry/abcdefABCDEF/record/"


@pytest.mark.parametrize("kind", ["eval", "train", "taskgen"])
@pytest.mark.parametrize("source", [
    {"record_id": ARN + "rec-alpha"},
    {"record_id": ["rec-alpha"]},
    {"record_id": {"rec-alpha": 1}},
    {"record_id": "rec-alpha "},
    {"record_id": "rec-1", "record_ids": [ARN + "rec-alpha"]},
    {"record_ids": {"rec-alpha": 1}},
    {"record_ids": "rec-alpha"},
    {"record_ids": [["rec-alpha"]]},
], ids=repr)
def test_a_record_has_one_spelling(lab, alphas_skill, kind, source):  # noqa: F811
    """The check compares ids. AWS takes an ARN too, and iterating a mapping gives its keys."""
    answer = _submit(lab, _taskset(lab, ["a"]) if kind != "taskgen" else None, type=kind,
                     skill_source={"kind": "registry", **source})
    assert (answer.status_code, answer.json()["code"]) == (
        422, "skill_lab.bad_params"), answer.text
    assert lab.get("/api/skill-lab/jobs").json() == []


def test_only_checked_values_reach_the_service(lab, alphas_skill, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(jobs, "submit_taskgen_job",
                        lambda *_a, skill_source, **_k: seen.append(skill_source) or {"id": "x"})
    for source in (
        {"kind": "registry", "record_ids": ["rec-1", "rec-2"], "staging_id": "s", "path": "p"},
        {"kind": "other", "record_id": alphas_skill},
        {"kind": ["registry"], "record_id": alphas_skill},
    ):
        assert _submit(lab, None, type="taskgen", skill_source=source).status_code == 201
    assert seen == [{"kind": "registry", "record_ids": ["rec-1", "rec-2"]}, {}, {}]


@pytest.mark.parametrize("record_id", ["rec-alpha", ARN + "rec-alpha"])
def test_a_job_does_not_publish_onto_another_projects_skill(
    lab, alphas_skill, monkeypatch, record_id  # noqa: F811
):
    monkeypatch.setattr(jobs, "publish_job", lambda *_a, **_k: pytest.fail("reached"))
    db = SessionLocal()
    row = SkillLabJob(workspace_id=DEFAULT_WORKSPACE_ID, type="train", status="succeeded",
                      taskset_id="ts", skill_source={"kind": "registry",
                                                     "record_id": record_id})
    with project_context(TEST_PROJECT):
        db.add(row)
        db.commit()
        job_id = row.id
    db.close()
    answer = lab.post(f"/api/skill-lab/jobs/{job_id}/publish", json={})
    assert (answer.status_code, answer.json()["code"]) in (
        (404, "aws.not_found"), (422, "skill_lab.bad_params")), answer.text


def test_an_answer_about_another_record_is_not_used():
    client = SimpleNamespace(get_registry_record=lambda **_kw: {
        "recordId": "rec-alpha", "recordType": "SKILL", "status": "APPROVED"})
    assert agentcore_registry.get_record(client, "reg", "rec-alpha")["recordId"] == "rec-alpha"
    assert agentcore_registry.get_record(client, "reg", ARN + "rec-alpha")
    with pytest.raises(NotFoundError):
        agentcore_registry.get_record(client, "reg", "REC-ALPHA")
    assert agentcore_registry.find_record_by_id(client, "reg", "REC-ALPHA") is None


def test_a_system_skill_is_protected_under_its_arn_too(monkeypatch):
    seen = []
    monkeypatch.setattr(skill_registry, "_registry_of", lambda _ws: "reg")
    monkeypatch.setattr(skill_registry, "protected_record",
                        lambda _db, _ws, _reg, record_id: seen.append(record_id))
    skill_registry.refuse_protected_mutation(
        SimpleNamespace(id="default"), ARN + "rec-system", "edit")
    assert seen == ["rec-system"]


@pytest.mark.parametrize("bound", [
    {"project_id": "alpha"}, {"workspace_id": "elsewhere"},
])
def test_an_upload_belongs_to_the_project_it_was_inspected_in(
    lab, monkeypatch, bound  # noqa: F811
):
    monkeypatch.setitem(registry._staging, "stg", {"bundles": [], "expires": 9e18, **bound})
    answer = _submit(lab, _taskset(lab, ["a"]),
                     skill_source={"kind": "upload", "staging_id": "stg", "index": 0})
    assert (answer.status_code, answer.json()["code"]) == (410, "registry.staging_expired")
    assert lab.get("/api/skill-lab/jobs").json() == []
    # the other way to use an upload without registering it
    answer = lab.post("/api/agent-skills/import", json={
        "staging_id": "stg", "selections": [{"index": 0}]})
    assert (answer.status_code, answer.json()["code"]) == (410, "registry.staging_expired")

