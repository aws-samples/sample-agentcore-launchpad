"""Every time an alert rule starts firing, its webhook is told once — whoever saw it first.

The console's "Re-check now" records state without posting, so the post it saw coming is
owed and the background check delivers it. These tests drive the two real entrances (the
route and the scheduler's tick) and stub only the outside world: DNS, httpx's transport
and the value a rule reads.
"""

import socket
import sqlite3
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, select
from sqlalchemy.exc import OperationalError

from app.core.db import SessionLocal, engine
from app.dlc import scheduler
from app.main import create_app
from app.models.dlc import SchedulerClaim
from app.models.ledger import AlertRule, Workspace
from app.services import alerts as alert_service

HOOK = "https://hook.example/x"
PUBLIC = "93.184.216.34"


class World:
    """What the rules read, and what the webhook endpoints answer."""

    def __init__(self):
        self.value: float | None = 0.0
        self.dns = {"hook.example": PUBLIC, "other.example": PUBLIC}
        self.answer = lambda request: httpx.Response(200)
        self.posts: list[tuple[str, dict]] = []  # (host, body) of every request that went out

    def read_value(self, rule, db, ws):
        return self.value, "no traffic" if self.value is None else f"read {self.value:g}"

    def getaddrinfo(self, host, port, *args, **kwargs):
        if host not in self.dns:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (self.dns[host], port))]

    def handle_request(self, request):
        body = httpx.Response(200, content=request.read()).json()
        self.posts.append((request.headers["host"], body))
        return self.answer(request)


@pytest.fixture
def world(monkeypatch):
    fake = World()
    monkeypatch.setattr(alert_service, "read_value", fake.read_value)
    monkeypatch.setattr(socket, "getaddrinfo", fake.getaddrinfo)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request",
                        lambda transport, request: fake.handle_request(request))
    monkeypatch.setattr(scheduler, "TASKS", tuple(
        task for task in scheduler.TASKS if task[0] == "dlc.alerts"))
    return fake


@pytest.fixture(autouse=True)
def _clean():
    def clear():
        with SessionLocal() as db:
            db.execute(delete(AlertRule))
            db.execute(delete(SchedulerClaim))
            db.commit()

    clear()
    yield
    clear()


@pytest.fixture
def client(world):
    with TestClient(create_app()) as test_client:
        yield test_client


@pytest.fixture
def rule_id(client) -> str:
    created = client.post("/api/alerts", json={
        "kind": "error_rate", "name": "errors", "threshold": 0.1, "webhook_url": HOOK})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def recheck(client) -> dict:
    """The console's "Re-check now"."""
    checked = client.post("/api/alerts/evaluate?notify=false")
    assert checked.status_code == 200, checked.text
    return checked.json()


def background(worker: str = "one") -> None:
    """The scheduler's tick, five minutes after the last one."""
    with SessionLocal() as db:
        db.execute(delete(SchedulerClaim))
        db.commit()
    out = scheduler.tick(worker=worker)["dlc.alerts"]
    assert [row for row in out["workspaces"] if "error" in row] == []


def stored(rule_id: str) -> AlertRule:
    with SessionLocal() as db:
        return db.scalar(select(AlertRule).where(AlertRule.id == rule_id))


def backdate(rule_id: str, age: timedelta) -> None:
    """Make what the rule still owes `age` old."""
    with SessionLocal() as db:
        rule = db.get(AlertRule, rule_id)
        rule.last_fired_at = datetime.now(UTC) - age
        rule.owed_notices = [{**notice, "fired_at": rule.last_fired_at.isoformat()}
                             for notice in rule.owed_notices]
        db.commit()


# ── who saw it first does not matter ────────────────────────────────────────────


def test_a_recheck_that_sees_it_first_does_not_swallow_the_webhook(client, world, rule_id):
    world.value = 0.9
    recheck(client)
    recheck(client)
    assert world.posts == []  # the console never pages anyone
    background()
    assert [(host, body["rule_id"]) for host, body in world.posts] == [
        ("hook.example", rule_id)]
    assert "errors is firing: error_rate = 0.9 (above 0.1)" in world.posts[0][1]["text"]
    background()
    recheck(client)
    background()
    assert len(world.posts) == 1  # once per trigger, however long it lasts


def test_each_trigger_gets_its_own_webhook(client, world, rule_id):
    for _ in range(2):
        world.value = 0.9
        recheck(client)
        background()
        world.value = 0.0
        background()
    assert len(world.posts) == 2
    assert world.posts[0][1]["fired_at"] != world.posts[1][1]["fired_at"]


