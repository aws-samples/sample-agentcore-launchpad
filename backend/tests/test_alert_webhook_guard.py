"""The alert webhook's SSRF guard, through the real routes and the real send path.

`tests/test_webhook_safety.py` covers the guard on its own; it stayed green while a merge
left the guard unused, because nothing here went through a caller. These tests therefore
stub only the outside world — the resolver, the TCP connect and (for an answer) httpx's
transport — never `webhook_safety` itself: they fail if saving or sending an alert
webhook stops going through it.
"""

import socket

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.dlc import scheduler
from app.main import create_app
from app.models.ledger import AlertRule
from app.services import alerts as alert_service

PUBLIC = "93.184.216.34"
PRIVATE = "10.1.2.3"
METADATA = "169.254.169.254"


class Net:
    """The network the test process sees: host → its successive DNS answers."""

    def __init__(self):
        self.dns: dict[str, list[list[str]]] = {}
        self.lookups: list[str] = []
        self.connects: list[tuple[str, int]] = []

    def host(self, name: str, *answers: list[str]) -> None:
        """Each lookup takes the next answer; the last one repeats."""
        self.dns[name] = list(answers)

    def getaddrinfo(self, host, port, *args, **kwargs):
        self.lookups.append(host)
        answers = self.dns.get(host)
        if answers is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        addresses = answers.pop(0) if len(answers) > 1 else answers[0]
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (a, port, 0, 0)) if ":" in a
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
            for a in addresses
        ]

    def create_connection(self, address, *args, **kwargs):
        self.connects.append(tuple(address[:2]))
        raise ConnectionRefusedError("no network in tests")


