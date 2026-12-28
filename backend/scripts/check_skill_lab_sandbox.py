"""Check on real AWS what the narrow Skill Lab worker role is built on.

Usage (from backend/):
    uv run python scripts/check_skill_lab_sandbox.py                        # show the plan
    uv run python scripts/check_skill_lab_sandbox.py --run --account <id>   # CREATES RESOURCES
    uv run python scripts/check_skill_lab_sandbox.py --cleanup <check id> --account <id>

``--run`` shows the Region, the bucket and the worker it found and asks for a confirmation;
where nobody can answer, give it with ``--confirm <region>/<bucket>``.

Three things are known from the AWS documentation or from reading code only:

  A. the credentials in a sandbox carry its session id, so the narrow policy lets it use
     its own task's files and no other's;
  B. another agent that may invoke every runtime and knows a session id gets into that
     running sandbox, and the Deny that agent roles have for this now keeps it out;
  C. the worker's log arrives although the narrow role may not list log streams.

Without an option nothing is sent to AWS; checks that did not finish on this host are
listed. ``--run`` uses resources of its own, so that the real worker, its role and its jobs
are not touched, and deletes them at the end, also after Ctrl-C, a kill or a lost
connection. After a SIGKILL or a crash of the host, ``--cleanup`` does it: the id and the
output of every check are in data/skill-lab/sandbox-checks/.

``--account`` must be the account of the credentials. It does not tell two installations in
one account apart: run this from the checkout of the installation you mean.
"""

import argparse
import base64
import contextlib
import json
import os
import re
import signal
import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

PLAN = """\
What --run does, in the account and Region of the workspace
  creates  2 IAM roles, `lp-sandbox-check-<id>-worker` (the narrow policy, for the runtime
           below) and `lp-sandbox-check-<id>-agent` (may invoke that runtime only), with one
           inline policy each
           1 AgentCore runtime `launchpad_sandbox_check_<id>` on platform version V2, from
           the worker's existing image; sessions end after 15 minutes at the latest
           3 runtime sessions, up to 10 small S3 objects under
           `skill-lab/exec-jobs/lp-sandbox-check-<id>…/`, 1 CloudWatch log group (by AgentCore)
  reads    the worker runtime (for its image), the new log group
  deletes  all of that at the end, also after a failure or an interruption, and looks
           again by name. What is left is listed; --cleanup <id> tries again
  leaves   CloudTrail events
  does not touch the worker runtime, its role, jobs or files, and calls no model
Time       10 to 20 minutes, most of it until the runtime is ready. An interrupted check also
           waits for that, since AWS deletes no runtime before
Cost       under 0.50 USD: at most 3 sessions x 15 minutes x (2 vCPU + 8 GB) at 0.1276 USD per
           vCPU-hour and 0.0169 USD per GB-hour is 0.30 USD (list price for ARM, 2026-12);
           S3 requests and logs are below a cent
Needs      iam: CreateRole, PutRolePolicy, DeleteRolePolicy, DeleteRole, GetRole, PassRole,
           TagRole on lp-sandbox-check-*; bedrock-agentcore: Create/Get/List/DeleteAgentRuntime,
           GetAgentRuntimeEndpoint, InvokeAgentRuntime, InvokeAgentRuntimeForUser,
           InvokeAgentRuntimeCommand, StopRuntimeSession; s3: Put/Get/DeleteObject on the
           artifacts bucket, ListBucketVersions and DeleteObjectVersion (or ListBucket: then
           old versions of the files stay); logs: DescribeLogStreams, DescribeLogGroups,
           DeleteLogGroup; sts: GetCallerIdentity, AssumeRole"""