def test_a_trigger_that_recovered_before_the_background_check_is_still_told(
    client, world, rule_id
):
    world.value = 0.9
    recheck(client)
    world.value = 0.02
    recheck(client)
    background()
    background()
    ((_, body),) = world.posts
    # it says what was, not that the rule is firing now
    assert "errors was firing at " in body["text"] and "It is now ok." in body["text"]
    assert (body["state"], body["value"], body["detail"]) == ("ok", 0.9, "read 0.9")


def test_two_triggers_between_background_checks_are_both_told(client, world, rule_id):
    for value in (0.8, 0.0, 0.9):
        world.value = value
        recheck(client)
    background()
    background()
    assert [body["value"] for _, body in world.posts] == [0.8, 0.9]
    assert "was firing at" in world.posts[0][1]["text"]
    assert "is firing: " in world.posts[1][1]["text"]


def test_a_value_that_becomes_unreadable_does_not_drop_it(client, world, rule_id):
    world.value = 0.9
    recheck(client)
    world.value = None
    background()
    ((_, body),) = world.posts
    assert "It is now unknown." in body["text"]


def test_an_evaluation_that_notifies_delivers_what_is_owed_too(client, world, rule_id):
    world.value = 0.9
    recheck(client)
    assert client.post("/api/alerts/evaluate").status_code == 200
    background()
    assert len(world.posts) == 1


# ── failures ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("failure", [
    lambda request: httpx.Response(503),
    lambda request: (_ for _ in ()).throw(httpx.ConnectError("refused")),
])
def test_a_failed_delivery_is_sent_again_until_it_succeeds(client, world, rule_id, failure):
    world.value, ok, world.answer = 0.9, world.answer, failure
    background()
    background()
    world.answer = ok
    background()
    background()
    assert len(world.posts) == 3  # two failures and the one that arrived
    assert stored(rule_id).last_notified_at is not None


def test_a_failure_stays_visible_until_it_is_delivered(client, world, rule_id):
    world.value, ok, world.answer = 0.9, world.answer, lambda request: httpx.Response(503)
    background()
    assert recheck(client)["rules"][0]["last_detail"] == "read 0.9 · webhook HTTP 503"
    world.answer = ok
    background()
    assert stored(rule_id).last_detail == "read 0.9 · webhook HTTP 200"
    background()
    assert stored(rule_id).last_detail == "read 0.9"


def test_a_dead_endpoint_is_given_up_on(client, world, rule_id):
    world.value, world.answer = 0.9, lambda request: httpx.Response(404)
    for _ in range(alert_service.MAX_SEND_ATTEMPTS + 3):
        background()
    assert len(world.posts) == alert_service.MAX_SEND_ATTEMPTS
    assert stored(rule_id).last_detail == "read 0.9 · webhook HTTP 404"  # and it says why


def test_no_answer_is_not_sent_twice(client, world, rule_id):
    """The request went out and may have been acted on: a slow endpoint would otherwise
    be paged every five minutes for one trigger."""
    def slow(request):
        raise httpx.ReadTimeout("no answer")

    world.value, world.answer = 0.9, slow
    background()
    background()
    assert len(world.posts) == 1


# ── refused addresses and changed webhooks ──────────────────────────────────────


def test_a_refused_address_is_told_once_the_webhook_is_replaced(client, world, rule_id):
    world.value, world.dns["hook.example"] = 0.9, "10.1.2.3"
    for _ in range(alert_service.MAX_SEND_ATTEMPTS + 1):  # longer than it keeps trying
        background()
    assert world.posts == [] and "webhook refused" in stored(rule_id).last_detail
    assert client.patch(f"/api/alerts/{rule_id}", json={
        "webhook_url": "https://other.example/y"}).status_code == 200
    background()
    background()
    assert [host for host, _ in world.posts] == ["other.example"]


def test_a_name_that_resolves_again_is_told(client, world, rule_id):
    world.value = 0.9
    address = world.dns.pop("hook.example")
    background()
    assert world.posts == []
    world.dns["hook.example"] = address
    background()
    assert len(world.posts) == 1


def test_a_webhook_changed_before_delivery_gets_it_and_the_old_one_does_not(
    client, world, rule_id
):
    world.value = 0.9
    recheck(client)
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": "https://other.example/y"})
    background()
    assert [host for host, _ in world.posts] == ["other.example"]


