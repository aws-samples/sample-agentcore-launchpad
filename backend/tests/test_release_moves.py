"""Moving `live` can outlast the request that asked for it, and AWS may see a changed role
late (`dlc/releases.moving`, `agent_images.move_endpoint`)."""

import random
import threading
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.project_scope import project_context
from app.dlc import releases
from app.models.ledger import Agent
from app.services import agent_images

from .conftest import client_error
from .image_world import byoc, uri
from .skill_world import MINE, set_agent
from .test_image_guard import deployed, gate, redeploy, release, world  # noqa: F401

WAIT = agent_images.ROLE_CHANGE_S


@pytest.fixture
def released(world, monkeypatch):  # noqa: F811
    """(world, agent): v2, v3 and v4 were released; `live` serves 4, the role has let go of
    what 2 needs."""
    agent_id = gate(world, monkeypatch)
    release(world, agent_id, "team/v2")
    release(world, agent_id, "team/v3")
    yield world, agent_id
    releases._MOVES.clear()


def post(w, agent_id, action, **body):
    return w.client_.post(f"/api/agents/{agent_id}/release/{action}", json=body,
                          headers={"X-Project": MINE})


def page(w, agent_id) -> dict:
    return w.client_.get(f"/api/agents/{agent_id}/release", headers={"X-Project": MINE}).json()


def live(w) -> str:
    return w.control.runtimes["mine-1"]["endpoints"]["live"]


class Slow:
    """AWS takes its time with an endpoint, until `done` is set."""

    def __init__(self, monkeypatch) -> None:
        self.asked, self.done, self.calls = threading.Event(), threading.Event(), 0
        real = releases.point_endpoint

        def point(*args, **kwargs):
            self.calls += 1
            self.asked.set()
            assert self.done.wait(20)
            return real(*args, **kwargs)

        monkeypatch.setattr(releases, "point_endpoint", point)


def in_background(call):
    out = []
    thread = threading.Thread(target=lambda: out.append(call()))
    thread.start()
    return lambda: (thread.join(20), out[0])[1]


# ── the request is gone, the move is not ────────────────────────────────────


def test_a_move_can_be_watched_and_is_the_only_one(released, monkeypatch):
    w, agent_id = released
    slow = Slow(monkeypatch)
    answer = in_background(lambda: post(w, agent_id, "rollback", request_id="r1",
                                        expect_version="4"))
    assert slow.asked.wait(20)
    seen = page(w, agent_id)["operation"]
    assert (seen["action"], seen["version"], seen["status"], seen["request_id"]) == (
        "rollback", "3", "running", "r1")
    # the same click again, and any other move of the same agent
    for action in ("rollback", "sign", "migrate", "block"):
        again = post(w, agent_id, action)
        assert again.status_code == 409 and again.json()["code"] == "release.in_progress"
    # the ledger is not locked meanwhile
    started = time.monotonic()
    set_agent(agent_id, error="something else is written")
    assert time.monotonic() - started < 2
    slow.done.set()
    assert answer().status_code == 200 and slow.calls == 1
    seen = page(w, agent_id)["operation"]
    assert seen["status"] == "succeeded" and seen["finished_at"] and seen["error"] is None


def test_asking_again_after_a_lost_answer_does_not_go_back_twice(released):
    w, agent_id = released
    assert post(w, agent_id, "rollback", expect_version="4").status_code == 200
    again = post(w, agent_id, "rollback", expect_version="4")
    assert again.status_code == 409 and again.json()["code"] == "release.changed_meanwhile"
    assert again.json()["detail"] == {"shown": "4", "actual": "3"} and live(w) == "3"
    # who has seen that it is version 3 now, and means it
    assert post(w, agent_id, "rollback", expect_version="3").status_code == 200
    assert live(w) == "2"


