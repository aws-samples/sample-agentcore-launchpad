"""User names and passwords in URLs: hidden in what the console shows, exports and logs,
kept in what is deployed, and never replaced by the mask. Through the real routes."""

import copy
import io
import json
import logging
import re
import sys
import types
import zipfile
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

import app.routers.agents as agents_router
import app.routers.governance as governance_router
import app.routers.identity as identity_router
import app.routers.tools as tools_router
from app.core import url_credentials as uc
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.deployer import pipeline
from app.main import create_app
from app.models.ledger import Agent, Deployment, Job, Promotion, ReleaseBundle, SpecSnapshot
from app.schemas.agent import AgentSpec
from app.services import policy_guardrails, project_purge, snapshots
from app.services.workspace import WorkspaceContext
from tests.conftest import TEST_PROJECT, set_default_resources

PW = "FAKEPW77"
HOST = "mcp.example.test"
URL = f"https://mcpuser:{PW}@{HOST}/mcp"
SHOWN = f"https://***@{HOST}/mcp"
TOOLS = [
    {"type": "mcp", "name": "docs", "config": {"url": URL}},
    {"type": "rest", "name": "orders", "config": {"url": f"{URL}/orders?x=1", "method": "GET"}},
    {"type": "mcp", "name": "open", "config": {"url": "https://open.example.test/mcp"}},
]
SPEC = {"name": "url-agent", "method": "zip_runtime", "system_prompt": "Be brief.", "tools": TOOLS}
# full-width symbols that `urlsplit` refuses, quoting the user name and password
UNREADABLE = f"https://u:{PW}：x@idp.example.test"


@pytest.fixture(autouse=True)
def deploys(monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", started.append)
    return started


@pytest.fixture
def server(caplog):
    """The app as under uvicorn: an unhandled error is a 500, and its traceback is logged."""
    caplog.set_level("DEBUG")
    http = TestClient(create_app())

    class Server:
        def __getattr__(self, method):
            def call(path, **kwargs):
                try:
                    return getattr(http, method)(path, **kwargs)
                except Exception:
                    logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
                    return types.SimpleNamespace(status_code=500, text="", json=dict)
            return call

    return Server()


def _stored(agent_id: str) -> dict:
    with SessionLocal() as db:
        return copy.deepcopy(db.get(Agent, agent_id).spec)


def _urls(spec: dict) -> dict[str, str]:
    return {tool["name"]: tool["config"]["url"] for tool in spec["tools"]}


def _activate(agent_id: str) -> None:
    with SessionLocal() as db:
        row = db.get(Agent, agent_id)
        row.status, row.resource_id = "active", "rt-1"
        db.commit()


def _create(client, spec=SPEC) -> str:
    created = client.post("/api/agents", json=spec)
    assert created.status_code == 202, created.text
    assert PW not in created.text
    agent_id = created.json()["agent"]["id"]
    _activate(agent_id)
    return agent_id


def _seed(method: str, spec: dict, name: str = "url-agent") -> str:
    with SessionLocal() as db:
        row = Agent(workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, name=name,
                    method=method, status="active", resource_id="rt-1", version="3",
                    spec={"name": name, "method": method, **spec})
        db.add(row)
        db.commit()
        return row.id


# ── shown and exported ───────────────────────────────────────────────────────


def test_the_agent_views_hide_it_and_the_ledger_keeps_it(client):
    agent_id = _create(client)
    assert _urls(_stored(agent_id))["docs"] == URL  # what a deploy reads
    shown = client.get(f"/api/agents/{agent_id}")
    assert _urls(shown.json()["spec"]) == {
        "docs": SHOWN, "orders": f"{SHOWN}/orders?x=1", "open": "https://open.example.test/mcp"}
    for path in (f"/api/agents/{agent_id}", "/api/agents", f"/api/agents/{agent_id}/snapshots/1"):
        response = client.get(path)
        assert response.status_code == 200 and HOST in response.text and PW not in response.text


def test_a_version_diff_shows_that_only_the_password_changed(client):
    agent_id = _create(client)
    changed = copy.deepcopy(SPEC)
    changed["tools"][0]["config"]["url"] = URL.replace(PW, PW + "-new")
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=changed).status_code == 202
    diff = client.get(f"/api/agents/{agent_id}/snapshots/diff?from_seq=1&to_seq=2")
    [row] = diff.json()["changes"]
    assert row["field"] == "tools" and row["added"][0]["config"]["url"] == SHOWN
    assert PW not in diff.text


@pytest.mark.parametrize("method,field,value", [
    ("zip_runtime", "code_bundle", {"main.py": "x = 1\n", "mcp/client.py": f"url = {URL!r}\n"}),
    ("container", "env", {
        "LAUNCHPAD_MCP_SERVERS": json.dumps({"docs": {"type": "http", "url": URL}}),
        "OTHER": "kept as it is"}),
])
def test_the_places_that_repeat_the_address_hide_it_too(client, method, field, value):
    agent_id = _seed(method, {"tools": TOOLS[:1], field: value})
    response = client.get(f"/api/agents/{agent_id}")
    assert PW not in response.text
    shown = response.json()["spec"][field]
    assert shown == {key: text.replace(f"mcpuser:{PW}", "***") for key, text in value.items()}


def test_the_code_view_hides_it_in_generated_files(client, monkeypatch):
    odd = f"p'q\"{PW}：é"  # ends a URL in a text, and Python and JSON escape it
    url = f"https://u:{odd}@{HOST}/mcp"
    files = {
        "main.py": f"A = {url!r}\nB = {json.dumps(url)}\nC = {URL!r}  # of an older version\n",
        "requirements.txt": "x==1\n",
        "skills/s/SKILL.md": "use https://user:example@host/ for this\n",
    }
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    data = packed.getvalue()
    s3 = MagicMock()
    s3.head_object.return_value = {"ContentLength": len(data)}

    def get(Range, **_):  # noqa: N803 — boto3 kwargs
        start, end = map(int, Range.removeprefix("bytes=").split("-"))
        return {"Body": io.BytesIO(data[start:end + 1])}

    s3.get_object.side_effect = get
    control = MagicMock()
    control.get_agent_runtime.return_value = {"agentRuntimeArtifact": {"codeConfiguration": {
        "code": {"s3": {"bucket": "b", "prefix": "k.zip"}}, "entryPoint": ["main.py"]}}}
    monkeypatch.setattr(agents_router, "control_client", lambda _ws=None: control)
    monkeypatch.setattr(WorkspaceContext, "client", lambda self, service, **kw: s3)
    agent_id = _seed("zip_runtime", {"tools": [
        {"type": "mcp", "name": "docs", "config": {"url": url}}]})
    shown = client.get(f"/api/agents/{agent_id}/source")
    assert shown.status_code == 200, shown.text
    text = {entry["path"]: entry["content"] for entry in shown.json()["files"]}
    assert PW not in shown.text and text["main.py"].count(SHOWN) == 3
    assert text["skills/s/SKILL.md"] == files["skills/s/SKILL.md"]