def test_changing_the_webhook_after_delivery_does_not_repeat_it(client, world, rule_id):
    world.value = 0.9
    background()
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": "https://other.example/y"})
    background()
    assert [host for host, _ in world.posts] == ["hook.example"]


def test_a_webhook_added_while_the_rule_is_firing_is_told(client, world, rule_id):
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": None})
    world.value = 0.9
    background()
    background()
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": HOOK})
    background()
    background()
    assert len(world.posts) == 1


def test_a_webhook_added_after_recovery_hears_nothing_of_the_past(client, world, rule_id):
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": None})
    world.value = 0.9
    background()
    world.value = 0.0
    background()
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": HOOK})
    background()
    assert world.posts == []


# ── disabled rules ──────────────────────────────────────────────────────────────


def test_a_disabled_rule_is_silent_and_told_once_enabled_again(client, world, rule_id):
    world.value = 0.9
    recheck(client)
    client.patch(f"/api/alerts/{rule_id}", json={"enabled": False})
    background()
    assert world.posts == []
    client.patch(f"/api/alerts/{rule_id}", json={"enabled": True})
    background()
    background()
    assert len(world.posts) == 1


@pytest.mark.parametrize("value,told", [(0.0, 0), (0.9, 1)])
def test_an_old_trigger_is_told_only_if_the_rule_still_fires(client, world, rule_id, value, told):
    """Enabled again (or started again) days later: a breach long over is not news."""
    world.value = 0.9
    recheck(client)
    client.patch(f"/api/alerts/{rule_id}", json={"enabled": False})
    backdate(rule_id, alert_service.LATE_NOTICE_MAX_AGE + timedelta(hours=1))
    client.patch(f"/api/alerts/{rule_id}", json={"enabled": True})
    world.value = value
    background()
    background()
    assert len(world.posts) == told


# ── restarts and overlapping passes ─────────────────────────────────────────────


class Killed(BaseException):
    """The process going away: nothing in the backend catches it."""


def test_a_restart_before_the_send_delivers_it_afterwards(client, world, rule_id, monkeypatch):
    def killed(*args, **kwargs):
        raise Killed

    world.value = 0.9
    with monkeypatch.context() as patch:
        patch.setattr(alert_service.webhook_safety, "post_json", killed)
        with SessionLocal() as db, pytest.raises(Killed):
            scheduler.evaluate_alerts(db)
    assert stored(rule_id).state == "firing" and world.posts == []

    background("after-the-restart")  # at once: the dead process may still be sending
    assert world.posts == []
    with SessionLocal() as db:
        rule = db.get(AlertRule, rule_id)
        rule.notify_claimed_at = datetime.now(UTC) - alert_service.SEND_CLAIM_STALE
        db.commit()
    background("after-the-restart")
    background("after-the-restart")
    assert len(world.posts) == 1


def test_overlapping_passes_send_one_webhook(client, world, rule_id):
    """An API caller's evaluation while the scheduler's send is still waiting."""
    sending, release = threading.Event(), threading.Event()

    def wait(request):
        sending.set()
        assert release.wait(10)
        return httpx.Response(200)

    world.value, world.answer = 0.9, wait
    pass_one = threading.Thread(target=background)
    pass_one.start()
    try:
        assert sending.wait(10)
        assert client.post("/api/alerts/evaluate").status_code == 200
    finally:
        release.set()
        pass_one.join(10)
    background()
    assert len(world.posts) == 1


def test_a_trigger_recorded_during_a_send_is_not_lost(client, world, rule_id):
    def meanwhile(request):
        if len(world.posts) == 1:
            for value in (0.0, 0.7):
                world.value = value
                recheck(client)
        return httpx.Response(200)

    world.value, world.answer = 0.9, meanwhile
    background()
    background()
    assert [body["value"] for _, body in world.posts] == [0.9, 0.7]


def test_two_passes_seeing_the_same_transition_owe_one_webhook(client, world, rule_id,
                                                              monkeypatch):
    """The other pass records it between this one's look at the rule and its write."""
    world.value = 0.9
    judge, nested = alert_service.breached, []

    def breached(rule, value):
        if not nested:
            nested.append(True)
            assert client.post("/api/alerts/evaluate").status_code == 200
        return judge(rule, value)

    monkeypatch.setattr(alert_service, "breached", breached)
    background()
    background()
    assert len(world.posts) == 1


