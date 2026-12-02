#!/usr/bin/env python3
"""Live probes for AgentCore Runtime **endpoint mounts** — REAL AWS, throwaway resources.

An *endpoint mount* is an S3 Files or EFS access point mounted through the service's
regional endpoint from a PUBLIC, platform-version V2 agent (AgentCore Preview,
2026-11; devguide runtime-filesystem-configurations "PUBLIC mount flow"). A *VPC
mount* reaches the same access point through mount targets from an agent in a VPC.
This script settles what the devguide leaves open before the platform offers endpoint
mounts. It talks to the control plane directly. The agent is a stdlib HTTP server (no
model), and every file operation runs through InvokeAgentRuntimeCommand (no shell, so
each command is wrapped in ``sh -c``).

    A1  V2 + PUBLIC + EFS access point (file system has NO mount target), the execution
        role carrying the endpoint actions: read + write at the mount path
    A2  the same with an S3 Files access point (NO mount target): read + write, and
        the written file reaches the backing bucket
    A3  A1/A2 with today's VPC-mount statements only (no CreateMountSession, no
        ``*-endpoint:Client*``) → the exact failure text, per kind
    A4  the endpoint actions without any ClientWrite → mount works, writes fail?
    A6  A3 through InvokeAgentRuntime (A3's InvokeAgentRuntimeCommand only answers a
        409 "Session operation in progress" after ~3 min): the invoke's error text
    A5  (only when A1/A2 fail) the same mount after a mount target is created in the
        default VPC → does an endpoint mount need a mount target after all?
    C   Harness, PUBLIC environment, EFS + S3 Files access points → accepted? backing
        runtime READY with both entries? the harness's shell writes through them?
    D1  platformVersion V1 + PUBLIC + EFS access point → the exact refusal
    D2  no platformVersion (AWS default) + PUBLIC + EFS access point → refusal or V2?

Run:  cd backend && uv run python scripts/probe_endpoint_mounts.py \\
          --account 434444145045 --region us-west-2 \\
          --sync-role arn:aws:iam::434444145045:role/launchpad-s3files-sync \\
          [--probe A1 --probe C ...] [--out /tmp/endpoint-mounts.md] [--keep]

Everything it creates is named ``launchpad-probe-epm-*`` / ``probe_epm_*`` (the S3 Files
backing bucket ``launchpad-s3files-<account>-epm<suffix>``, the only prefix the shared
sync role reaches), tagged ``launchpad:probe=epm``, and deleted in ``finally`` together
with the runtimes' log groups (``--keep`` skips that). Not run by the test suite.
"""

from __future__ import annotations

import argparse
import io
import json
import shlex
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

from app.services.agentcore import harness as hc  # noqa: E402
from app.services.agentcore import runtime as rt  # noqa: E402
from app.services.agentcore.client import control_client, data_client  # noqa: E402
from app.services.workspace import WorkspaceContext  # noqa: E402

ALL_PROBES = ("A1", "A2", "A3", "A4", "A5", "A6", "C", "D1", "D2")
TAGS = {"launchpad:probe": "epm"}
EFS_MOUNT, S3F_MOUNT = "/mnt/efs", "/mnt/s3f"

