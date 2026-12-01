"""Deploy the front-desk A2A routing demo agent.

Usage: uv run python scripts/deploy_frontdesk_agent.py [--api http://localhost:8000]
       [--name front-desk] [--model global.anthropic.claude-sonnet-4-6]

Creates, or redeploys in place, an agent equivalent to the console's Routing-agent
template: a zip_runtime (Strands) agent with Delegation switched on and an empty
allow-list, so it discovers APPROVED Specialists in the Registry and hands each
question to one. The platform derives the agent's IAM and injects the registry id;
the script then polls until the agent is active.
"""

import argparse
import sys
import time
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services import agent_templates  # noqa: E402


def build_spec(name: str, model: str) -> dict[str, Any]:
    """The Routing-agent template's spec, so the demo never drifts from the console."""
    template = agent_templates.get("routing-agent")
    if template is None:
        raise SystemExit("the routing-agent template is missing")
    return {
        "name": name,
        "method": template.method,
        "model_id": model,
        "system_prompt": template.system_prompt,
        "delegation": {"allow": []},
        "memory": {"short_term": True, "long_term": False},
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--name", default="front-desk")
    parser.add_argument("--model", default="global.anthropic.claude-sonnet-4-6")
    args = parser.parse_args()

    spec = build_spec(args.name, args.model)
    agents_res = httpx.get(f"{args.api}/api/agents", timeout=30)
    agents_res.raise_for_status()
    existing = next(
        (
            agent
            for agent in agents_res.json().get("agents", [])
            if agent["name"] == args.name and agent["status"] != "deleted"
        ),
        None,
    )
    if existing:
        endpoint = f"{args.api}/api/agents/{existing['id']}/redeploy"
        action = "redeploying"
    else:
        endpoint = f"{args.api}/api/agents"
        action = "deploying"
    res = httpx.post(endpoint, json=spec, timeout=60)
    res.raise_for_status()
    agent_id = res.json()["agent"]["id"]
    print(f"{action} agent {agent_id} …")
    for _ in range(90):
        # Real-AWS deployment polling is intentionally paced and attempt-bounded.
        time.sleep(10)  # nosemgrep: arbitrary-sleep
        agent = httpx.get(f"{args.api}/api/agents/{agent_id}", timeout=30).json()
        status = agent.get("status")
        print("status:", status)
        if status in ("active", "failed"):
            print("arn:", agent.get("arn"))
            sys.exit(0 if status == "active" else 2)
    print("timed out waiting for active")
    sys.exit(2)


if __name__ == "__main__":
    main()
