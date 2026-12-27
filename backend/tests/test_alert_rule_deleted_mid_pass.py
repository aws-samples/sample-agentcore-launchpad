"""An alert rule deleted while a check is running costs only that rule (#278).

A check reads every rule's value from AWS (up to tens of seconds each), so a rule can be
deleted from the console meanwhile. These tests delete it through the real route, from
inside the check's own reads and sends, and run the check through its two real entrances:
the re-check route and the scheduler's pass.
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

FIRING = (0.9, "9/10 traces failed")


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
def posted(monkeypatch):
    """The rule ids whose webhook was called; the network behind them is a stub."""
    seen: list[str] = []

    def answer(self, request):
        seen.append(httpx.Response(200, content=request.read()).json()["rule_id"])
        return httpx.Response(200)

    monkeypatch.setattr(socket, "getaddrinfo", lambda host, port, *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))])
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", answer)
    return seen


def _rule(name: str) -> str:
    with SessionLocal() as db:
        rule = AlertRule(workspace_id=DEFAULT_WORKSPACE_ID, kind="error_rate", name=name,
                         comparison="above", threshold=0.1, window="24h",
                         webhook_url="https://hook.example/x")
        db.add(rule)
        db.commit()
        return rule.id


def _states() -> dict[str, str]:
    with SessionLocal() as db:
        return {rule.name: rule.state for rule in db.scalars(select(AlertRule)).all()}


def _check(client, entrance: str) -> None:
    if entrance == "scheduler":
        with SessionLocal() as db:
            out = scheduler.evaluate_alerts(db)
        assert [row for row in out["workspaces"] if "error" in row] == []
        return
    checked = client.post("/api/alerts/evaluate")
    assert checked.status_code == 200, checked.text
    assert "doomed" not in {rule["name"] for rule in checked.json()["rules"]}


@pytest.mark.parametrize("entrance", ["route", "scheduler"])
def test_deleted_while_its_own_value_is_read(client, posted, monkeypatch, entrance):
    first, doomed, last = _rule("first"), _rule("doomed"), _rule("last")

    def read(rule, db, ws):
        if rule.name == "doomed":
            assert client.delete(f"/api/alerts/{doomed}").status_code == 200
        return FIRING

    monkeypatch.setattr(alert_service, "read_value", read)
    _check(client, entrance)
    assert _states() == {"first": "firing", "last": "firing"}  # and not written back
    assert posted == [first, last]  # a deleted rule notifies nobody


@pytest.mark.parametrize("entrance", ["route", "scheduler"])
def test_deleted_before_its_turn(client, posted, monkeypatch, entrance):
    first, doomed = _rule("first"), _rule("doomed")
    read_rules = []

    def read(rule, db, ws):
        read_rules.append(rule.name)
        client.delete(f"/api/alerts/{doomed}")
        return FIRING

    monkeypatch.setattr(alert_service, "read_value", read)
    _check(client, entrance)
    assert read_rules == ["first"]  # no billed read for a rule that is gone
    assert _states() == {"first": "firing"} and posted == [first]


@pytest.mark.parametrize("entrance", ["route", "scheduler"])
def test_deleted_between_the_last_look_and_the_write(client, posted, monkeypatch, entrance):
    _rule("first"), _rule("doomed"), _rule("last")
    monkeypatch.setattr(alert_service, "read_value", lambda rule, db, ws: FIRING)
    judge = alert_service.breached

    def breached(rule, value):
        if rule.name == "doomed":
            client.delete(f"/api/alerts/{rule.id}")
        return judge(rule, value)

    monkeypatch.setattr(alert_service, "breached", breached)
    _check(client, entrance)
    assert _states() == {"first": "firing", "last": "firing"}


@pytest.mark.parametrize("entrance", ["route", "scheduler"])
def test_deleted_while_its_webhook_is_called(client, posted, monkeypatch, entrance):
    _rule("first"), _rule("doomed"), _rule("last")
    monkeypatch.setattr(alert_service, "read_value", lambda rule, db, ws: FIRING)
    send = alert_service.webhook_safety.post_json

    def post_json(url, body, **kwargs):
        with SessionLocal() as db:
            doomed = db.get(AlertRule, body["rule_id"])
            if doomed.name == "doomed":
                client.delete(f"/api/alerts/{doomed.id}")
        return send(url, body, **kwargs)

    monkeypatch.setattr(alert_service.webhook_safety, "post_json", post_json)
    _check(client, entrance)
    assert _states() == {"first": "firing", "last": "firing"}


def test_a_change_made_while_the_value_is_read_counts(client, posted, monkeypatch):
    """The read takes a while; the rule is judged as it is when the value arrives."""
    raised, disabled, moved = _rule("raised"), _rule("disabled"), _rule("moved")
    changes = {raised: {"threshold": 0.95}, disabled: {"enabled": False},
               moved: {"webhook_url": ""}}

    def read(rule, db, ws):
        assert client.patch(f"/api/alerts/{rule.id}", json=changes[rule.id]).status_code == 200
        return FIRING

    monkeypatch.setattr(alert_service, "read_value", read)
    _check(client, "scheduler")
    assert _states() == {"raised": "ok", "disabled": "unknown", "moved": "firing"}
    assert posted == []
