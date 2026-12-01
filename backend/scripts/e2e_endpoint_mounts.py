#!/usr/bin/env python3
"""E2E for **endpoint mounts** — REAL AWS through a running backend.

An endpoint mount is an S3 Files / EFS access point mounted through the regional
endpoint from a PUBLIC agent on Runtime platform V2 (GLOSSARY.md); a VPC mount goes
through mount targets from an agent in a VPC. The flow, on one workspace:

1. the console creates an **endpoint-only** S3 Files storage ``e2e-epm-<rand>``
   (``POST /api/storage-mounts/provision`` with ``endpoint_only``: bucket, file system,
   access point — no mount target, no security group, no network profile), allowed for
   the suite's project; its check is not blocked by the missing mount target
2. the preflight of a PUBLIC V2 spec passes with the endpoint-policy hint; a V1 one is
   blocked, and creating a V1 agent with the mount answers 422
3. deploy a PUBLIC zip_runtime agent (platform V2) mounting it read-write: the live
   runtime is PUBLIC with the ``s3FilesAccessPoint`` entry, and the execution role's
   ``launchpad-fs-*`` policy carries the endpoint actions
4. one console chat turn (the mount happens at invoke time: a failed mount answers
   ``424 agent.mount_failed``)
5. write a file inside a session (InvokeAgentRuntimeCommand, ``sh -c``) and find the
   object S3 Files synchronized into the bucket; the agent's storage card says
   ``nfs_route: endpoint``
6. re-publish → the mount is still on the runtime and a new session reads the file
7. cleanup: agent, storage teardown (job), the kept bucket (all versions), runtime log
   groups (``--keep`` skips it)

The workspace needs its S3 Files sync role (``resources.s3files_sync_role_arn``). Run
against a backend that serves this branch (the dev runbook's throwaway recipe):

    cd backend && uv run uvicorn app.main:app --port 8011 &
    uv run python scripts/e2e_endpoint_mounts.py --base http://127.0.0.1:8011

Not part of `make verify`.
"""

from __future__ import annotations

import argparse
import shlex
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _e2e_client import E2E_PROJECT_ID, chat_sse, e2e_client  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402

from app.services.agentcore import runtime as rt  # noqa: E402
from app.services.agentcore.client import control_client, data_client  # noqa: E402
from app.services.workspace import default_workspace_context  # noqa: E402

MODEL = "global.anthropic.claude-sonnet-5"
V2 = {"platform_version": "V2", "billing_model": "consumption"}
failures: list[str] = []


def log(msg: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S} {msg}", flush=True)


def check(cond: bool, what: str) -> bool:
    log(("ok · " if cond else "FAIL · ") + what)
    if not cond:
        failures.append(what)
    return cond


def new_session() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex


