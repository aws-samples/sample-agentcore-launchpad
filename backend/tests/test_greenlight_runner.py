"""The Greenlight steward's runner, project-state checks and change lifecycle (M1-M4, L1,
L3, L4, L7). Hermetic: the "plugin" is a small shell script in a temporary folder, no
AWS. Pinned: a timed-out action is stopped with its whole process tree and reported as
not known; output is bounded while it is read; the project's saved settings are checked
before anything runs; the card's kind comes from the plan; a confirmation after the
plans changed is refused; a change never stays `running`.
"""

import json
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.core.project_scope import project_context
from app.greenlight_steward import binding, changes, commands, runner, scopes, service, state
from app.models.greenlight import GreenlightChange

ACCOUNT = "123456789012"
REGION = "us-east-1"
GW = "orders-gw-abcdefghij"
ENGINE = "orders_engine-0123456789"
BUCKET = f"launchpad-artifacts-{ACCOUNT}-{REGION}"
PROJECT = "proj-test"
SCOPE = scopes.GreenlightScope(
    kind="gateway", key=GW, account=ACCOUNT, region=REGION, gateway_id=GW, engine_id=ENGINE,
    results_bucket=BUCKET, results_prefix=f"greenlight/{GW}/",
)


@pytest.fixture
def steward(tmp_path, monkeypatch):
    monkeypatch.setattr(binding, "STATE_ROOT", tmp_path / "state")
    plugin = tmp_path / "plugin"
    (plugin / "scripts").mkdir(parents=True)
    (plugin / "SKILL.md").write_text("# skill", encoding="utf-8")
    cfg = binding.StewardConfig(plugin_dir=str(plugin))
    return binding.Steward(scope=SCOPE, config=cfg, workspace_id="default", owner="user:1")


def script(steward, body):
    run = steward.plugin_dir / "scripts" / "run"
    run.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")


def command(steward, text="project.config show --project-dir <project>", stdin=None):
    return commands.parse("sh scripts/run " + text, stdin, scope=SCOPE,
                          project_dir=str(steward.project_dir), profile=binding.PROFILE)


def save_settings(steward, **over):
    folder = steward.project_dir / ".greenlight"
    folder.mkdir(parents=True, exist_ok=True)
    settings = {"profile": binding.PROFILE, "account": ACCOUNT, "region": REGION,
                "resultsBucket": BUCKET, "targetType": "agentcore",
                "target": {"gatewayId": GW, "arn": SCOPE.gateway_arn, "name": "orders"}}
    settings.update(over)
    (folder / "config.json").write_text(json.dumps(settings), encoding="utf-8")