def test_a_signature_is_for_the_candidate_that_was_shown(released):
    w, agent_id = released
    deployed(w, redeploy(w, agent_id, byoc("mine", uri("team/v2", "v"))))
    db = SessionLocal()
    with project_context(MINE):
        releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id).gate_report = {
            "verdict": "PASS"}
        db.commit()
    db.close()
    signed = post(w, agent_id, "sign", expect_version="4")
    assert signed.status_code == 409 and signed.json()["code"] == "release.changed_meanwhile"
    assert live(w) == "4"


def test_what_is_refused_before_aws_is_asked_is_no_move(released):
    w, agent_id = released
    assert post(w, agent_id, "sign").status_code == 404  # nothing is pending
    assert page(w, agent_id)["operation"] is None
    assert post(w, agent_id, "rollback", request_id="r1").status_code == 200
    assert post(w, agent_id, "sign").status_code == 404
    assert page(w, agent_id)["operation"]["request_id"] == "r1"  # the last real one stays


def test_a_move_is_over_when_it_is_in_the_ledger(released):
    """Who asks how it ended reads the ledger next."""
    w, agent_id = released
    seen = []

    def committing(_session):
        seen.append(releases._MOVES.get(agent_id, {}).get("status"))

    event.listen(Session, "before_commit", committing)
    try:
        assert post(w, agent_id, "rollback").status_code == 200
    finally:
        event.remove(Session, "before_commit", committing)
    assert seen[-1] == "running"


def test_a_move_without_a_request_does_not_revive_the_last_one(released):
    """`releases.rollback` from a script or a job, after one from the page."""
    w, agent_id = released
    assert post(w, agent_id, "rollback", request_id="r1").status_code == 200
    db = SessionLocal()
    with project_context(MINE):
        releases.rollback(db, db.get(Agent, agent_id), w.control, actor="ops")
        db.commit()
    db.close()
    seen = page(w, agent_id)["operation"]
    assert (seen["status"], seen["request_id"], seen["version"]) == ("succeeded", "r1", "3")


def test_the_last_move_is_shown_for_an_hour(released, monkeypatch):
    w, agent_id = released
    assert post(w, agent_id, "rollback").status_code == 200
    now = releases._now()
    monkeypatch.setattr(releases, "_now", lambda: now + timedelta(minutes=59))
    assert page(w, agent_id)["operation"]
    monkeypatch.setattr(releases, "_now", lambda: now + timedelta(minutes=61))
    assert page(w, agent_id)["operation"] is None


# ── a role AWS has not seen yet ─────────────────────────────────────────────


