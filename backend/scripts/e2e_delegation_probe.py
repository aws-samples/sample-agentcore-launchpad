"""Delegation spike (real AWS): what InvokeAgentRuntime / InvokeHarness answer for a
qualifier that names no endpoint, and which IAM resources a qualified call needs.

Usage: uv run python scripts/e2e_delegation_probe.py --runtime-arn ARN [--harness-arn ARN]
"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.agentcore.client import data_client  # noqa: E402
from app.services.agentcore.harness import new_session_id  # noqa: E402
from app.services.workspace import default_workspace_context  # noqa: E402


def _error(exc: Exception) -> dict:
    err = getattr(exc, "response", {}).get("Error", {})
    return {"type": type(exc).__name__, "code": err.get("Code"), "message": err.get("Message")}


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--runtime-arn", required=True)
    p.add_argument("--harness-arn")
    args = p.parse_args()
    client = data_client(default_workspace_context())
    out: dict = {}
    for qualifier in ("live", "DEFAULT"):
        try:
            r = client.invoke_agent_runtime(
                agentRuntimeArn=args.runtime_arn, runtimeSessionId=new_session_id(),
                qualifier=qualifier, payload=json.dumps({"prompt": "ping"}).encode())
            out[f"runtime:{qualifier}"] = {"ok": True, "contentType": r.get("contentType")}
        except Exception as exc:  # noqa: BLE001 — the spike records whatever comes back
            out[f"runtime:{qualifier}"] = _error(exc)
    if args.harness_arn:
        for qualifier in ("live", "DEFAULT"):
            try:
                r = client.invoke_harness(
                    harnessArn=args.harness_arn, runtimeSessionId=new_session_id(),
                    actorId="probe", qualifier=qualifier,
                    messages=[{"role": "user", "content": [{"text": "ping"}]}])
                for _ in r["stream"]:
                    pass
                out[f"harness:{qualifier}"] = {"ok": True}
            except Exception as exc:  # noqa: BLE001
                out[f"harness:{qualifier}"] = _error(exc)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