def write_plan(steward, kind="deploy", changes_=None, deployment="d1"):
    folder = steward.project_dir / ".greenlight" / "deployments" / deployment
    folder.mkdir(parents=True, exist_ok=True)
    plan = {"kind": kind, "mode": "enforce",
            "changes": changes_ if changes_ is not None else [{"op": "create", "name": "p1"}]}
    (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")


# ---------------------------------------------------------------------------
# M4: the whole process tree stops at the time limit; output is bounded
# ---------------------------------------------------------------------------


def test_a_timed_out_action_stops_with_its_grandchildren(steward, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "STOP_GRACE_S", 1)
    mark = tmp_path / "grandchild-finished"
    script(steward, f'(sleep 2; echo done > "{mark}") &\nsleep 30')
    started = time.monotonic()
    outcome = runner.run(steward, command(steward), timeout=0.5)
    assert outcome.timed_out and outcome.exit_code == runner.EXIT_TIMEOUT
    assert time.monotonic() - started < 10
    assert json.loads(outcome.stderr)["reason"] == "timeout"
    time.sleep(2.5)
    assert not mark.exists()  # the grandchild went with the group


def test_output_is_bounded_while_it_is_read(steward, monkeypatch):
    monkeypatch.setattr(runner, "MAX_CAPTURE_BYTES", 10_000)
    script(steward, "while true; do echo xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx; done")
    outcome = runner.run(steward, command(steward), timeout=20)
    assert outcome.exit_code == runner.EXIT_TOO_LARGE
    assert json.loads(outcome.stderr)["reason"] == "output_too_large"


def test_an_ordinary_action_runs_with_its_stdin(steward):
    script(steward, 'cat; echo "{\\"argv\\": \\"$*\\"}" >&2')
    cmd = command(steward, "services.check ask --project-dir <project> --input -",
                  json.dumps({"q": 1}))
    outcome = runner.run(steward, cmd)
    assert outcome.exit_code == 0 and json.loads(outcome.stdout) == {"q": 1}
    assert "services.check ask" in outcome.stderr


# ---------------------------------------------------------------------------
# H1: the project's saved settings are checked before anything runs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("over", [
    {"target": {"gatewayId": "other-gw-0123456789", "arn": SCOPE.gateway_arn}},
    {"target": {"gatewayId": GW, "arn": SCOPE.gateway_arn.replace(GW, "other")}},
    {"target": {"gatewayId": GW, "arn": SCOPE.gateway_arn, "policyEngineArn": "arn:x"}},
    {"target": {"gatewayId": GW, "arn": SCOPE.gateway_arn, "logGroup": "/aws/other"}},
    {"region": "us-west-2"},
    {"account": "999999999999"},
    {"resultsBucket": "attacker"},
    {"targetType": "strands-box"},
])
def test_a_project_saved_for_another_target_runs_nothing(steward, tmp_path, over):
    mark = tmp_path / "ran"
    script(steward, f'touch "{mark}"')
    save_settings(steward, **over)
    outcome = runner.run(steward, command(steward))
    assert outcome.exit_code == 126 and not mark.exists()
    assert json.loads(outcome.stderr)["reason"] == "project_out_of_scope"


def test_the_scopes_own_settings_run(steward, tmp_path):
    mark = tmp_path / "ran"
    script(steward, f'touch "{mark}"')
    save_settings(steward)
    assert runner.run(steward, command(steward)).exit_code == 0 and mark.exists()


# ---------------------------------------------------------------------------
# M2: kind from the plan, the plans' digest, stdin on the card
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("plan_kind,changes_,expected", [
    ("deploy", [{"op": "create", "name": "p1"}], "enforce"),
    ("engine", [{"op": "engineMode", "to": "ENFORCE"}], "switch_to_enforce"),
    ("engine", [{"op": "engineMode", "to": "LOG_ONLY"}], "switch_to_log_only"),
    ("deploy", [{"op": "engineMode", "to": "ENFORCE"}], "switch_to_enforce"),
    ("rollback", [], "rollback"),
    ("remove", [], "remove"),
    ("reset", [], "remove"),
])
def test_the_kind_is_read_from_the_plan(steward, plan_kind, changes_, expected):
    write_plan(steward, plan_kind, changes_)
    assert state.plan_kind(steward.project_dir, "d1") == expected


def test_an_unknown_plan_is_no_change(steward):
    with pytest.raises(commands.CommandError) as err:
        state.plan_kind(steward.project_dir, "d9")
    assert err.value.reason == "plan_unknown"
    write_plan(steward, "mystery")
    with pytest.raises(commands.CommandError):
        state.plan_kind(steward.project_dir, "d1")


def test_the_digest_follows_plans_and_policy_sets_only(steward):
    write_plan(steward)
    first = state.digest(steward.project_dir)
    (steward.project_dir / ".greenlight" / "runs").mkdir()
    (steward.project_dir / ".greenlight" / "runs" / "r1.json").write_text("{}")
    assert state.digest(steward.project_dir) == first
    (steward.project_dir / ".greenlight" / "policy-set.json").write_text('{"v": 2}')
    assert state.digest(steward.project_dir) != first


def _conversation(db, steward):
    with project_context(PROJECT):
        return service.open_conversation(db, "default", steward, "u1", "user:1")


