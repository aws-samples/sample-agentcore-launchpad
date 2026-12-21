"""claude_only_features_enabled: the three Claude-only features turn off together.

Off, the console hides the Claude Agent SDK method, Studio AI fix and Skill Lab (the
flag rides on GET /api/models/defaults) and their routes refuse with 409
features.claude_only_disabled before any AWS call. On (the default), nothing changes.
"""

import pytest

from app.core.config import Settings, get_settings


@pytest.fixture
def claude_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "claude_only_features_enabled", False)


def _refused(res, feature):
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["code"] == "features.claude_only_disabled"
    assert body["detail"]["feature"] == feature


def test_on_by_default():
    assert Settings.model_fields["claude_only_features_enabled"].default is True


def test_defaults_endpoint_carries_the_flag(client, monkeypatch):
    assert client.get("/api/models/defaults").json()["claude_only_features_enabled"] is True
    monkeypatch.setattr(get_settings(), "claude_only_features_enabled", False)
    assert client.get("/api/models/defaults").json()["claude_only_features_enabled"] is False


def test_container_create_is_refused_before_any_job(client, claude_off):
    from app.core.db import SessionLocal
    from app.models.ledger import Agent

    res = client.post("/api/agents", json={
        "name": "sdk-off-agent", "method": "container", "system_prompt": "hi"})
    _refused(res, "container")
    with SessionLocal() as db:
        assert db.query(Agent).filter(Agent.name == "sdk-off-agent").count() == 0


def test_other_methods_still_create(client, claude_off):
    res = client.post("/api/agents", json={
        "name": "harness-on-agent", "method": "harness", "system_prompt": "hi",
        "model_id": "us.amazon.nova-2-lite-v1:0"})
    assert res.status_code == 202, res.text


def test_ai_fix_status_says_disabled_and_the_stream_refuses(client, claude_off):
    status = client.get("/api/generate-code/status").json()
    assert status["available"] is False and status["disabled"] is True
    res = client.post("/api/fix-code/stream", json={
        "code": "print(1)", "error": "boom", "flow_data": {"nodes": [], "edges": []}})
    _refused(res, "ai_fix")


@pytest.mark.parametrize("method,path", [
    ("get", "/api/skill-lab/status"),
    ("get", "/api/skill-lab/tasksets"),
    ("get", "/api/skill-lab/jobs"),
    ("post", "/api/skill-lab/jobs"),
])
def test_every_skill_lab_route_refuses(client, claude_off, method, path):
    res = getattr(client, method)(path, **({"json": {}} if method == "post" else {}))
    _refused(res, "skill_lab")


def test_skill_lab_answers_while_on(client):
    assert client.get("/api/skill-lab/tasksets").status_code == 200


def test_require_method_ignores_the_other_methods(claude_off):
    from app.services import claude_features

    for method in ("harness", "zip_runtime", "studio", "byoc", None):
        claude_features.require_method(method)  # no raise


# ── the Greenlight steward's model is a model role too ──────────────────────


def test_steward_model_follows_the_role_unless_the_plugin_setting_names_one(monkeypatch):
    from app.greenlight_steward import binding
    from app.system_agents import presets

    s = get_settings()
    assert Settings.model_fields["greenlight_steward_model_id"].default == (
        "global.openai.gpt-6.1-sol")
    monkeypatch.setattr(s, "greenlight_steward", {"plugin_dir": "/opt/gl"})
    assert presets.GREENLIGHT_STEWARD.default_options().model_id == "global.openai.gpt-6.1-sol"
    monkeypatch.setattr(s, "greenlight_steward_model_id", "us.amazon.ergo-1.0")
    assert binding.model_id() == "us.amazon.ergo-1.0"
    assert presets.GREENLIGHT_STEWARD.default_options().model_id == "us.amazon.ergo-1.0"
    # reasoning_effort is preset for OpenAI models only
    assert presets.GREENLIGHT_STEWARD.default_options().reasoning_effort is None
    monkeypatch.setattr(s, "greenlight_steward",
                        {"plugin_dir": "/opt/gl", "model_id": "global.zai.glm-5.3"})
    assert binding.model_id() == "global.zai.glm-5.3"
    assert presets.GREENLIGHT_STEWARD.default_options().model_id == "global.zai.glm-5.3"


def test_steward_role_is_on_the_models_page(client):
    from app.services import model_settings as ms

    role = ms.role("greenlight_steward_model_id")
    assert role.needs_tools and role.families is None
    assert client.get("/api/models/defaults").json()["greenlight_steward_model_id"] == (
        "global.openai.gpt-6.1-sol")
