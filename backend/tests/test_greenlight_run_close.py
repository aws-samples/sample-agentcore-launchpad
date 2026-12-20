# ruff: noqa: F811  (the imported `steward` fixture is requested by name)
"""The plugin's run after a confirmed apply (spike finding: lab 5, event 7c435278).

An apply's run stays open until ``project.runs complete``. The model learns the apply ran
only when the learner writes again, so a conversation that ended at the card left the run
open and the next Remove, in any chat, was refused with ``run_in_progress``. Launchpad
now completes the run itself when an apply ran and nothing else waits for the learner,
records that on the change, and says so to the model; where it does not, the card and the
refusal say what to do. Hermetic: the "plugin" is a shell script, no AWS.
"""

import json

import pytest

from app.core.db import SessionLocal
from app.core.project_scope import project_context
from app.greenlight_steward import changes, commands, runner, service
from app.models.greenlight import GreenlightChange
from tests.test_greenlight_runner import (  # noqa: F401
    PROJECT,
    Recorder,
    _apply,
    _conversation,
    command,
    script,
    steward,
    write_plan,
)

COMPLETE = "project.runs complete"


class Plugin:
    """A runner double: one outcome per plugin action, every command recorded."""

    def __init__(self, **by_action):
        self.by_action = by_action
        self.calls = []

    def __call__(self, steward, cmd, **kw):
        self.calls.append(f"{cmd.module} {cmd.action}")
        return self.by_action.get(f"{cmd.module} {cmd.action}", runner.Outcome(0, "{}", ""))

    def closed(self):
        return self.calls.count(COMPLETE) > 0


def _confirm(db, steward, conv, **kw):
    row, _ = _apply(db, steward, conv, **kw)
    done = changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
    db.refresh(done)
    return done


def _complete_ok(run="0004-enforce", status="complete"):
    return runner.Outcome(0, json.dumps({"run": run, "status": status}), "")


def _refused(reason, error="x"):
    return runner.Outcome(1, "", json.dumps({"error": error, "reason": reason}))


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


def test_an_apply_that_ran_completes_its_run_and_the_card_records_it(steward, monkeypatch, db):
    plugin = Plugin(**{COMPLETE: _complete_ok()})
    monkeypatch.setattr(runner, "run", plugin)
    write_plan(steward)
    conv = _conversation(db, steward)
    done = _confirm(db, steward, conv)
    assert done.status == "executed"
    assert plugin.calls == ["agentcore.deploy apply", COMPLETE]
    assert done.result["run"] == {"closed": True, "id": "0004-enforce", "status": "complete"}
    card = changes.projection(done, with_code=False)
    assert card["result"]["run"]["closed"] is True
    # the model is told, so it does not complete the run a second time
    note = changes.report_note(changes.unreported(db, conv.id))
    assert "completed the run (0004-enforce, complete)" in note
    assert "do not run `project.runs complete`" in note


def test_the_run_is_completed_by_the_plugin_itself_against_the_project(steward, db):
    """End to end with a script as the plugin: the apply, then `project.runs complete`
    on this conversation's own project folder; nothing else is run."""
    log = steward.project_dir.parent / "calls.log"
    done_json = '{"run":"0004-enforce","status":"complete"}'
    script(steward, f'echo "$@" >> "{log}"\n'
                    'case "$1 $2" in\n'
                    f"  \"project.runs complete\") echo '{done_json}' ;;\n"
                    "  *) echo '{\"status\":\"applied\"}' ;;\nesac")
    write_plan(steward)
    conv = _conversation(db, steward)
    done = _confirm(db, steward, conv)
    assert done.status == "executed" and done.result["run"]["closed"] is True
    lines = log.read_text().splitlines()
    assert [ln.split()[0:2] for ln in lines] == [["agentcore.deploy", "apply"],
                                                 ["project.runs", "complete"]]
    assert f"--project-dir {steward.project_dir}" in lines[1]


@pytest.mark.parametrize("kind,plan", [
    ("switch_to_enforce", [{"op": "engineMode", "from": "LOG_ONLY", "to": "ENFORCE"}]),
    ("enforce", [{"op": "create", "name": "p1"}]),
])
def test_every_apply_kind_that_ran_closes_its_run(steward, monkeypatch, db, kind, plan):
    plugin = Plugin(**{COMPLETE: _complete_ok()})
    monkeypatch.setattr(runner, "run", plugin)
    write_plan(steward, "engine" if kind == "switch_to_enforce" else "deploy", plan)
    done = _confirm(db, steward, _conversation(db, steward), kind=kind)
    assert done.kind == kind and plugin.closed()


def test_an_apply_that_failed_leaves_its_run_open_for_a_retry(steward, monkeypatch, db):
    plugin = Plugin(**{"agentcore.deploy apply": _refused("access_denied")})
    monkeypatch.setattr(runner, "run", plugin)
    write_plan(steward)
    conv = _conversation(db, steward)
    done = _confirm(db, steward, conv)
    assert done.status == "failed" and plugin.calls == ["agentcore.deploy apply"]
    assert done.result["run"] == {"closed": False, "reason": "not_applied"}
    note = changes.report_note(changes.unreported(db, conv.id))
    assert "run is still open" in note and "project.runs abandon" in note