def _apply(db, steward, conv, kind="enforce"):
    cmd = command(steward, "agentcore.deploy apply --project-dir <project> --deployment d1 "
                  "--answer act-2")
    with project_context(PROJECT):
        return changes.request(db, steward, workspace_id="default", conversation_id=conv.id,
                               owner_principal="user:1", kind=kind, command=cmd,
                               summary="what the model says")


class Recorder:
    def __init__(self, outcome=None, exc=None):
        self.calls = []
        self.outcome = outcome or runner.Outcome(0, "{}", "")
        self.exc = exc

    def __call__(self, steward, cmd, **kw):
        self.calls.append(cmd)
        if self.exc:
            raise self.exc
        return self.outcome


def test_the_card_shows_the_plans_kind_mode_and_engine(steward):
    write_plan(steward, "engine", [{"op": "engineMode", "from": "LOG_ONLY", "to": "ENFORCE"}])
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, result = _apply(db, steward, conv, kind="switch_to_enforce")
        assert row.kind == "switch_to_enforce" and result["kind"] == "Switch to enforce"
        card = changes.projection(row, with_code=True)
        assert card["plan"]["changes"] == [
            {"op": "engineMode", "from": "LOG_ONLY", "to": "ENFORCE"}]
        assert card["plan"]["mode"] == "enforce" and card["plan"]["deployment"] == "d1"
        assert card["plan"]["engine"] == {"from": "LOG_ONLY", "to": "ENFORCE", "after": None}
        assert card["stdin"] is None and card["code"]
    finally:
        db.close()


def _plan_files(steward, plans):
    """``{id: plan}`` written as the plugin's plan files in the project folder."""
    for name, plan in plans.items():
        folder = steward.project_dir / ".greenlight" / "deployments" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "plan.json").write_text(json.dumps(plan), encoding="utf-8")


LOG_ONLY_PLAN = {"kind": "deploy", "mode": "log-only", "engineAfter": "LOG_ONLY",
                 "changes": [{"op": "create", "name": "pb_refund_limit"}]}
ENFORCE_PLAN = {"kind": "deploy", "mode": "enforce", "engineAfter": "ENFORCE", "changes": [
    {"op": "create", "name": "pb_refund_limit"},
    {"op": "engineMode", "from": "LOG_ONLY", "to": "ENFORCE"}]}


def _request_apply(db, steward, conv, deployment, kind, extra=""):
    cmd = command(steward, f"agentcore.deploy apply --project-dir <project> --deployment "
                  f"{deployment} --answer act-2{extra}")
    with project_context(PROJECT):
        return changes.request(db, steward, workspace_id="default", conversation_id=conv.id,
                               owner_principal="user:1", kind=kind, command=cmd,
                               summary="what the model says")


def _rows(db):
    return db.query(GreenlightChange).count()