def failing(monkeypatch, times: int, error=None) -> list[int]:
    """The first moves fail; the seconds each was given."""
    given, real = [], releases.point_endpoint

    def point(*args, timeout_s, **kwargs):
        given.append(timeout_s)
        if len(given) <= times:
            raise error or RuntimeError("endpoint live entered UPDATE_FAILED: no access")
        return real(*args, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(releases, "point_endpoint", point)
    return given


def test_a_move_after_a_change_of_the_role_is_tried_again(released, monkeypatch):
    w, agent_id = released
    deployed(w, redeploy(w, agent_id, byoc("mine", uri("team/v3", "v"))))
    assert post(w, agent_id, "rollback").status_code == 200 and w.slept == []
    given = failing(monkeypatch, 2)
    assert post(w, agent_id, "rollback").status_code == 200
    assert live(w) == "2" and len(given) == 3 and w.slept == [WAIT] * 3  # before each
    assert page(w, agent_id)["operation"]["status"] == "succeeded"


@pytest.mark.parametrize("error,code,status,moves", [
    (RuntimeError("endpoint live entered UPDATE_FAILED: no access"),
     "release.endpoint_failed", 502, 3),
    (client_error("AccessDeniedException"), None, None, 3),
    (client_error("ValidationException"), None, None, 1),
    (TimeoutError("still UPDATING"), "release.endpoint_slow", 504, 1),
])
def test_a_move_that_fails_leaves_the_ledger_and_says_so(
    released, monkeypatch, error, code, status, moves,
):
    w, agent_id = released
    deployed(w, redeploy(w, agent_id, byoc("mine", uri("team/v3", "v"))))
    assert post(w, agent_id, "rollback").status_code == 200
    before = page(w, agent_id)["records"]
    given = failing(monkeypatch, 9, error)
    answer = post(w, agent_id, "rollback")
    assert answer.status_code == (status or answer.status_code) and answer.status_code >= 400
    if code:
        assert answer.json()["code"] == code
    assert len(given) == moves and page(w, agent_id)["records"] == before and live(w) == "3"
    seen = page(w, agent_id)["operation"]
    assert seen["status"] == "failed" and seen["error"]["message"]
    # and it can be asked for again
    monkeypatch.setattr(releases, "point_endpoint", lambda *a, **k: {})
    assert post(w, agent_id, "rollback").status_code == 200


def test_without_a_change_of_the_role_nothing_is_tried_again(released, monkeypatch):
    w, agent_id = released
    given = failing(monkeypatch, 1)
    assert post(w, agent_id, "rollback").status_code == 502
    assert len(given) == 1 and w.slept == []


def test_all_attempts_together_have_one_limit(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(agent_images.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(agent_images, "_sleep", lambda s: setattr(clock, "now", clock.now + s))
    given = []

    def move(seconds):
        given.append(seconds)
        clock.now += 200
        raise RuntimeError("UPDATE_FAILED")

    with pytest.raises(RuntimeError):
        agent_images.move_endpoint(move, role_changed=True)
    assert given == [600, 340, 80]  # 200 and 60 less each time
    clock.now, given[:] = 0, []

    def slower(seconds):
        given.append(seconds)
        clock.now += 541
        raise RuntimeError("UPDATE_FAILED")

    with pytest.raises(RuntimeError):
        agent_images.move_endpoint(slower, role_changed=True)
    assert given == [600]  # no time for another


# ── what the ledger does not know ───────────────────────────────────────────


def candidate(w, agent_id, repository) -> str:
    """A version that waits for its sign-off, by somebody else than who asks for it."""
    deployed(w, redeploy(w, agent_id, byoc("mine", uri(repository, "v"))))
    db = SessionLocal()
    with project_context(MINE):
        record = releases.pending_for(db, DEFAULT_WORKSPACE_ID, agent_id)
        record.gate_report, record.requested_by = {"verdict": "PASS"}, "somebody"
        record.requested_by_user_id = None
        version = record.candidate_version
        db.commit()
    db.close()
    return version


def aws_moves_it_later(monkeypatch) -> None:
    real = releases.point_endpoint

    def late(*args, **kwargs):
        monkeypatch.setattr(releases, "point_endpoint", real)
        real(*args, **kwargs)
        raise TimeoutError("still UPDATING")

    monkeypatch.setattr(releases, "point_endpoint", late)


def records(w, agent_id) -> list[tuple[str, str]]:
    return [(r["candidate_version"], r["decision"]) for r in page(w, agent_id)["records"]]


@pytest.mark.parametrize("then", ["nothing", "another candidate"])
def test_a_rollback_goes_one_back_from_a_sign_off_that_was_not_recorded(
    released, monkeypatch, then,
):
    w, agent_id = released  # live serves 4, the one before it is 3
    assert candidate(w, agent_id, "team/v2") == "5"
    aws_moves_it_later(monkeypatch)
    assert post(w, agent_id, "sign", expect_version="5").status_code == 504 and live(w) == "5"
    if then == "another candidate":
        candidate(w, agent_id, "team/v3")  # 5 is superseded in the ledger, and serves
        assert kept(agent_id) == ["4", "5"]
    assert post(w, agent_id, "rollback", expect_version="5").status_code == 200
    assert live(w) == "4"
    assert ("5", "rolled_back") in records(w, agent_id)
    assert ("4", "released") in records(w, agent_id)  # not touched
    noted = next(r for r in page(w, agent_id)["records"] if r["candidate_version"] == "5")
    assert "served without a recorded sign-off" in noted["note"] and noted["decided_by"]
    # and on from there as ever
    assert post(w, agent_id, "rollback", expect_version="4").status_code == 200
    assert live(w) == "3"


def test_the_first_release_can_be_taken_back_too(world, monkeypatch):  # noqa: F811
    agent_id = gate(world, monkeypatch)  # `live` serves 2, nothing was ever released
    assert post(world, agent_id, "rollback").json()["code"] == "release.nothing_to_roll_back"
    candidate(world, agent_id, "team/v2")
    assert post(world, agent_id, "rollback").json()["code"] == "release.nothing_to_roll_back"
    aws_moves_it_later(monkeypatch)
    assert post(world, agent_id, "sign").status_code == 504 and live(world) == "3"
    assert post(world, agent_id, "rollback").status_code == 200 and live(world) == "2"
    releases._MOVES.clear()


def test_a_sign_off_that_was_not_recorded_can_be_repeated(released, monkeypatch):
    w, agent_id = released
    candidate(w, agent_id, "team/v2")
    aws_moves_it_later(monkeypatch)
    assert post(w, agent_id, "sign").status_code == 504
    assert post(w, agent_id, "sign", expect_version="5").status_code == 200
    assert post(w, agent_id, "rollback", expect_version="5").status_code == 200
    assert live(w) == "4"


def test_a_candidate_that_does_not_serve_changes_nothing_for_a_rollback(released):
    w, agent_id = released
    candidate(w, agent_id, "team/v2")
    assert post(w, agent_id, "rollback").status_code == 200 and live(w) == "3"
    assert ("5", "pending") in records(w, agent_id)


def test_a_rollback_that_was_not_recorded_can_be_repeated(released, monkeypatch):
    """`live` serves 5, whose sign-off was never recorded, again: that is not to be undone too."""
    w, agent_id = released
    candidate(w, agent_id, "team/v2")
    aws_moves_it_later(monkeypatch)
    assert post(w, agent_id, "sign").status_code == 504 and live(w) == "5"
    candidate(w, agent_id, "team/v3")
    assert post(w, agent_id, "sign").status_code == 200 and live(w) == "6"
    aws_moves_it_later(monkeypatch)
    assert post(w, agent_id, "rollback").status_code == 504 and live(w) == "5"
    assert post(w, agent_id, "rollback").json()["live_version"] == "5"
    assert ("6", "rolled_back") in records(w, agent_id)
    assert post(w, agent_id, "rollback").json()["live_version"] == "4"


# ── `live` moved between the deploy of a candidate and its sign-off ─────────


def ask(agent_id, question):
    db = SessionLocal()
    try:
        with project_context(MINE):
            return question(db, db.get(Agent, agent_id))
    finally:
        db.close()


def kept(agent_id) -> list[str]:
    """What the role keeps its images for; the same versions as for its memory."""
    versions = agent_images.rollback_versions(ask(agent_id, lambda db, agent: agent))
    memory = ask(agent_id, releases.memory_specs_in_use)
    latest = ask(agent_id, lambda db, agent: agent.version)
    assert set(memory) == {*versions, latest}
    return versions


def test_a_release_goes_back_to_what_served_when_it_was_signed(released):
    w, agent_id = released  # live serves 4, the one before it is 3
    candidate(w, agent_id, "team/v2")
    assert post(w, agent_id, "rollback").status_code == 200 and live(w) == "3"  # 4 is bad
    pending = page(w, agent_id)["pending"]
    assert (pending["candidate_version"], pending["previous_live_version"]) == ("5", "3")
    assert kept(agent_id) == ["2", "3"]
    assert post(w, agent_id, "sign").status_code == 200 and live(w) == "5"
    assert ask(agent_id, releases.live_version) == "5" and kept(agent_id) == ["3", "5"]
    assert post(w, agent_id, "rollback").status_code == 200 and live(w) == "3"  # not 4 again


@pytest.mark.parametrize("recorded", [True, False])
def test_what_served_is_read_from_aws(released, monkeypatch, recorded):
    """Not every move of `live` is in a record; and it is kept when the sign-off is not."""
    w, agent_id = released
    candidate(w, agent_id, "team/v2")
    w.control.runtimes["mine-1"]["endpoints"]["live"] = "2"
    if not recorded:
        aws_moves_it_later(monkeypatch)
    signed = post(w, agent_id, "sign", expect_version="5")
    assert signed.status_code == (200 if recorded else 504) and live(w) == "5"
    if not recorded:  # `live` is at the candidate already: that is not what it replaced
        assert post(w, agent_id, "sign", expect_version="5").status_code == 200
    assert post(w, agent_id, "rollback").status_code == 200 and live(w) == "2"


def test_a_sign_off_after_a_direct_publish_is_what_serves(released, monkeypatch):
    w, agent_id = released
    candidate(w, agent_id, "team/v2")
    with monkeypatch.context() as patch:
        patch.setattr(releases, "release_mode", lambda workspace: "direct")
        deployed(w, redeploy(w, agent_id, byoc("mine", uri("team/v3", "v"))))
    assert live(w) == "6" == ask(agent_id, releases.live_version)
    assert kept(agent_id) == ["6"]  # a rollback over it gives the role what it needs first
    assert post(w, agent_id, "sign").status_code == 200 and live(w) == "5"
    assert ask(agent_id, releases.live_version) == "5" and kept(agent_id) == ["5", "6"]
    assert post(w, agent_id, "rollback").status_code == 200 and live(w) == "6"


@pytest.mark.parametrize("seed", range(5))
def test_a_rollback_undoes_the_last_release_in_any_order(released, monkeypatch, seed):
    w, agent_id = released
    rng, served, waiting, done = random.Random(seed), ["2", "3", "4"], None, []
    for _ in range(28):
        action = rng.choice(["deploy", "sign", "rollback", "rollback", "block"])
        late = action in ("sign", "rollback") and rng.random() < 0.3
        if action == "deploy":
            waiting = candidate(w, agent_id, f"team/v{rng.randint(1, 3)}")
            continue
        if (action != "rollback" and waiting is None) or (
                action == "rollback" and len(served) == 1):
            continue
        if late:
            aws_moves_it_later(monkeypatch)
        answer = post(w, agent_id, action, note="no")
        assert answer.status_code == (504 if late else 200), answer.text
        if late and (action == "rollback" or rng.random() < 0.5):
            # the same again records it; after a sign-off a rollback may come next as well
            assert post(w, agent_id, action).status_code == 200
        if action == "sign":
            served.append(waiting)
        elif action == "rollback":
            served.pop()
        waiting = None if action != "rollback" else waiting
        done.append(action)
        assert live(w) == served[-1], done
        if not late:
            assert ask(agent_id, releases.live_version) == served[-1], done
            assert ask(agent_id, releases.rollback_version) == (
                served[-2] if len(served) > 1 else None), done
    assert {"sign", "rollback"} <= set(done)


def test_the_online_update_lists_a_move_that_a_restart_would_interrupt(released, monkeypatch):
    from app.services import system_update

    w, agent_id = released
    slow = Slow(monkeypatch)
    answer = in_background(lambda: post(w, agent_id, "rollback"))
    assert slow.asked.wait(20)
    db = SessionLocal()
    try:
        summary = system_update.inflight_summary(db)
        assert [i["id"] for i in summary["items"] if i["kind"] == "release_move"] == [agent_id]
        assert summary["interrupted"] >= 1
        slow.done.set()
        assert answer().status_code == 200
        assert "release_move" not in {
            i["kind"] for i in system_update.inflight_summary(db)["items"]}
    finally:
        slow.done.set()
        db.close()