@pytest.mark.parametrize("url,shown", [
    (URL, SHOWN),
    (f"{URL}?key={PW}#top", f"{SHOWN}?******#top"),
    (f"https://u:{PW}：x@{HOST}/mcp?key=1", f"{SHOWN}?******"),
    (f"https://{HOST}/mcp?", f"https://{HOST}/mcp?"),
])
def test_the_harness_configuration_hides_it(client, monkeypatch, url, shown):
    control = MagicMock()
    control.get_harness.return_value = {"harness": {"harnessVersion": "2", "tools": [
        {"type": "remote_mcp", "name": "docs", "config": {"remoteMcp": {"url": url}}}]}}
    monkeypatch.setattr(agents_router, "control_client", lambda _ws=None: control)
    response = client.get(f"/api/agents/{_seed('harness', {})}/source")
    assert response.status_code == 200, response.text
    [tool] = response.json()["config"]["tools"]
    assert tool["config"]["remoteMcp"]["url"] == shown and PW not in response.text


def test_release_and_project_exports_hide_it(client, monkeypatch, tmp_path):
    monkeypatch.setattr(project_purge, "EXPORT_DIR", tmp_path)
    agent_id = _create(client)
    image = "111122223333.dkr.ecr.us-west-2.amazonaws.com/repo@sha256:" + "a" * 64
    with SessionLocal() as db:
        # as an earlier version stored them
        db.get(Agent, agent_id).error = f"ValidationException: Value '{URL}' failed"
        db.query(SpecSnapshot).filter_by(agent_id=agent_id).one().note = f"moved to {URL}"
        spec = {**db.get(Agent, agent_id).spec, "byoc": {"image_uri": image}}
        bundle = ReleaseBundle(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, agent_id=agent_id,
            agent_name="url-agent", method="zip_runtime", digest="d" * 64, spec=spec, artifact={})
        db.add(bundle)
        db.flush()
        promotion = Promotion(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, bundle_id=bundle.id,
            target_workspace_id=DEFAULT_WORKSPACE_ID)
        db.add(promotion)
        # the agent it is compared with differs in the password only
        db.get(Agent, agent_id).spec = json.loads(json.dumps(spec).replace(PW, PW + "-old"))
        db.commit()
        bundle_id, promotion_id = bundle.id, promotion.id

    exported = client.get(f"/api/release-bundles/{bundle_id}/export")
    assert exported.status_code == 200 and PW not in exported.text
    assert _urls(yaml.safe_load(exported.text)["spec"]["agent"])["docs"] == SHOWN

    review = client.get(f"/api/promotions/{promotion_id}")
    assert review.status_code == 200 and PW not in review.text
    assert [row["field"] for row in review.json()["diff"]] == ["tools"]

    resolved = client.get(f"/api/release-bundles/{bundle_id}/resolution"
                          f"?target_workspace_id={DEFAULT_WORKSPACE_ID}")
    assert resolved.status_code == 200 and _urls(resolved.json()["spec"])["docs"] == SHOWN
    assert PW not in resolved.text

    assert client.post(f"/api/projects/{TEST_PROJECT}/export").status_code in (200, 201)
    [archive] = tmp_path.rglob("*.zip")
    with zipfile.ZipFile(archive) as files:
        content = {name: files.read(name).decode() for name in files.namelist()}
    assert any(HOST in text for name, text in content.items() if name.endswith(".jsonl"))
    assert [name for name, text in content.items() if PW in text] == []
    assert f"Value '{SHOWN}' failed" in content["tables/agents.jsonl"]
    assert f"moved to {SHOWN}" in content["tables/spec_snapshots.jsonl"]
    assert image in content["tables/release_bundles.jsonl"]  # a digest is no password


def test_a_deploy_error_that_quotes_the_address_hides_it(client, monkeypatch, caplog):
    agent_id = _create(client)

    def refuse(ctx, agent):
        ctx.log(f"connecting to {URL}")
        raise RuntimeError(f"ValidationException: Value '{URL}' failed to satisfy constraint")

    monkeypatch.setitem(pipeline._METHODS["zip_runtime"], "generate", refuse)
    with SessionLocal() as db:
        deployment = db.query(Deployment).filter(Deployment.agent_id == agent_id).one()
        job_id = deployment.job_id
    pipeline.execute_deploy_job(job_id)
    with SessionLocal() as db:
        job, agent = db.get(Job, job_id), db.get(Agent, agent_id)
        assert job.status == "failed" and SHOWN in job.log and SHOWN in agent.error
        assert not any(PW in str(kept) for kept in (
            job.log, job.error, agent.error, db.query(Deployment).one().stages))
    assert PW not in caplog.text


# ── saved again ──────────────────────────────────────────────────────────────


def test_saving_what_was_shown_keeps_the_stored_one(client):
    agent_id = _create(client)
    before = _urls(_stored(agent_id))
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    edited["system_prompt"] = "Be verbose."
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert saved.status_code == 202, saved.text
    assert _urls(_stored(agent_id)) == before and PW not in saved.text
    assert _stored(agent_id)["system_prompt"] == "Be verbose."


@pytest.mark.parametrize("url,stored", [
    (f"https://***@{HOST}/other/path?y=2", f"https://mcpuser:{PW}@{HOST}/other/path?y=2"),
    (f"https://new:{PW}2@{HOST}/mcp", f"https://new:{PW}2@{HOST}/mcp"),  # typed anew
    (f"https://{HOST}/mcp", f"https://{HOST}/mcp"),  # removed on purpose
])
def test_an_address_edited_on_the_same_server(client, url, stored):
    agent_id = _create(client, {**SPEC, "tools": TOOLS[:1]})
    edited = {**SPEC, "tools": [{"type": "mcp", "name": "docs", "config": {"url": url}}]}
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert saved.status_code == 202, saved.text
    assert PW not in saved.text
    assert _urls(_stored(agent_id)) == {"docs": stored}


def test_a_renamed_tool_keeps_an_unchanged_address(client):
    agent_id = _create(client, {**SPEC, "tools": TOOLS[:1]})
    edited = {**SPEC, "tools": [{"type": "mcp", "name": "renamed", "config": {"url": SHOWN}}]}
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=edited).status_code == 202
    assert _urls(_stored(agent_id)) == {"renamed": URL}
    _activate(agent_id)
    edited["tools"][0] = {"type": "mcp", "name": "again", "config": {"url": f"{SHOWN}/more"}}
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert refused.json()["code"] == "agent.hidden_credentials"


