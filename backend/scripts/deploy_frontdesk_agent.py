"""Deploy the front-desk A2A routing demo agent.

Usage: uv run python scripts/deploy_frontdesk_agent.py [--api http://localhost:8000]
       [--name front-desk] [--model global.anthropic.claude-sonnet-4-6]

A console with sign-in on (prod) needs an account: set LAUNCHPAD_USERNAME and
LAUNCHPAD_PASSWORD in the environment (never on the command line).

Creates, or redeploys in place, an agent equivalent to the console's Routing-agent
template: a zip_runtime (Strands) agent with Delegation switched on and an empty
allow-list, so it discovers APPROVED Specialists in the Registry and hands each
question to one. The platform derives the agent's IAM and injects the registry id;
the script then polls until the agent is active.
"""

import argparse
import os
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


def api_client(api: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    """A client for the console API, signed in when LAUNCHPAD_USERNAME / _PASSWORD
    are set. The session cookie is Secure, so a cookie jar would not send it to an
    http://localhost API — the header is set explicitly."""
    client = httpx.Client(base_url=api, timeout=60, transport=transport)
    username = os.environ.get("LAUNCHPAD_USERNAME")
    password = os.environ.get("LAUNCHPAD_PASSWORD")
    if username and password:
        res = client.post("/api/auth/login", json={"username": username, "password": password})
        res.raise_for_status()
        session = res.cookies.get("launchpad_session")
        if not session:
            raise SystemExit("sign-in returned no launchpad_session cookie")
        client.cookies.clear()
        client.headers["cookie"] = f"launchpad_session={session}"
    return client


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8000")
    parser.add_argument("--name", default="front-desk")
    parser.add_argument("--model", default="global.anthropic.claude-sonnet-4-6")
    args = parser.parse_args()

    spec = build_spec(args.name, args.model)
    client = api_client(args.api)
    agents_res = client.get("/api/agents")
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
        endpoint = f"/api/agents/{existing['id']}/redeploy"
        action = "redeploying"
    else:
        endpoint = "/api/agents"
        action = "deploying"
    res = client.post(endpoint, json=spec)
    if res.is_error:
        raise SystemExit(f"{action} refused: {res.status_code} {res.text[:500]}")
    agent_id = res.json()["agent"]["id"]
    print(f"{action} agent {agent_id} …")
    for _ in range(90):
        # Real-AWS deployment polling is intentionally paced and attempt-bounded.
        time.sleep(10)  # nosemgrep: arbitrary-sleep
        agent = client.get(f"/api/agents/{agent_id}").json()
        status = agent.get("status")
        print("status:", status)
        if status in ("active", "failed"):
            print("arn:", agent.get("arn"))
            sys.exit(0 if status == "active" else 2)
    print("timed out waiting for active")
    sys.exit(2)


if __name__ == "__main__":
    main()
