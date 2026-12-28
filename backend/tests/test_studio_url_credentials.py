"""A Studio agent that holds both kinds of secret: a password in a tool's URL
(``core/url_credentials``) and a provider key on a flow node (``services/studio_agents``).

Each is hidden by its own module, and every view of a spec passes through both. Neither may
be shown anywhere, and whatever is deployed must hold both as they were entered."""

import json
import zipfile

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer import pipeline
from app.deployer.environment import runtime_environment
from app.deployer.zip_runtime import _generate_code
from app.models.ledger import Agent, ReleaseBundle
from app.optimization import canary_infra, canary_service
from app.schemas.agent import AgentSpec
from app.services import project_purge
from tests.conftest import TEST_PROJECT, ws_ctx
from tests.test_promotion_execution import (  # noqa: F401 — fixtures
    admin,
    clock,
    execute,
    gated_app,
    promotion_row,
    seed_bundle,
    seed_promotion,
    target_agent,
    world,
)
from tests.test_runtime_config_recovery import (
    RESOURCES,
    VersionedControl,
    stub_canary_setup,
    stub_mint_build,
)
from tests.test_studio_agents import (  # noqa: F401 — fixtures
    OPENAI,
    STORED,
    _post,
    _settle,
    _spec,
    _store,
    launched,
)

PW = "FAKEPW77"
KEY = "sk-old-node-key"
URL = f"https://alice:{PW}@mcp.example.test/mcp"
SHOWN = "https://***@mcp.example.test/mcp"


def _body() -> dict:
    body = json.loads(json.dumps(STORED[OPENAI]))
    # at the top: the canvas's `__main__` block at the end is not packaged
    body["code"] = f'DOCS_URL = "{URL}"\n' + body["code"]
    body["studio_flow"]["nodes"].append({"id": "m1", "type": "mcp-tool", "data": {"url": URL}})
    assert KEY in json.dumps(body["studio_flow"]) and body["env"]["OPENAI_API_KEY"] == KEY
    return body


@pytest.fixture
def agent_id():
    return _store(_body())


def _hidden(text: str, *, url: bool = True) -> None:
    """Neither secret is in ``text``, and it is not clean only because nothing was there."""
    assert PW not in text and KEY not in text and "sk-new" not in text
    if url:
        assert SHOWN in text


def _real(spec: dict, key: str = KEY) -> None:
    """What a build of the stored ``spec`` ships."""
    parsed = AgentSpec(**spec)
    assert URL in _generate_code(parsed)[0] and "***" not in parsed.code
    assert runtime_environment(parsed, {})["OPENAI_API_KEY"] == key
    assert URL in json.dumps(spec["studio_flow"])


def test_no_view_shows_either(client, agent_id):
    assert _post(client, agent_id, {"provider_keys": {"OPENAI_API_KEY": "sk-new"}}).status_code \
        == 202
    base = f"/api/agents/{agent_id}"
    for path in ("/api/agents", base, f"{base}/snapshots/1", f"{base}/snapshots/2"):
        shown = client.get(path)
        assert shown.status_code == 200
        _hidden(shown.text)
        assert "******" in shown.text
    _hidden(client.get(f"{base}/snapshots").text, url=False)
    diff = client.get(f"{base}/snapshots/diff?from_seq=1&to_seq=2")
    assert {"env.OPENAI_API_KEY", "studio_flow"} <= {c["field"] for c in diff.json()["changes"]}
    _hidden(diff.text)


@pytest.mark.parametrize("body", [{}, {"network": None},
                                  {"provider_keys": {"OPENAI_API_KEY": "sk-new"}}])
def test_a_redeploy_and_a_new_key_ship_both(client, agent_id, body):
    res = _post(client, agent_id, body)
    assert res.status_code == 202, res.text
    _hidden(res.text)
    _real(_spec(agent_id), "sk-new" if "provider_keys" in body else KEY)
    assert (KEY in json.dumps(_spec(agent_id))) is ("provider_keys" not in body)

    _settle(agent_id)
    res = client.post(f"/api/agents/{agent_id}/snapshots/1/rollback")
    assert res.status_code == 202
    _hidden(res.text)
    _real(_spec(agent_id))


def test_what_was_read_is_refused_when_sent_back(client, agent_id, launched):  # noqa: F811
    before = _spec(agent_id)
    base = f"/api/agents/{agent_id}"
    for shown in (client.get(base).json()["spec"],
                  client.get(f"{base}/snapshots/1").json()["spec"]):
        res = client.post(f"{base}/redeploy", json=shown)
        assert res.status_code == 422 and res.json()["code"] == "agent.hidden_credentials"
        # with the address put back, the key is still a placeholder
        shown = json.loads(json.dumps(shown).replace(SHOWN, URL))
        res = client.post(f"{base}/redeploy", json=shown)
        assert res.status_code == 422 and res.json()["code"] == "agent.studio_key_masked"
    assert _spec(agent_id) == before and launched == []