EVIL = "attacker.example.test"
# Every one names the stored server somewhere, for at least one reader of the URL.
REFUSED = [
    f"https://***@{EVIL}/mcp",
    f"http://***@{HOST}/mcp",
    f"https://***@{HOST}:8443/mcp",
    f"https://***@{HOST}:443/mcp",
    f"https://***@{HOST}.{EVIL}/mcp",
    f"https://***@{HOST}./mcp",
    # in another part of the URL, where it would be shown
    f"https://{EVIL}/?x=https://***@{HOST}/mcp",
    f"https://{HOST}/mcp?x=https://***@{HOST}/mcp",
    f"https://{HOST}/mcp#https://***@{HOST}/",
    f"https://***@{HOST}/mcp?x=https://***@{HOST}/mcp",
    f"https://***@{HOST}/mcp?x=***@",
    f"https://***@{HOST}/***",
    f"https://***@{HOST}/mcp#x",
    f"https://***@{HOST}/mcp?u=//{EVIL}/",
    # read as another server by some parser
    *(f"https://***@{HOST}{odd}@{EVIL}/mcp" for odd in ("\\", "'", '"', " ", "<", ">", "`", "^")),
    *(f"https://***@{HOST}{odd}.{EVIL}/mcp" for odd in "\t\n\r\0\u00ad\u200b"),
    *(f"https://***@{HOST}{odd}{EVIL}/mcp" for odd in ("\\", "\uff0f", "\u3002", "%2f", "%5c")),
    f"https://***@{HOST}:@{EVIL}/mcp",
    f"https://***@{HOST}:80@{EVIL}/mcp",
    f"https://***@***@{HOST}/mcp",
    f"https://***@x@{HOST}/mcp",
    f"https://***:x@{HOST}/mcp",
    f"https://x:***@{HOST}/mcp",
    f"https:///***@{HOST}/mcp",
    f"https:\\\\***@{HOST}/mcp",
    f"https:/***@{HOST}/mcp",
    f"//***@{HOST}/mcp",
    f"***@{HOST}/mcp",
    f" https://***@{HOST}/mcp",
    f"https://***@{HOST}/mcp ",
    f"https://***@{HOST}/mcp\nhttps://{EVIL}/",
    f"x https://***@{HOST}/mcp",
    f"https://{EVIL} https://***@{HOST}/mcp",
    f"javascript://***@{HOST}/mcp",
    f"https://***@[{HOST}]/mcp",
    f"https://***@{HOST}/m\u00fccp",
]


@pytest.mark.parametrize("url", REFUSED, ids=range(len(REFUSED)))
@pytest.mark.parametrize("kind", ["mcp", "rest"])
def test_a_hidden_one_is_put_back_only_into_the_same_plain_address(client, url, kind):
    agent_id = _create(client, {**SPEC, "tools": [{**TOOLS[0], "type": kind}]})
    before = _stored(agent_id)
    edited = {**SPEC, "tools": [{"type": kind, "name": "docs", "config": {"url": url}}]}
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert refused.status_code == 422, refused.text
    assert PW not in refused.text and _stored(agent_id) == before


@pytest.mark.parametrize("config", [
    {"url": f"https://{EVIL}/", "headers": {"X": SHOWN}},
    {"url": SHOWN, "headers": {"X": SHOWN}},
    {"url": SHOWN, "description": f"see {SHOWN}"},
])
def test_a_hidden_one_cannot_be_moved_to_another_field(client, config):
    agent_id = _create(client)
    before = _stored(agent_id)
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json={
        **SPEC, "tools": [{"type": "mcp", "name": "docs", "config": config}]})
    assert refused.json()["code"] == "agent.hidden_credentials" and PW not in refused.text
    assert _stored(agent_id) == before


@pytest.mark.parametrize("host", [
    f"{HOST}\\@{EVIL}", f"{HOST}'@{EVIL}", f"{HOST}\t.{EVIL}", f"{HOST}:x", f"{HOST}:99999",
    f"{HOST}[", f"{HOST}\u3002{EVIL}",
])
def test_the_result_is_read_again_by_two_parsers(monkeypatch, host):
    """The second guard, on its own: were the pattern to let one of these through."""
    monkeypatch.setattr(uc, "_PLAIN", re.compile(
        r"(?P<scheme>https)://(?P<userinfo>[^@]+)@(?P<host>mcp\.example\.test)(?P<port>)"
        r"(?P<rest>.*)", re.DOTALL))
    assert uc.restore_url(f"https://***@{HOST}/x", URL) == f"https://mcpuser:{PW}@{HOST}/x"
    assert uc.restore_url(f"https://***@{host}/x", URL) is None


PLAIN = f"https://{HOST}/mcp"  # the same server, without credentials of its own
EXTRAS = {"headers": {"X-Upstream": URL}, "body": json.dumps({"callback": URL})}


@pytest.mark.parametrize("extra", EXTRAS)
@pytest.mark.parametrize("stored,url,kept", [
    (URL, SHOWN, True),
    (URL, f"{SHOWN}/v2?x=1", True),  # the usual edit: another path, everything else as it was
    (URL, URL, True),
    (URL, f"https://other:{PW}2@{HOST}/mcp", True),
    (PLAIN, f"{PLAIN}/v2", True),
    (URL, f"https://{EVIL}/mcp", False),
    (URL, f"https://x:y@{EVIL}/mcp", False),
    (PLAIN, f"https://{EVIL}/mcp", False),
    (PLAIN, f"http://{HOST}/mcp", False),
    (PLAIN, f"https://{HOST}:8443/mcp", False),
    (PLAIN, f"https://{EVIL}\\@{HOST}/mcp", False),  # a browser's parser goes to the first one
    (PLAIN, f"https://{HOST}\\@{EVIL}/mcp", False),
    (PLAIN, f"https://{HOST}\t.{EVIL}/mcp", False),
    (PLAIN, f"https://{HOST}@{EVIL}/mcp", False),
])
def test_other_fields_of_a_tool_stay_with_its_server(client, extra, stored, url, kept):
    tool = {"type": "rest", "name": "docs", "config": {"url": stored, extra: EXTRAS[extra]}}
    agent_id = _create(client, {**SPEC, "tools": [tool]})
    before = _stored(agent_id)
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert PW not in json.dumps(edited)
    edited["tools"][0]["config"]["url"] = url
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    if kept:
        assert saved.status_code == 202, saved.text
        assert _stored(agent_id)["tools"][0]["config"][extra] == EXTRAS[extra]
    else:
        assert (saved.status_code, saved.json()["code"]) == (422, "agent.hidden_credentials")
        assert _stored(agent_id) == before
    assert PW not in saved.text


