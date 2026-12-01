#!/usr/bin/env python3
"""Live probes for AgentCore Runtime V2 ``cpuConfigurations`` (x86_64) — REAL AWS.

Settles what the devguide (runtime-how-it-works § CPU architecture) leaves open before
the platform offers an X86_64 CPU architecture for BYOC agents. Talks to the control
plane directly with throwaway resources; the agent is a stdlib HTTP server (no model,
no native code) so one zip runs on either architecture.

    X1  V2 + X86_64 zip create → READY; GetAgentRuntime echo; what the session reports
        (machine, glibc, OS) — the manylinux target for x86 code zips
    X2  V2 with cpuConfigurations omitted → what GetAgentRuntime reports (absent or ARM64)
    X3  UpdateAgentRuntime of the X1 runtime WITHOUT cpuConfigurations → kept or reset?
    X4  UpdateAgentRuntime of the X1 runtime with ARM64 → the exact refusal
    X5  UpdateAgentRuntime of the X2 runtime echoing ARM64 (same value) → accepted?
    X6  V1 + X86_64 create → the exact refusal
    X7  UpdateAgentRuntime of the X1 runtime to platformVersion V1 → refusal?
    X8  an arm64-only container image on an X86_64 runtime → create / READY / invoke error
        (only with --arm-image <ecr uri>)

Run:  cd backend && uv run python scripts/probe_runtime_x86.py \\
          --account 123456789012 --region us-west-2 [--probe X1 ...] \\
          [--arm-image 1234.dkr.ecr.us-west-2.amazonaws.com/launchpad-agents:tag] \\
          [--out probe-x86.md] [--keep]

Everything it creates is named ``launchpad-probe-x86-*`` / ``probe_x86_*``, tagged
``launchpad:probe=x86``, and deleted in ``finally`` (``--keep`` skips that), log groups
included. Not run by the test suite.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
import traceback
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from botocore.exceptions import ClientError  # noqa: E402

from app.services.agentcore import runtime as rt  # noqa: E402
from app.services.agentcore.client import control_client, data_client  # noqa: E402
from app.services.workspace import WorkspaceContext  # noqa: E402

ALL_PROBES = ("X1", "X2", "X3", "X4", "X5", "X6", "X7", "X8")
TAGS = {"launchpad:probe": "x86"}
X86 = [{"architecture": "X86_64"}]
ARM = [{"architecture": "ARM64"}]

AGENT_MAIN = r'''
import json, os, platform
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def facts():
    osr = {}
    try:
        with open("/etc/os-release") as fh:
            for line in fh:
                k, _, v = line.strip().partition("=")
                if k in ("PRETTY_NAME", "VERSION_ID"):
                    osr[k] = v.strip('"')
    except OSError:
        pass
    return {"machine": platform.machine(), "libc": list(platform.libc_ver()),
            "python": platform.python_version(), "os": osr,
            "probe_env": os.environ.get("PROBE_REV")}


class H(BaseHTTPRequestHandler):
    def _send(self, payload):
        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send({"status": "Healthy"})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send(facts())

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
'''


def log(msg: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S} {msg}", flush=True)


def _code(exc: BaseException) -> str:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return f"{err.get('Code')} (HTTP {status}): {err.get('Message')}"
    return f"{type(exc).__name__}: {exc}"


def session_id() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex


def build_zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("main.py", AGENT_MAIN)
    return buf.getvalue()


class Probe:
    def __init__(self, ws: WorkspaceContext, args: argparse.Namespace) -> None:
        self.ws, self.args = ws, args
        self.suffix = uuid.uuid4().hex[:8]
        self.bucket = f"launchpad-probe-x86-{ws.account_id}-{self.suffix}"
        self.control = control_client(ws)
        self.data = data_client(ws, read_timeout=120)
        self.s3 = ws.client("s3")
        self.iam = ws.client("iam")
        self.logs = ws.client("logs")
        self.runtimes: dict[str, str] = {}  # tag → runtime id
        self.names: list[str] = []
        self.role_name = f"launchpad-probe-x86-{self.suffix}"
        self.results: list[dict[str, Any]] = []
        self.code_key = "code/probe.zip"

    def record(self, probe: str, verdict: str, detail: str, **extra: Any) -> None:
        self.results.append({"probe": probe, "verdict": verdict, "detail": detail, **extra})
        log(f"{probe}: {verdict} — {detail}")

    # ── shared resources ─────────────────────────────────────────────────────

    def setup(self) -> None:
        params: dict[str, Any] = {"Bucket": self.bucket}
        if self.ws.region != "us-east-1":
            params["CreateBucketConfiguration"] = {"LocationConstraint": self.ws.region}
        self.s3.create_bucket(**params)
        self.s3.put_bucket_tagging(Bucket=self.bucket, Tagging={
            "TagSet": [{"Key": k, "Value": v} for k, v in TAGS.items()]})
        self.s3.put_object(Bucket=self.bucket, Key=self.code_key, Body=build_zip())
        trust = {"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
            "Action": "sts:AssumeRole",
            "Condition": {"StringEquals": {"aws:SourceAccount": self.ws.account_id}}}]}
        self.role_arn = self.iam.create_role(
            RoleName=self.role_name, AssumeRolePolicyDocument=json.dumps(trust),
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()])["Role"]["Arn"]
        policy = {"Version": "2012-10-17", "Statement": [
            {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream",
                                           "logs:PutLogEvents", "logs:DescribeLogStreams"],
             "Resource": "*"},
            {"Effect": "Allow", "Action": "s3:GetObject",
             "Resource": f"arn:aws:s3:::{self.bucket}/{self.code_key}"},
            {"Effect": "Allow", "Action": "ecr:GetAuthorizationToken", "Resource": "*"},
            {"Effect": "Allow", "Action": ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
             "Resource": f"arn:aws:ecr:{self.ws.region}:{self.ws.account_id}:repository/*"},
        ]}
        self.iam.put_role_policy(RoleName=self.role_name, PolicyName="probe",
                                 PolicyDocument=json.dumps(policy))
        log(f"bucket {self.bucket}, role {self.role_name}")
        time.sleep(15)  # nosemgrep: arbitrary-sleep — IAM propagation before CreateAgentRuntime

    def _artifact(self, image: str | None = None) -> dict[str, Any]:
        if image:
            return {"containerConfiguration": {"containerUri": image}}
        return {"codeConfiguration": {
            "code": {"s3": {"bucket": self.bucket, "prefix": self.code_key}},
            "runtime": "PYTHON_3_13", "entryPoint": ["main.py"]}}

    def create(self, tag: str, *, platform: str = "V2", cpu: list[dict] | None = None,
               image: str | None = None) -> str:
        name = f"probe_x86_{tag}_{self.suffix}"
        params: dict[str, Any] = {
            "agentRuntimeName": name, "agentRuntimeArtifact": self._artifact(image),
            "roleArn": self.role_arn, "networkConfiguration": {"networkMode": "PUBLIC"},
            "protocolConfiguration": {"serverProtocol": "HTTP"},
            "platformVersion": platform, "tags": TAGS,
            "environmentVariables": {"PROBE_REV": "1"},
        }
        if cpu is not None:
            params["cpuConfigurations"] = cpu
        self.names.append(name)
        runtime_id = self.control.create_agent_runtime(**params)["agentRuntimeId"]
        self.runtimes[tag] = runtime_id
        return runtime_id

    def update(self, runtime_id: str, *, rev: str, cpu: list[dict] | None = None,
               platform: str | None = None, image: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {
            "agentRuntimeId": runtime_id, "agentRuntimeArtifact": self._artifact(image),
            "roleArn": self.role_arn, "networkConfiguration": {"networkMode": "PUBLIC"},
            "protocolConfiguration": {"serverProtocol": "HTTP"},
            "environmentVariables": {"PROBE_REV": rev},
        }
        if cpu is not None:
            params["cpuConfigurations"] = cpu
        if platform is not None:
            params["platformVersion"] = platform
        return self.control.update_agent_runtime(**params)

    def ready(self, runtime_id: str) -> dict[str, Any]:
        return rt.wait_runtime_ready(self.control, runtime_id, timeout_s=self.args.timeout,
                                     on_status=lambda s: log(f"  {runtime_id}: {s}"))

    def get(self, runtime_id: str) -> dict[str, Any]:
        return self.control.get_agent_runtime(agentRuntimeId=runtime_id)

    def call(self, runtime_id: str) -> dict[str, Any]:
        arn = self.get(runtime_id)["agentRuntimeArn"]
        try:
            res = self.data.invoke_agent_runtime(
                agentRuntimeArn=arn, runtimeSessionId=session_id(), qualifier="DEFAULT",
                contentType="application/json", accept="application/json", payload=b"{}")
            return json.loads(res["response"].read() or b"{}")
        except ClientError as exc:
            return {"aws_error": _code(exc)}

    def _ensure(self, tag: str, **kwargs: Any) -> str:
        if tag not in self.runtimes:
            self.create(tag, **kwargs)
            self.ready(self.runtimes[tag])
        return self.runtimes[tag]

    # ── probes ───────────────────────────────────────────────────────────────

    def x1(self) -> None:
        rid = self._ensure("x1", cpu=X86)
        detail = self.get(rid)
        facts = self.call(rid)
        ok = facts.get("machine") == "x86_64"
        self.record("X1", "PASS" if ok else "FAIL",
                    f"get cpuConfigurations={detail.get('cpuConfigurations')!r} "
                    f"platform={detail.get('platformVersion')} session={facts}")

    def x2(self) -> None:
        rid = self._ensure("x2")
        detail = self.get(rid)
        facts = self.call(rid)
        self.record("X2", "INFO",
                    f"omitted → get cpuConfigurations={detail.get('cpuConfigurations')!r} "
                    f"session machine={facts.get('machine')} libc={facts.get('libc')} "
                    f"os={facts.get('os')}")

    def x3(self) -> None:
        rid = self._ensure("x1", cpu=X86)
        self.update(rid, rev="3")
        self.ready(rid)
        detail = self.get(rid)
        facts = self.call(rid)
        kept = facts.get("machine") == "x86_64"
        self.record("X3", "KEPT" if kept else "RESET",
                    f"update without cpuConfigurations → get cpuConfigurations="
                    f"{detail.get('cpuConfigurations')!r} "
                    f"version={detail.get('agentRuntimeVersion')} "
                    f"session machine={facts.get('machine')} rev={facts.get('probe_env')}")

    def x4(self) -> None:
        rid = self._ensure("x1", cpu=X86)
        try:
            self.update(rid, rev="4", cpu=ARM)
        except ClientError as exc:
            self.record("X4", "REFUSED", _code(exc))
            return
        detail = self.ready(rid)
        cpu = self.get(rid).get("cpuConfigurations")
        self.record("X4", "ACCEPTED", f"cpuConfigurations={cpu!r} "
                    f"status={detail.get('status')} session={self.call(rid)}")

    def x5(self) -> None:
        rid = self._ensure("x2")
        try:
            self.update(rid, rev="5", cpu=ARM)
        except ClientError as exc:
            self.record("X5", "REFUSED", _code(exc))
            return
        self.ready(rid)
        self.record("X5", "ACCEPTED",
                    f"cpuConfigurations={self.get(rid).get('cpuConfigurations')!r}")

    def x6(self) -> None:
        try:
            rid = self.create("x6", platform="V1", cpu=X86)
        except ClientError as exc:
            self.record("X6", "REFUSED", _code(exc))
            return
        try:
            detail = self.ready(rid)
            self.record("X6", "ACCEPTED", f"status={detail.get('status')}")
        except Exception as exc:  # noqa: BLE001
            self.record("X6", "FAILED_ASYNC", _code(exc))

    def x7(self) -> None:
        rid = self._ensure("x1", cpu=X86)
        try:
            self.update(rid, rev="7", platform="V1")
        except ClientError as exc:
            self.record("X7", "REFUSED", _code(exc))
            return
        try:
            detail = self.ready(rid)
            self.record("X7", "ACCEPTED", f"status={detail.get('status')} "
                        f"platform={self.get(rid).get('platformVersion')}")
        except Exception as exc:  # noqa: BLE001
            self.record("X7", "FAILED_ASYNC", _code(exc))

    def x8(self) -> None:
        if not self.args.arm_image:
            self.record("X8", "SKIPPED", "no --arm-image")
            return
        try:
            rid = self.create("x8", cpu=X86, image=self.args.arm_image)
        except ClientError as exc:
            self.record("X8", "REFUSED_AT_CREATE", _code(exc))
            return
        try:
            detail = self.ready(rid)
        except Exception as exc:  # noqa: BLE001
            self.record("X8", "FAILED_ASYNC", f"{_code(exc)} reason="
                        f"{self.get(rid).get('failureReason')!r}")
            return
        self.record("X8", "READY_THEN_INVOKE", f"status={detail.get('status')} "
                    f"invoke={self.call(rid)}")

    # ── cleanup / report ─────────────────────────────────────────────────────

    def cleanup(self) -> None:
        if self.args.keep:
            log(f"--keep: leaving runtimes {self.runtimes}, role {self.role_name}, "
                f"bucket {self.bucket}")
            return
        for tag, rid in self.runtimes.items():
            self._safe(f"runtime {tag}", lambda r=rid: self.control.delete_agent_runtime(
                agentRuntimeId=r))
        self._wait_gone()
        self._safe("role", self._delete_role)
        self._safe("bucket", self._delete_bucket)
        for name in self.names:
            self._safe(f"log groups {name}", lambda n=name: self._delete_logs(n))

    def _safe(self, what: str, fn: Any) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — keep cleaning up
            log(f"cleanup of {what} failed: {_code(exc)}")

    def _wait_gone(self, timeout_s: int = 300) -> None:
        deadline = time.monotonic() + timeout_s
        pending = set(self.runtimes.values())
        while pending and time.monotonic() < deadline:
            for rid in sorted(pending):
                try:
                    self.get(rid)
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                        pending.discard(rid)
            if pending:
                time.sleep(10)  # nosemgrep: arbitrary-sleep — polling a deletion
        if pending:
            log(f"runtimes still deleting after {timeout_s}s: {sorted(pending)}")

    def _delete_role(self) -> None:
        for name in self.iam.list_role_policies(RoleName=self.role_name)["PolicyNames"]:
            self.iam.delete_role_policy(RoleName=self.role_name, PolicyName=name)
        self.iam.delete_role(RoleName=self.role_name)

    def _delete_bucket(self) -> None:
        for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=self.bucket):
            keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
            if keys:
                self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})
        self.s3.delete_bucket(Bucket=self.bucket)

    def _delete_logs(self, name: str) -> None:
        prefix = f"/aws/bedrock-agentcore/runtimes/{name}-"
        for page in self.logs.get_paginator("describe_log_groups").paginate(
                logGroupNamePrefix=prefix):
            for group in page.get("logGroups", []):
                self.logs.delete_log_group(logGroupName=group["logGroupName"])

    def report(self) -> str:
        lines = [
            "# Runtime x86_64 (cpuConfigurations) probe results", "",
            f"- date: {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
            f"- account/region: {self.ws.account_id} / {self.ws.region}",
            f"- suffix: {self.suffix}", "",
            "| Probe | Verdict | Detail |", "|---|---|---|",
        ]
        for r in self.results:
            detail = r["detail"].replace("|", "\\|").replace("\n", " ")[:700]
            lines.append(f"| {r['probe']} | {r['verdict']} | {detail} |")
        return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--probe", action="append", choices=ALL_PROBES)
    parser.add_argument("--arm-image")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--out")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    ws = WorkspaceContext(account_id=args.account, region=args.region)
    probe = Probe(ws, args)
    try:
        probe.setup()
        for name in args.probe or list(ALL_PROBES):
            try:
                getattr(probe, name.lower())()
            except Exception as exc:  # noqa: BLE001 — one probe failing must not stop the rest
                probe.record(name, "ERROR", f"{_code(exc)}\n{traceback.format_exc()[-400:]}")
    finally:
        probe.cleanup()
        text = probe.report()
        if args.out:
            Path(args.out).write_text(text)
            log(f"wrote {args.out}")
        print(text)
    return 0 if all(r["verdict"] not in ("FAIL", "ERROR") for r in probe.results) else 1


if __name__ == "__main__":
    sys.exit(main())