def test_exports_show_neither(client, agent_id, monkeypatch, tmp_path):
    monkeypatch.setattr(project_purge, "EXPORT_DIR", tmp_path)
    with SessionLocal() as db:
        bundle = ReleaseBundle(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, agent_id=agent_id,
            agent_name="flow-agent", method="studio", digest="d" * 64, artifact={},
            spec=db.get(Agent, agent_id).spec)
        db.add(bundle)
        db.commit()
        bundle_id = bundle.id
    base = f"/api/release-bundles/{bundle_id}"
    for path in (f"{base}/export",
                 f"{base}/resolution?target_workspace_id={DEFAULT_WORKSPACE_ID}"):
        shown = client.get(path)
        assert shown.status_code == 200
        _hidden(shown.text)
    assert client.post(f"/api/projects/{TEST_PROJECT}/export").status_code == 201
    [archive] = tmp_path.rglob("*.zip")
    with zipfile.ZipFile(archive) as files:
        content = {name: files.read(name).decode() for name in files.namelist()}
    for name in ("tables/agents.jsonl", "tables/spec_snapshots.jsonl",
                 "tables/release_bundles.jsonl"):
        _hidden(content[name])
    _hidden("".join(content.values()))


def test_a_canary_shows_neither_and_its_candidate_runs_with_both(
    client, monkeypatch, tmp_path
):
    agent_id = _store(_body())
    with SessionLocal() as db:
        db.get(Agent, agent_id).resource_id = "billing_rt-abcdefghij"
        db.commit()
    control = VersionedControl()
    monkeypatch.setattr(canary_service, "control_client", lambda _ws=None: control)
    shown = client.get(f"/api/agents/{agent_id}").json()["spec"]["code"]
    edited = {"system_prompt": "x", "code": shown + "print(1)\n"}
    res = client.post("/api/runtime-canaries", json={"agent_id": agent_id, "candidate": edited})
    assert res.status_code == 422 and res.json()["code"] == "agent.hidden_credentials"
    # what the page sends when only the prompt was edited: the code as it was shown
    res = client.post("/api/runtime-canaries", json={
        "agent_id": agent_id, "candidate": {"system_prompt": "edited", "code": shown}})
    assert res.status_code == 201, res.text
    _hidden(res.text)
    canary_id = res.json()["id"]
    assert canary_service._get(canary_id).artifacts["edited_spec"]["code"] == _body()["code"]

    generate, built = canary_infra._generate_code, []
    stub_mint_build(monkeypatch, tmp_path)
    stub_canary_setup(monkeypatch)
    monkeypatch.setattr(canary_infra, "_generate_code",
                        lambda spec: built.append(generate(spec)[0]) or (built[-1], "test"))
    monkeypatch.setattr(canary_service, "context_for_workspace", lambda _id: ws_ctx(RESOURCES))
    canary_service.act_setup(canary_id, lambda _m: None)
    assert URL in built[0]
    assert control.updates[-1]["environmentVariables"]["OPENAI_API_KEY"] == KEY
    for path in ("/api/runtime-canaries", f"/api/runtime-canaries/{canary_id}"):
        _hidden(client.get(path).text)
    canary_service.act_complete(canary_id, lambda _m: None, allow_non_significant=False)
    _real(_spec(agent_id))


def test_a_promotion_shows_neither_and_deploys_both(
    admin, world, monkeypatch, caplog  # noqa: F811
):
    caplog.set_level("INFO")
    built = []

    def deploy(ctx, agent):
        built.append(agent.spec)
        ctx.log(f"connecting to {URL}")
        return pipeline._METHODS["harness"]["deploy"](ctx, agent)

    monkeypatch.setitem(pipeline._METHODS, "studio", {"deploy": deploy})
    extra = AgentSpec(**_body()).model_dump()
    extra.pop("name")
    promotion_id = seed_promotion(seed_bundle(method="studio", extra=extra))
    base = f"/api/promotions/{promotion_id}"
    for path in (base, f"{base}/plan"):
        shown = admin.get(path)
        assert shown.status_code == 200
        _hidden(shown.text, url=False)
    started = execute(admin, promotion_id)
    assert started.status_code == 202, started.text
    assert promotion_row(promotion_id).status == "succeeded", promotion_row(promotion_id).error
    _real(built[0])
    _real(target_agent().spec)
    for path in (base, f"{base}/plan", f"{base}/execution", "/api/promotions", "/api/inbox"):
        _hidden(admin.get(path).text + started.text, url=False)
    assert PW not in caplog.text and KEY not in caplog.text


@pytest.mark.parametrize("extra", [
    {"requirements": [f"docs @ git+https://alice:{PW}@git.example.test/docs"]},
    {"allowed_models": ["*"]},
])
def test_refused_settings_are_named_without_their_secrets(admin, world, extra):  # noqa: F811
    agent_id = _store(_body(), **extra)
    refused = _post(admin, agent_id)
    assert refused.status_code == 422
    assert refused.json()["code"] == "agent.stored_spec_invalid"
    _hidden(refused.text, url=False)

    stored = {**_spec(agent_id), **extra}
    stored.pop("name")
    promotion_id = seed_promotion(seed_bundle(method="studio", extra=stored))
    assert execute(admin, promotion_id).status_code == 202
    row = promotion_row(promotion_id)
    assert row.status == "failed" and "not valid" in row.error
    _hidden(row.error, url=False)


def test_an_address_entered_as_a_model_is_not_echoed(client, agent_id):
    res = _post(client, agent_id, {"allowed_models": [URL]})
    assert res.json()["code"] == "agent.studio_model_invalid"
    _hidden(res.text)