def test_a_trigger_given_up_on_does_not_come_back_with_the_next_one(client, world, rule_id):
    ok, world.answer = world.answer, lambda request: httpx.Response(503)
    world.value = 0.8
    for _ in range(alert_service.MAX_SEND_ATTEMPTS - 1):
        background()
    world.value = 0.0
    background()  # the last attempt, for a trigger that is over
    world.posts.clear()
    world.value, world.answer = 0.9, ok
    background()
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": "https://other.example/y"})
    background()
    assert [(host, body["value"]) for host, body in world.posts] == [("hook.example", 0.9)]


# ── a busy ledger ───────────────────────────────────────────────────────────────


@pytest.fixture
def ledger_lock():
    """Another writer of the ledger, which the app waits 0.1 s for instead of 5."""
    def impatient(connection, _record):
        connection.execute("PRAGMA busy_timeout = 100")

    event.listen(engine, "connect", impatient)
    other = sqlite3.connect(engine.url.database, check_same_thread=False, isolation_level=None)
    yield other
    other.rollback()
    other.close()
    event.remove(engine, "connect", impatient)


def second_rule(client, **fields) -> str:
    created = client.post("/api/alerts", json={
        "kind": "error_rate", "name": "second", "threshold": 0.1, **fields})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def expire_claim(rule_id: str) -> None:
    with SessionLocal() as db:
        rule = db.get(AlertRule, rule_id)
        if rule.notify_claimed_at is not None:
            rule.notify_claimed_at = datetime.now(UTC) - alert_service.SEND_CLAIM_STALE
            db.commit()


def test_a_ledger_busy_after_the_send_does_not_repeat_it(client, world, rule_id, ledger_lock):
    other = second_rule(client)

    def answer(request):
        ledger_lock.execute("BEGIN IMMEDIATE")
        threading.Timer(1, ledger_lock.rollback).start()
        return httpx.Response(200)

    world.value, world.answer = 0.9, answer
    background()
    assert stored(rule_id).owed_notices is None and stored(other).state == "firing"
    expire_claim(rule_id)
    background()
    assert len(world.posts) == 1


def test_one_rules_database_error_costs_only_that_rule(
    client, world, rule_id, ledger_lock, monkeypatch
):
    """Longer than a pass waits: the lock goes only once the next rule is read."""
    monkeypatch.setattr(alert_service, "SETTLE_RETRY_SECONDS", 0)
    other = second_rule(client)

    def read(rule, db, ws):
        if rule.id == other:
            ledger_lock.rollback()
        return 0.9, "read 0.9"

    def answer(request):
        ledger_lock.execute("BEGIN IMMEDIATE")
        return httpx.Response(200)

    monkeypatch.setattr(alert_service, "read_value", read)
    world.answer = answer
    checked = client.post("/api/alerts/evaluate")
    assert checked.status_code == 200, checked.text
    body = checked.json()
    assert body["failed"] == 1 and [rule["id"] for rule in body["rules"]] == [other]
    assert stored(other).state == "firing"


def test_a_rules_half_written_result_is_undone_and_told_later(client, world, rule_id):
    """The ledger fails after taking the new state and before the notice it owes. Kept in
    the session, the next rule's commit would save that state, and nobody would be told."""
    other, broken = second_rule(client), []

    def fail_once(conn, cursor, statement, *_):
        if not broken and statement.startswith("UPDATE alert_rules"):
            broken.append(statement)
            raise OperationalError(statement, None, Exception("disk I/O error"))

    world.value = 0.9
    event.listen(engine, "after_cursor_execute", fail_once)
    try:
        checked = client.post("/api/alerts/evaluate").json()
    finally:
        event.remove(engine, "after_cursor_execute", fail_once)
    assert checked["failed"] == 1 and [rule["id"] for rule in checked["rules"]] == [other]
    assert stored(rule_id).state == "unknown"
    background()
    background()
    assert [body["rule_id"] for _, body in world.posts] == [rule_id]


def test_the_claim_outlasts_a_send_and_the_record_of_it():
    sqlite_wait = 5  # sqlite3's default; the last try and its commit may each take it
    assert alert_service.SEND_CLAIM_STALE.total_seconds() > (
        alert_service.webhook_safety.DEADLINE_SECONDS + alert_service.SETTLE_RETRY_SECONDS
        + 2 * sqlite_wait)


# ── no answer ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("error", [
    httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError])