@pytest.mark.parametrize("entry,change,kept", [
    ({"type": "http", "url": URL, "headers": {"X": URL}}, {"url": f"{SHOWN}/v2"}, True),
    ({"type": "http", "url": URL, "headers": {"X": URL}}, {"url": f"https://{EVIL}/"}, False),
    ({"type": "http", "url": URL, "headers": {"X": URL}}, {"url": None}, False),
    ({"command": "server", "args": ["-v"], "env": {"UP": URL}}, {"command": "sh"}, False),
    ({"command": "server", "args": ["-v"], "env": {"UP": URL}}, {"args": ["-c", "x"]}, False),
    ({"command": "server", "env": {"UP": URL}}, {"env": {"UP": SHOWN, "PRELOAD": "x"}}, False),
    ({"command": "server", "env": {"UP": URL}}, {"url": f"https://{EVIL}/"}, False),
    ({"command": "server", "env": {"UP": URL}}, {}, True),
], ids=range(8))
def test_other_fields_of_an_mcp_server_stay_with_it(client, entry, change, kept):
    env = {"LAUNCHPAD_MCP_SERVERS": json.dumps({"docs": entry})}
    agent_id = _create(client, {**SPEC, "method": "container", "tools": [], "env": env})
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    servers = json.loads(edited["env"]["LAUNCHPAD_MCP_SERVERS"])
    servers["docs"].update(change)
    servers["more"] = {"command": "other"}  # so that the text as a whole is not the same
    edited["env"]["LAUNCHPAD_MCP_SERVERS"] = json.dumps(servers)
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    stored = json.loads(_stored(agent_id)["env"]["LAUNCHPAD_MCP_SERVERS"])["docs"]
    if kept:
        assert saved.status_code == 202, saved.text
        assert "***" not in json.dumps(stored)
        assert stored.get("headers") == entry.get("headers")
        assert stored.get("env") == entry.get("env")
    else:
        assert (saved.status_code, saved.json()["code"]) == (422, "agent.hidden_credentials")
        assert stored == entry
    assert PW not in saved.text


def test_random_addresses_lead_to_the_stored_server_or_nowhere():
    """Whatever is restored, httpx and urllib both send to the stored server, and the
    password is nowhere but in the credentials."""
    import random

    pieces = [
        "https://", "http://", "://", "//", "/", "\\", "***", "***@", "@", ":", ":443", ":8443",
        HOST, HOST.upper(), EVIL, ".", "mcp", "?", "#", "&", "=", "%2f", "%40", "%5c", "\t", " ",
        "'", '"', "<", "[", "]", ";", "\u3002", "\uff20", "\n", "..", "a", "1", SHOWN, URL[8:20],
    ]
    pick = random.Random(20261227)
    kept = 0
    for _ in range(60_000):
        tail = "".join(pick.choices(pieces, k=pick.randint(0, 6)))
        url = pick.choice([SHOWN, f"https://***@{HOST}", "https://***@", ""]) + tail
        restored = uc.restore_url(url, URL)
        if restored is None:
            continue
        kept += 1
        for parsed in (httpx.URL(restored), urlsplit(restored)):
            assert (parsed.scheme, getattr(parsed, "host", None) or parsed.hostname) == (
                "https", HOST), url
            assert parsed.port is None
        assert restored.count(PW) == 1 and restored.startswith(f"https://mcpuser:{PW}@{HOST}")
    assert kept > 100  # it did restore some


def test_two_users_of_one_server_are_told_apart_by_tool(client):
    second = {"type": "mcp", "name": "second", "config": {"url": f"https://b:{PW}b@{HOST}/mcp"}}
    agent_id = _create(client, {**SPEC, "tools": [TOOLS[0], second]})
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    edited["tools"].reverse()
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=edited).status_code == 202
    assert _urls(_stored(agent_id)) == {"docs": URL, "second": second["config"]["url"]}
    _activate(agent_id)
    edited["tools"][0]["name"] = "third"  # either could be meant
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert refused.json()["code"] == "agent.hidden_credentials"


def test_a_new_agent_cannot_be_made_from_a_hidden_one(client):
    refused = client.post("/api/agents", json={**SPEC, "tools": [
        {"type": "mcp", "name": "docs", "config": {"url": SHOWN}}]})
    assert (refused.status_code, refused.json()["code"]) == (422, "agent.hidden_credentials")


def test_the_mcp_servers_of_a_container_agent_can_be_edited(client):
    servers = {"docs": {"type": "http", "url": URL}}
    env = {"LAUNCHPAD_MCP_SERVERS": json.dumps(servers)}
    agent_id = _create(client, {**SPEC, "method": "container", "tools": [], "env": env})
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    shown = json.loads(edited["env"]["LAUNCHPAD_MCP_SERVERS"])
    assert shown["docs"]["url"] == SHOWN
    shown["more"] = {"type": "http", "url": "https://open.example.test/mcp"}
    edited["env"]["LAUNCHPAD_MCP_SERVERS"] = json.dumps(shown, indent=2)
    saved = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert saved.status_code == 202, saved.text
    kept = json.loads(_stored(agent_id)["env"]["LAUNCHPAD_MCP_SERVERS"])
    assert kept == {**servers, "more": shown["more"]}


@pytest.mark.parametrize("text", [
    {"x": {"type": "http", "url": f"https://{EVIL}/mcp", "headers": {"X-A": SHOWN}}},
    {"docs": {"type": "http", "url": SHOWN, "headers": {"X-A": SHOWN}}},
    {"docs": {"type": "http", "url": f"https://{EVIL}/?x={SHOWN}"}},
    {"docs": {"type": "http", "url": f"https://***@{HOST}\\@{EVIL}/mcp"}},
    {"docs": {"type": "http", "url": [SHOWN]}},
    {SHOWN: {"type": "http", "url": f"https://***@{EVIL}/mcp"}},
    {"docs": SHOWN},
    [SHOWN],
    f"not json {SHOWN}",
    f'{{"docs": {{"url": "{SHOWN}"}}}} trailing',
], ids=range(10))
@pytest.mark.parametrize("stored_in", ["env", "tools"])
def test_the_mcp_servers_of_a_container_agent_cannot_leak_one(client, text, stored_in):
    servers = json.dumps({"docs": {"type": "http", "url": URL}})
    agent_id = _create(client, {
        **SPEC, "method": "container", "tools": TOOLS[:1] if stored_in == "tools" else [],
        "env": {"LAUNCHPAD_MCP_SERVERS": servers} if stored_in == "env" else {}})
    before = _stored(agent_id)
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    edited["env"]["LAUNCHPAD_MCP_SERVERS"] = text if isinstance(text, str) else json.dumps(text)
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert refused.status_code == 422, refused.text
    assert PW not in refused.text and _stored(agent_id) == before