class E2E:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.client = e2e_client(args.base, timeout=600)
        self.ws = default_workspace_context()
        self.s3 = self.ws.client("s3")
        self.iam = self.ws.client("iam")
        self.control = control_client(self.ws)
        self.data = data_client(self.ws, read_timeout=120)
        self.suffix = uuid.uuid4().hex[:8]
        self.storage_id = f"e2e-epm-{self.suffix}"
        self.mount = f"/mnt/{self.storage_id}"
        self.bucket: str | None = None
        self.provisioned = False
        self.agent_id: str | None = None
        self.runtime_name: str | None = None

    # ── helpers ──────────────────────────────────────────────────────────────

    def api(self, method: str, path: str, **kw: Any) -> Any:
        res = self.client.request(method, path, **kw)
        if res.status_code >= 400:
            raise RuntimeError(f"{method} {path} → {res.status_code}: {res.text[:500]}")
        return res.json() if res.content else None

    def wait_job(self, job_id: str) -> dict[str, Any]:
        deadline = time.time() + self.args.timeout
        while time.time() < deadline:
            job = self.api("GET", f"/api/storage-mounts/provision/jobs/{job_id}")
            if job["status"] in ("succeeded", "failed"):
                return job
            time.sleep(10)  # nosemgrep: arbitrary-sleep — real job polling
        raise TimeoutError(f"job {job_id} not done after {self.args.timeout}s")

    def wait_agent(self) -> dict[str, Any]:
        deadline = time.time() + self.args.timeout
        while time.time() < deadline:
            agent = self.api("GET", f"/api/agents/{self.agent_id}")
            if agent["status"] in ("active", "failed"):
                return agent
            time.sleep(10)  # nosemgrep: arbitrary-sleep — real deploy polling
        raise TimeoutError(f"agent {self.agent_id} not active after {self.args.timeout}s")

    def command(self, session: str, script: str) -> tuple[int | None, str]:
        """Run ``sh -c <script>`` inside the agent's session; (exit code, stdout+stderr)."""
        arn = self.api("GET", f"/api/agents/{self.agent_id}")["arn"]
        res = self.data.invoke_agent_runtime_command(
            agentRuntimeArn=arn, runtimeSessionId=session, qualifier="DEFAULT",
            body={"command": f"sh -c {shlex.quote(script)}", "timeout": 60})
        out, code = [], None
        for event in res["stream"]:
            chunk = event.get("chunk") or {}
            delta = chunk.get("contentDelta") or {}
            out += [delta.get("stdout") or "", delta.get("stderr") or ""]
            if "contentStop" in chunk:
                code = chunk["contentStop"].get("exitCode")
        return code, "".join(out)

    def synced(self, key: str, wait_s: int = 240) -> bool:
        deadline = time.time() + wait_s
        while time.time() < deadline:
            try:
                self.s3.head_object(Bucket=self.bucket, Key=key)
                return True
            except ClientError:
                time.sleep(10)  # nosemgrep: arbitrary-sleep — S3 Files syncs asynchronously
        return False

    def spec(self, **over: Any) -> dict[str, Any]:
        return {
            "name": f"e2e-epm-{self.suffix}", "method": "zip_runtime", "model_id": MODEL,
            "system_prompt": "You are a terse test agent. Answer in one short sentence.",
            "toolkits": [], "runtime_config": V2,
            "filesystem": {"mounts": [{"storage_id": self.storage_id, "mode": "rw"}]},
            **over,
        }

    # ── flow ─────────────────────────────────────────────────────────────────

    def run(self) -> None:
        job = self.api("POST", "/api/storage-mounts/provision", json={
            "id": self.storage_id, "name": "E2E endpoint-only S3 Files",
            "endpoint_only": True, "max_mode": "rw", "data_class": "scratch",
            "project_ids": [E2E_PROJECT_ID]})
        self.provisioned = True
        job = self.wait_job(job["job_id"])
        stages = {s["name"]: s for s in job.get("stages") or []}
        self.bucket = (job.get("resources") or {}).get("bucket")
        if not check(job["status"] == "succeeded",
                     f"endpoint-only provision: {job['status']} {job.get('error') or ''}"):
            return
        check(all("endpoint only" in stages[n]["detail"]
                  for n in ("security-group", "mount-targets")),
              "no security group and no mount target were made")
        entry = self.api("GET", f"/api/storage-mounts/{self.storage_id}")
        self.bucket = self.bucket or (entry.get("bucket_arn") or "").split(":::")[-1] or None
        mt = next((r for r in entry.get("check_results") or []
                   if r.get("check") == "mount_targets"), {})
        check(entry.get("status") in ("ok", "warn") and mt.get("severity") == "info",
              f"entry checked {entry.get('status')}, mount_targets {mt.get('severity')}")

        mounts = [{"storage_id": self.storage_id, "mode": "rw"}]
        ok = self.api("POST", "/api/storage-mounts/preflight", json={
            "mounts": mounts, "method": "zip_runtime", "platform_version": "V2"})
        checks = {r["check"]: r for r in ok["results"]}
        check(ok["status"] != "blocked" and "storage.endpoint_policy" in checks
              and "storage.azs" not in checks,
              f"V2 PUBLIC preflight: {ok['status']} {sorted(checks)}")
        v1 = self.api("POST", "/api/storage-mounts/preflight", json={
            "mounts": mounts, "method": "zip_runtime", "platform_version": "V1"})
        check(v1["status"] == "blocked", f"V1 PUBLIC preflight blocked: {v1['status']}")
        refused = self.client.post("/api/agents", json=self.spec(
            name=f"e2e-epm-v1-{self.suffix}",
            runtime_config={**V2, "platform_version": "V1"}))
        # refused before any job: the catalog reference is stamped (kind known) and
        # preflighted at create, 409 storage.preflight_failed
        check(refused.status_code in (409, 422) and "endpoint mounts" in refused.text,
              f"V1 agent with the mount refused: {refused.status_code} {refused.text[:200]}")

        body = self.api("POST", "/api/agents", json=self.spec())
        self.agent_id = body["agent"]["id"]
        agent = self.wait_agent()
        if not check(agent["status"] == "active",
                     f"agent {self.agent_id} deployed ({agent.get('error') or 'ok'})"):
            return
        live = rt.get_runtime(self.control, agent["resource_id"])
        self.runtime_name = live.get("agentRuntimeName")
        entries = [fs for fs in live.get("filesystemConfigurations") or []
                   if "s3FilesAccessPoint" in fs]
        check(bool(entries) and live.get("platformVersion") == "V2"
              and (live.get("networkConfiguration") or {}).get("networkMode") == "PUBLIC",
              f"live runtime: {live.get('networkConfiguration')} platform="
              f"{live.get('platformVersion')} mounts={entries}")
        self.check_role(live["roleArn"])

        turn = chat_sse(self.client, str(self.agent_id), "Say hello.")
        session = turn["session_id"]
        check(bool(turn.get("text")), f"chat turn answered (session {session[:12]}…)")
        token = uuid.uuid4().hex[:12]
        code, out = self.command(session, f"echo {token} > {self.mount}/e2e.txt && "
                                          f"cat {self.mount}/e2e.txt")
        check(code == 0 and token in out, f"session write: exit={code} out={out.strip()[:120]!r}")
        key = "data/e2e.txt"
        check(self.synced(key), f"S3 Files synchronized s3://{self.bucket}/{key}")
        card = self.api("GET", f"/api/storage-mounts/agents/{self.agent_id}")
        check(card.get("nfs_route") == "endpoint", f"storage card route: {card.get('nfs_route')}")

        self.api("POST", f"/api/agents/{self.agent_id}/redeploy",
                 json=self.api("GET", f"/api/agents/{self.agent_id}")["spec"])
        agent = self.wait_agent()
        live = rt.get_runtime(self.control, agent["resource_id"])
        check(agent["status"] == "active"
              and any("s3FilesAccessPoint" in fs
                      for fs in live.get("filesystemConfigurations") or []),
              "re-publish keeps the endpoint mount")
        code, out = self.command(new_session(), f"cat {self.mount}/e2e.txt")
        check(code == 0 and token in out,
              f"a new session after the re-publish reads it: exit={code} out={out.strip()!r}")

    def check_role(self, role_arn: str) -> None:
        role = role_arn.rsplit("/", 1)[-1]
        names = self.iam.list_role_policies(RoleName=role)["PolicyNames"]
        actions: set[str] = set()
        for name in names:
            doc = self.iam.get_role_policy(RoleName=role, PolicyName=name)["PolicyDocument"]
            for statement in doc.get("Statement") or []:
                act = statement.get("Action")
                actions.update([act] if isinstance(act, str) else act or [])
        wanted = {"s3files-endpoint:ClientMount", "s3files-endpoint:ClientWrite",
                  "s3files:CreateMountSession"}
        check(wanted <= actions,
              f"execution role {role} has the endpoint actions (missing {wanted - actions})")

    # ── cleanup ──────────────────────────────────────────────────────────────

    def cleanup(self) -> None:
        if self.args.keep:
            log(f"--keep: agent {self.agent_id}, storage {self.storage_id}, bucket {self.bucket}")
            return
        if self.agent_id:
            self._quiet("agent", lambda: self.client.delete(f"/api/agents/{self.agent_id}"))
            deadline = time.time() + 600
            while time.time() < deadline:
                res = self.client.get(f"/api/agents/{self.agent_id}")
                if res.status_code == 404 or res.json().get("status") == "deleted":
                    break
                time.sleep(10)  # nosemgrep: arbitrary-sleep
        if self.provisioned:
            self._quiet("storage teardown", self._teardown)
        if self.bucket:
            self._quiet(f"bucket {self.bucket}", self._delete_bucket)
        self._quiet("log groups", self._delete_log_groups)

    def _teardown(self) -> None:
        job = self.api("POST", f"/api/storage-mounts/{self.storage_id}/teardown",
                       json={"confirm": self.storage_id})
        job = self.wait_job(job["job_id"])
        if job["status"] != "succeeded":
            raise RuntimeError(f"teardown {job['status']}: {job.get('error')}")

    def _delete_bucket(self) -> None:
        paginator = self.s3.get_paginator("list_object_versions")
        for page in paginator.paginate(Bucket=self.bucket):
            keys = [{"Key": o["Key"], "VersionId": o["VersionId"]}
                    for o in [*page.get("Versions", []), *page.get("DeleteMarkers", [])]]
            if keys:
                self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": keys})
        self.s3.delete_bucket(Bucket=self.bucket)

    def _delete_log_groups(self) -> None:
        if not self.runtime_name:
            return
        logs = self.ws.client("logs")
        prefix = f"/aws/bedrock-agentcore/runtimes/{self.runtime_name}-"
        for page in logs.get_paginator("describe_log_groups").paginate(logGroupNamePrefix=prefix):
            for group in page.get("logGroups", []):
                logs.delete_log_group(logGroupName=group["logGroupName"])

    def _quiet(self, what: str, fn: Any) -> None:
        try:
            fn()
            log(f"cleaned {what}")
        except Exception as exc:  # noqa: BLE001 — cleanup reports, never stops
            log(f"cleanup of {what} failed: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://127.0.0.1:8011")
    parser.add_argument("--timeout", type=int, default=1500)
    parser.add_argument("--keep", action="store_true")
    args = parser.parse_args()
    e2e = E2E(args)
    try:
        e2e.run()
    except Exception as exc:  # noqa: BLE001 — report, then clean up
        failures.append(f"aborted: {exc}")
        log(f"FAIL · aborted: {exc}")
    finally:
        e2e.cleanup()
    log("PASS" if not failures else f"FAILED: {failures}")
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())