AGENT_MAIN = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class H(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self._send(200, {"status": "Healthy"})

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._send(200, {"ok": True})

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
        self.code_bucket = f"launchpad-probe-epm-{ws.account_id}-{self.suffix}"
        self.s3f_bucket = f"launchpad-s3files-{ws.account_id}-epm{self.suffix}"
        self.control = control_client(ws)
        self.data = data_client(ws, read_timeout=180)
        self.s3 = ws.client("s3")
        self.iam = ws.client("iam")
        self.efs = ws.client("efs")
        self.s3files = ws.client("s3files")
        self.ec2 = ws.client("ec2")
        self.runtimes: list[str] = []
        self.harnesses: list[str] = []
        self.roles: list[str] = []
        self.mount_targets: list[tuple[str, str]] = []  # (kind, id)
        self.security_groups: list[str] = []
        self.results: list[dict[str, Any]] = []
        self.code_key = "code/probe.zip"
        self.efs_fs = self.efs_ap = self.s3f_fs = self.s3f_ap = ""

    # ── bookkeeping ──────────────────────────────────────────────────────────

    def record(self, probe: str, verdict: str, detail: str, **extra: Any) -> None:
        self.results.append({"probe": probe, "verdict": verdict, "detail": detail, **extra})
        log(f"{probe}: {verdict} — {detail[:400]}")

    # ── shared resources ─────────────────────────────────────────────────────

    def _bucket(self, name: str, versioned: bool = False) -> None:
        params: dict[str, Any] = {"Bucket": name}
        if self.ws.region != "us-east-1":
            params["CreateBucketConfiguration"] = {"LocationConstraint": self.ws.region}
        self.s3.create_bucket(**params)
        self.s3.put_public_access_block(Bucket=name, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
        if versioned:
            self.s3.put_bucket_versioning(Bucket=name,
                                          VersioningConfiguration={"Status": "Enabled"})
        self.s3.put_bucket_tagging(Bucket=name, Tagging={
            "TagSet": [{"Key": k, "Value": v} for k, v in TAGS.items()]})
        log(f"bucket {name}")

    def setup(self) -> None:
        self._bucket(self.code_bucket)
        self.s3.put_object(Bucket=self.code_bucket, Key=self.code_key, Body=build_zip())
        # EFS: a file system with no mount target, and an access point that owns /data
        fs = self.efs.create_file_system(
            CreationToken=f"probe-epm-{self.suffix}", Encrypted=True,
            Tags=[{"Key": "Name", "Value": f"launchpad-probe-epm-{self.suffix}"},
                  *({"Key": k, "Value": v} for k, v in TAGS.items())])
        self.efs_fs = fs["FileSystemId"]
        log(f"efs {self.efs_fs}")
        self._wait("efs available", lambda: self.efs.describe_file_systems(
            FileSystemId=self.efs_fs)["FileSystems"][0]["LifeCycleState"] == "available")
        ap = self.efs.create_access_point(
            FileSystemId=self.efs_fs, PosixUser={"Uid": 1000, "Gid": 1000},
            RootDirectory={"Path": "/data", "CreationInfo": {
                "OwnerUid": 1000, "OwnerGid": 1000, "Permissions": "755"}},
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()])
        self.efs_ap = ap["AccessPointArn"]
        self._wait("efs access point", lambda: self.efs.describe_access_points(
            AccessPointId=ap["AccessPointId"])["AccessPoints"][0]["LifeCycleState"]
            == "available")
        log(f"efs access point {self.efs_ap}")
        # S3 Files: an EMPTY versioned bucket (a pre-seeded one makes /data root-owned)
        self._bucket(self.s3f_bucket, versioned=True)
        sfs = self.s3files.create_file_system(
            bucket=f"arn:{self.ws.partition}:s3:::{self.s3f_bucket}",
            roleArn=self.args.sync_role,
            tags=[{"key": "Name", "value": f"launchpad-probe-epm-{self.suffix}"},
                  *({"key": k, "value": v} for k, v in TAGS.items())])
        self.s3f_fs, self.s3f_fs_arn = sfs["fileSystemId"], sfs["fileSystemArn"]
        log(f"s3files {self.s3f_fs}")
        self._wait("s3files available", lambda: self.s3files.get_file_system(
            fileSystemId=self.s3f_fs).get("status") == "available")
        sap = self.s3files.create_access_point(
            fileSystemId=self.s3f_fs, posixUser={"uid": 1000, "gid": 1000},
            rootDirectory={"path": "/data", "creationPermissions": {
                "ownerUid": 1000, "ownerGid": 1000, "permissions": "755"}},
            tags=[{"key": k, "value": v} for k, v in TAGS.items()])
        self.s3f_ap = sap["accessPointArn"]
        self._wait("s3files access point", lambda: self.s3files.get_access_point(
            accessPointId=sap["accessPointId"]).get("status") == "available")
        log(f"s3files access point {self.s3f_ap}")
        self.full_role = self.role("full", self.policy(endpoint=True, write=True))
        self.vpc_role = self.role("vpconly", self.policy(endpoint=False, write=True))
        self.ro_role = self.role("ro", self.policy(endpoint=True, write=False))
        time.sleep(15)  # nosemgrep: arbitrary-sleep — IAM propagation before CreateAgentRuntime

    def _wait(self, what: str, probe: Any, timeout: float = 600) -> None:
        deadline = time.monotonic() + timeout
        while not probe():
            if time.monotonic() > deadline:
                raise TimeoutError(f"{what} not reached in {timeout}s")
            time.sleep(5)  # nosemgrep: arbitrary-sleep — polling AWS state

    def _trust(self) -> dict[str, Any]:
        return {"Version": "2012-10-17", "Statement": [{
            "Effect": "Allow", "Principal": {"Service": "bedrock-agentcore.amazonaws.com"},
            "Action": "sts:AssumeRole",
            "Condition": {"StringEquals": {"aws:SourceAccount": self.ws.account_id}}}]}

    def policy(self, *, endpoint: bool, write: bool) -> dict[str, Any]:
        """The VPC-mount statements Launchpad grants today (`storage_iam_statements`:
        client actions on the file system conditioned on the access point ARN), plus —
        with ``endpoint`` — the endpoint-mount additions in the same shape: the
        ``*-endpoint`` client actions next to their twins and an unconditioned
        CreateMountSession on the file system (the EFS doc: the network-path keys do not
        apply to CreateMountSession)."""
        efs_fs_arn = (f"arn:{self.ws.partition}:elasticfilesystem:{self.ws.region}:"
                      f"{self.ws.account_id}:file-system/{self.efs_fs}")
        s3f = ["s3files:ClientMount", *(["s3files:ClientWrite"] if write else [])]
        efs = ["elasticfilesystem:ClientMount",
               *(["elasticfilesystem:ClientWrite"] if write else [])]
        if endpoint:
            s3f += [a.replace("s3files:", "s3files-endpoint:") for a in s3f]
            efs += [a.replace("elasticfilesystem:", "elasticfilesystem-endpoint:") for a in efs]
        statements: list[dict[str, Any]] = [
            {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream",
                                           "logs:PutLogEvents", "logs:DescribeLogStreams"],
             "Resource": "*"},
            {"Effect": "Allow", "Action": ["bedrock:InvokeModel",
                                           "bedrock:InvokeModelWithResponseStream"],
             "Resource": "*"},
            # the Harness (probe C) keeps its conversation in a memory of its own
            {"Effect": "Allow", "Action": ["bedrock-agentcore:CreateEvent",
                                           "bedrock-agentcore:GetEvent",
                                           "bedrock-agentcore:ListEvents",
                                           "bedrock-agentcore:ListSessions",
                                           "bedrock-agentcore:RetrieveMemoryRecords",
                                           "bedrock-agentcore:ListMemoryRecords"],
             "Resource": f"arn:aws:bedrock-agentcore:{self.ws.region}:"
                         f"{self.ws.account_id}:memory/*"},
            {"Effect": "Allow", "Action": ["s3:GetObject"],
             "Resource": f"arn:aws:s3:::{self.code_bucket}/{self.code_key}"},
            {"Effect": "Allow", "Action": s3f, "Resource": [self.s3f_fs_arn],
             "Condition": {"ArnEquals": {"s3files:AccessPointArn": [self.s3f_ap]}}},
            {"Effect": "Allow", "Action": ["s3files:GetAccessPoint"], "Resource": [self.s3f_ap]},
            {"Effect": "Allow", "Action": ["s3files:ListMountTargets"],
             "Resource": [self.s3f_fs_arn]},
            {"Effect": "Allow", "Action": efs, "Resource": "*",
             "Condition": {"ArnEquals": {"elasticfilesystem:AccessPointArn": [self.efs_ap]}}},
            {"Effect": "Allow", "Action": ["elasticfilesystem:DescribeAccessPoints"],
             "Resource": "*"},
        ]
        if endpoint:
            statements += [
                {"Effect": "Allow", "Action": ["s3files:CreateMountSession"],
                 "Resource": [self.s3f_fs_arn]},
                {"Effect": "Allow", "Action": ["elasticfilesystem:CreateMountSession"],
                 "Resource": [efs_fs_arn]},
            ]
        return {"Version": "2012-10-17", "Statement": statements}

    def role(self, name: str, policy: dict[str, Any]) -> str:
        role_name = f"launchpad-probe-epm-{name}-{self.suffix}"
        arn = self.iam.create_role(
            RoleName=role_name, AssumeRolePolicyDocument=json.dumps(self._trust()),
            Tags=[{"Key": k, "Value": v} for k, v in TAGS.items()])["Role"]["Arn"]
        self.roles.append(role_name)
        self.iam.put_role_policy(RoleName=role_name, PolicyName="probe",
                                 PolicyDocument=json.dumps(policy))
        return arn

    # ── runtimes ─────────────────────────────────────────────────────────────

    def efs_entry(self) -> dict[str, Any]:
        return {"efsAccessPoint": {"accessPointArn": self.efs_ap, "mountPath": EFS_MOUNT}}

    def s3f_entry(self) -> dict[str, Any]:
        return {"s3FilesAccessPoint": {"accessPointArn": self.s3f_ap, "mountPath": S3F_MOUNT}}

    def create_runtime(self, tag: str, mounts: list[dict[str, Any]], *, role: str,
                       platform: str | None = "V2") -> str:
        name = f"probe_epm_{tag}_{self.suffix}"
        params: dict[str, Any] = {
            "agentRuntimeName": name,
            "agentRuntimeArtifact": {"codeConfiguration": {
                "code": {"s3": {"bucket": self.code_bucket, "prefix": self.code_key}},
                "runtime": "PYTHON_3_13", "entryPoint": ["main.py"]}},
            "roleArn": role,
            "networkConfiguration": {"networkMode": "PUBLIC"},
            "protocolConfiguration": {"serverProtocol": "HTTP"},
            "filesystemConfigurations": mounts,
            "tags": TAGS,
        }
        if platform:
            params["platformVersion"] = platform
        runtime_id = self.control.create_agent_runtime(**params)["agentRuntimeId"]
        self.runtimes.append(runtime_id)
        return runtime_id

    def ready(self, runtime_id: str) -> dict[str, Any]:
        return rt.wait_runtime_ready(self.control, runtime_id, timeout_s=self.args.timeout,
                                     on_status=lambda s: log(f"  {runtime_id}: {s}"))

    def command(self, runtime_id: str, sid: str, script: str) -> dict[str, Any]:
        """``sh -c <script>`` inside the session → {exit, out} or {aws_error}."""
        arn = rt.get_runtime(self.control, runtime_id)["agentRuntimeArn"]
        try:
            res = self.data.invoke_agent_runtime_command(
                agentRuntimeArn=arn, runtimeSessionId=sid, qualifier="DEFAULT",
                body={"command": f"sh -c {shlex.quote(script)}", "timeout": 60})
        except ClientError as exc:
            return {"aws_error": _code(exc)}
        out, code = [], None
        for event in res["stream"]:
            chunk = event.get("chunk") or {}
            delta = chunk.get("contentDelta") or {}
            out += [delta.get("stdout") or "", delta.get("stderr") or ""]
            if "contentStop" in chunk:
                code = chunk["contentStop"].get("exitCode")
            for key, val in event.items():
                if key != "chunk":
                    out.append(f"[{key}] {val}")
        return {"exit": code, "out": "".join(out)[-1500:]}

    def rw(self, runtime_id: str, mount: str, token: str) -> dict[str, Any]:
        return self.command(runtime_id, session_id(), (
            f"id; grep ' {mount} ' /proc/mounts; ls -la {mount}; "
            f"echo {token} > {mount}/probe.txt; echo write_exit=$?; "
            f"cat {mount}/probe.txt"))

    def s3f_synced(self, key: str = "data/probe.txt", wait_s: int = 180) -> bool:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            try:
                self.s3.head_object(Bucket=self.s3f_bucket, Key=key)
                return True
            except ClientError:
                time.sleep(10)  # nosemgrep: arbitrary-sleep — S3 Files sync is async
        return False

    def _mount_verdict(self, res: dict[str, Any], token: str) -> str:
        if "aws_error" in res:
            return "MOUNT_FAILED"
        out = res.get("out", "")
        if token in out and "write_exit=0" in out:
            return "PASS"
        return "WRITE_FAILED" if "write_exit=" in out else "FAIL"

    # ── probes ───────────────────────────────────────────────────────────────

    def _rw_probe(self, name: str, tag: str, entry: dict[str, Any], mount: str,
                  role: str, *, synced: bool = False) -> str:
        try:
            rid = self.create_runtime(tag, [entry], role=role)
        except ClientError as exc:
            self.record(name, "REFUSED_AT_CREATE", _code(exc))
            return "REFUSED_AT_CREATE"
        try:
            detail = self.ready(rid)
        except (RuntimeError, TimeoutError) as exc:
            self.record(name, "FAILED_AFTER_CREATE", str(exc))
            return "FAILED_AFTER_CREATE"
        token = uuid.uuid4().hex[:12]
        res = self.rw(rid, mount, token)
        verdict = self._mount_verdict(res, token)
        extra: dict[str, Any] = {"platform": detail.get("platformVersion"),
                                 "network": detail.get("networkConfiguration"),
                                 "live_entries": detail.get("filesystemConfigurations")}
        if synced and verdict == "PASS":
            extra["bucket_object"] = self.s3f_synced()
        self.record(name, verdict, json.dumps(res)[:1200], **extra)
        return verdict

    def a1(self) -> None:
        self.a1_verdict = self._rw_probe("A1", "a1", self.efs_entry(), EFS_MOUNT,
                                         self.full_role)

    def a2(self) -> None:
        self.a2_verdict = self._rw_probe("A2", "a2", self.s3f_entry(), S3F_MOUNT,
                                         self.full_role, synced=True)

    def a3(self) -> None:
        self._rw_probe("A3-efs", "a3e", self.efs_entry(), EFS_MOUNT, self.vpc_role)
        self._rw_probe("A3-s3f", "a3s", self.s3f_entry(), S3F_MOUNT, self.vpc_role)

    def a4(self) -> None:
        self._rw_probe("A4-efs", "a4e", self.efs_entry(), EFS_MOUNT, self.ro_role)
        self._rw_probe("A4-s3f", "a4s", self.s3f_entry(), S3F_MOUNT, self.ro_role)

    def invoke(self, runtime_id: str) -> dict[str, Any]:
        """One InvokeAgentRuntime of the stdlib agent → {ok} or {aws_error}."""
        arn = rt.get_runtime(self.control, runtime_id)["agentRuntimeArn"]
        try:
            res = self.data.invoke_agent_runtime(
                agentRuntimeArn=arn, runtimeSessionId=session_id(), qualifier="DEFAULT",
                contentType="application/json", accept="application/json", payload=b"{}")
            return {"ok": True, "body": res["response"].read().decode()[:200]}
        except ClientError as exc:
            return {"ok": False, "aws_error": _code(exc)}

    def a6(self) -> None:
        for name, tag, entry in (("A6-efs", "a6e", self.efs_entry()),
                                 ("A6-s3f", "a6s", self.s3f_entry())):
            rid = self.create_runtime(tag, [entry], role=self.vpc_role)
            self.ready(rid)
            started = time.monotonic()
            res = self.invoke(rid)
            self.record(name, "PASS" if res.get("ok") else "MOUNT_FAILED",
                        f"{json.dumps(res)[:800]} after {time.monotonic() - started:.0f}s")

    def a5(self) -> None:
        failed = [k for k, v in (("efs", getattr(self, "a1_verdict", "PASS")),
                                 ("s3f", getattr(self, "a2_verdict", "PASS"))) if v != "PASS"]
        if not failed:
            self.record("A5", "SKIPPED", "A1 and A2 passed without a mount target")
            return
        vpc = self.ec2.describe_vpcs(
            Filters=[{"Name": "is-default", "Values": ["true"]}])["Vpcs"][0]["VpcId"]
        subnet = self.ec2.describe_subnets(Filters=[
            {"Name": "vpc-id", "Values": [vpc]},
            {"Name": "default-for-az", "Values": ["true"]}])["Subnets"][0]["SubnetId"]
        sg = self.ec2.create_security_group(
            GroupName=f"launchpad-probe-epm-{self.suffix}", VpcId=vpc,
            Description="probe endpoint mounts (no rules needed)")["GroupId"]
        self.security_groups.append(sg)
        if "efs" in failed:
            mt = self.efs.create_mount_target(FileSystemId=self.efs_fs, SubnetId=subnet,
                                              SecurityGroups=[sg])["MountTargetId"]
            self.mount_targets.append(("efs", mt))
            self._wait("efs mount target", lambda: self.efs.describe_mount_targets(
                MountTargetId=mt)["MountTargets"][0]["LifeCycleState"] == "available")
            self._rw_probe("A5-efs", "a5e", self.efs_entry(), EFS_MOUNT, self.full_role)
        if "s3f" in failed:
            mt = self.s3files.create_mount_target(fileSystemId=self.s3f_fs, subnetId=subnet,
                                                  securityGroups=[sg])["mountTargetId"]
            self.mount_targets.append(("s3f", mt))
            self._wait("s3files mount target", lambda: any(
                m.get("mountTargetId") == mt and m.get("status") == "available"
                for m in self.s3files.list_mount_targets(
                    fileSystemId=self.s3f_fs).get("mountTargets", [])))
            self._rw_probe("A5-s3f", "a5s", self.s3f_entry(), S3F_MOUNT, self.full_role,
                           synced=True)

    def c(self) -> None:
        params = {
            "harnessName": f"probe_epm_h_{self.suffix}", "executionRoleArn": self.full_role,
            "model": {"bedrockModelConfig": {"modelId": self.args.harness_model,
                                             "apiFormat": "converse_stream"}},
            "systemPrompt": [{"text": "You are a file-system probe. Use the shell tool "
                                      "and follow instructions exactly."}],
            "environment": {"agentCoreRuntimeEnvironment": {
                "networkConfiguration": {"networkMode": "PUBLIC"},
                "filesystemConfigurations": [self.efs_entry(), self.s3f_entry()]}},
            "allowedTools": ["shell", "file_operations"],
            "tags": TAGS,
        }
        try:
            res = hc.create_harness(self.control, params)
        except ClientError as exc:
            self.record("C", "REFUSED_AT_CREATE", _code(exc))
            return
        harness_id = str(res["harnessId"])
        self.harnesses.append(harness_id)
        try:
            live = hc.wait_harness_ready(self.control, harness_id, timeout_s=self.args.timeout)
        except (RuntimeError, TimeoutError) as exc:
            self.record("C", "FAILED_AFTER_CREATE", str(exc))
            return
        env = (live.get("environment") or {}).get("agentCoreRuntimeEnvironment") or {}
        backing: dict[str, Any] = {}
        if env.get("agentRuntimeId"):
            backing = rt.get_runtime(self.control, env["agentRuntimeId"])
        token = uuid.uuid4().hex[:12]
        try:
            answer = hc.invoke_harness_text(
                self.data, live["arn"],
                f"Run this exact shell command and reply with its output only: "
                f"echo {token} > {EFS_MOUNT}/h.txt && echo {token} > {S3F_MOUNT}/h.txt "
                f"&& cat {EFS_MOUNT}/h.txt {S3F_MOUNT}/h.txt")["text"]
        except Exception as exc:  # noqa: BLE001 — the probe reports every failure
            answer = f"invoke failed: {_code(exc)}"
        synced = self.s3f_synced("data/h.txt")
        ok = answer.count(token) >= 2 and synced
        self.record("C", "PASS" if ok else "FAIL",
                    f"answer={answer[:400]!r} s3files_object_synced={synced}",
                    backing_platform=backing.get("platformVersion"),
                    backing_network=backing.get("networkConfiguration"),
                    live_entries=env.get("filesystemConfigurations"),
                    backing_entries=backing.get("filesystemConfigurations"))

    def _refusal(self, name: str, tag: str, platform: str | None) -> None:
        try:
            rid = self.create_runtime(tag, [self.efs_entry()], role=self.full_role,
                                      platform=platform)
        except ClientError as exc:
            self.record(name, "REFUSED_AT_CREATE", _code(exc))
            return
        try:
            detail = self.ready(rid)
        except (RuntimeError, TimeoutError) as exc:
            self.record(name, "FAILED_AFTER_CREATE", str(exc))
            return
        token = uuid.uuid4().hex[:12]
        res = self.rw(rid, EFS_MOUNT, token)
        self.record(name, f"ACCEPTED ({self._mount_verdict(res, token)})",
                    json.dumps(res)[:800], platform=detail.get("platformVersion"))

    def d1(self) -> None:
        self._refusal("D1", "d1", "V1")

    def d2(self) -> None:
        self._refusal("D2", "d2", None)

    # ── cleanup + report ─────────────────────────────────────────────────────

    def cleanup(self) -> None:
        if self.args.keep:
            log(f"--keep: runtimes {self.runtimes}, harnesses {self.harnesses}, roles "
                f"{self.roles}, efs {self.efs_fs}, s3files {self.s3f_fs}, buckets "
                f"{self.code_bucket} {self.s3f_bucket}")
            return
        for harness_id in self.harnesses:
            self._quiet(f"harness {harness_id}", hc.delete_harness, self.control, harness_id)
        for runtime_id in self.runtimes:
            self._quiet(f"runtime {runtime_id}", rt.delete_runtime, self.control, runtime_id)
        self._quiet("runtimes gone", self._wait_gone)
        self._quiet("harnesses gone", self._wait_harnesses_gone)
        for role_name in self.roles:
            self._quiet(f"role {role_name}", self._delete_role, role_name)
        self._quiet("efs", self._delete_efs)
        self._quiet("s3files", self._delete_s3files)
        for sg in self.security_groups:
            self._quiet(f"security group {sg}", self._delete_sg, sg)
        for bucket in (self.code_bucket, self.s3f_bucket):
            self._quiet(f"bucket {bucket}", self._delete_bucket, bucket)
        self._quiet("runtime log groups", self._delete_log_groups)

    def _delete_efs(self) -> None:
        if not self.efs_fs:
            return
        for ap in self.efs.describe_access_points(FileSystemId=self.efs_fs)["AccessPoints"]:
            self.efs.delete_access_point(AccessPointId=ap["AccessPointId"])
        for mt in self.efs.describe_mount_targets(FileSystemId=self.efs_fs)["MountTargets"]:
            self.efs.delete_mount_target(MountTargetId=mt["MountTargetId"])
        self._wait("efs mount targets gone", lambda: not self.efs.describe_mount_targets(
            FileSystemId=self.efs_fs)["MountTargets"])
        self.efs.delete_file_system(FileSystemId=self.efs_fs)

    def _delete_s3files(self) -> None:
        if not self.s3f_fs:
            return
        for ap in self.s3files.list_access_points(fileSystemId=self.s3f_fs).get(
                "accessPoints", []):
            self.s3files.delete_access_point(accessPointId=ap["accessPointId"])
        for mt in self.s3files.list_mount_targets(fileSystemId=self.s3f_fs).get(
                "mountTargets", []):
            self.s3files.delete_mount_target(mountTargetId=mt["mountTargetId"])

        def drained() -> bool:
            aps = self.s3files.list_access_points(fileSystemId=self.s3f_fs).get(
                "accessPoints", [])
            mts = self.s3files.list_mount_targets(fileSystemId=self.s3f_fs).get(
                "mountTargets", [])
            return not [a for a in aps if a.get("status") != "deleted"] and not [
                m for m in mts if m.get("status") != "deleted"]

        self._wait("s3files access points / mount targets gone", drained)
        self.s3files.delete_file_system(fileSystemId=self.s3f_fs)

        def fs_gone() -> bool:
            try:
                return self.s3files.get_file_system(
                    fileSystemId=self.s3f_fs).get("status") == "deleted"
            except ClientError:
                return True

        self._wait("s3files file system gone", fs_gone)

    def _delete_sg(self, group_id: str) -> None:
        self._wait("security group free", lambda: self._try_delete_sg(group_id))

    def _try_delete_sg(self, group_id: str) -> bool:
        try:
            self.ec2.delete_security_group(GroupId=group_id)
            return True
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "DependencyViolation":
                return False
            raise

    def _delete_log_groups(self) -> None:
        logs = self.ws.client("logs")
        prefix = "/aws/bedrock-agentcore/runtimes/"
        for page in logs.get_paginator("describe_log_groups").paginate(
                logGroupNamePrefix=prefix):
            for group in page.get("logGroups", []):
                name = group["logGroupName"]
                if self.suffix in name and ("probe_epm_" in name or "harness_" in name):
                    logs.delete_log_group(logGroupName=name)
                    log(f"deleted log group {name}")

    def _quiet(self, what: str, fn: Any, *a: Any, **kw: Any) -> None:
        try:
            fn(*a, **kw)
            log(f"deleted {what}")
        except Exception as exc:  # noqa: BLE001 — cleanup reports, never stops
            log(f"cleanup of {what} failed: {_code(exc)}")

    def _wait_gone(self, timeout_s: int = 600) -> None:
        deadline = time.monotonic() + timeout_s
        pending = set(self.runtimes)
        while pending and time.monotonic() < deadline:
            for runtime_id in sorted(pending):
                try:
                    rt.get_runtime(self.control, runtime_id)
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                        pending.discard(runtime_id)
            if pending:
                time.sleep(10)  # nosemgrep: arbitrary-sleep — polling a deletion
        if pending:
            log(f"runtimes still deleting after {timeout_s}s: {sorted(pending)}")

    def _wait_harnesses_gone(self, timeout_s: int = 600) -> None:
        deadline = time.monotonic() + timeout_s
        pending = set(self.harnesses)
        while pending and time.monotonic() < deadline:
            for harness_id in sorted(pending):
                try:
                    hc.get_harness(self.control, harness_id)
                except ClientError as exc:
                    if exc.response.get("Error", {}).get("Code") == "ResourceNotFoundException":
                        pending.discard(harness_id)
            if pending:
                time.sleep(10)  # nosemgrep: arbitrary-sleep — polling a deletion

    def _delete_role(self, role_name: str) -> None:
        for name in self.iam.list_role_policies(RoleName=role_name)["PolicyNames"]:
            self.iam.delete_role_policy(RoleName=role_name, PolicyName=name)
        self.iam.delete_role(RoleName=role_name)

    def _delete_bucket(self, bucket: str) -> None:
        paginator = self.s3.get_paginator("list_object_versions")
        for page in paginator.paginate(Bucket=bucket):
            keys = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                    for o in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]]
            if keys:
                self.s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})
        self.s3.delete_bucket(Bucket=bucket)

    def report(self) -> str:
        lines = [
            "# Endpoint mount probe results", "",
            f"- date: {datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
            f"- account/region: {self.ws.account_id} / {self.ws.region}",
            f"- suffix: {self.suffix}", "",
            "| Probe | Verdict | Detail |", "|---|---|---|",
        ]
        for r in self.results:
            detail = r["detail"].replace("|", "\\|").replace("\n", " ")[:600]
            lines.append(f"| {r['probe']} | {r['verdict']} | {detail} |")
        lines += ["", "## Raw", "", "```json",
                  json.dumps(self.results, indent=2, default=str), "```", ""]
        return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--sync-role", required=True,
                        help="the workspace's S3 Files sync role (launchpad-s3files-sync)")
    parser.add_argument("--probe", action="append", choices=ALL_PROBES)
    parser.add_argument("--harness-model", default="global.anthropic.claude-sonnet-5")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--out")
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    probes = args.probe or list(ALL_PROBES)
    ws = WorkspaceContext(account_id=args.account, region=args.region)
    probe = Probe(ws, args)
    try:
        probe.setup()
        for name in probes:
            try:
                getattr(probe, name.lower())()
            except Exception as exc:  # noqa: BLE001 — one probe failing must not stop the rest
                probe.record(name, "ERROR", f"{_code(exc)}\n{traceback.format_exc()[-600:]}")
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
