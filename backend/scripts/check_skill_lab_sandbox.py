"""Check on real AWS what the narrow Skill Lab worker role is built on.

Usage (from backend/):
    uv run python scripts/check_skill_lab_sandbox.py                        # show the plan
    uv run python scripts/check_skill_lab_sandbox.py --run --account <id>   # CREATES RESOURCES
    uv run python scripts/check_skill_lab_sandbox.py --cleanup <check id> --account <id>

Three things are known from the AWS documentation or from reading code only:

  A. the credentials in a sandbox carry its session id, so the narrow policy lets it use
     its own task's files and no other's;
  B. another agent that may invoke every runtime and knows a session id gets into that
     running sandbox, and the Deny that agent roles have for this now keeps it out;
  C. the worker's log arrives although the narrow role may not list log streams.

Without an option nothing is sent to AWS. ``--run`` uses resources of its own, so that the
real worker, its role and its jobs are not touched, and deletes them at the end. Run it in
a development account: ``--account`` must be the account of the credentials.
"""

import argparse
import base64
import contextlib
import json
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
  deletes  all of that at the end, also after a failure. What could not be deleted is
           listed; --cleanup <id> tries again
  leaves   CloudTrail events
  does not touch the worker runtime, its role, jobs or files, and calls no model
Time       10 to 20 minutes, most of it until the runtime is ready
Cost       under 0.50 USD: at most 3 sessions x 15 minutes x (2 vCPU + 8 GB) at 0.1276 USD per
           vCPU-hour and 0.0169 USD per GB-hour is 0.30 USD (list price for ARM, 2026-12);
           S3 requests and logs are below a cent