def test_an_apply_that_was_stopped_leaves_its_run_open(steward, monkeypatch, db):
    stopped = runner.Outcome(124, "", '{"reason": "timeout"}', timed_out=True)
    plugin = Plugin(**{"agentcore.deploy apply": stopped})
    monkeypatch.setattr(runner, "run", plugin)
    write_plan(steward)
    done = _confirm(db, steward, _conversation(db, steward))
    assert done.status == "unknown" and not plugin.closed()


def test_an_approve_never_completes_a_run(steward, monkeypatch, db):
    """Approving finishes a run that changes the policy set: that is the user's step."""
    plugin = Plugin()
    monkeypatch.setattr(runner, "run", plugin)
    conv = _conversation(db, steward)
    cmd = command(steward, "project.approval approve --project-dir <project> --answer act-7")
    with project_context(PROJECT):
        row, _ = changes.request(db, steward, workspace_id="default", conversation_id=conv.id,
                                 owner_principal="user:1", kind="approve", command=cmd,
                                 summary="save")
    done = changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
    db.refresh(done)
    assert done.status == "executed" and plugin.calls == ["project.approval approve"]
    assert "run" not in done.result


def test_a_change_still_waiting_for_the_user_keeps_the_run_open(steward, monkeypatch, db):
    plugin = Plugin()
    monkeypatch.setattr(runner, "run", plugin)
    write_plan(steward)
    conv = _conversation(db, steward)
    first, _ = _apply(db, steward, conv)
    # another conversation of the same owner and gateway has a card waiting
    other = _conversation(db, steward)
    db.add(GreenlightChange(workspace_id="default", conversation_id=other.id,
                            owner_principal="user:1", kind="enforce",
                            argv=["sh", "scripts/run", "agentcore.deploy", "apply"],
                            code="ABCDEF"))
    db.commit()
    done = changes.confirm(db, steward, first.id, "user:1", "u1", first.code, background=None)
    db.refresh(done)
    assert done.status == "executed" and not plugin.closed()
    assert done.result["run"] == {"closed": False, "reason": "change_waiting"}


def test_a_run_the_plugin_will_not_complete_is_said_on_the_card(steward, monkeypatch, db):
    plugin = Plugin(**{COMPLETE: _refused("deploy_unfinished", "0004 stopped partway")})
    monkeypatch.setattr(runner, "run", plugin)
    write_plan(steward)
    conv = _conversation(db, steward)
    done = _confirm(db, steward, conv)
    assert done.status == "executed"  # the change itself ran
    assert done.result["run"]["closed"] is False
    assert done.result["run"]["reason"] == "deploy_unfinished"
    assert "0004 stopped partway" in done.result["run"]["message"]
    note = changes.report_note(changes.unreported(db, conv.id))
    assert "could not complete the run (deploy_unfinished)" in note


def test_no_run_to_complete_is_not_an_error(steward, monkeypatch, db):
    monkeypatch.setattr(runner, "run", Plugin(**{COMPLETE: _refused("no_open_run")}))
    write_plan(steward)
    done = _confirm(db, steward, _conversation(db, steward))
    assert done.status == "executed" and "run" not in done.result


def test_a_run_that_could_not_be_run_never_fails_the_change(steward, monkeypatch, db):
    def boom(steward, cmd, **kw):
        if cmd.action == "complete":
            raise ValueError("embedded null byte")
        return runner.Outcome(0, "{}", "")

    monkeypatch.setattr(runner, "run", boom)
    write_plan(steward)
    done = _confirm(db, steward, _conversation(db, steward))
    assert done.status == "executed"
    assert done.result["run"]["closed"] is False and done.result["run"]["reason"] == "not_runnable"


def test_the_refusal_of_an_open_run_says_who_closes_it_and_how(steward, db):
    refusal = runner.Outcome(1, "", json.dumps({
        "error": "run 0004-enforce is still in progress; complete or abandon it first",
        "reason": "run_in_progress"}))
    conv = _conversation(db, steward)
    handler = service.ToolHandler(db, steward, conv, run=Recorder(refusal))
    result = handler.handle(commands.RUN_TOOL, json.dumps({
        "command": "sh scripts/run project.runs start --project-dir <project> "
                   "--operations enforce"}))
    assert result["result"]["reason"] == "run_in_progress"
    said = result["launchpad_note"]
    assert "project.runs complete" in said and "project.runs abandon" in said
    assert "changes nothing on the gateway" in said
    # any other answer carries no such note
    fine = service.ToolHandler(db, steward, conv, run=Recorder()).handle(
        commands.RUN_TOOL, json.dumps({"command": "sh scripts/run project.runs list "
                                                  "--project-dir <project>"}))
    assert "launchpad_note" not in fine