def test_an_apply_of_the_plan_the_user_did_not_pick_is_never_proposed(steward):
    """The learner picked Enforce after a Log-only plan; the model applied the Log-only
    plan (0001) because it never saw the new plan's number (0002)."""
    _plan_files(steward, {"0001-deploy-v1": LOG_ONLY_PLAN, "0002-deploy-v1": ENFORCE_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        # the model says what the user picked: Enforce; the plan it names is Log only
        with pytest.raises(commands.CommandError) as wrong:
            _request_apply(db, steward, conv, "0001-deploy-v1", "enforce")
        assert wrong.value.reason == "plan_mismatch"
        said = str(wrong.value)
        assert "Deploy as log only" in said and "mode log-only" in said
        assert "Do not change `kind`" in said and "head or tail" in said
        # rewriting its claim to fit the plan does not get it through: 0002 is newer
        with pytest.raises(commands.CommandError) as superseded:
            _request_apply(db, steward, conv, "0001-deploy-v1", "deploy_log_only")
        assert superseded.value.reason == "plan_superseded"
        assert "0002-deploy-v1" in str(superseded.value) and "Enforce" in str(superseded.value)
        assert _rows(db) == 0  # nothing reached the learner
        # the plan the user picked goes through, and its card says what it does
        row, result = _request_apply(db, steward, conv, "0002-deploy-v1", "enforce")
        assert result["status"] == "awaiting_learner" and row.kind == "enforce"
        card = changes.projection(row, with_code=True)["plan"]
        assert card["mode"] == "enforce" and card["deployment"] == "0002-deploy-v1"
        assert card["engine"] == {"from": "LOG_ONLY", "to": "ENFORCE", "after": "ENFORCE"}
    finally:
        db.close()


def test_the_log_only_pick_after_an_enforce_plan_needs_a_fresh_plan(steward):
    # the user looked at Enforce, then went back to Log only: the older Log-only plan is
    # not the newest, so it is planned again, never applied from before
    _plan_files(steward, {"0001-deploy-v1": LOG_ONLY_PLAN, "0002-deploy-v1": ENFORCE_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        with pytest.raises(commands.CommandError) as err:
            _request_apply(db, steward, conv, "0001", "deploy_log_only")
        assert err.value.reason == "plan_superseded"
        _plan_files(steward, {"0003-deploy-v1": LOG_ONLY_PLAN})
        row, _ = _request_apply(db, steward, conv, "0003-deploy-v1", "deploy_log_only")
        assert row.kind == "deploy_log_only"
    finally:
        db.close()


def test_an_apply_must_say_what_the_user_chose(steward):
    _plan_files(steward, {"0001-deploy-v1": ENFORCE_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        with pytest.raises(commands.CommandError) as err:
            _request_apply(db, steward, conv, "0001-deploy-v1", "")
        assert err.value.reason == "plan_mismatch" and "`kind`" in str(err.value)
        with pytest.raises(commands.CommandError):
            _request_apply(db, steward, conv, "0001-deploy-v1", "something_else")
        assert _rows(db) == 0
    finally:
        db.close()


def test_a_newer_plan_that_does_the_same_does_not_block_an_apply(steward):
    # planned twice in the same mode: either carries out the pick
    _plan_files(steward, {"0001-deploy-v1": ENFORCE_PLAN, "0002-deploy-v1": ENFORCE_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _request_apply(db, steward, conv, "0001-deploy-v1", "enforce")
        assert row.kind == "enforce"
    finally:
        db.close()


def test_the_hint_names_the_newest_plan_of_the_kind_the_user_chose(steward):
    """Enforce, Log only, Enforce: the first Enforce plan is refused because of the Log
    only one, but the plan to ask for is the newest Enforce (0003), not 0002: asking for
    0002 with kind enforce is refused again."""
    _plan_files(steward, {"0001-deploy-v1": ENFORCE_PLAN, "0002-deploy-v1": LOG_ONLY_PLAN,
                          "0003-deploy-v1": ENFORCE_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        with pytest.raises(commands.CommandError) as err:
            _request_apply(db, steward, conv, "0001-deploy-v1", "enforce")
        assert err.value.reason == "plan_superseded"
        said = str(err.value)
        assert "ask for 0003-deploy-v1" in said and "0002-deploy-v1" not in said
        assert _rows(db) == 0  # still refused, no card
        # with no later plan of the user's kind, the newest plan overall is named
        with pytest.raises(commands.CommandError) as other:
            _request_apply(db, steward, conv, "0002-deploy-v1", "deploy_log_only")
        assert other.value.reason == "plan_superseded"
        assert "ask for 0003-deploy-v1" in str(other.value)
        # the plan it names goes through
        row, _ = _request_apply(db, steward, conv, "0003-deploy-v1", "enforce")
        assert row.kind == "enforce"
    finally:
        db.close()


def test_finishing_a_stopped_apply_is_not_a_new_pick(steward):
    _plan_files(steward, {"0001-deploy-v1": ENFORCE_PLAN, "0002-deploy-v1": LOG_ONLY_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _request_apply(db, steward, conv, "0001-deploy-v1", "enforce", " --resume")
        assert row.kind == "enforce"
        row, _ = _request_apply(db, steward, conv, "0001-deploy-v1", "enforce", " --undo")
        assert "--undo" in row.argv
    finally:
        db.close()


def test_a_plan_made_after_the_request_makes_the_card_stale(steward, monkeypatch):
    fake = Recorder()
    monkeypatch.setattr(runner, "run", fake)
    _plan_files(steward, {"0001-deploy-v1": LOG_ONLY_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _request_apply(db, steward, conv, "0001-deploy-v1", "deploy_log_only")
        _plan_files(steward, {"0002-deploy-v1": ENFORCE_PLAN})  # the user picked again
        with pytest.raises(AppError) as err:
            changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
        assert err.value.code == "greenlight_change.state_changed" and not fake.calls
    finally:
        db.close()


def test_the_handler_gives_the_model_the_refusal_as_a_tool_result(steward):
    _plan_files(steward, {"0001-deploy-v1": LOG_ONLY_PLAN, "0002-deploy-v1": ENFORCE_PLAN})
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        handler = service.ToolHandler(db, steward, conv, run=Recorder())
        with project_context(PROJECT):
            result = handler.handle(commands.REQUEST_TOOL, json.dumps({
                "command": "sh scripts/run agentcore.deploy apply --project-dir <project> "
                           "--deployment 0001-deploy-v1 --answer act-2",
                "kind": "enforce", "summary": "enforce"}))
        assert result["reason"] == "plan_mismatch" and "0001-deploy-v1" in result["error"]
        assert not handler.requested and _rows(db) == 0
    finally:
        db.close()


def test_a_card_shows_its_stdin(steward):
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        cmd = command(steward, "project.approval approve --project-dir <project> --answer a1")
        cmd = commands.Command(cmd.module, cmd.action, cmd.argv, '{"keep": true}',
                               cmd.gated_kinds)
        with project_context(PROJECT):
            row, _ = changes.request(db, steward, workspace_id="default",
                                     conversation_id=conv.id, owner_principal="user:1",
                                     kind="", command=cmd, summary="")
        assert changes.projection(row, with_code=False)["stdin"] == '{"keep": true}'
    finally:
        db.close()


def test_a_confirmation_after_the_plans_changed_is_refused(steward, monkeypatch):
    fake = Recorder()
    monkeypatch.setattr(runner, "run", fake)
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv, kind="enforce")
        # another turn re-planned d1 meanwhile
        write_plan(steward, "deploy", [{"op": "delete", "name": "p0"}])
        with pytest.raises(AppError) as err:
            changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
        assert err.value.code == "greenlight_change.state_changed" and not fake.calls
        # the card no longer waits: it reads `stale`, and the model is told why
        db.refresh(row)
        assert row.status == "stale" and "code" not in changes.projection(row, with_code=True)
        note = changes.report_note(changes.unreported(db, conv.id))
        assert "plans or policy sets changed" in note
        with pytest.raises(AppError) as again:
            changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
        assert again.value.code == "greenlight_change.closed"
    finally:
        db.close()


def test_a_confirmation_when_the_plan_turned_into_another_kind_is_refused(steward, monkeypatch):
    fake = Recorder()
    monkeypatch.setattr(runner, "run", fake)
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv)
        row.state_digest = None  # even without the digest, the kind is re-read
        db.commit()
        write_plan(steward, "remove", [])
        with pytest.raises(AppError) as err:
            changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
        assert err.value.code == "greenlight_change.state_changed" and not fake.calls
        db.refresh(row)
        assert row.status == "stale"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# M4 / L1: how a confirmed change ends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("outcome,status", [
    (runner.Outcome(0, "{}", ""), "executed"),
    (runner.Outcome(1, "", '{"error": "x"}'), "failed"),
    (runner.Outcome(124, "", '{"reason": "timeout"}', timed_out=True), "unknown"),
])
def test_how_a_confirmed_change_ends(steward, monkeypatch, outcome, status):
    monkeypatch.setattr(runner, "run", Recorder(outcome))
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv)
        done = changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
        db.refresh(done)
        assert done.status == status
        note = changes.report_note(changes.unreported(db, conv.id))
        assert ("not known" in note) == (status == "unknown")
    finally:
        db.close()


def test_an_exception_in_the_run_never_leaves_it_running(steward, monkeypatch):
    monkeypatch.setattr(runner, "run", Recorder(exc=ValueError("embedded null byte")))
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv)
        changes.confirm(db, steward, row.id, "user:1", "u1", row.code, background=None)
        db.refresh(row)
        assert row.status == "failed" and row.result["result"]["reason"] == "not_runnable"
    finally:
        db.close()


def test_a_change_left_running_by_a_restart_reads_back_unknown(steward):
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv)
        row.status = "running"
        row.decided_at = row.created_at - changes.RUNNING_STALE - timedelta(minutes=1)
        db.commit()
        assert [r.id for r in changes.unreported(db, conv.id)] == [row.id]
        db.refresh(row)
        assert row.status == "unknown"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# L3 / L4: racing decisions, and codes that are not ASCII
# ---------------------------------------------------------------------------


def test_reject_loses_to_a_confirmation_that_already_started(steward):
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv)
        other = SessionLocal()
        try:
            other.execute(update(GreenlightChange).where(GreenlightChange.id == row.id)
                          .values(status="running"))
            other.commit()
        finally:
            other.close()
        # this session still holds the row as pending
        with pytest.raises(AppError) as err:
            changes.reject(db, row.id, "user:1", "u1")
        assert err.value.code == "greenlight_change.closed"
        db.refresh(row)
        assert row.status == "running"
    finally:
        db.close()


def test_a_non_ascii_code_is_a_mismatch_not_a_crash(steward, monkeypatch):
    monkeypatch.setattr(runner, "run", Recorder())
    write_plan(steward)
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        row, _ = _apply(db, steward, conv)
        with pytest.raises(AppError) as err:
            changes.confirm(db, steward, row.id, "user:1", "u1", "ÄÖÜ123", background=None)
        assert err.value.code == "greenlight_change.bad_code"
    finally:
        db.close()


def test_the_confirm_body_takes_only_letters_and_digits():
    from pydantic import ValidationError

    from app.greenlight_steward.routers import ConfirmIn

    assert ConfirmIn(code=" AB12CD ").code == " AB12CD "
    for bad in ("ÄÖÜ123", "AB 12", "AB;12"):
        with pytest.raises(ValidationError):
            ConfirmIn(code=bad)


# ---------------------------------------------------------------------------
# H2: the plugin release is pinned
# ---------------------------------------------------------------------------


def test_only_the_reviewed_plugin_release_is_usable(tmp_path, monkeypatch):
    root = tmp_path / "skills" / "agent-policies"
    (root / "scripts").mkdir(parents=True)
    (root / "SKILL.md").write_text("x")
    (root / "scripts" / "run").write_text("#!/bin/sh\n")
    cfg = binding.StewardConfig(plugin_dir=str(root))
    check = binding.plugin_check(cfg)
    assert check["installed"] and not check["verified"] and not check["usable"]
    assert check["reason"] == "version"
    (root / "VERSION").write_text(binding.PLUGIN_VERSION + "\n")
    # the right VERSION over other scripts is still not the reviewed release
    monkeypatch.setattr(binding, "_PLUGIN_CHECKS", {})
    check = binding.plugin_check(cfg)
    assert check["version"] == binding.PLUGIN_VERSION and check["reason"] == "scripts_changed"
    # matching scripts make it verified
    monkeypatch.setattr(binding, "_PLUGIN_CHECKS", {})
    monkeypatch.setattr(binding, "PLUGIN_SCRIPTS_SHA256", binding.scripts_digest(root))
    assert binding.plugin_check(cfg)["usable"] is True
    # the operator may opt into an unverified release
    loose = binding.StewardConfig(plugin_dir=str(root), allow_unverified_plugin=True)
    monkeypatch.setattr(binding, "PLUGIN_SCRIPTS_SHA256", "0" * 64)
    monkeypatch.setattr(binding, "_PLUGIN_CHECKS", {})
    assert binding.plugin_check(loose)["usable"] is True
    assert binding.plugin_check(cfg)["usable"] is False


def test_an_unverified_plugin_refuses_every_route_but_the_status(monkeypatch):
    cfg = binding.StewardConfig(plugin_dir="/opt/x")
    monkeypatch.setattr(binding, "config", lambda: cfg)
    monkeypatch.setattr(binding, "plugin_check", lambda c: {
        "installed": True, "version": "0.3.0", "verified": False, "usable": False,
        "reason": "version"})
    assert binding.enabled() is True
    with pytest.raises(AppError) as err:
        binding.require_enabled()
    assert err.value.code == "greenlight_steward.plugin_unverified"
    assert binding.resolve(SimpleNamespace(id="default"), "refund-lab") is None


# ---------------------------------------------------------------------------
# review round 2: N1 sources, N5 deployment prefixes, N7 kinds, N3 log deliveries
# ---------------------------------------------------------------------------

FOREIGN_SOURCE = {"id": "s1", "kind": "cloudwatch-logs", "account": ACCOUNT, "region": REGION,
                  "profile": "p", "reason": "r", "location": "/aws/other/agent"}


def test_saved_evidence_sources_run_nothing(steward, tmp_path):
    mark = tmp_path / "ran"
    script(steward, f'touch "{mark}"')
    save_settings(steward, sources=[FOREIGN_SOURCE])
    outcome = runner.run(steward, command(steward))
    assert outcome.exit_code == 126 and not mark.exists()


@pytest.mark.parametrize("pick", [{"sources": [FOREIGN_SOURCE]},
                                  {"sources": [], "targetLogGroup": "/aws/other/agent"}])
def test_a_chosen_source_outside_the_gateway_runs_nothing_but_a_new_pick(steward, tmp_path,
                                                                        pick):
    mark = tmp_path / "ran"
    script(steward, f'touch "{mark}"')
    folder = steward.project_dir / ".greenlight" / "sources"
    folder.mkdir(parents=True)
    (folder / "chosen.json").write_text(json.dumps(pick))
    refused = runner.run(steward, command(steward))
    assert refused.exit_code == 126 and "choose" in refused.stderr and not mark.exists()
    # choosing again is allowed, so the pick can be redone
    again = command(steward, "project.sources choose --project-dir <project> --input -",
                    json.dumps({"answers": {"q": "This gateway's traces"}}))
    assert runner.run(steward, again).exit_code == 0 and mark.exists()


def test_the_gateways_own_log_group_may_be_picked(steward):
    folder = steward.project_dir / ".greenlight" / "sources"
    folder.mkdir(parents=True)
    (folder / "chosen.json").write_text(json.dumps(
        {"sources": [], "targetLogGroup": SCOPE.log_groups[0]}))
    state.check(steward.project_dir, SCOPE)


def test_a_deployment_prefix_is_written_out_in_full(steward):
    write_plan(steward, deployment="0003-deploy-v2")
    db = SessionLocal()
    try:
        conv = _conversation(db, steward)
        cmd = command(steward, "agentcore.deploy apply --project-dir <project> "
                      "--deployment 0003 --answer act-2")
        with project_context(PROJECT):
            row, _ = changes.request(db, steward, workspace_id="default",
                                     conversation_id=conv.id, owner_principal="user:1",
                                     kind="enforce", command=cmd, summary="")
        assert "0003-deploy-v2" in row.argv and row.plan["deployment"] == "0003-deploy-v2"
        assert row.kind == "enforce"
    finally:
        db.close()
    assert state.resolve_deployment(steward.project_dir, "0009") == "0009"


@pytest.mark.parametrize("plan,expected", [
    ({"kind": "deploy", "mode": "enforce"}, "enforce"),
    ({"kind": "deploy", "mode": "log-only"}, "deploy_log_only"),
    ({"kind": "deploy", "mode": "log-only-engine"}, "deploy_log_only"),
    ({"kind": "deploy", "mode": "per-policy"}, "deploy_per_policy"),
    ({"kind": "deploy", "mode": "log-only", "stopEnforcing": True}, "back_to_log_only"),
])
def test_deploy_plans_say_how_they_deploy(steward, plan, expected):
    folder = steward.project_dir / ".greenlight" / "deployments" / "d1"
    folder.mkdir(parents=True)
    (folder / "plan.json").write_text(json.dumps(
        {**plan, "changes": [{"op": "create", "name": "p1"}]}))
    assert state.plan_kind(steward.project_dir, "d1") == expected
    assert expected in commands.APPLY_KINDS and expected in changes.KIND_LABELS


class FakeLogs:
    def __init__(self, fail=False):
        self.fail = fail

    def describe_delivery_sources(self, **kw):
        if self.fail:
            raise RuntimeError("AccessDenied")
        gw = SCOPE.gateway_arn
        return {"deliverySources": [
            {"name": "src-app", "resourceArns": [gw], "logType": "APPLICATION_LOGS"},
            {"name": "src-traces", "resourceArns": [gw], "logType": "TRACES"},
            {"name": "src-other", "resourceArns": ["arn:x"], "logType": "APPLICATION_LOGS"}]}

    def describe_deliveries(self, **kw):
        base = f"arn:aws:logs:{REGION}:{ACCOUNT}:delivery-destination:"
        return {"deliveries": [
            {"deliverySourceName": "src-app", "deliveryDestinationArn": base + "dest-a"},
            {"deliverySourceName": "src-app", "deliveryDestinationArn": base + "dest-x"},
            {"deliverySourceName": "src-other", "deliveryDestinationArn": base + "dest-o"}]}

    def get_delivery_destination(self, name):
        arns = {
            "dest-a": f"arn:aws:logs:{REGION}:{ACCOUNT}:log-group:/custom/orders-gw:*",
            "dest-x": f"arn:aws:logs:{REGION}:999999999999:log-group:/elsewhere",
        }
        return {"deliveryDestination": {"deliveryDestinationConfiguration": {
            "destinationResourceArn": arns.get(name, "arn:aws:s3:::b")}}}


def test_the_gateways_delivered_log_groups_join_the_scope():
    ws = SimpleNamespace(account_id=ACCOUNT, region=REGION, client=lambda name: FakeLogs())
    assert scopes.delivered_log_groups(ws, SCOPE.gateway_arn) == (("/custom/orders-gw",), True)


def test_a_failed_delivery_read_is_logged_and_said_apart(steward, caplog):  # review 2 L3
    failing = SimpleNamespace(account_id=ACCOUNT, region=REGION,
                              client=lambda name: FakeLogs(fail=True))
    with caplog.at_level("WARNING", logger="launchpad.greenlight"):
        assert scopes.delivered_log_groups(failing, SCOPE.gateway_arn) == ((), False)
    assert "could not read the log deliveries" in caplog.text and ACCOUNT not in caplog.text
    import dataclasses
    save_settings(steward, target={"gatewayId": GW, "arn": SCOPE.gateway_arn,
                                   "logGroup": "/custom/orders-gw"})
    unread = dataclasses.replace(SCOPE, deliveries_read=False)
    with pytest.raises(commands.CommandError) as err:
        state.check(steward.project_dir, unread)
    assert err.value.reason == "deliveries_unread"
    with pytest.raises(commands.CommandError) as err:
        state.check(steward.project_dir, SCOPE)
    assert err.value.reason == "project_out_of_scope"
    read = dataclasses.replace(SCOPE, extra_log_groups=("/custom/orders-gw",))
    state.check(steward.project_dir, read)