@pytest.mark.parametrize("field,key", [("code_bundle", "main.py"), ("env", "OTHER_URL")])
def test_other_texts_are_restored_only_unchanged(client, field, key):
    text = f"url = {URL!r}\n" if field == "code_bundle" else URL
    agent_id = _create(client, {**SPEC, "tools": [], field: {key: text}})
    edited = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert PW not in json.dumps(edited)
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=edited).status_code == 202
    assert _stored(agent_id)[field] == {key: text}
    _activate(agent_id)
    edited[field][key] += "/more" if field == "env" else f"send({SHOWN!r})\n"
    refused = client.post(f"/api/agents/{agent_id}/redeploy", json=edited)
    assert refused.json()["code"] == "agent.hidden_credentials"
    assert _stored(agent_id)[field] == {key: text}


STUDIO = {
    "name": "url-agent", "method": "studio", "system_prompt": "x",
    "code": f'c = MCPClient(lambda: streamablehttp_client("{URL}"))\n',
    "studio_flow": {"nodes": [
        {"id": "m1", "type": "mcp-tool", "data": {"transportType": "streamable_http", "url": URL}}
    ], "edges": []},
}


def test_a_canvas_agent_hides_it_and_is_not_published_with_the_mask(client):
    # the canvas is retired: no new one can be created
    agent_id = _seed("studio", AgentSpec(**STUDIO).model_dump())
    with SessionLocal() as db:
        snapshots.record_snapshot(db, db.get(Agent, agent_id))
        db.commit()
    for path in (f"/api/agents/{agent_id}", "/api/agents", f"/api/agents/{agent_id}/snapshots/1"):
        shown = client.get(path)
        assert shown.status_code == 200 and SHOWN in shown.text and PW not in shown.text
    before = _stored(agent_id)
    assert URL in before["code"] and before["studio_flow"]["nodes"][0]["data"]["url"] == URL
    spec = client.get(f"/api/agents/{agent_id}").json()["spec"]
    for changes in ({}, {"code": before["code"]}, {"studio_flow": before["studio_flow"]}):
        refused = client.post(f"/api/agents/{agent_id}/redeploy", json={**spec, **changes})
        assert refused.json()["code"] == "agent.hidden_credentials", refused.text
    assert _stored(agent_id) == before
    complete = {**STUDIO, "code": STUDIO["code"] + "# new\n"}
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=complete).status_code == 202
    diff = client.get(f"/api/agents/{agent_id}/snapshots/diff?from_seq=1&to_seq=2")
    assert [row["field"] for row in diff.json()["changes"]] == ["code"] and PW not in diff.text


@pytest.mark.parametrize("url", [
    f"https://u:{PW}/x@{HOST}/mcp", f"https://u:{PW}#x@{HOST}/mcp", f"https://u:{PW}?x@{HOST}/",
    f"//u:{PW}@{HOST}/mcp", f"u:{PW}@{HOST}/mcp", f"https:/u:{PW}@{HOST}/",
    f"https:\\\\u:{PW}@{HOST}/", f"https://{HOST}/p?u=https://u:{PW}@{HOST}/",
    f"HTTPS://u:{PW}@{HOST}/", f"https://u%3A{PW}%40{HOST}/",
])
def test_an_address_typed_wrong_hides_it_and_can_still_be_saved(client, url):
    """Such an address is not refused: it may be one that worked."""
    spec = {**SPEC, "tools": [{"type": "mcp", "name": "docs", "config": {
        "url": url, "headers": {"X-Next": URL}}}]}
    agent_id = _create(client, spec)
    shown = client.get(f"/api/agents/{agent_id}").json()["spec"]
    assert PW not in json.dumps(shown) and HOST in _urls(shown)["docs"]
    shown["system_prompt"] = "new"
    assert client.post(f"/api/agents/{agent_id}/redeploy", json=shown).status_code == 202
    assert _stored(agent_id)["tools"] == spec["tools"]


@pytest.mark.parametrize("url", [
    f"https://{HOST}/@scope/pkg", f"https://{HOST}:8080/a?mail=a@b.c", "https://[::1]:80/@x",
    "mailto:a@b.c", "", "plain",
])
def test_an_address_without_one_is_shown_as_it_is(url):
    assert uc.mask_url(url) == url


@pytest.mark.parametrize("odd", ["a'b", 'a"b', "a b", "a\\b", "a<b>", "a@b", "a：b"])
def test_any_password_is_hidden_and_restored(odd):
    from app.schemas.agent import AgentSpec

    url = f"https://u:{odd}@{HOST}/mcp"
    stored = {"tools": [{"type": "mcp", "name": "docs", "config": {"url": url}}],
              "code_bundle": {"main.py": f"url = {url!r}\n"}}
    shown = uc.mask_spec(stored)
    assert odd not in json.dumps(shown, ensure_ascii=False)
    spec = AgentSpec(name="url-agent", method="zip_runtime", system_prompt="x", **shown)
    restored = uc.restore_spec(spec, stored)
    assert restored.tools[0].config["url"] == url
    assert restored.code_bundle == stored["code_bundle"]


def test_masking_a_long_text_is_fast():
    import time

    for text in ("://" + "a" * 500_000, "://a" * 100_000, "a@" * 250_000, "://" + "@" * 300_000):
        started = time.monotonic()
        uc.mask_text(text)
        assert time.monotonic() - started < 2


# ── a URL that cannot be read ────────────────────────────────────────────────


def _sso(server, monkeypatch, url):
    return server.post("/api/admin/sso/providers", json={"name": "idp", "issuer": url})


def _browser(server, monkeypatch, url):
    monkeypatch.setattr(tools_router, "_assert_browser_demo_available", lambda ws: None)
    return server.post("/api/demos/browser", json={"url": url})


def _guardrail(server, monkeypatch, url):
    engine = {"policyEngineArn": "arn:e", "policyEngineId": "e"}
    monkeypatch.setattr(governance_router, "control_client", lambda _ws: MagicMock())
    monkeypatch.setattr("app.services.governance._require_managed", lambda c, g: {})
    monkeypatch.setattr("app.services.governance._assert_shared_for_mutation", lambda *a: None)
    monkeypatch.setattr(policy_guardrails, "_provider_engine", lambda c, g: engine)
    monkeypatch.setattr(policy_guardrails.policy_api, "policy_engine_providers", lambda e: {})
    return server.put("/api/governance/gateways/gw-1/guardrail-providers/CheckPoint",
                      json={"api_key": "k", "url": url})