def test_no_answer_is_shown_while_firing_and_sent_again_only_on_request(
    client, world, rule_id, error
):
    def no_answer(request):
        raise error("nothing came back")

    world.value, ok, world.answer = 0.9, world.answer, no_answer
    for _ in range(3):
        background()
    recheck(client)
    assert len(world.posts) == 1  # it may have been acted on: never repeated by itself
    assert stored(rule_id).last_detail == f"read 0.9 · webhook {error.__name__}"

    world.answer = ok
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": HOOK})
    background()
    background()
    assert len(world.posts) == 2 and stored(rule_id).last_detail == "read 0.9"


def test_no_answer_to_one_trigger_does_not_lose_the_next(client, world, rule_id):
    for value in (0.8, 0.0, 0.9):
        world.value = value
        recheck(client)
    ok = world.answer

    def no_answer_at_first(request):
        if len(world.posts) == 1:
            raise httpx.ReadTimeout("nothing came back")
        return ok(request)

    world.answer = no_answer_at_first
    for _ in range(3):
        background()
    assert [body["value"] for _, body in world.posts] == [0.8, 0.9]


def test_no_answer_is_forgotten_once_the_trigger_is_over(client, world, rule_id):
    def no_answer(request):
        raise httpx.ReadTimeout("nothing came back")

    world.value, world.answer = 0.9, no_answer
    background()
    world.value = 0.0
    background()
    assert stored(rule_id).last_detail == "read 0"
    client.patch(f"/api/alerts/{rule_id}", json={"webhook_url": HOOK})
    background()
    assert len(world.posts) == 1


def test_a_reading_older_than_the_recorded_one_is_not_a_new_trigger(
    client, world, rule_id, monkeypatch
):
    """Told and still firing; a slow pass read that, and meanwhile a re-check recorded
    the recovery."""
    world.value = 0.9
    background()
    slow = []

    def read(rule, db, ws):
        if not slow:
            slow.append(True)
            world.value = 0.0
            recheck(client)
            return 0.9, "read 0.9"
        return world.read_value(rule, db, ws)

    monkeypatch.setattr(alert_service, "read_value", read)
    background()
    assert stored(rule_id).state == "ok"
    background()
    assert len(world.posts) == 1


def test_a_rule_reset_during_the_check_is_judged_again(client, world, rule_id, monkeypatch):
    """`sync_budget_rule` sets a retuned budget rule back to `unknown` to have it told
    again; a pass about to record the same rule must not write over that."""
    world.value = 0.9
    background()
    judge, resets = alert_service.breached, []

    def breached(rule, value):
        if not resets:
            resets.append(True)
            with SessionLocal() as db:
                db.get(AlertRule, rule_id).state = "unknown"
                db.commit()
        return judge(rule, value)

    monkeypatch.setattr(alert_service, "breached", breached)
    background()
    background()
    assert len(world.posts) == 2


# ── a host that is down ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("failure", ["refused", "connect-timeout", "no-dns", "hangs"])
def test_a_host_that_is_down_is_tried_once_per_pass(client, world, monkeypatch, failure):
    """Each try can hold the scheduler's only thread for 15 s. The other rules on that
    host wait for the next pass, and a rule on another host is not held up."""
    world.dns["dead.example"] = PUBLIC
    dead = [second_rule(client, name=f"dead{i}", webhook_url=f"https://dead.example/{i}")
            for i in range(4)]
    alive = second_rule(client, name="alive", webhook_url=HOOK)
    tries, hang, ok = [], threading.Event(), world.answer

    def lookup(host, port, *args, **kwargs):
        if host == "dead.example":
            tries.append(host)
            if failure == "no-dns":
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
            if failure == "hangs":
                hang.wait(10)
        return world.getaddrinfo(host, port)

    def answer(request):
        if request.headers["host"] == "dead.example":
            if failure == "refused":
                raise httpx.ConnectError("refused")
            if failure == "connect-timeout":
                raise httpx.ConnectTimeout("no route")
        return ok(request)

    with monkeypatch.context() as patch:
        patch.setattr(socket, "getaddrinfo", lookup)
        patch.setattr(alert_service.webhook_safety, "DEADLINE_SECONDS", 0.3)
        world.value, world.answer = 0.9, answer
        for done in (1, 2):
            background()
            assert len(tries) == done
        assert [body["rule_id"] for host, body in world.posts if host != "dead.example"] == [
            alive]
        # waiting costs no attempt
        assert [stored(rule).owed_notices[0]["attempts"] for rule in dead] == [2, 0, 0, 0]
    hang.set()
    for thread in threading.enumerate():
        if thread.name == "webhook-delivery":  # called off by httpcore's trace, not by a stub
            thread.join(10)

    world.answer = ok
    world.posts.clear()
    background()
    background()
    assert [body["rule_id"] for _, body in world.posts] == dead