# Runs in the sandbox, with the credentials that a Skill's own code gets there.
PROBE = '''
import boto3, json
session = boto3.Session()
s3 = session.client("s3")
def attempt(call):
    try:
        call()
        return "allowed"
    except Exception as exc:
        code = getattr(exc, "response", {}).get("Error", {}).get("Code") or type(exc).__name__
        return "refused" if code.startswith("AccessDenied") else code
print(json.dumps({
    "write its own file": attempt(lambda: s3.put_object(Bucket=B, Key=OWN + "/probe", Body=b"x")),
    "read its own file": attempt(lambda: s3.get_object(Bucket=B, Key=OWN + "/probe")),
    "write another session's": attempt(
        lambda: s3.put_object(Bucket=B, Key=OTHER + "/probe", Body=b"x")),
    "read another session's": attempt(lambda: s3.get_object(Bucket=B, Key=OTHER + "/theirs")),
    "list files": attempt(lambda: s3.list_objects_v2(Bucket=B, Prefix=PREFIX)),
    "list log streams": attempt(lambda: session.client("logs", region_name=REGION)
        .describe_log_streams(logGroupName=LOGS)),
}))
'''
EXPECTED = {
    "write its own file": "allowed", "read its own file": "allowed",
    "write another session's": "refused", "read another session's": "refused",
    "list files": "refused", "list log streams": "refused",
}
WAIT_S, INTERVAL_S, IN_A_ROW = 180, 10, 3
# Cleaning up: a runtime that is being created cannot be deleted, and a deletion takes time.
RUNTIME_WAIT_S, ROUND_S, ROUNDS = 1500, 10, 6
RECORDS = Path(__file__).resolve().parents[2] / "data" / "skill-lab" / "sandbox-checks"
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Check:
    def __init__(self, workspace, check_id: str, sleep=time.sleep) -> None:
        from app.skill_lab import infra

        self.ws, self.id, self.sleep = workspace, check_id, sleep
        self.name = f"launchpad_sandbox_check_{check_id}"
        self.roles = {kind: f"lp-sandbox-check-{check_id}-{kind}" for kind in ("worker", "agent")}
        self.bucket = str(workspace.resources["artifacts_bucket"])
        self.prefix = infra.EXEC_JOBS_PREFIX
        self.iam, self.s3 = workspace.client("iam"), workspace.client("s3")
        self.sessions: list[str] = []
        self.runtime: dict = {}
        self.wrong: list[str] = []
        self.unanswered: str | None = None  # a create call that was cut off
        self.versions_stay = False
        RECORDS.mkdir(parents=True, exist_ok=True)
        self.record, self.log = RECORDS / f"{check_id}.json", RECORDS / f"{check_id}.log"

    def say(self, text: str) -> None:
        """To the terminal and to the log. A terminal that is gone must not stop the clean-up."""
        with contextlib.suppress(OSError), open(self.log, "a", encoding="utf-8") as log:
            log.write(text + "\n")
        try:
            print(text, flush=True)
        except (OSError, ValueError):
            sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - for the rest of the process

    @property
    def target(self) -> dict[str, str]:
        return {"account": self.ws.account_id, "region": self.ws.region, "bucket": self.bucket,
                "worker": str(self.ws.resources["skill_lab_worker_runtime_id"])}

    @contextlib.contextmanager
    def asking_for(self, what: str):
        """Around a create call: cut off, it may have created something all the same, which a
        look right after it does not always show."""
        self.unanswered = what
        yield
        self.unanswered = None

    # ── what is reported ──

    def result(self, what: str, found: object, expected: object) -> None:
        right = found == expected
        self.say(f"{'OK   ' if right else 'WRONG'} {what}: {found}"
                 + ("" if right else f" (expected {expected})"))
        if not right:
            self.wrong.append(what)

    # ── resources ──

    def session_id(self) -> str:
        session = f"lp-sandbox-check-{self.id}-{uuid.uuid4().hex}"
        self.sessions.append(session)
        return session

    def role(self, kind: str, trust: dict, policy: dict) -> str:
        with self.asking_for(self.roles[kind]):
            role = self.iam.create_role(
                RoleName=self.roles[kind], AssumeRolePolicyDocument=json.dumps(trust),
                Description="Temporary: check_skill_lab_sandbox.py",
                Tags=[{"Key": "launchpad:sandbox-check", "Value": self.id}],
            )["Role"]["Arn"]
        self.policy(kind, policy)
        return role

    def policy(self, kind: str, document: dict) -> None:
        self.iam.put_role_policy(RoleName=self.roles[kind], PolicyName="check",
                                 PolicyDocument=json.dumps(document))

    def create(self) -> None:
        from app.services import workspace_iam
        from app.services.agent_iam import retry_iam_propagation
        from app.services.agentcore import runtime as rt
        from app.services.agentcore.client import control_client
        from app.skill_lab import infra

        ws, control = self.ws, control_client(self.ws)
        worker = rt.get_runtime(control, str(ws.resources["skill_lab_worker_runtime_id"]))
        image = worker["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"]
        repository = (f"arn:{ws.partition}:ecr:{ws.region}:{ws.account_id}:repository/"
                      f"{image.partition('/')[2].partition('@')[0].partition(':')[0]}")
        worker_role = self.role(
            "worker",
            workspace_iam.service_trust_policy("bedrock-agentcore.amazonaws.com", ws.account_id),
            workspace_iam.skill_lab_worker_role_policy(
                self.bucket, repository, ws.account_id, ws.region,
                exec_prefix=self.prefix, runtime_name=self.name))
        self.say("the runtime is being created")
        with self.asking_for(self.name):
            created = retry_iam_propagation(lambda: rt.create_container_runtime(
                control, runtime_name=self.name, container_uri=image, role_arn=worker_role,
                environment=infra.worker_runtime_environment(ws.region),
                lifecycle={"idleRuntimeSessionTimeout": 300, "maxLifetime": 900},
                platform_version="V2"), self.say)
        self.runtime = rt.wait_runtime_ready(control, created["agentRuntimeId"], timeout_s=1200)
        caller = ws.client("sts").get_caller_identity()["Arn"]
        if ":assumed-role/" in caller:
            caller = self.iam.get_role(RoleName=caller.split("/")[1])["Role"]["Arn"]
        self.agent_grant = {
            "Effect": "Allow", "Resource": f"{self.runtime['agentRuntimeArn']}*",
            "Action": ["bedrock-agentcore:InvokeAgentRuntime",
                       "bedrock-agentcore:InvokeAgentRuntimeForUser"]}
        self.agent_role = self.role(
            "agent",
            {"Version": "2012-10-17", "Statement": [{
                "Effect": "Allow", "Principal": {"AWS": caller}, "Action": "sts:AssumeRole"}]},
            {"Version": "2012-10-17", "Statement": [self.agent_grant]})

    # ── calls into a sandbox ──

    @property
    def log_group(self) -> str:
        return f"/aws/bedrock-agentcore/runtimes/{self.runtime['agentRuntimeId']}-DEFAULT"

    def command(self, session: str, command: str) -> str:
        """Run a shell command in the session's sandbox, as the operator."""
        from app.services.agentcore.client import data_client

        answer = data_client(self.ws).invoke_agent_runtime_command(
            agentRuntimeArn=self.runtime["agentRuntimeArn"], runtimeSessionId=session,
            contentType="application/json", accept="application/vnd.amazon.eventstream",
            body={"command": command, "timeout": 60})
        out = ""
        for event in answer["stream"]:
            if "chunk" not in event:
                raise RuntimeError(f"the command failed: {event}")
            out += event["chunk"].get("contentDelta", {}).get("stdout") or ""
        return out

    def invoke(self, session: str, payload: dict, *, agent: bool = False,
               user: str | None = None) -> dict | str:
        """Invoke the runtime as the operator, or as the other agent: its answer, or "refused"."""
        from botocore.exceptions import ClientError

        from app.core.errors import aws_error_code
        from app.services.agentcore.client import data_client
        from app.services.workspace import WorkspaceContext

        ws = self.ws if not agent else WorkspaceContext(
            self.ws.account_id, self.ws.region, {}, role_arn=self.agent_role)
        try:
            answer = data_client(ws).invoke_agent_runtime(
                agentRuntimeArn=self.runtime["agentRuntimeArn"], runtimeSessionId=session,
                contentType="application/json", accept="application/json",
                payload=json.dumps(payload).encode(), **({"runtimeUserId": user} if user else {}))
        except ClientError as exc:
            if aws_error_code(exc).startswith("AccessDenied"):
                return "refused"
            raise
        return json.loads(answer["response"].read())

    def task(self, session: str) -> dict:
        """A request the worker refuses to work on: it makes the task's directory in the
        sandbox, finds no input and gives up. No model is called."""
        return {"action": "exec", "wait": True, "backend": "claude_code_exec",
                "bucket": self.bucket, "job_prefix": f"{self.prefix}/{session}"}

    def until(self, ask, wanted) -> object:
        """`ask` until it gives `wanted` a few times in a row: a policy takes time to arrive."""
        deadline, right = time.monotonic() + WAIT_S, 0
        while True:
            try:
                found = ask()
            except Exception as exc:  # noqa: BLE001 — shown if it stays
                found = f"{type(exc).__name__}: {exc}"
            right = right + 1 if found == wanted else 0
            if right == IN_A_ROW or time.monotonic() > deadline:
                return found
            self.sleep(INTERVAL_S)

    # ── the checks ──

    def own_files_only(self) -> None:
        self.say("\nA. what the credentials in a sandbox reach")
        session, other = self.session_id(), self.session_id()
        self.s3.put_object(Bucket=self.bucket, Key=f"{self.prefix}/{other}/theirs", Body=b"theirs")
        settings = "\n".join(f"{name} = {value!r}" for name, value in {
            "B": self.bucket, "OWN": f"{self.prefix}/{session}", "OTHER": f"{self.prefix}/{other}",
            "PREFIX": f"{self.prefix}/", "REGION": self.ws.region, "LOGS": self.log_group,
        }.items())
        program = base64.b64encode((settings + PROBE).encode()).decode()
        command = f"python3 -c \"import base64; exec(base64.b64decode('{program}'))\""
        found = self.until(lambda: json.loads(self.command(session, command)), EXPECTED)
        if not isinstance(found, dict):
            return self.result("the sandbox answers", found, "the results")
        for what, expected in EXPECTED.items():
            self.result(what, found.get(what), expected)
        answer = self.until(lambda: self.invoke(session, self.task(session)).get("ok"), True)
        self.result("the worker itself writes its own files", answer, True)

    def other_agents(self) -> None:
        self.say("\nB. another agent that knows the session id")
        session = self.session_id()
        look = "ls -d /tmp/exec/* /mnt/workspace/exec/* 2>/dev/null; true"
        self.result("a new sandbox is empty", self.command(session, look).strip(), "")
        self.until(lambda: isinstance(self.invoke(session, self.task(session), agent=True), dict),
                   True)
        joined = session in self.command(session, look)
        self.say("NOTE  without the Deny, the other agent "
                 + ("GETS into the running sandbox" if joined else "does not get into the sandbox"))
        pinned = self.session_id()
        self.invoke(pinned, {"action": "ping"}, user="sandbox-check-owner")
        self.result("another agent in a session that is pinned to a user",
                    self.invoke(pinned, {"action": "ping"}, agent=True), "refused")
        self.policy("agent", {"Version": "2012-10-17", "Statement": [self.agent_grant, {
            "Effect": "Deny", "Action": ["bedrock-agentcore:InvokeAgentRuntime*"],
            "Resource": [f"arn:{self.ws.partition}:bedrock-agentcore:{self.ws.region}:"
                         f"{self.ws.account_id}:runtime/{self.name}-*"]}]})
        self.result("another agent, with the Deny", self.until(
            lambda: self.invoke(session, {"action": "ping"}, agent=True), "refused"), "refused")

    def log_arrives(self) -> None:
        self.say("\nC. the log of a worker that may not list log streams")
        session = self.sessions[0]

        def seen() -> bool:
            streams = self.ws.client("logs").describe_log_streams(
                logGroupName=self.log_group, orderBy="LastEventTime", descending=True, limit=50)
            return any(session in s["logStreamName"] and s.get("lastEventTimestamp")
                       for s in streams["logStreams"])

        self.result("the session has a log stream with lines", self.until(seen, True), True)

    # ── the end ──

    def find(self) -> dict[str, object]:
        """What there is of this check, by name, and how to delete it. None: wait for it."""
        from app.services.agentcore import runtime as rt
        from app.services.agentcore.client import control_client

        found: dict[str, object] = {}

        def look(where: str, search) -> None:
            try:
                search()
            except Exception as exc:  # noqa: BLE001 — not knowing is not the same as nothing
                found[f"could not look for {where} ({type(exc).__name__}: {exc})"] = None

        def runtimes() -> None:
            control = control_client(self.ws)
            for runtime in rt.list_runtimes(control):
                if runtime.get("agentRuntimeName") == self.name:
                    self.runtime = self.runtime or runtime
                    status, runtime_id = runtime.get("status"), runtime["agentRuntimeId"]
                    waits = status in ("CREATING", "UPDATING", "DELETING")
                    found[f"runtime {runtime_id} ({status})"] = None if waits else (
                        lambda runtime_id=runtime_id: rt.delete_runtime(control, runtime_id))

        def log_groups() -> None:
            logs = self.ws.client("logs")
            for group in logs.describe_log_groups(
                logGroupNamePrefix=f"/aws/bedrock-agentcore/runtimes/{self.name}-"
            )["logGroups"]:
                name = group["logGroupName"]
                found[f"log group {name}"] = (
                    lambda name=name: logs.delete_log_group(logGroupName=name))

        def files() -> None:
            where = {"Bucket": self.bucket, "Prefix": f"{self.prefix}/lp-sandbox-check-{self.id}-"}
            try:
                page = self.s3.list_object_versions(**where)
                items = [*page.get("Versions", []), *page.get("DeleteMarkers", [])]
            except Exception as exc:  # noqa: BLE001
                if "AccessDenied" not in f"{type(exc).__name__}{exc}":
                    raise
                self.versions_stay = True  # may not list versions: the files at least
                items = self.s3.list_objects_v2(**where).get("Contents", [])
            for item in items:
                version = {"VersionId": v} if (v := item.get("VersionId")) else {}
                what = f"s3://{self.bucket}/{item['Key']}" + (f" version {v}" if v else "")
                found[what] = lambda key=item["Key"], version=version: self.s3.delete_object(
                    Bucket=self.bucket, Key=key, **version)

        def role(name: str) -> None:
            try:
                self.iam.get_role(RoleName=name)
            except Exception as exc:  # noqa: BLE001
                if _is_gone(exc):
                    return
                raise

            def delete() -> None:
                try:
                    self.iam.delete_role_policy(RoleName=name, PolicyName="check")
                except Exception as exc:  # noqa: BLE001 — it may have none yet
                    if not _is_gone(exc):
                        raise
                self.iam.delete_role(RoleName=name)

            found[f"role {name}"] = delete

        look("the runtime", runtimes)
        look("the log group", log_groups)
        look("the files", files)
        for name in self.roles.values():
            look(f"the role {name}", lambda name=name: role(name))
        return found

    def cleanup(self) -> bool:
        """Delete everything that `find` finds until it finds nothing. Signals are ignored
        from here on: a second Ctrl-C would leave things behind."""
        from app.services.agentcore.client import data_client

        _ignore_signals()
        self.say("\ndeleting what was created; this cannot be interrupted")
        with contextlib.suppress(Exception):
            for session in self.sessions:  # they end with the runtime, but sooner this way
                data_client(self.ws, read_timeout=30).stop_runtime_session(
                    agentRuntimeArn=self.runtime["agentRuntimeArn"],
                    runtimeSessionId=session, qualifier="DEFAULT")
        deadline, rounds, nothing = time.monotonic() + RUNTIME_WAIT_S, 0, 0
        told: set[str] = set()
        errors: dict[str, str] = {}
        while rounds < ROUNDS:
            found = self.find()
            if not found:
                nothing += 1
                if nothing > (3 if self.unanswered else 0):
                    break
                self.sleep(ROUND_S)
                continue
            nothing = 0
            runtime = {what: d for what, d in found.items() if what.startswith("runtime ")}
            waiting = any(delete is None for delete in runtime.values())
            if waiting and time.monotonic() < deadline:
                # Its role and its log group are in use until it is gone.
                for what in runtime.keys() - told:
                    self.say(f"waiting for {what}")
                    told.add(what)
                self.sleep(ROUND_S)
                continue
            rounds += 1
            for what, delete in found.items():
                if delete is None or (runtime and what not in runtime and rounds < ROUNDS - 1):
                    continue
                try:
                    delete()
                    errors.pop(what, None)
                    self.say(f"deleted {what}")
                except Exception as exc:  # noqa: BLE001 — tried again, then reported
                    if not _is_gone(exc):
                        errors[what] = f"{type(exc).__name__}: {exc}"
            self.sleep(ROUND_S if errors else 1)
        left = self.find()
        for what in left:
            self.say(f"LEFT BEHIND: {what}" + (f" ({errors[what]})" if what in errors else ""))
        if self.versions_stay:
            self.say("NOTE  these credentials may not list versions: old versions of a few small "
                     f"files under {self.prefix}/lp-sandbox-check-{self.id}- stay in the bucket")
        if left:
            self.say(f"try again with --cleanup {self.id}")
        else:
            self.say(f"nothing named {self.id} is left in {self.ws.region}: no role, runtime, log "
                     "group or file")
            self.record.unlink(missing_ok=True)
        return not left

    def run(self) -> bool:
        """Whether everything was as expected and is deleted again."""
        # before anything is created: what --cleanup needs to know
        self.record.write_text(json.dumps(self.target), encoding="utf-8")
        self.say(f"check id: {self.id} (also in {self.record}; output in {self.log})")
        stopped = None
        try:
            self.create()
            self.own_files_only()
            self.other_agents()
            self.log_arrives()
            _ignore_signals()  # still in here: one that comes before this line is caught
        except BaseException as exc:
            _ignore_signals()
            self.say(f"\nSTOPPED: {type(exc).__name__}: {exc}")
            stopped = exc
        clean = self.cleanup()
        if stopped is not None:
            raise stopped
        self.say("\n" + (f"WRONG: {'; '.join(self.wrong)}" if self.wrong else "all as expected"))
        return clean and not self.wrong


