"""scripts/deploy_frontdesk_agent.py builds the spec of the console's Routing-agent
template: the A2A demo route accepts only agents whose spec carries ``delegation``."""

import importlib.util
from pathlib import Path

from app.schemas.agent import AgentSpec
from app.services import agent_templates

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "deploy_frontdesk_agent.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("deploy_frontdesk_agent", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_build_spec_matches_the_routing_agent_template():
    script = _load_script()
    template = agent_templates.get("routing-agent")
    body = script.build_spec("front-desk", "global.anthropic.claude-sonnet-4-6")

    spec = AgentSpec.model_validate(body)
    assert spec.method == template.method == "zip_runtime"
    assert spec.system_prompt == template.system_prompt
    assert spec.delegation is not None and spec.delegation.allow == []
    assert spec.model_id == "global.anthropic.claude-sonnet-4-6"
    assert spec.memory.short_term and not spec.memory.long_term
    # no hand-written bundle, no env the platform now injects itself
    assert not spec.code_bundle and "env" not in body


def test_session_signs_in_and_sends_the_cookie_explicitly(monkeypatch):
    """A console with sign-in on (prod) needs the session cookie; it is Secure, so a
    cookie jar would not send it to http://localhost — the script sets the header."""
    import httpx

    script = _load_script()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/auth/login":
            return httpx.Response(200, json={"ok": True}, headers={
                "set-cookie": "launchpad_session=abc123; Path=/; HttpOnly; Secure"})
        return httpx.Response(200, json={"agents": []})

    monkeypatch.setenv("LAUNCHPAD_USERNAME", "admin")
    monkeypatch.setenv("LAUNCHPAD_PASSWORD", "pw")
    client = script.api_client("http://localhost:8000", transport=httpx.MockTransport(handler))
    client.get("/api/agents")

    assert seen[0].url.path == "/api/auth/login"
    assert seen[1].headers["cookie"] == "launchpad_session=abc123"


def test_session_without_credentials_does_not_sign_in(monkeypatch):
    import httpx

    script = _load_script()
    seen: list[str] = []
    monkeypatch.delenv("LAUNCHPAD_USERNAME", raising=False)
    monkeypatch.delenv("LAUNCHPAD_PASSWORD", raising=False)
    client = script.api_client("http://localhost:8000", transport=httpx.MockTransport(
        lambda r: seen.append(r.url.path) or httpx.Response(200, json={"agents": []})))
    client.get("/api/agents")
    assert seen == ["/api/agents"]