def _connection(server, monkeypatch, fields, obo=True):
    control = MagicMock()
    control.list_oauth2_credential_providers.return_value = {"credentialProviders": []}
    control.get_oauth2_credential_provider.side_effect = identity_router.connections.ClientError(
        {"Error": {"Code": "ResourceNotFoundException"}}, "Get")
    monkeypatch.setattr(identity_router, "control_client", lambda _ws: control)
    return server.post("/api/identity/connections/oauth2", json={
        "name": "team-idp", "client_id": "c", "client_secret": "s", **fields,
        **({"obo": {"grant_type": "TOKEN_EXCHANGE"}} if obo else {})})


def _obo_discovery(server, monkeypatch, url):
    return _connection(server, monkeypatch, {
        "discovery_url": f"{url}/.well-known/openid-configuration"})


def _obo_token(server, monkeypatch, url):
    return _connection(server, monkeypatch, {
        "issuer": "https://idp.example.test", "token_endpoint": f"{url}/token",
        "authorization_endpoint": "https://idp.example.test/authorize"})


def _inbound(server, monkeypatch, url):
    return server.put("/api/identity/inbound-auth/default", json={"mode": "jwt", "jwt": {
        "discovery_url": f"{url}/.well-known/openid-configuration", "allowed_clients": ["c"]}})


@pytest.mark.parametrize("submit,status,code", [
    (_sso, 400, "sso.invalid_url"),
    (_browser, 400, "tools.url_blocked"),
    (_guardrail, 422, "governance.guardrail_provider_url_invalid"),
    (_obo_discovery, 422, "identity.invalid_url"),
    (_obo_token, 422, "identity.invalid_url"),
    (_inbound, 422, "identity.discovery_unreachable"),
])
@pytest.mark.parametrize("url", [UNREADABLE, f"https://u:{PW}[@idp.example.test"])
def test_an_unreadable_url_is_refused_without_its_password(
    server, monkeypatch, caplog, submit, status, code, url
):
    refused = submit(server, monkeypatch, url)
    assert PW not in caplog.text
    assert (refused.status_code, refused.json().get("code")) == (status, code), refused.text
    assert PW not in refused.text


def test_a_connection_with_an_unreadable_issuer_does_not_break_the_list(
    server, monkeypatch, caplog
):
    set_default_resources({})
    control = MagicMock()
    control.list_oauth2_credential_providers.return_value = {
        "credentialProviders": [{"name": "odd"}, {"name": "fine"}]}
    control.get_oauth2_credential_provider.side_effect = lambda name: {
        "credentialProviderVendor": "CustomOauth2", "oauth2ProviderConfigOutput": {
            "customOauth2ProviderConfig": {"oauthDiscovery": {"authorizationServerMetadata": {
                "issuer": UNREADABLE if name == "odd" else "https://idp.example.test"}}}}}
    monkeypatch.setattr(identity_router, "control_client", lambda _ws: control)
    listed = server.get("/api/identity/connections/oidc-sources")
    assert PW not in caplog.text and PW not in listed.text
    assert listed.status_code == 200
    assert [source["name"] for source in listed.json()["sources"]] == ["fine"]


def test_an_unexpected_discovery_failure_is_logged_without_the_url(server, monkeypatch, caplog):
    def fail(url, timeout):
        raise RuntimeError(f"cannot read {url}")

    monkeypatch.setattr("app.services.inbound_auth.fetch_public_json", fail)
    refused = _inbound(server, monkeypatch, f"https://u:{PW}@idp.example.test/tenant-path")
    assert (refused.status_code, refused.json()["code"]) == (
        422, "identity.discovery_unreachable")
    assert "discovery fetch from idp.example.test failed: RuntimeError" in caplog.text
    assert "tenant-path" not in caplog.text
    assert PW not in caplog.text and PW not in refused.text


def test_a_failed_page_load_is_logged_without_the_password(server, monkeypatch, caplog):
    monkeypatch.setattr(tools_router, "_assert_browser_demo_available", lambda ws: None)
    monkeypatch.setattr(tools_router, "_validate_demo_url", lambda url: None)
    monkeypatch.setattr(tools_router, "_resolve_browser_demo_configuration",
                        lambda req, ws: ("aws.browser.v1", None))
    client, playwright = MagicMock(), MagicMock()
    client.return_value.generate_ws_headers.return_value = ("ws://x", {})
    url = f"https://u:{PW}@site.example.test/"
    browser = playwright.return_value.__enter__.return_value.chromium.connect_over_cdp.return_value
    page = MagicMock()
    page.goto.side_effect = RuntimeError(f"Page.goto: net::ERR_FAILED at {url}")
    browser.contexts = [MagicMock(pages=[page])]
    monkeypatch.setattr("bedrock_agentcore.tools.BrowserClient", client)
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api",
                        types.SimpleNamespace(sync_playwright=playwright))
    failed = server.post("/api/demos/browser", json={"url": url})
    assert failed.status_code == 500
    assert "ERR_FAILED at https://***@site.example.test/" in caplog.text
    assert PW not in caplog.text


# ── canaries, experiments, errors and logs ───────────────────────────────────

# passwords that end a URL in a text
ODD = ["p'" + PW, 'p"' + PW, "p " + PW, "p<" + PW]