Needs      iam: CreateRole, PutRolePolicy, DeleteRolePolicy, DeleteRole, GetRole, PassRole,
           TagRole on lp-sandbox-check-*; bedrock-agentcore: Create/Get/List/DeleteAgentRuntime,
           GetAgentRuntimeEndpoint, InvokeAgentRuntime, InvokeAgentRuntimeForUser,
           InvokeAgentRuntimeCommand, StopRuntimeSession; s3: Put/Get/DeleteObject on the
           artifacts bucket; logs: DescribeLogStreams, DeleteLogGroup; sts: GetCallerIdentity"""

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
        self.objects: set[str] = set()
        self.runtime: dict = {}
        self.wrong: list[str] = []

    # ── what is reported ──

    def result(self, what: str, found: object, expected: object) -> None:
        right = found == expected
        print(f"{'OK   ' if right else 'WRONG'} {what}: {found}"
              + ("" if right else f" (expected {expected})"), flush=True)
        if not right:
            self.wrong.append(what)

    # ── resources ──

    def session_id(self) -> str:
        session = f"lp-sandbox-check-{self.id}-{uuid.uuid4().hex}"
        self.sessions.append(session)
        self.objects |= {f"{self.prefix}/{session}/{name}"
                         for name in ("probe", "started.json", "result.json")}
        return session

    def role(self, kind: str, trust: dict, policy: dict) -> str:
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
                      f"{ws.resources['ecr_repo']}")
        worker_role = self.role(
            "worker",
            workspace_iam.service_trust_policy("bedrock-agentcore.amazonaws.com", ws.account_id),
            workspace_iam.skill_lab_worker_role_policy(
                self.bucket, repository, ws.account_id, ws.region,
                exec_prefix=self.prefix, runtime_name=self.name))
        print("roles and runtime are being created", flush=True)
        created = retry_iam_propagation(lambda: rt.create_container_runtime(
            control, runtime_name=self.name, container_uri=image, role_arn=worker_role,
            environment=infra.worker_runtime_environment(ws.region),
            lifecycle={"idleRuntimeSessionTimeout": 300, "maxLifetime": 900},
            platform_version="V2"), print)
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
        print("\nA. what the credentials in a sandbox reach", flush=True)
        session, other = self.session_id(), self.session_id()
        theirs = f"{self.prefix}/{other}/theirs"
        self.objects.add(theirs)
        self.s3.put_object(Bucket=self.bucket, Key=theirs, Body=b"theirs")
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
        print("\nB. another agent that knows the session id", flush=True)
        session = self.session_id()
        look = "ls -d /tmp/exec/* /mnt/workspace/exec/* 2>/dev/null; true"
        self.result("a new sandbox is empty", self.command(session, look).strip(), "")
        self.until(lambda: isinstance(self.invoke(session, self.task(session), agent=True), dict),
                   True)
        joined = session in self.command(session, look)
        print("NOTE  without the Deny, the other agent "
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
        print("\nC. the log of a worker that may not list log streams", flush=True)
        session = self.sessions[0]

        def seen() -> bool:
            streams = self.ws.client("logs").describe_log_streams(
                logGroupName=self.log_group, orderBy="LastEventTime", descending=True, limit=50)
            return any(session in s["logStreamName"] and s.get("lastEventTimestamp")
                       for s in streams["logStreams"])

        self.result("the session has a log stream with lines", self.until(seen, True), True)

    # ── the end ──

    def cleanup(self) -> bool:
        """Delete what this check created. Every name has its id in it."""
        from app.services.agentcore import runtime as rt
        from app.services.agentcore.client import control_client, data_client

        print("\ndeleting what was created", flush=True)
        control = control_client(self.ws)
        left: list[str] = []

        def delete(what: str, call) -> None:
            try:
                call()
            except Exception as exc:  # noqa: BLE001 — reported
                if not any(gone in f"{type(exc).__name__}{exc}" for gone in (
                        "NoSuchEntity", "NoSuchKey", "ResourceNotFound")):
                    left.append(f"{what} ({type(exc).__name__}: {exc})")

        if not self.runtime:
            with contextlib.suppress(StopIteration):
                self.runtime = next(r for r in rt.list_runtimes(control)
                                    if r.get("agentRuntimeName") == self.name)
        if self.runtime:
            for session in self.sessions:
                with contextlib.suppress(Exception):  # they end with the runtime
                    data_client(self.ws).stop_runtime_session(
                        agentRuntimeArn=self.runtime["agentRuntimeArn"],
                        runtimeSessionId=session, qualifier="DEFAULT")
            delete(f"runtime {self.name}",
                   lambda: rt.delete_runtime(control, self.runtime["agentRuntimeId"]))
            delete(f"log group {self.log_group}",
                   lambda: self.ws.client("logs").delete_log_group(logGroupName=self.log_group))
        for key in sorted(self.objects):
            delete(f"s3://{self.bucket}/{key}",
                   lambda key=key: self.s3.delete_object(Bucket=self.bucket, Key=key))
        for role in self.roles.values():
            delete(f"policy of role {role}",
                   lambda role=role: self.iam.delete_role_policy(RoleName=role, PolicyName="check"))
            delete(f"role {role}", lambda role=role: self.iam.delete_role(RoleName=role))
        for item in left:
            print(f"LEFT BEHIND: {item}")
        if left:
            print(f"try again with --cleanup {self.id}; objects under {self.prefix}/ expire after "
                  "seven days")
        return not left

    def run(self) -> bool:
        """Whether everything was as expected and is deleted again."""
        print(f"check id: {self.id}", flush=True)
        try:
            self.create()
            self.own_files_only()
            self.other_agents()
            self.log_arrives()
        finally:
            clean = self.cleanup()
        print("\n" + (f"WRONG: {'; '.join(self.wrong)}" if self.wrong else "all as expected"))
        return clean and not self.wrong


def _stop(number: int, _frame: object) -> None:
    raise SystemExit(f"stopped by {signal.Signals(number).name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workspace", metavar="ID", default="default")
    parser.add_argument("--account", metavar="ID", help="the account it may run in")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--run", action="store_true", help="create resources and check (AWS)")
    action.add_argument("--cleanup", metavar="CHECK_ID", help="delete what a check left behind")
    args = parser.parse_args(argv)
    if not args.run and not args.cleanup:
        print(PLAN)
        return 0

    from app.services.workspace import context_for_workspace

    workspace = context_for_workspace(args.workspace)
    account = workspace.client("sts").get_caller_identity()["Account"]
    if args.account != account:
        print("--account is not the account of these credentials; nothing was done",
              file=sys.stderr)
        return 2
    if args.cleanup:
        if not args.cleanup.isalnum():
            parser.error("a check id has only letters and digits")
        return 0 if Check(workspace, args.cleanup).cleanup() else 1
    for number in (signal.SIGTERM, signal.SIGHUP):  # also then delete what was created
        signal.signal(number, _stop)
    return 0 if Check(workspace, uuid.uuid4().hex[:8]).run() else 1


if __name__ == "__main__":
    sys.exit(main())