def test_one_bad_webhook_does_not_hold_up_others_on_its_host(client, world, rule_id):
    """Every Slack hook is on one host: that one was deleted says nothing of the rest."""
    other = second_rule(client, webhook_url="https://hook.example/other")
    world.value, world.answer = 0.9, lambda request: httpx.Response(
        404 if request.url.path == "/x" else 200)
    background()
    assert [body["rule_id"] for _, body in world.posts] == [rule_id, other]


def test_a_workspace_deleted_during_the_check_does_not_stop_the_later_ones(
    client, world, rule_id, monkeypatch
):
    ids = ("w-a", "w-gone", "w-last")
    try:
        with SessionLocal() as db:
            for i, name in enumerate(ids):
                db.add(Workspace(id=name, name=name, account_id=f"11112222333{i}",
                                 region="eu-west-1"))
            db.add(AlertRule(workspace_id="w-last", kind="error_rate", threshold=0.1))
            db.commit()
        world.value = 0.9
        recheck(client)
        with SessionLocal() as db:  # another pass is sending: this one's claim rolls back
            db.get(AlertRule, rule_id).notify_claimed_at = datetime.now(UTC)
            db.commit()
        read = []

        def read_value(rule, db, ws):
            read.append(ws.id)
            with SessionLocal() as other:
                other.execute(delete(Workspace).where(Workspace.id == "w-gone"))
                other.commit()
            return 0.9, "read 0.9"

        monkeypatch.setattr(alert_service, "read_value", read_value)
        with SessionLocal() as db:
            out = scheduler.evaluate_alerts(db)["workspaces"]
    finally:
        with SessionLocal() as db:
            db.execute(delete(Workspace).where(Workspace.id.in_(ids)))
            db.commit()
    assert read == ["default", "w-last"]
    assert [row["workspace_id"] for row in out if "error" in row] == ["w-gone"]


# ── what the reviewed tests left open ───────────────────────────────────────────


def test_a_failed_send_counts_for_everything_waiting(client, world, rule_id):
    for value in (0.8, 0.0, 0.9):
        world.value = value
        recheck(client)
    world.answer = lambda request: httpx.Response(503)
    for _ in range(alert_service.MAX_SEND_ATTEMPTS + 3):
        background()
    assert len(world.posts) == alert_service.MAX_SEND_ATTEMPTS  # not that many for each


def test_a_trigger_still_going_on_is_told_with_its_latest_value(client, world, rule_id):
    for value in (0.8, 0.95):
        world.value = value
        recheck(client)
    background()
    ((_, body),) = world.posts
    assert (body["value"], body["detail"]) == (0.95, "read 0.95")


def test_a_workspace_that_fails_leaves_the_later_ones_a_working_session(
    client, world, rule_id, ledger_lock, monkeypatch
):
    """The ledger is busy when the first one writes its budget rules."""
    sync = alert_service.sync_budget_rules

    def busy(db, workspace_id):
        if workspace_id != "default":
            return sync(db, workspace_id)
        ledger_lock.execute("BEGIN IMMEDIATE")
        try:
            db.add(AlertRule(workspace_id="default", kind="cost_mtd_usd", threshold=1))
            db.flush()
        finally:
            ledger_lock.rollback()

    monkeypatch.setattr(alert_service, "sync_budget_rules", busy)
    try:
        with SessionLocal() as db:
            db.add(Workspace(id="w-later", name="w-later", account_id="111122223333",
                             region="eu-west-1"))
            db.add(AlertRule(workspace_id="w-later", kind="error_rate", threshold=0.1))
            db.commit()
        world.value = 0.9
        with SessionLocal() as db:
            out = scheduler.evaluate_alerts(db)["workspaces"]
    finally:
        with SessionLocal() as db:
            db.execute(delete(Workspace).where(Workspace.id == "w-later"))
            db.commit()
    assert out == [{"workspace_id": "default", "error": "OperationalError"},
                   {"workspace_id": "w-later", "firing": 1}]
