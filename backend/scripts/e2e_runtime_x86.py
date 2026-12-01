#!/usr/bin/env python3
"""E2E for X86_64 BYOC agents — REAL AWS through a running backend.

The member flow for `runtime_config.cpu_architecture` (docs/architecture.md § CPU
architecture), every step through the console API:

1. ``code_zip`` on X86_64 — upload (dry resolve for x86_64), create, invoke: the session
   reports ``x86_64`` and imports a native wheel (``orjson``) installed for x86_64
2. re-publish the same agent — the update echoes ``cpuConfigurations`` (an omitted one
   means ARM64 and AWS refuses it on an x86 runtime); invoke again
3. re-publish naming ARM64 → ``409 agent.cpu_architecture_immutable``, no job
4. ``container_source`` on X86_64 — CodeBuild on the x86 environment override, the
   image is ``linux/amd64`` (image-platforms route), the session reports ``x86_64``
5. ``container_image`` of that amd64 image on ARM64 → the deploy's generate stage fails
   ``byoc.image_architecture_mismatch`` before any runtime exists
6. cleanup: the agents (the platform deletes their runtimes asynchronously — keep the
   backend up until they are gone, then delete the ``/aws/bedrock-agentcore/runtimes/
   e2e_x86_*`` log groups); ``--keep`` keeps the agents of 1 and 4

    cd backend && uv run uvicorn app.main:app --port 8011 &
    uv run python scripts/e2e_runtime_x86.py --base http://127.0.0.1:8011

Not part of `make verify`.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from _e2e_client import e2e_client  # noqa: E402

from app.services.agentcore import runtime as rt  # noqa: E402
from app.services.agentcore.client import control_client  # noqa: E402
from app.services.workspace import default_workspace_context  # noqa: E402

X86 = {"platform_version": "V2", "billing_model": "consumption", "cpu_architecture": "X86_64"}
ARM = {"platform_version": "V2", "billing_model": "consumption"}

# stdlib HTTP agent: /ping + /invocations on :8080, answers with what it runs on
AGENT_MAIN = r'''
import json, platform
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import orjson
    NATIVE = f"orjson {orjson.__version__} ok"
except Exception as exc:  # noqa: BLE001
    NATIVE = f"orjson failed: {type(exc).__name__}: {exc}"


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
        facts = {"machine": platform.machine(), "libc": platform.libc_ver()[1], "native": NATIVE}
        self._send({"result": json.dumps(facts)})

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
'''
DOCKERFILE = """FROM python:3.13-slim-bookworm
WORKDIR /app
COPY main.py requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
EXPOSE 8080
CMD ["python", "main.py"]
"""


def log(msg: str) -> None:
    print(f"{datetime.now(UTC):%H:%M:%S} {msg}", flush=True)


def zip_of(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


class E2E:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.client = e2e_client(args.base, timeout=900)
        self.ws = default_workspace_context()
        self.control = control_client(self.ws)
        self.suffix = uuid.uuid4().hex[:6]
        self.agents: dict[str, str] = {}  # label → agent id
        self.failures: list[str] = []

    def check(self, cond: bool, what: str) -> bool:
        log(("PASS " if cond else "FAIL ") + what)
        if not cond:
            self.failures.append(what)
        return cond

    def api(self, method: str, path: str, *, ok: bool = True, **kw: Any) -> Any:
        res = self.client.request(method, path, **kw)
        if ok and res.status_code >= 400:
            raise RuntimeError(f"{method} {path} → {res.status_code}: {res.text[:600]}")
        return res

    def upload(self, files: dict[str, str], cpu: str) -> dict[str, Any]:
        return self.api("POST", f"/api/agents/uploads?cpu_architecture={cpu}",
                        files={"file": ("agent.zip", zip_of(files), "application/zip")}).json()

    def create(self, label: str, byoc: dict[str, Any], config: dict[str, Any]) -> str:
        spec = {"name": f"e2e-x86-{label}-{self.suffix}", "method": "byoc", "toolkits": [],
                "system_prompt": "x86 e2e", "byoc": byoc, "runtime_config": config,
                "memory": {"short_term": False, "long_term": False}}
        agent_id = self.api("POST", "/api/agents", json=spec).json()["agent"]["id"]
        self.agents[label] = agent_id
        return agent_id

    def wait(self, agent_id: str) -> dict[str, Any]:
        deadline = time.time() + self.args.timeout
        while time.time() < deadline:
            agent = self.api("GET", f"/api/agents/{agent_id}").json()
            if agent["status"] in ("active", "failed"):
                return agent
            time.sleep(15)  # nosemgrep: arbitrary-sleep — real deploy polling
        raise TimeoutError(f"agent {agent_id} not settled after {self.args.timeout}s")

    def invoke(self, agent_id: str) -> dict[str, Any]:
        res = self.api("POST", f"/api/agents/{agent_id}/invoke",
                       json={"prompt": "where do you run?"}).json()
        try:
            return json.loads(res["text"])
        except (json.JSONDecodeError, TypeError):
            return {"raw": res.get("text")}

    def live_cpu(self, agent: dict[str, Any]) -> Any:
        return rt.get_runtime(self.control, agent["resource_id"]).get("cpuConfigurations")

    # ── steps ────────────────────────────────────────────────────────────────

    def code_zip(self) -> None:
        upload = self.upload({"main.py": AGENT_MAIN, "requirements.txt": "orjson==3.10.18\n"},
                             "X86_64")
        reqs = upload["detected"].get("requirements") or {}
        self.check(reqs.get("status") == "ok" and reqs.get("cpu_architecture") == "X86_64",
                   f"1 upload dry-resolves for x86_64 ({reqs})")
        agent_id = self.create("zip", {"artifact_kind": "code_zip",
                                       "upload_id": upload["upload_id"],
                                       "entrypoint": "main.py"}, X86)
        agent = self.wait(agent_id)
        if not self.check(agent["status"] == "active",
                          f"1 code_zip deploy active ({agent.get('error')})"):
            return
        self.check(self.live_cpu(agent) == [{"architecture": "X86_64"}],
                   "1 live runtime cpuConfigurations = X86_64")
        facts = self.invoke(agent_id)
        self.check(facts.get("machine") == "x86_64", f"1 session machine x86_64 ({facts})")
        self.check(str(facts.get("native", "")).endswith("ok"), "1 x86_64 native wheel imports")

        spec = agent["spec"]
        self.api("POST", f"/api/agents/{agent_id}/redeploy", json=spec)
        agent = self.wait(agent_id)
        self.check(agent["status"] == "active",
                   f"2 re-publish of an x86 runtime succeeds ({agent.get('error')})")
        self.check(self.invoke(agent_id).get("machine") == "x86_64", "2 still x86_64")

        res = self.api("POST", f"/api/agents/{agent_id}/redeploy", ok=False,
                       json={**spec, "runtime_config": ARM})
        self.check(res.status_code == 409 and res.json().get("code")
                   == "agent.cpu_architecture_immutable",
                   f"3 ARM64 re-publish refused ({res.status_code} {res.text[:160]})")

    def container_source(self) -> str | None:
        upload = self.upload({"Dockerfile": DOCKERFILE, "main.py": AGENT_MAIN,
                              "requirements.txt": "orjson==3.10.18\n"}, "X86_64")
        agent_id = self.create("img", {"artifact_kind": "container_source",
                                       "upload_id": upload["upload_id"]}, X86)
        agent = self.wait(agent_id)
        if not self.check(agent["status"] == "active",
                          f"4 container_source deploy active ({agent.get('error')})"):
            return None
        live = rt.get_runtime(self.control, agent["resource_id"])
        image = live["agentRuntimeArtifact"]["containerConfiguration"]["containerUri"]
        report = self.api("GET", "/api/agents/byoc/image-platforms",
                          params={"image_uri": image}).json()
        self.check(report.get("cpu_architectures") == ["X86_64"],
                   f"4 the built image is linux/amd64 ({report})")
        facts = self.invoke(agent_id)
        self.check(facts.get("machine") == "x86_64", f"4 container session x86_64 ({facts})")
        return image

    def mismatch(self, image: str) -> None:
        agent_id = self.create("mis", {"artifact_kind": "container_image", "image_uri": image},
                               ARM)
        agent = self.wait(agent_id)
        self.check(agent["status"] == "failed" and not agent.get("resource_id")
                   and "built for linux/amd64" in (agent.get("error") or ""),
                   f"5 amd64 image on ARM64 fails before a runtime ({agent.get('error')})")

    def cleanup(self) -> None:
        for label, agent_id in self.agents.items():
            if self.args.keep and label in ("zip", "img"):
                log(f"--keep: agent {label} {agent_id}")
                continue
            try:
                self.api("DELETE", f"/api/agents/{agent_id}")
                log(f"deleted {label} {agent_id}")
            except Exception as exc:  # noqa: BLE001 — keep cleaning up
                log(f"cleanup of {label} failed: {exc}")
        if self.agents and not self.args.keep:
            log("the agents' runtime log groups: delete them once the runtimes are gone — "
                "/aws/bedrock-agentcore/runtimes/e2e_x86_*")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", default="http://127.0.0.1:8011")
    parser.add_argument("--timeout", type=int, default=2400)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--skip-container", action="store_true")
    args = parser.parse_args()
    run = E2E(args)
    try:
        run.code_zip()
        if not args.skip_container and (image := run.container_source()):
            run.mismatch(image)
    finally:
        run.cleanup()
    log("PASS" if not run.failures else f"FAILED: {run.failures}")
    return 0 if not run.failures else 1


if __name__ == "__main__":
    sys.exit(main())