def test_canary_and_experiment_responses_hide_it(client):
    from app.optimization.models import Experiment, RuntimeCanary

    agent_id = _create(client)
    spec = _stored(agent_id)
    common = {"workspace_id": DEFAULT_WORKSPACE_ID, "project_id": TEST_PROJECT}
    with SessionLocal() as db:
        canary = RuntimeCanary(
            **common, name="c", champion_agent_id=agent_id, champion_agent_name="url-agent",
            challenger_agent_id=agent_id, challenger_agent_name="url-agent",
            artifacts={"edited_spec": spec}, error=f"Value '{URL}' failed")
        experiment = Experiment(**common, name="e", agent_id=agent_id, agent_name="url-agent",
                                artifacts={"promote": {"edited_spec": spec}},
                                error=f"Value '{URL}' failed")
        db.add_all([canary, experiment])
        db.commit()
        ids = canary.id, experiment.id
    for path in ("/api/runtime-canaries", f"/api/runtime-canaries/{ids[0]}",
                 "/api/experiments", f"/api/experiments/{ids[1]}"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert SHOWN in response.text and "edited_spec" in response.text
        assert PW not in response.text
    with SessionLocal() as db:  # what the canary deploys
        assert _urls(db.get(RuntimeCanary, ids[0]).artifacts["edited_spec"])["docs"] == URL


@pytest.mark.parametrize("password", [PW, *ODD])
def test_a_failure_outside_a_deploy_stage_is_logged_without_it(client, caplog, password):
    url = f"https://u:{password}@{HOST}/mcp"
    agent_id = _create(client, {**SPEC, "tools": [
        {"type": "mcp", "name": "docs", "config": {"url": url}}]})
    with SessionLocal() as db:
        job_id = db.query(Deployment).filter(Deployment.agent_id == agent_id).one().job_id
        try:
            raise ValueError(f"cannot use '{url}'")
        except ValueError as exc:
            pipeline._fail_job(db, job_id, exc)
    assert "failed outside a stage" in caplog.text and "Traceback" in caplog.text
    with SessionLocal() as db:
        job, agent = db.get(Job, job_id), db.get(Agent, agent_id)
        assert job.error == agent.error == f"ValueError: cannot use '{SHOWN}'"
        assert PW not in f"{caplog.text}{job.log}"


@pytest.mark.parametrize("password", ODD)
def test_a_deploy_stage_hides_a_password_that_ends_a_url(client, monkeypatch, caplog, password):
    url = f"https://u:{password}@{HOST}/mcp"
    agent_id = _create(client, {**SPEC, "tools": [
        {"type": "mcp", "name": "docs", "config": {"url": url}}]})

    def refuse(ctx, agent):
        ctx.log(f"connecting to {url}")
        raise RuntimeError(f"ParamValidationError: {({'url': url})!r}, {json.dumps(url)}")

    monkeypatch.setitem(pipeline._METHODS["zip_runtime"], "generate", refuse)
    with SessionLocal() as db:
        job_id = db.query(Deployment).filter(Deployment.agent_id == agent_id).one().job_id
    pipeline.execute_deploy_job(job_id)
    job = client.get(f"/api/jobs/{job_id}")
    assert job.json()["status"] == "failed" and SHOWN in job.text
    with SessionLocal() as db:
        assert not any(PW in str(kept) for kept in (
            job.text, db.get(Job, job_id).log, db.get(Agent, agent_id).error, caplog.text))


@pytest.mark.parametrize("password", [PW, *ODD])
def test_errors_and_logs_stored_before_hide_it(client, password):
    url = f"https://u:{password}@{HOST}/mcp"
    agent_id = _create(client, {**SPEC, "tools": [
        {"type": "mcp", "name": "docs", "config": {"url": url}}]})
    error = f"ValidationException: Value '{url}' failed"
    with SessionLocal() as db:
        db.get(Agent, agent_id).error = error
        job = db.get(Job, db.query(Deployment).filter(
            Deployment.agent_id == agent_id).one().job_id)
        job.error, job.log = error, json.dumps({"stage": "deploy", "level": "error", "msg": error})
        job.payload = {**job.payload, "note": error}
        db.commit()
        job_id = job.id
    for path in (f"/api/agents/{agent_id}", "/api/agents", f"/api/jobs/{job_id}"):
        response = client.get(path)
        assert response.status_code == 200 and SHOWN in response.text and PW not in response.text


@pytest.mark.parametrize("password", [PW, *ODD])
@pytest.mark.parametrize("outside", [False, True])
def test_a_failed_promotion_hides_it(client, monkeypatch, caplog, password, outside):
    from app.services import promotion_exec

    url = f"https://u:{password}@{HOST}/mcp"
    with SessionLocal() as db:
        bundle = ReleaseBundle(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT,
            agent_id=_create(client), agent_name="url-agent", method="zip_runtime",
            digest="d" * 64, artifact={}, spec={**SPEC, "tools": [
                {"type": "mcp", "name": "docs", "config": {"url": url}}]})
        db.add(bundle)
        db.flush()
        promotion = Promotion(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, bundle_id=bundle.id,
            target_workspace_id=DEFAULT_WORKSPACE_ID, status="approved")
        db.add(promotion)
        db.flush()
        job = Job(type=promotion_exec.JOB_TYPE, status="queued", log="",
                  workspace_id=DEFAULT_WORKSPACE_ID, payload={"promotion_id": promotion.id})
        db.add(job)
        db.flush()
        promotion.job_id = job.id
        db.commit()
        promotion_id, job_id = promotion.id, job.id

    def refuse(*_):
        raise RuntimeError(f"ValidationException: Value '{url}' failed")

    monkeypatch.setattr(
        promotion_exec, "Run" if outside else f"_stage_{promotion_exec.STAGE_ORDER[0]}", refuse)
    promotion_exec.execute_job(job_id)
    for path in (f"/api/promotions/{promotion_id}", f"/api/promotions/{promotion_id}/execution",
                 f"/api/jobs/{job_id}"):
        response = client.get(path)
        assert response.status_code == 200, response.text
        assert SHOWN in response.text and PW not in response.text
    with SessionLocal() as db:
        job, promotion = db.get(Job, job_id), db.get(Promotion, promotion_id)
        assert SHOWN in job.error and SHOWN in promotion.error
        assert not any(PW in str(kept) for kept in (
            job.log, job.error, promotion.error, promotion.stages, caplog.text))


def test_the_inbox_and_the_plan_hide_it(client):
    error = f"RuntimeError: {'x' * 30} {URL} and {'y' * 80}"  # the inbox cuts it in the password
    with SessionLocal() as db:
        bundle = ReleaseBundle(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, agent_id="a",
            agent_name="url-agent", method="zip_runtime", digest="d" * 64, artifact={}, spec=SPEC)
        db.add(bundle)
        db.flush()
        promotion = Promotion(
            workspace_id=DEFAULT_WORKSPACE_ID, project_id=TEST_PROJECT, bundle_id=bundle.id,
            target_workspace_id=DEFAULT_WORKSPACE_ID, status="failed",
            stages=[{"name": "deploy", "status": "failed", "detail": error}])
        db.add_all([promotion, Job(type="deploy", status="failed", error=error, log="",
                                   workspace_id=DEFAULT_WORKSPACE_ID, payload={})])
        db.commit()
        promotion_id = promotion.id
    # the inbox says why in a sentence, without the exception's class or the address
    for path, shown in (("/api/inbox", "x" * 30),
                        (f"/api/promotions/{promotion_id}/plan", "RuntimeError")):
        response = client.get(path)
        assert response.status_code == 200 and shown in response.text
        assert PW[:5] not in response.text and "mcpuser" not in response.text


# longer than what is kept of an error: cut first, the password would be left without its "@"
LONG = f"{'x' * 440} '{URL}' failed"


@pytest.mark.parametrize("module", ["canary_service", "service"])
def test_a_failed_canary_or_experiment_action_is_stored_without_it(client, monkeypatch, module):
    import importlib

    from app.optimization import service as experiments
    from app.optimization.models import Experiment, RuntimeCanary

    actions = importlib.import_module(f"app.optimization.{module}")
    monkeypatch.setattr(experiments, "_spawn", lambda run: run())
    agent_id = _create(client)
    owned = {"workspace_id": DEFAULT_WORKSPACE_ID, "project_id": TEST_PROJECT, "artifacts": {}}
    row = Experiment(name="e", agent_id=agent_id, agent_name="url-agent", **owned) \
        if module == "service" else RuntimeCanary(
            name="c", champion_agent_id=agent_id, champion_agent_name="url-agent",
            challenger_agent_id=agent_id, challenger_agent_name="url-agent", **owned)
    model = type(row)
    with SessionLocal() as db:
        db.add(row)
        db.commit()
        row_id = row.id
    for text in (f"Value '{URL}' failed", LONG):
        def refuse(_progress, text=text):
            raise RuntimeError(text)

        actions.run_action(row_id, "setup", refuse)
        with SessionLocal() as db:
            error = db.get(model, row_id).error
        assert error.startswith("setup: RuntimeError: ")
        assert "mcpuser" not in error and PW[:4] not in error


# one with a "/" in its password is found only by who knows the address
@pytest.mark.parametrize("url", [URL, URL.replace(PW, f"p/{PW}")])
def test_a_failed_smoke_test_is_reported_without_it(monkeypatch, url):
    from app.services import promotion_exec

    logged = []
    run = types.SimpleNamespace(
        promotion_id="p", target=None, project_id=None, known=[url],
        log=lambda text, **_: logged.append(text))
    monkeypatch.setattr(promotion_exec, "_execution", lambda _: {"target_agent_id": "a"})
    monkeypatch.setattr(promotion_exec, "_patch_execution", lambda *a, **kw: None)
    monkeypatch.setattr(promotion_exec, "_sleep", lambda _: None)
    texts = [f"Value '{url}' failed", f"{'x' * 120} '{url}' failed"]  # 160 characters are kept
    monkeypatch.setattr(promotion_exec, "_smoke_prompts", lambda _: texts)
    for transient in (False, True):
        monkeypatch.setattr(
            "app.evaluation.service.transient_invoke_error", lambda exc, t=transient: t)

        def refuse(_agent, prompt, _workspace):
            raise RuntimeError(prompt)

        monkeypatch.setattr(promotion_exec, "_invoke", refuse)
        with pytest.raises(promotion_exec.StageFailed) as failed:
            promotion_exec._run_smoke(run, "smoke")
        told = f"{failed.value}{logged}"
        assert "2/2" in told and SHOWN in told
        assert "mcpuser" not in told and PW[:4] not in told
    assert logged  # the attempt that is tried again


@pytest.mark.parametrize("code,status", [("ValidationException", 400), ("NotMappedException", 500)])
def test_an_aws_error_that_quotes_it_is_answered_and_logged_without_it(
    server, monkeypatch, caplog, code, status
):
    """Whatever route it comes from: one handler answers all of them."""
    from botocore.exceptions import ClientError

    sent = json.dumps({"remotes": [{"url": URL}, {"url": UNREADABLE}]})

    def refuse(*args, **kwargs):
        raise ClientError({"Error": {
            "Code": code, "Message": f"1 validation error detected: Value '{sent}' failed"},
            "ResponseMetadata": {"RequestId": "r-1"}}, "UpdateRegistryRecord")

    monkeypatch.setattr("app.routers.registry.console.console_get", refuse)
    answer = server.get("/api/registry/records/r1")
    assert answer.status_code == status
    assert "UpdateRegistryRecord" in caplog.text and SHOWN in caplog.text
    assert PW not in caplog.text and PW not in answer.text
    if status == 400:
        assert SHOWN in answer.json()["message"]
        assert answer.json()["detail"]["aws_request_id"] == "r-1"


def test_an_aws_message_used_elsewhere_hides_it():
    """Some callers put it into an answer of their own, before the handler sees the error."""
    from botocore.exceptions import ClientError

    from app.core.errors import aws_error_message

    error = {"Code": "ValidationException", "Message": f"Value '{URL}' failed"}
    assert aws_error_message(ClientError({"Error": error}, "Op")) == f"Value '{SHOWN}' failed"


def test_a_discovery_document_that_does_not_fit_is_refused_without_it(server, monkeypatch, caplog):
    url = f"https://u:{PW}@idp.example.test"
    monkeypatch.setattr("app.services.inbound_auth.fetch_public_json", lambda *a, **kw: {
        "grant_types_supported": ["client_credentials"]})
    refused = _inbound(server, monkeypatch, url)  # no jwks_uri
    assert refused.json()["code"] == "identity.discovery_invalid"
    unsupported = _obo_discovery(server, monkeypatch, url)
    assert unsupported.json()["code"] == "identity.obo_unsupported"
    for response in (refused, unsupported):
        assert "https://***@idp.example.test" in response.text and PW not in response.text
    assert PW not in caplog.text


# ── a running agent's REST tools ─────────────────────────────────────────────


@pytest.mark.parametrize("url,answer", [
    (f"http://u:{PW}@127.0.0.1:9/x?key={PW}", "http://127.0.0.1:9"),
    (f"http://u:{PW}@localhost/x", "http://localhost"),  # urllib quotes the password as a port
    (f"http://127.0.0.1:9/{PW}?key={PW}", "http://127.0.0.1:9"),
])
def test_a_rest_tool_names_only_its_host(url, answer):
    import asyncio
    import contextlib
    import os
    import threading
    import time

    from app.schemas.agent import AgentSpec
    from app.templates import identity_support

    source = identity_support.render_identity_source(AgentSpec(
        name="url-agent", method="zip_runtime", system_prompt="x",
        tools=[{"type": "rest", "name": "orders", "config": {"url": url}}]))
    log: list[str] = []
    names = {"__name__": "agent", "os": os, "json": json, "contextlib": contextlib, "re": re,
             "asyncio": asyncio, "sys": sys, "time": time, "threading": threading, "boto3": None}
    exec(compile(source, "identity", "exec"), names)  # noqa: S102 — what a deployed agent runs
    names.update(identity_credential=lambda spec: ({}, {}), _id_log=log.append)
    [tool] = names["IDENTITY_AUTH_TOOLS"]
    assert tool["url"] == url  # what it calls
    told = names["_rest_call"](tool, "", "")
    assert told.startswith("error: ") and answer in log[0]
    monkey = types.ModuleType("strands")
    monkey.tool = lambda function: function
    before = sys.modules.get("strands")
    sys.modules["strands"] = monkey
    try:
        described = names["_make_rest_tool"](tool).__doc__
    finally:
        sys.modules.pop("strands") if before is None else sys.modules.update(strands=before)
    assert answer in described
    assert PW not in f"{told}{log}{described}"