@pytest.fixture
def net(monkeypatch):
    fake = Net()
    monkeypatch.setattr(socket, "getaddrinfo", fake.getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", fake.create_connection)
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    return fake


@pytest.fixture(autouse=True)
def _no_rules():
    def clear():
        with SessionLocal() as db:
            db.execute(delete(AlertRule))
            db.commit()

    clear()
    yield
    clear()


@pytest.fixture
def client():
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def breaching(monkeypatch):
    """Every rule reads a value past its threshold."""
    monkeypatch.setattr(
        alert_service, "read_value", lambda rule, db, ws: (0.9, "9/10 traces failed")
    )


def _stored_rule(name: str, url: str) -> str:
    """A rule already in the ledger — saved before the guard, so never checked."""
    with SessionLocal() as db:
        rule = AlertRule(workspace_id=DEFAULT_WORKSPACE_ID, kind="error_rate", name=name,
                         comparison="above", threshold=0.1, window="24h", webhook_url=url)
        db.add(rule)
        db.commit()
        return rule.id


def _rules() -> dict[str, AlertRule]:
    with SessionLocal() as db:
        return {rule.name: rule for rule in db.scalars(select(AlertRule)).all()}


def _background_pass() -> None:
    """What the DLC scheduler runs every five minutes."""
    with SessionLocal() as db:
        out = scheduler.evaluate_alerts(db)
    assert [row for row in out["workspaces"] if "error" in row] == []


# ── on save ─────────────────────────────────────────────────────────────────────

REFUSED = [
    ("https://intranet.example/x", [PRIVATE], "alert.webhook_non_public"),
    ("https://metadata.example/x", [METADATA], "alert.webhook_non_public"),
    ("https://mapped.example/x", [f"::ffff:{METADATA}"], "alert.webhook_non_public"),
    ("https://v6.example/x", ["fd00:ec2::254"], "alert.webhook_non_public"),
    ("https://mixed.example/x", [PUBLIC, PRIVATE], "alert.webhook_non_public"),
    ("https://user:pw@public.example/x", [PUBLIC], "alert.webhook_credentials"),
    ("http://public.example/x", [PUBLIC], "alert.webhook_not_https"),
    ("https://gone.example/x", None, "alert.webhook_unresolvable"),
]


@pytest.mark.parametrize("url,answer,code", REFUSED)
def test_create_refuses_an_unsafe_webhook(client, net, url, answer, code):
    if answer is not None:
        net.host(httpx.URL(url).host, answer)
    refused = client.post(
        "/api/alerts", json={"kind": "error_rate", "threshold": 0.1, "webhook_url": url}
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == code
    for address in answer or []:  # what the name resolves to is not the caller's business
        assert address not in refused.text
    assert _rules() == {}


@pytest.mark.parametrize("url,answer,code", REFUSED)
def test_patch_refuses_an_unsafe_webhook_and_changes_nothing(client, net, url, answer, code):
    if answer is not None:
        net.host(httpx.URL(url).host, answer)
    rule_id = _stored_rule("r", "https://hook.example/before")
    refused = client.patch(
        f"/api/alerts/{rule_id}", json={"threshold": 0.5, "webhook_url": url}
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == code
    rule = _rules()["r"]
    assert (rule.webhook_url, rule.threshold) == ("https://hook.example/before", 0.1)


def test_a_public_webhook_is_saved_and_never_returned(client, net):
    net.host("hook.example", [PUBLIC])
    created = client.post("/api/alerts", json={
        "kind": "error_rate", "name": "r", "threshold": 0.1,
        "webhook_url": " https://hook.example/s3cret ",
    })
    assert created.status_code == 201, created.text
    assert created.json()["has_webhook"] is True and "s3cret" not in created.text
    assert "s3cret" not in client.get("/api/alerts").text  # a member route
    assert _rules()["r"].webhook_url == "https://hook.example/s3cret"
    assert net.connects == []  # saving resolves the name; it does not call the hook

    cleared = client.patch(f"/api/alerts/{created.json()['id']}", json={"webhook_url": ""})
    assert cleared.status_code == 200 and cleared.json()["has_webhook"] is False


def test_a_rule_with_an_old_unsafe_webhook_can_still_be_edited(client, net):
    """The URL is judged when it is sent, not whenever its rule is touched: an upgrade
    must not lock an administrator out of retuning or disabling a rule."""
    net.host("intranet.example", [PRIVATE])
    rule_id = _stored_rule("old", "https://intranet.example/x")
    patched = client.patch(f"/api/alerts/{rule_id}", json={"threshold": 0.5, "enabled": False})
    assert patched.status_code == 200, patched.text
    assert _rules()["old"].webhook_url == "https://intranet.example/x"


# ── on send ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("entrance", ["scheduler", "route"])
def test_a_stored_unsafe_webhook_is_not_called_and_does_not_stop_the_others(
    client, net, breaching, entrance
):
    net.host("intranet.example", [PRIVATE])
    net.host("metadata.example", [METADATA])
    net.host("hook.example", [PUBLIC])
    _stored_rule("private", "https://intranet.example/x")
    _stored_rule("metadata", "https://metadata.example/latest")
    _stored_rule("plain-http", "http://hook.example/x")
    _stored_rule("good", "https://hook.example/x")

    if entrance == "scheduler":
        _background_pass()
    else:
        assert client.post("/api/alerts/evaluate").json()["firing"] == 4

    # only the compliant rule reached the network, at the address that was checked
    assert net.connects == [(PUBLIC, 443)]
    rules = _rules()
    assert {rule.state for rule in rules.values()} == {"firing"}
    for name in ("private", "metadata", "plain-http"):
        detail = rules[name].last_detail
        assert detail.startswith("9/10 traces failed · webhook refused ("), detail
        assert PRIVATE not in detail and METADATA not in detail and "example" not in detail
        assert rules[name].last_notified_at is not None  # an attempt, like any failure
    assert rules["good"].last_detail == "9/10 traces failed · webhook ConnectError"
    # the stored URL is left for its administrator to replace
    assert rules["private"].webhook_url == "https://intranet.example/x"
    assert rules["plain-http"].webhook_url == "http://hook.example/x"


def test_a_name_that_turns_private_after_saving_is_refused_on_send(client, net, breaching):
    net.host("hook.example", [PUBLIC], [PRIVATE])
    created = client.post("/api/alerts", json={
        "kind": "error_rate", "name": "r", "threshold": 0.1,
        "webhook_url": "https://hook.example/x",
    })
    assert created.status_code == 201, created.text
    _background_pass()
    assert net.connects == []
    assert "webhook refused" in _rules()["r"].last_detail


def test_the_send_connects_to_the_address_it_checked(net, breaching):
    """DNS rebinding: a second lookup would get the internal address, so there is none."""
    net.host("hook.example", [PUBLIC], [PRIVATE])
    _stored_rule("r", "https://hook.example/x")
    _background_pass()
    assert net.lookups == ["hook.example"]
    assert net.connects == [(PUBLIC, 443)]


def test_a_proxy_in_the_environment_does_not_carry_the_send(net, breaching, monkeypatch):
    """A proxy would make the connection itself, past the pinned address (and verify the
    certificate against the bare IP)."""
    net.host("hook.example", [PUBLIC])
    net.host("proxy.internal", [PRIVATE])
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://proxy.internal:3128")
    _stored_rule("r", "https://hook.example/x")
    _background_pass()
    assert net.connects == [(PUBLIC, 443)]


def test_a_redirect_is_a_failed_delivery(net, breaching, monkeypatch):
    net.host("hook.example", [PUBLIC])
    seen: list[httpx.Request] = []

    def answer(self, request):
        seen.append(request)
        return httpx.Response(302, headers={"Location": f"https://{METADATA}/latest"})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    _stored_rule("r", "https://hook.example/x")
    _background_pass()
    assert [(r.method, r.url.host, r.headers["host"]) for r in seen] == [
        ("POST", PUBLIC, "hook.example")]
    assert _rules()["r"].last_detail == (
        "9/10 traces failed · webhook redirect refused (HTTP 302)")


def test_a_delivery_that_blows_up_does_not_stop_the_other_rules(net, breaching, monkeypatch):
    net.host("bad.example", [PUBLIC])
    net.host("hook.example", [PUBLIC])

    def answer(self, request):
        if request.headers["host"] == "bad.example":
            raise RuntimeError("anything at all")
        return httpx.Response(200)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    _stored_rule("bad", "https://bad.example/a b")
    _stored_rule("good", "https://hook.example/x")
    _background_pass()
    rules = _rules()
    assert rules["bad"].last_detail == "9/10 traces failed · webhook RuntimeError"
    assert rules["good"].last_detail == "9/10 traces failed · webhook HTTP 200"
