"""Deleting a steward conversation under the DeleteEvent quota.

A few turns write a few hundred Memory events and AgentCore takes 5 deletes a second per
actor and session: deletes are paced and a throttled one retried, and what one request
cannot finish goes on in the background while the conversation is already hidden.

Hermetic: the Memory data plane is a throttling double and time is a counter.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.core.project_scope import project_context
from app.greenlight_steward import history, retention, service
from app.greenlight_steward import memory as steward_memory
from app.models.greenlight import GreenlightChange, GreenlightConversation
from tests.test_greenlight_history import (  # noqa: F401
    NOW,
    PROJECT,
    change,
    conversation,
    db,
    steward,
)

WORKSPACE = SimpleNamespace(id="default")
SESSION = ("a1__u1", "s" * 40)


def _error(code):
    exc = RuntimeError(code)
    exc.response = {"Error": {"Code": code}}
    return exc


class Throttling:
    """``quota`` deletes a second, then ``ThrottledException``; ``refuse`` fails them all."""

    def __init__(self, count, clock, *, quota=5):
        self.events = [f"e{i}" for i in range(count)]
        self.clock = clock
        self.quota = quota
        self.refuse = None
        self.gone = set()
        self.times = []
        self.throttled = 0

    def list_events(self, *, maxResults, nextToken=None, **kw):
        start = int(nextToken or 0)
        page = self.events[start:start + maxResults]
        more = start + maxResults < len(self.events)
        return {"events": [{"eventId": e} for e in page],
                **({"nextToken": str(start + maxResults)} if more else {})}

    def delete_event(self, *, eventId, **kw):
        if self.refuse:
            raise self.refuse
        if eventId in self.gone:
            self.events.remove(eventId)
            raise _error("ResourceNotFoundException")
        now = self.clock.now
        if len([t for t in self.times if now - t < 1.0]) >= self.quota:
            self.throttled += 1
            raise _error("ThrottledException")
        self.times.append(now)
        self.events.remove(eventId)


class Clock:
    now = 0.0

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    out = Clock()
    monkeypatch.setattr(steward_memory, "_clock", lambda: out.now)
    monkeypatch.setattr(steward_memory, "_sleep", out.sleep)
    return out


@pytest.fixture
def spawned(monkeypatch):
    """Background finishers, held until the test runs them."""
    jobs = []
    monkeypatch.setattr(history, "_spawn", jobs.append)
    return jobs


def _conversation(db, steward, **fields):  # noqa: F811
    return conversation(db, steward, memory_id="m-1", memory_actor=SESSION[0], **fields)


def _delete(db, row, client):  # noqa: F811
    with project_context(PROJECT):
        return history.delete_conversation(db, row, WORKSPACE, memory_client=client)


def test_deletes_are_paced_under_the_quota(db, steward, clock, spawned):  # noqa: F811
    row = _conversation(db, steward)
    client = Throttling(30, clock)
    assert _delete(db, row, client) == {"deleted": row.id, "memory_events": 30}
    assert (client.events, client.throttled, spawned) == ([], 0, [])
    assert clock.now >= 29 * steward_memory.DELETE_INTERVAL_S


def test_a_throttled_delete_is_retried(db, steward, clock, spawned):  # noqa: F811
    row = _conversation(db, steward)
    client = Throttling(6, clock, quota=1)  # somebody else uses the account's quota
    assert _delete(db, row, client)["memory_events"] == 6
    assert client.events == [] and client.throttled > 0
    db.expire_all()
    assert db.get(GreenlightConversation, row.id) is None


def test_an_event_already_gone_does_not_stop_the_rest(db, steward, clock,  # noqa: F811
                                                      spawned):
    row = _conversation(db, steward)
    client = Throttling(5, clock)
    client.gone = {"e1"}
    assert "pending" not in _delete(db, row, client)
    assert client.events == []


def test_a_long_conversation_is_hidden_at_once_and_finished_later(
        db, steward, clock, spawned):  # noqa: F811
    row = _conversation(db, steward)
    card = change(db, row, "pending")
    client = Throttling(262, clock)
    out = _delete(db, row, client)
    assert out["pending"] is True and 0 < out["memory_events"] < 262
    assert clock.now <= history.DELETE_WAIT_S + 1
    assert len(spawned) == 1
    db.expire_all()
    # the row still points at the events that are left, and nobody is shown it
    held = db.get(GreenlightConversation, row.id)
    assert held.deleting_at is not None and client.events
    assert db.get(GreenlightChange, card.id).status == "expired"
    with project_context(PROJECT):
        listed = history.list_conversations(db, held.workspace_id, held.scope_kind,
                                            held.scope_ref, held.owner_principal)
        assert listed == {"items": [], "resume": None}
        [shown] = history.scope_changes(db, held.workspace_id, held.scope_kind,
                                        held.scope_ref, held.owner_principal)
        assert shown["conversation"]["exists"] is False
        with pytest.raises(AppError):
            service.owned_conversation(db, held.workspace_id, held.id, held.owner_principal)
        with pytest.raises(AppError):
            service.visible_conversation(db, held.workspace_id, held.id)
        with pytest.raises(AppError):
            service._claim(db, held.id)

    assert history.finish_deletions(db, workspace_of=lambda _ws: WORKSPACE,
                                    memory_client=client) == {"deleted": 1, "kept": 0}
    db.expire_all()
    assert client.events == [] and db.get(GreenlightConversation, row.id) is None
    assert db.get(GreenlightChange, card.id) is not None


def test_a_deletion_that_fails_later_keeps_its_row_and_is_tried_again(
        db, steward, clock, spawned):  # noqa: F811
    row = _conversation(db, steward)
    client = Throttling(100, clock)
    _delete(db, row, client)
    client.refuse = _error("AccessDeniedException")
    again = {"workspace_of": lambda _ws: WORKSPACE, "memory_client": client}
    assert history.finish_deletions(db, **again) == {"deleted": 0, "kept": 1}
    db.expire_all()
    assert db.get(GreenlightConversation, row.id) is not None
    # the hourly pass starts it again (a restart does the same from the app's startup)
    spawned.clear()
    with project_context(PROJECT):
        retention.run(db, now=NOW + timedelta(days=1), workspace_of=lambda _ws: WORKSPACE)
    assert len(spawned) == 1
    client.refuse = None
    assert history.finish_deletions(db, **again) == {"deleted": 1, "kept": 0}
    assert client.events == []


def test_a_refused_delete_keeps_the_conversation_in_the_list(db, steward, clock,  # noqa: F811
                                                             spawned):
    row = _conversation(db, steward)
    client = Throttling(3, clock)
    client.refuse = _error("AccessDeniedException")
    with pytest.raises(AppError) as err:
        _delete(db, row, client)
    assert err.value.code == "greenlight_steward.memory_delete_failed"
    db.expire_all()
    assert db.get(GreenlightConversation, row.id).deleting_at is None and spawned == []


def test_startup_takes_up_an_unfinished_deletion(db, steward, clock, spawned):  # noqa: F811
    assert history.resume_deletions() is False and spawned == []
    row = _conversation(db, steward)
    _delete(db, row, Throttling(100, clock))
    spawned.clear()
    assert history.resume_deletions() is True and len(spawned) == 1