def _is_gone(exc: Exception) -> bool:
    return any(name in f"{type(exc).__name__}{exc}"
               for name in ("NoSuchEntity", "NoSuchKey", "ResourceNotFound"))


def _ignore_signals() -> None:
    for number in SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def _stop(number: int, _frame: object) -> None:
    _ignore_signals()  # the next one comes while things are being deleted
    raise SystemExit(f"stopped by {signal.Signals(number).name}")


def _unfinished() -> list[str]:
    return [f"{path.stem} in {json.loads(path.read_text(encoding='utf-8'))['region']}"
            for path in sorted(RECORDS.glob("*.json"))]


def _confirmed(check: Check, answer: str | None) -> bool:
    """Show where this will run, and have it confirmed: two installations can share an account."""
    from app.core.config import REPO_ROOT

    wanted = f"{check.ws.region}/{check.bucket}"
    print(f"account   {check.ws.account_id}\n"
          f"Region    {check.ws.region}\n"
          f"bucket    {check.bucket}\n"
          f"worker    {check.target['worker']} (only read, for its image)\n"
          f"checkout  {REPO_ROOT}", flush=True)
    if answer is None and sys.stdin.isatty():
        answer = input(f"Create the resources there? Type {wanted} to go on: ").strip()
    if answer != wanted:
        print(f"not confirmed; nothing was done. Without a terminal: --confirm {wanted}",
              file=sys.stderr)
    return answer == wanted


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workspace", metavar="ID", default="default")
    parser.add_argument("--account", metavar="ID", help="the account it may run in")
    parser.add_argument("--confirm", metavar="REGION/BUCKET", help="answers the question of --run")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--run", action="store_true", help="create resources and check (AWS)")
    action.add_argument("--cleanup", metavar="CHECK_ID", help="delete what a check left behind")
    args = parser.parse_args(argv)
    for unfinished in _unfinished():
        print(f"NOT CLEANED UP: check {unfinished}; see --cleanup")
    if not args.run and not args.cleanup:
        print(PLAN)
        return 0
    if args.cleanup and not re.fullmatch("[0-9a-f]{8}", args.cleanup):
        parser.error("a check id has 8 characters, 0-9 and a-f")

    from app.services.workspace import context_for_workspace

    workspace = context_for_workspace(args.workspace)
    account = workspace.client("sts").get_caller_identity()["Account"]
    if not args.account == account == workspace.account_id:
        print("--account is not the account of these credentials; nothing was done",
              file=sys.stderr)
        return 2
    check = Check(workspace, args.cleanup or uuid.uuid4().hex[:8])
    if args.cleanup:
        if check.record.is_file():
            recorded = json.loads(check.record.read_text(encoding="utf-8"))
            if recorded != check.target:
                print(f"this check ran elsewhere: {recorded}; nothing was done", file=sys.stderr)
                return 2
        check.say(f"looking in {workspace.region} and s3://{check.bucket} for {args.cleanup}")
        return 0 if check.cleanup() else 1
    if not _confirmed(check, args.confirm):
        return 2
    for number in SIGNALS:
        signal.signal(number, _stop)
    return 0 if check.run() else 1


if __name__ == "__main__":
    sys.exit(main())
