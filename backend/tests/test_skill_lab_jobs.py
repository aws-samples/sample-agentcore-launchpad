"""Skill Lab eval jobs: command contract, lifecycle, cancel, sweep, results.

The vendored CLI is replaced by a stub script whose behavior is driven by the
TASK CONTENT (the env is allowlisted, so control flags could not ride there):
a task question of SLEEP:<s> sleeps, FAIL:<rc> exits nonzero, SPAWNCHILD forks
a sleeping child (process-group-kill proof); anything else writes one passing
results.json row per task.
"""

from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.core.config import get_settings
from app.skill_lab import artifacts, jobs, runner
from app.skill_lab import tasksets as taskset_svc
from tests.conftest import set_default_resources

STUB_CLI = '''
import argparse, json, os, pathlib, subprocess, sys, time
parser = argparse.ArgumentParser()
for flag in ("--skill","--tasks","--out_root","--target_backend","--model",
             "--optimizer_backend","--optimizer_model","--judge_mode",
             "--judge_exec_backend","--judge_exec_model","--judge_exec_effort",
             "--claude_code_exec_effort",
             "--judge_sandbox_command","--workers","--timeout","--limit","--assets-dir"):
    parser.add_argument(flag)
args = parser.parse_args()
tasks = json.loads(pathlib.Path(args.tasks).read_text())
out = pathlib.Path(args.out_root); out.mkdir(parents=True, exist_ok=True)
print("[skilleval] tasks: %d from %s" % (len(tasks), args.tasks), flush=True)
rows = []
for task in tasks:
    q = task["question"]
    if q.startswith("SLEEP:"):
        time.sleep(float(q.split(":",1)[1]))
    elif q.startswith("FAIL:"):
        print("boom", flush=True); sys.exit(int(q.split(":",1)[1]))
    elif q.startswith("SPAWNCHILD"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        (out / "child_pid.txt").write_text(str(child.pid))
        time.sleep(60)
    rows.append({"id": task["id"], "task_type": "default", "hard": 1, "soft": 1.0,
                 "score_valid": True, "duration_s": 0.1, "judge_status": "valid_pass",
                 "judge_reason": "ok", "response": "done", "artifacts": []})
print("[skilleval] judging %d responses" % len(rows), flush=True)
(out / "results.json").write_text(json.dumps(rows))
print("[skilleval] done", flush=True)
'''

WORKER_RESOURCES = {
    "skill_lab_worker_runtime_arn": "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/rt",
    "skill_lab_worker_role_arn": "arn:aws:iam::111122223333:role/worker",
    "skill_lab_worker_image_digest": "sha256:x",
    "artifacts_bucket": "bkt",
}


@pytest.fixture
def lab(tmp_path, monkeypatch, client):
    stub = tmp_path / "stub_cli.py"
    stub.write_text(STUB_CLI)
    # A real Settings copy, not a namespace: spawn() derives the child's rlimit
    # profile from it (model_copy), so a stand-in would hide that code path.
    fake_settings = get_settings().model_copy(
        update={
            "skill_lab_python": sys.executable,
            "skill_lab_target_model_id": "us.anthropic.claude-sonnet-5",
            "skill_lab_judge_model_id": "us.anthropic.claude-sonnet-5",
        }
    )
    monkeypatch.setattr(runner, "EVAL_SCRIPT", stub)
    monkeypatch.setattr(runner, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(artifacts, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(taskset_svc, "TASKSETS_DIR", tmp_path / "tasksets")
    monkeypatch.setattr(
        taskset_svc, "get_settings", lambda: SimpleNamespace(skill_lab_python=sys.executable)
    )
    # the janitor lists real S3 — never in hermetic tests
    monkeypatch.setattr(runner, "sweep_exec_jobs_prefix", lambda ws, log: None)

    def fake_materialize(workspace, record_id, dest_parent, log):
        skill_dir = dest_parent / "skills" / "demo-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text("# demo\n")
        log("materialized stub skill")
        return skill_dir, {"kind": "registry", "record_id": record_id, "name": "demo-skill"}

    monkeypatch.setattr(runner, "materialize_registry_skill", fake_materialize)
    set_default_resources(WORKER_RESOURCES)
    return client


def _taskset(client, questions: list[str], name="ts") -> str:
    tasks = [
        {"id": f"task_{i:03d}", "question": q, "rubric": "PASS always"}
        for i, q in enumerate(questions, start=1)
    ]
    response = client.post(
        "/api/skill-lab/tasksets",
        json={"name": name, "mode": "single", "tasks_by_split": {"tasks": tasks}},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _submit(client, taskset_id, **overrides):
    body = {
        "type": "eval",
        "skill_source": {"kind": "registry", "record_id": "rec-1"},
        "taskset_id": taskset_id,
    }
    body.update(overrides)
    return client.post("/api/skill-lab/jobs", json=body)


def _wait(client, job_id, statuses=("succeeded", "failed", "cancelled"), timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/api/skill-lab/jobs/{job_id}").json()
        if job["status"] in statuses:
            return job
        time.sleep(0.1)
    pytest.fail(f"job {job_id} did not reach {statuses} in {timeout}s (last: {job})")


# ── command + env contracts ────────────────────────────────────────────────


def test_command_contract(lab, tmp_path):
    params = runner.clamp_params({"workers": 3, "limit": 5})
    command = runner.build_eval_command(
        skill_dir=tmp_path / "skill",
        tasks_file=tmp_path / "tasks.json",
        out_dir=tmp_path / "out",
        params=params,
    )
    text = " ".join(command)
    assert command[0] == sys.executable
    assert "--target_backend claude_code_exec" in text
    assert "--optimizer_backend bedrock_chat" in text
    assert "--judge_mode auto" in text
    assert "--workers 3" in text and "--limit 5" in text


def test_target_backend_param(lab, tmp_path):
    """codex_exec flows into argv and swaps the blank-model default to the codex
    catalog slug; an explicit model always wins; unknown backends 422."""
    params = runner.clamp_params({"target_backend": "codex_exec"})
    assert params["target_model"] == get_settings().skill_lab_codex_target_model_id
    command = runner.build_eval_command(
        skill_dir=tmp_path / "skill",
        tasks_file=tmp_path / "tasks.json",
        out_dir=tmp_path / "out",
        params=params,
    )
    text = " ".join(command)
    assert "--target_backend codex_exec" in text
    assert f"--model {params['target_model']}" in text

    explicit = runner.clamp_params(
        {"target_backend": "codex_exec", "target_model": "openai.gpt-5.5"}
    )
    assert explicit["target_model"] == "openai.gpt-5.5"

    # claude default untouched by the codex path
    assert runner.clamp_params(None)["target_model"] == "us.anthropic.claude-sonnet-5"

    from app.core.errors import AppError

    with pytest.raises(AppError) as err:
        runner.clamp_params({"target_backend": "gemini_exec"})
    assert err.value.status_code == 422


def test_train_config_carries_target_backend(lab, tmp_path):
    params = runner.clamp_train_params({"target_backend": "codex_exec"})
    split_env = {"split_mode": "ratio", "data_path": "x", "split_ratio": "4:3:3"}
    config_path = runner.build_train_config(
        skill_dir=tmp_path / "skill",
        split_env=split_env,
        eval_test=True,
        out_config=tmp_path / "config.yaml",
        params=params,
    )
    import yaml

    config = yaml.safe_load(config_path.read_text())
    assert config["model"]["target_backend"] == "codex_exec"
    assert config["model"]["target"] == get_settings().skill_lab_codex_target_model_id


def test_judge_mode_param(lab, tmp_path):
    """auto is the default; chat carries NO judge-exec flags; auto/agentic carry
    the host-side judge quartet with judge_exec_model mirroring judge_model."""
    from app.core.errors import AppError

    def argv(params):
        return " ".join(
            runner.build_eval_command(
                skill_dir=tmp_path / "s", tasks_file=tmp_path / "t.json",
                out_dir=tmp_path / "o", params=params,
            )
        )

    default = runner.clamp_params(None)
    assert default["judge_mode"] == "auto"
    text = argv(default)
    assert "--judge_mode auto" in text
    assert f"--judge_exec_model {default['judge_model']}" in text
    assert "--judge_exec_backend claude_code_exec" in text
    assert "--judge_sandbox_command bwrap" in text

    # `chat` states the route too (08-26): a per-task explicit judge_mode can still
    # escalate under a chat run, and omitting the flags left that escalation on the
    # vendored default backend regardless of the judge model's family. The mode —
    # not flag presence — is what decides whether the agentic judge runs; see
    # tests/test_skill_lab_judge_routing.py.
    chat = argv(runner.clamp_params({"judge_mode": "chat"}))
    assert "--judge_mode chat" in chat
    assert "--judge_exec_backend claude_code_exec" in chat
    assert "--judge_sandbox_command bwrap" in chat

    with pytest.raises(AppError) as err:
        runner.clamp_params({"judge_mode": "vibes"})
    assert err.value.status_code == 422


def test_train_config_judge_keys(lab, tmp_path):
    import yaml

    split_env = {"split_mode": "ratio", "data_path": "x", "split_ratio": "4:3:3"}

    def env_of(params):
        path = runner.build_train_config(
            skill_dir=tmp_path / "skill", split_env=split_env, eval_test=True,
            out_config=tmp_path / f"cfg-{params.get('judge_mode', 'auto')}.yaml",
            params=params,
        )
        return yaml.safe_load(path.read_text())["env"]

    auto_env = env_of(runner.clamp_train_params(None))
    assert auto_env["judge_mode"] == "auto"
    assert auto_env["judge_backend"] == "claude_code_exec"
    assert auto_env["judge_model"] == runner.clamp_train_params(None)["judge_model"]
    assert auto_env["judge_sandbox_command"] == "bwrap"

    # Same contract change as the eval path (08-26).
    chat_env = env_of(runner.clamp_train_params({"judge_mode": "chat"}))
    assert chat_env["judge_mode"] == "chat"
    assert chat_env["judge_backend"] == "claude_code_exec"


def test_status_reports_agentic_judge_readiness(lab):
    body = lab.get("/api/skill-lab/status").json()
    assert body["judge_modes"] == ["auto", "chat", "agentic"]
    for key in ("agentic_judge_ready", "judge_codex_ready", "judge_claude_ready",
                "judge_cli_ready"):
        assert isinstance(body[key], bool), key


def test_judge_codex_home_seed(lab, tmp_path, monkeypatch):
    """A codex judge starts from an isolated empty CODEX_HOME (vendored
    fail-closed behavior) — the runner materializes a Bedrock provider seed and
    points SKILLOPT_JUDGE_CODEX_HOME at it so the judge never needs an OpenAI
    key. Catalog mirrors the host file, `{}` when absent."""
    from app.core.config import get_settings

    catalog = tmp_path / "cat.json"
    catalog.write_text('{"models": []}')
    monkeypatch.setattr(
        get_settings(), "skill_lab_codex_catalog_path", str(catalog), raising=False
    )
    seed = runner.ensure_judge_codex_home()
    config_text = (seed / "config.toml").read_text()
    assert 'model_provider = "amazon-bedrock-runtime"' in config_text
    assert "[model_providers.amazon-bedrock-runtime.aws]" in config_text
    assert 'web_search = "disabled"' in config_text
    assert 'region = "us-east-1"' in config_text
    assert "[features.multi_agent_v2]" in config_text
    assert str(seed / "bedrock-models.json") in config_text
    assert (seed / "bedrock-models.json").read_text() == '{"models": []}'

    workspace = SimpleNamespace(resources=dict(WORKER_RESOURCES), region="us-west-2")
    env = runner.build_job_env(workspace)
    assert env["SKILLOPT_JUDGE_CODEX_HOME"] == str(seed)


def test_judge_exec_route_by_family(lab, tmp_path):
    """An openai-family judge model (e.g. us.openai.gpt-6-sol) runs
    the agentic judge on the host codex CLI with the SAME profile id — codex's
    amazon-bedrock-runtime provider rejects bare ids for on-demand throughput.
    Anthropic judges keep the claude CLI unchanged."""
    assert runner.judge_exec_route("us.openai.gpt-6-sol") == (
        "codex_exec", "us.openai.gpt-6-sol",
    )
    assert runner.judge_exec_route("global.openai.gpt-6-sol") == (
        "codex_exec", "global.openai.gpt-6-sol",
    )
    assert runner.judge_exec_route("global.anthropic.claude-opus-5") == (
        "claude_code_exec", "global.anthropic.claude-opus-5",
    )

    params = runner.clamp_params({"judge_model": "us.openai.gpt-6-sol"})
    text = " ".join(
        runner.build_eval_command(
            skill_dir=tmp_path / "s", tasks_file=tmp_path / "t.json",
            out_dir=tmp_path / "o", params=params,
        )
    )
    assert "--optimizer_model us.openai.gpt-6-sol" in text
    assert "--judge_exec_backend codex_exec" in text
    assert "--judge_exec_model us.openai.gpt-6-sol" in text

    import yaml

    cfg = runner.build_train_config(
        skill_dir=tmp_path / "skill",
        split_env={"split_mode": "ratio", "data_path": "x", "split_ratio": "4:3:3"},
        eval_test=True,
        out_config=tmp_path / "cfg-gpt.yaml",
        params=runner.clamp_train_params({"judge_model": "us.openai.gpt-6-sol"}),
    )
    env = yaml.safe_load(cfg.read_text())["env"]
    assert env["judge_backend"] == "codex_exec"
    assert env["judge_model"] == "us.openai.gpt-6-sol"
    config = yaml.safe_load(cfg.read_text())
    assert config["model"]["optimizer"] == "us.openai.gpt-6-sol"


def test_env_is_allowlisted(lab, monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_ADMIN_PASSWORD", "secret")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIATEST")
    workspace = SimpleNamespace(resources=dict(WORKER_RESOURCES), region="us-west-2")
    env = runner.build_job_env(workspace)
    assert "LAUNCHPAD_ADMIN_PASSWORD" not in env
    assert env["AWS_ACCESS_KEY_ID"] == "AKIATEST"
    assert env["SKILLOPT_EXEC_RUNNER"] == "agentcore"
    # codex contract (both ride the exec-job payload into the worker): >=0.147
    # has no `exec --full-auto`, and the microVM kernel can't run bubblewrap —
    # the VM itself is the sandbox. Live-verified 2026-08-18.
    assert env["CODEX_EXEC_FULL_AUTO"] == "false"
    assert env["CODEX_EXEC_SANDBOX"] == "danger-full-access"
    # the vendored "none" default reaches the CLI verbatim and GPT-6.1 Sol /
    # GPT-6 Astra refuse it (live 2026-11-03)
    assert env["CODEX_EXEC_REASONING_EFFORT"] == "high"
    assert env["SKILLOPT_AGENTCORE_S3_PREFIX"] == "skill-lab/exec-jobs"
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    assert env["PYTHONUNBUFFERED"] == "1"  # killed jobs must not lose buffered log output


def test_effort_defaults_to_high_and_rejects_none(lab):
    from app.core.errors import AppError

    assert runner.clamp_params(None)["effort"] == "high"
    assert runner.clamp_params({"effort": ""})["effort"] == "high"
    assert runner.clamp_params({"effort": "XHigh"})["effort"] == "xhigh"
    assert runner.clamp_train_params({"effort": "low"})["effort"] == "low"
    assert runner.clamp_taskgen_params({"effort": "max"})["effort"] == "max"
    assert runner.clamp_taskgen_params(None)["effort"] == "high"
    # "none" is what broke GPT-6.1 Sol / GPT-6 Astra rollouts (live 2026-11-03)
    for bad in ("none", "turbo"):
        with pytest.raises(AppError) as err:
            runner.clamp_params({"effort": bad})
        assert err.value.code == "skill_lab.bad_params"
    # a row written before `effort` existed (or resumed) runs on the default
    assert runner.job_effort({}) == runner.job_effort(None) == "high"
    assert runner.job_effort({"effort": "none"}) == "high"


def test_effort_reaches_every_cli_path(lab, tmp_path):
    import yaml

    params = runner.clamp_params({"effort": "medium"})
    command = runner.build_eval_command(
        skill_dir=tmp_path / "s", tasks_file=tmp_path / "t.json",
        out_dir=tmp_path / "o", params=params,
    )
    assert "--claude_code_exec_effort medium" in " ".join(command)
    # the judge keeps its own fixed effort
    assert "--judge_exec_effort low" in " ".join(command)

    cfg = runner.build_train_config(
        skill_dir=tmp_path / "skill",
        split_env={"split_mode": "ratio", "data_path": "x", "split_ratio": "4:3:3"},
        eval_test=True,
        out_config=tmp_path / "cfg.yaml",
        params=runner.clamp_train_params({"effort": "max"}),
    )
    model = yaml.safe_load(cfg.read_text())["model"]
    assert model["codex_exec_reasoning_effort"] == "max"
    assert model["claude_code_exec_effort"] == "max"

    workspace = SimpleNamespace(resources=dict(WORKER_RESOURCES), region="us-west-2")
    env = runner.build_job_env(workspace, effort="xhigh")
    assert env["CODEX_EXEC_REASONING_EFFORT"] == env["CLAUDE_CODE_EXEC_EFFORT"] == "xhigh"
    default_env = runner.build_job_env(workspace)
    assert default_env["CODEX_EXEC_REASONING_EFFORT"] == "high"


def test_submitted_job_runs_with_its_effort(lab, monkeypatch):
    seen: list[str | None] = []
    real = runner.build_job_env

    def spy(workspace, *, effort=None):
        seen.append(effort)
        return real(workspace, effort=effort)

    monkeypatch.setattr(runner, "build_job_env", spy)
    ts = _taskset(lab, ["do a"])
    created = _submit(lab, ts, params={"effort": "low"})
    assert created.status_code == 201, created.text
    assert created.json()["params"]["effort"] == "low"
    assert _wait(lab, created.json()["id"])["status"] == "succeeded"
    assert seen == ["low"]


def test_status_reports_effort_choices(lab):
    body = lab.get("/api/skill-lab/status").json()
    assert body["default_effort"] == "high"
    assert body["efforts"] == ["low", "medium", "high", "xhigh", "max"]


def test_worker_role_policy_covers_codex_mantle_path():
    """codex's amazon-bedrock provider calls bedrock-mantle (a separate IAM
    service): without the statement a codex_exec rollout 401s at runtime."""
    from app.services.workspace_iam import skill_lab_worker_role_policy

    policy = skill_lab_worker_role_policy("bkt", "arn:aws:ecr:us-west-2:1:repository/r", "1")
    statements = {s["Sid"]: s for s in policy["Statement"]}
    mantle = statements["BedrockMantleInference"]
    assert "bedrock-mantle:CreateInference" in mantle["Action"]
    # Mantle models live outside the workspace region (sol is us-east-1-only),
    # so the region segment must stay wildcarded.
    assert mantle["Resource"].startswith("arn:aws:bedrock-mantle:*:")


# ── lifecycle ──────────────────────────────────────────────────────────────


def test_lifecycle_success_with_results_and_log(lab):
    ts = _taskset(lab, ["do a", "do b"])
    created = _submit(lab, ts)
    assert created.status_code == 201, created.text
    job = _wait(lab, created.json()["id"])
    assert job["status"] == "succeeded"
    assert job["skill_source"]["name"] == "demo-skill"

    results = lab.get(f"/api/skill-lab/jobs/{job['id']}/results").json()
    # The stub CLI writes no usage: the projection reports exactly that (see the
    # token-usage tests for the arithmetic) and stays out of the scoring summary.
    token_usage = results["summary"].pop("token_usage")
    assert token_usage["target"]["missing_rows"] == 2 and token_usage["target"]["input"] is None
    assert results["summary"] == {
        "tasks": 2, "passed": 2, "invalid": 0, "pass_rate": 1.0,
        "soft_mean": 1.0, "duration_s": 0.2,
        # empty on a healthy run; populated only when a judge failure names a
        # missing host CLI (08-26)
        "judge_prerequisite_missing": [],
    }
    assert [r["id"] for r in results["rows"]] == ["task_001", "task_002"]

    log_1 = lab.get(f"/api/skill-lab/jobs/{job['id']}/log").json()
    assert "[skilleval] tasks: 2" in log_1["content"]
    log_2 = lab.get(
        f"/api/skill-lab/jobs/{job['id']}/log", params={"offset": log_1["next_offset"]}
    ).json()
    assert log_2["content"] == ""  # nothing new past EOF


def test_failure_captures_exit_code_and_tail(lab):
    ts = _taskset(lab, ["FAIL:3"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    assert job["status"] == "failed"
    assert "process exited 3" in job["error"]
    assert "boom" in job["error"]
    # results are pending forever for a failed run → 404 with the status
    pending = lab.get(f"/api/skill-lab/jobs/{job['id']}/results")
    assert pending.status_code == 404
    assert pending.json()["code"] == "skill_lab.results_pending"


def test_cancel_running_kills_the_process_group(lab):
    ts = _taskset(lab, ["SPAWNCHILD"])
    job_id = _submit(lab, ts).json()["id"]
    # wait for the stub to record its child pid
    child_file = artifacts.out_root(job_id) / "child_pid.txt"
    deadline = time.monotonic() + 15
    while not child_file.is_file():
        assert time.monotonic() < deadline, "stub never spawned its child"
        time.sleep(0.1)
    child_pid = int(child_file.read_text())

    cancelled = lab.post(f"/api/skill-lab/jobs/{job_id}/cancel")
    assert cancelled.status_code == 200
    job = _wait(lab, job_id, statuses=("cancelled",))
    assert job["status"] == "cancelled"
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("grandchild survived the group kill")


def test_cancel_during_the_spawn_window_still_kills(lab, monkeypatch):
    """A cancel that lands after the `running` flip but before the process is
    registered must not leave a full-price run going to completion."""
    from sqlalchemy import select

    from app.core.db import SessionLocal
    from app.skill_lab.models import SkillLabJob

    real_spawn = runner.spawn

    def spawn_then_cancel(command, env, log_file):
        proc = real_spawn(command, env, log_file)
        db = SessionLocal()
        try:
            for row in db.scalars(select(SkillLabJob)).all():
                row.cancel_requested = True
            db.commit()
        finally:
            db.close()
        return proc

    monkeypatch.setattr(runner, "spawn", spawn_then_cancel)
    ts = _taskset(lab, ["SLEEP:60"], name="spawn-window")
    # The stub would run for a minute; settling as cancelled inside the wait
    # below is only possible if the group kill happened in that window.
    job = _wait(lab, _submit(lab, ts).json()["id"], statuses=("cancelled",), timeout=15.0)
    assert job["status"] == "cancelled"


def test_cancel_while_queued(lab):
    blocker_ts = _taskset(lab, ["SLEEP:8"], name="blocker")
    queued_ts = _taskset(lab, ["quick"], name="queued")
    blocker = _submit(lab, blocker_ts).json()
    queued = _submit(lab, queued_ts).json()
    assert queued["queue_position"] >= 1

    cancelled = lab.post(f"/api/skill-lab/jobs/{queued['id']}/cancel").json()
    assert cancelled["status"] == "cancelled"
    lab.post(f"/api/skill-lab/jobs/{blocker['id']}/cancel")
    _wait(lab, blocker["id"], statuses=("cancelled",))
    # the cancelled-in-queue job never ran: no out/, no log
    assert not artifacts.out_root(queued["id"]).exists()


def test_terminal_jobs_cannot_cancel_but_can_delete(lab):
    ts = _taskset(lab, ["quick"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    refused = lab.post(f"/api/skill-lab/jobs/{job['id']}/cancel")
    assert refused.status_code == 400
    directory = artifacts.job_dir(job["id"])
    assert directory.exists()
    assert lab.delete(f"/api/skill-lab/jobs/{job['id']}").json() == {"ok": True}
    assert not directory.exists()
    assert lab.get(f"/api/skill-lab/jobs/{job['id']}").status_code == 404


def test_interrupted_sweep(lab):
    from app.core.db import SessionLocal
    from app.skill_lab.models import SkillLabJob

    db = SessionLocal()
    try:
        db.add(
            SkillLabJob(
                workspace_id="default", type="eval", status="running",
                taskset_id="ts_x", skill_source={}, params={},
            )
        )
        db.commit()
    finally:
        db.close()
    (job_id,) = [job["id"] for job in lab.get("/api/skill-lab/jobs").json()]
    unpacking = artifacts.job_dir(job_id) / "staging" / "tmp1"
    unpacking.mkdir(parents=True)
    (unpacking / "out.tar.gz").write_bytes(b"half an archive")
    jobs.sweep_interrupted_jobs()
    assert not unpacking.parent.exists()
    listed = lab.get("/api/skill-lab/jobs").json()
    assert listed[0]["status"] == "interrupted"
    assert "restart" in (listed[0]["error"] or "")


# ── guards ─────────────────────────────────────────────────────────────────


def test_submit_refused_without_worker_resources(lab):
    set_default_resources({})
    ts_missing = _submit(lab, "ts_whatever")
    assert ts_missing.status_code == 503
    assert ts_missing.json()["code"] == "skill_lab.not_provisioned"


def test_submit_refused_on_assumed_role_workspace(lab, monkeypatch):
    workspace = SimpleNamespace(
        resources=dict(WORKER_RESOURCES), region="us-west-2", role_arn="arn:role/spoke"
    )
    with pytest.raises(Exception) as err:
        runner.require_worker(workspace)
    assert "assumed-role" in str(err.value)


def test_param_bounds(lab):
    ts = _taskset(lab, ["quick"])
    bad = _submit(lab, ts, params={"workers": 99})
    assert bad.status_code == 422
    assert bad.json()["code"] == "skill_lab.bad_params"


def test_unknown_split_rejected_and_single_ignores_split(lab):
    ts = _taskset(lab, ["quick"])
    bad = _submit(lab, ts, split="test")
    # single-mode sets have no split files; explicit split → 422
    assert bad.status_code == 422


def test_taskset_delete_blocked_while_referenced(lab):
    ts = _taskset(lab, ["quick"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    blocked = lab.delete(f"/api/skill-lab/tasksets/{ts}")
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "skill_lab.taskset_in_use"
    lab.delete(f"/api/skill-lab/jobs/{job['id']}")
    assert lab.delete(f"/api/skill-lab/tasksets/{ts}").json() == {"ok": True}


# ── results math + artifacts ───────────────────────────────────────────────


def test_results_exclude_invalid_rows_from_denominators(lab, tmp_path):
    job_id = "job_fixture01"
    out = artifacts.out_root(job_id)
    out.mkdir(parents=True)
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0},
        {"id": "b", "hard": 0, "soft": 0.5, "score_valid": True, "duration_s": 1.0},
        {"id": "c", "hard": 0, "soft": 0.0, "score_valid": False, "duration_s": 0.0,
         "judge_error": "infra"},
    ]
    (out / "results.json").write_text(json.dumps(rows))
    results = artifacts.eval_results(job_id)
    assert results["summary"]["tasks"] == 3
    assert results["summary"]["invalid"] == 1
    assert results["summary"]["pass_rate"] == 0.5   # 1/2 scored, c excluded
    assert results["summary"]["soft_mean"] == 0.75


# ── token usage projection ─────────────────────────────────────────────────
#
# Shapes below are the ones the vendored producers actually write (read, not
# imported): `extract_exec_usage` → {input, cache_write, cache_read, output,
# total} for a claude transcript and a total-only form (four literal zeros +
# total) for a codex transcript; the judge worker / chat judge → {input, output}
# only, with the agentic worker folding cache reads+writes into `input`; the
# agentic evaluation-error fragment → judge_usage {"input": 0, "output": 0}.

_CLAUDE_USAGE = {"input": 1000, "cache_write": 200, "cache_read": 300, "output": 50, "total": 1550}
_CODEX_TOTAL_ONLY = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0, "total": 4200}
_JUDGE_USAGE = {"input": 700, "output": 40}

_UNKNOWN = {"input": None, "cache_write": None, "cache_read": None, "output": None}


def _write_results(job_id, rows):
    out = artifacts.out_root(job_id)
    out.mkdir(parents=True)
    (out / "results.json").write_text(json.dumps(rows))
    return artifacts.eval_results(job_id)


def test_usage_record_claude_and_judge_shapes():
    target = artifacts.usage_record(_CLAUDE_USAGE)
    assert target == {
        "status": "reported",
        "input": 1000,
        "cache_write": 200,
        "cache_read": 300,
        "output": 50,
        "unattributed": None,
    }
    judge = artifacts.usage_record(_JUDGE_USAGE)
    # The judge never reports cache counters — unknown, not zero.
    assert judge == {
        "status": "reported",
        "input": 700,
        "cache_write": None,
        "cache_read": None,
        "output": 40,
        "unattributed": None,
    }


def test_usage_record_codex_total_only_is_unattributed_not_zero():
    record = artifacts.usage_record(_CODEX_TOTAL_ONLY)
    assert record["status"] == "reported"
    assert record["unattributed"] == 4200
    # The four literal zeros are placeholders under a positive total, so they
    # must not read as measured zero counters.
    assert {k: record[k] for k in _UNKNOWN} == _UNKNOWN
    # A mixed transcript (claude segment + codex segment) keeps the real
    # counters and reports only the excess as unattributed.
    mixed = artifacts.usage_record({**_CLAUDE_USAGE, "total": 1550 + 900})
    assert mixed["input"] == 1000 and mixed["unattributed"] == 900
    # A total smaller than the counters is inconsistent: ignored, counters stand.
    low = artifacts.usage_record({**_CLAUDE_USAGE, "total": 10})
    assert low["input"] == 1000 and low["unattributed"] is None
    assert low["status"] == "reported"


def test_usage_record_zero_vs_missing():
    zero = artifacts.usage_record({"input": 0, "output": 0})
    assert zero["status"] == "reported" and zero["input"] == 0 and zero["output"] == 0
    assert zero["cache_read"] is None
    for absent in (None, {}):
        record = artifacts.usage_record(absent)
        assert record["status"] == "missing"
        assert {k: record[k] for k in _UNKNOWN} == _UNKNOWN
        assert record["unattributed"] is None


@pytest.mark.parametrize(
    "bad",
    [-1, True, False, float("nan"), float("inf"), -float("inf"), 1.5, "12", [12], {"n": 1}],
)
def test_usage_record_malformed_counter_never_becomes_zero(bad):
    record = artifacts.usage_record({"input": bad, "output": 40})
    assert record["status"] == "malformed"
    assert record["input"] is None  # dropped, not coerced
    assert record["output"] == 40  # the valid sibling survives
    total = artifacts.usage_record({"input": 5, "output": 1, "total": bad})
    assert total["status"] == "malformed" and total["unattributed"] is None


def test_usage_record_integral_float_and_non_dict():
    assert artifacts.usage_record({"input": 12.0})["input"] == 12
    for raw in ("1000", 1000, [1000], True):
        record = artifacts.usage_record(raw)
        assert record["status"] == "malformed"
        assert {k: record[k] for k in _UNKNOWN} == _UNKNOWN


def test_results_usage_sums_target_and_judge_independently(lab):
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": _CLAUDE_USAGE, "judge_usage": _JUDGE_USAGE},
        {"id": "b", "hard": 0, "soft": 0.5, "score_valid": True, "duration_s": 1.0,
         "usage": {"input": 10, "cache_write": 1, "cache_read": 2, "output": 3, "total": 16},
         "judge_usage": {"input": 30, "output": 4}},
    ]
    usage = _write_results("job_usage_sums", rows)["summary"]["token_usage"]
    assert usage["scope"] == "reported"
    target, judge = usage["target"], usage["judge"]
    assert (target["input"], target["cache_write"], target["cache_read"], target["output"]) == (
        1010, 201, 302, 53)
    assert (judge["input"], judge["output"]) == (730, 44)
    # Judge cache counters: no row reported them → unknown, not 0.
    assert judge["cache_write"] is None and judge["cache_read"] is None
    assert judge["counter_rows"]["cache_write"] == 0
    assert target["unattributed"] is None
    for side in (target, judge):
        assert side["rows"] == 2 and side["reported_rows"] == 2
        assert side["missing_rows"] == 0 and side["malformed_rows"] == 0
        assert side["reports_complete"] is True
        # Judge cache counters were reported by NO row: unknown, which does not
        # make the breakdown partial — every counter anyone reported, all did.
        assert side["complete"] is True
    assert judge["counter_complete"] == {
        "input": True, "cache_write": False, "cache_read": False, "output": True,
        "unattributed": False}
    # Raw producer fields stay on the row (compatibility) next to the projection.
    first = artifacts.eval_results("job_usage_sums")["rows"][0]
    assert first["usage"] == _CLAUDE_USAGE and first["judge_usage"] == _JUDGE_USAGE
    assert first["token_usage"]["target"]["input"] == 1000
    assert first["token_usage"]["judge"]["output"] == 40


def test_results_usage_partial_missing_and_malformed_rows(lab):
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": _CLAUDE_USAGE, "judge_usage": _JUDGE_USAGE},
        # rollout crashed before the transcript existed: no usage key at all;
        # the chat judge skipped the empty response: no judge_usage key.
        {"id": "b", "hard": 0, "soft": 0.0, "score_valid": True, "duration_s": 0.2,
         "error": "claude_code_exec failed"},
        # a hand-edited / corrupted record
        {"id": "c", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": {"input": -5, "output": 7}, "judge_usage": "n/a"},
    ]
    results = _write_results("job_usage_partial", rows)
    target = results["summary"]["token_usage"]["target"]
    assert target["rows"] == 3
    assert target["reported_rows"] == 1
    assert target["missing_rows"] == 1
    assert target["malformed_rows"] == 1
    assert target["reports_complete"] is False and target["complete"] is False
    # Valid counters from the malformed row still count; the bad one does not.
    assert target["input"] == 1000 and target["output"] == 57
    assert target["counter_rows"] == {
        "input": 1, "cache_write": 1, "cache_read": 1, "output": 2, "unattributed": 0}
    judge = results["summary"]["token_usage"]["judge"]
    assert judge["reported_rows"] == 1 and judge["missing_rows"] == 1
    assert judge["malformed_rows"] == 1 and judge["complete"] is False
    assert judge["input"] == 700 and judge["output"] == 40
    statuses = [r["token_usage"]["target"]["status"] for r in results["rows"]]
    assert statuses == ["reported", "missing", "malformed"]
    assert [r["token_usage"]["judge"]["status"] for r in results["rows"]] == [
        "reported", "missing", "malformed"]


def test_results_usage_codex_total_only_run(lab):
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": _CODEX_TOTAL_ONLY, "judge_usage": _JUDGE_USAGE},
        {"id": "b", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": {**_CODEX_TOTAL_ONLY, "total": 800}, "judge_usage": _JUDGE_USAGE},
    ]
    target = _write_results("job_usage_codex", rows)["summary"]["token_usage"]["target"]
    assert target["reports_complete"] is True and target["reported_rows"] == 2
    # Every row reported and none broke anything down: nothing is partial.
    assert target["complete"] is True
    assert target["unattributed"] == 5000
    # Not a single attributed counter: every one stays unknown rather than 0.
    assert {k: target[k] for k in _UNKNOWN} == _UNKNOWN
    assert target["counter_rows"]["input"] == 0


def test_usage_record_total_only_zero_is_a_report():
    record = artifacts.usage_record({"total": 0})
    assert record["status"] == "reported"
    assert record["unattributed"] == 0
    assert {k: record[k] for k in _UNKNOWN} == _UNKNOWN  # no breakdown invented
    both_zero = artifacts.usage_record({"input": 0, "output": 0, "total": 0})
    assert both_zero["input"] == 0 and both_zero["unattributed"] is None


def test_usage_summary_complementary_partial_rows_are_not_complete():
    """Every row reported, but `input` came from one of two rows: report
    coverage is complete, the breakdown is not — the 10 must not read as a
    run total."""
    side = artifacts._usage_side_summary([
        artifacts.usage_record({"input": 10, "output": 2}),
        artifacts.usage_record({"output": 3}),
    ])
    assert side["reports_complete"] is True and side["reported_rows"] == 2
    assert side["complete"] is False
    assert side["input"] == 10 and side["output"] == 5
    assert side["counter_rows"]["input"] == 1 and side["counter_rows"]["output"] == 2
    assert side["counter_complete"]["input"] is False
    assert side["counter_complete"]["output"] is True


def test_results_usage_mixed_claude_and_total_only_rows(lab):
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": _CLAUDE_USAGE, "judge_usage": _JUDGE_USAGE},
        {"id": "b", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": _CODEX_TOTAL_ONLY, "judge_usage": _JUDGE_USAGE},
    ]
    usage = _write_results("job_usage_mixed", rows)["summary"]["token_usage"]
    target, judge = usage["target"], usage["judge"]
    assert target["reports_complete"] is True and target["reported_rows"] == 2
    assert target["complete"] is False  # breakdown covers 1 of 2 reported rows
    assert target["input"] == 1000 and target["unattributed"] == 4200
    assert target["counter_rows"] == {
        "input": 1, "cache_write": 1, "cache_read": 1, "output": 1, "unattributed": 1}
    assert target["counter_complete"]["input"] is False
    # Both judge rows carry input+output: complete on both axes.
    assert judge["reports_complete"] is True and judge["complete"] is True


def test_results_route_serializes_nonfinite_raw_usage(lab):
    """`json.loads` admits NaN/Infinity tokens; the route must still answer 200
    with the raw compatibility fields visible and the projection sanitized."""
    ts = _taskset(lab, ["do a"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    out = artifacts.out_root(job["id"])
    raw_text = json.dumps([{
        "id": "task_001", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
        "usage": {"input": float("nan"), "output": 7, "nested": {"x": [float("inf"), 1]}},
        "judge_usage": {"input": -float("inf"), "output": 3},
    }])
    assert "NaN" in raw_text and "Infinity" in raw_text
    (out / "results.json").write_text(raw_text)
    response = lab.get(f"/api/skill-lab/jobs/{job['id']}/results")
    assert response.status_code == 200, response.text
    row = response.json()["rows"][0]
    assert row["usage"] == {"input": "nan", "output": 7, "nested": {"x": ["inf", 1]}}
    assert row["judge_usage"] == {"input": "-inf", "output": 3}
    assert row["token_usage"]["target"]["status"] == "malformed"
    assert row["token_usage"]["target"]["input"] is None
    assert row["token_usage"]["target"]["output"] == 7
    assert row["token_usage"]["judge"]["input"] is None
    summary = response.json()["summary"]
    assert summary["token_usage"]["target"]["malformed_rows"] == 1
    assert summary["pass_rate"] == 1.0  # scoring untouched
    # The file itself is exactly what the CLI wrote.
    assert (out / "results.json").read_text() == raw_text


def test_results_usage_legacy_rows_without_usage_keys(lab):
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0},
        {"id": "b", "hard": 0, "soft": 0.5, "score_valid": True, "duration_s": 1.0},
    ]
    results = _write_results("job_usage_legacy", rows)
    for side in ("target", "judge"):
        summary = results["summary"]["token_usage"][side]
        assert summary["rows"] == 2 and summary["reported_rows"] == 0
        assert summary["missing_rows"] == 2 and summary["complete"] is False
        assert summary["reports_complete"] is False
        assert {k: summary[k] for k in _UNKNOWN} == _UNKNOWN
        assert summary["unattributed"] is None
    # Scoring is untouched by the projection.
    assert results["summary"]["pass_rate"] == 0.5 and results["summary"]["passed"] == 1


def test_results_usage_counts_invalid_rows_but_scores_do_not(lab):
    rows = [
        {"id": "a", "hard": 1, "soft": 1.0, "score_valid": True, "duration_s": 1.0,
         "usage": _CLAUDE_USAGE, "judge_usage": _JUDGE_USAGE},
        # The agentic evaluation-error fragment: tokens were spent on the
        # rollout, the judge reports its placeholder zeros, the score is invalid.
        {"id": "c", "hard": 0, "soft": 0.0, "score_valid": False, "duration_s": 3.0,
         "judge_status": "evaluation_error", "judge_error": "infra",
         "usage": {"input": 500, "cache_write": 0, "cache_read": 0, "output": 20, "total": 520},
         "judge_usage": {"input": 0, "output": 0}},
    ]
    results = _write_results("job_usage_invalid", rows)
    summary = results["summary"]
    # Unchanged denominators: c is excluded from the score, not from usage.
    assert summary["tasks"] == 2 and summary["invalid"] == 1
    assert summary["pass_rate"] == 1.0 and summary["soft_mean"] == 1.0
    target, judge = summary["token_usage"]["target"], summary["token_usage"]["judge"]
    assert target["input"] == 1500 and target["output"] == 70
    assert target["rows"] == 2 and target["reported_rows"] == 2 and target["complete"]
    # A reported zero is a reported zero — coverage says both rows reported.
    assert judge["input"] == 700 and judge["output"] == 40 and judge["reported_rows"] == 2


def test_results_usage_empty_run(lab):
    results = _write_results("job_usage_empty", [])
    for side in ("target", "judge"):
        summary = results["summary"]["token_usage"][side]
        assert summary["rows"] == 0 and summary["complete"] is False
        assert summary["input"] is None


def test_results_route_carries_token_usage(lab):
    """The existing results route ships the projection — no new route."""
    ts = _taskset(lab, ["do a"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    body = lab.get(f"/api/skill-lab/jobs/{job['id']}/results").json()
    assert body["summary"]["token_usage"]["scope"] == "reported"
    # The stub CLI writes no usage: every side is missing, nothing reads as 0.
    assert body["summary"]["token_usage"]["target"]["missing_rows"] == body["summary"]["tasks"]
    assert body["summary"]["token_usage"]["target"]["input"] is None
    assert all(r["token_usage"]["target"]["status"] == "missing" for r in body["rows"])


def test_artifact_traversal_guard_and_reads(lab):
    job_id = "job_fixture02"
    out = artifacts.out_root(job_id)
    (out / "rollouts").mkdir(parents=True)
    (out / "rollouts" / "note.txt").write_text("hello")
    (out / "rollouts" / "blob.bin").write_bytes(b"\x00\x01")

    listing = artifacts.list_artifacts(job_id, "rollouts")
    assert [f["name"] for f in listing["files"]] == ["blob.bin", "note.txt"]
    assert artifacts.read_artifact(job_id, "rollouts/note.txt")["content"] == "hello"
    assert artifacts.read_artifact(job_id, "rollouts/blob.bin")["kind"] == "binary"
    from app.core.errors import AppError

    with pytest.raises(AppError):
        artifacts.list_artifacts(job_id, "../../secrets")
    with pytest.raises(AppError):
        artifacts.list_artifacts(job_id, "/etc")
    with pytest.raises(AppError):  # a NUL would blow up Path.resolve() as a 500
        artifacts.list_artifacts(job_id, "note\0.txt")

    # A symlink planted inside out/ (the CLI copies rollout trees around) is
    # resolved before the containment check, so it cannot widen the window.
    (out / "escape").symlink_to("/etc")
    with pytest.raises(AppError):
        artifacts.list_artifacts(job_id, "escape")
    with pytest.raises(AppError):
        artifacts.read_artifact(job_id, "escape/hostname")


def test_reads_are_capped(lab, monkeypatch):
    job_id = "job_fixture03"
    out = artifacts.out_root(job_id)
    out.mkdir(parents=True)
    monkeypatch.setattr(artifacts, "TEXT_ARTIFACT_CAP", 8)
    monkeypatch.setattr(artifacts, "LOG_CHUNK_CAP", 8)
    (out / "big.txt").write_text("0123456789abcdef")
    read = artifacts.read_artifact(job_id, "big.txt")
    assert read["content"] == "01234567" and read["truncated"] is True
    assert read["size"] == 16  # the real size, not the served slice

    (artifacts.job_dir(job_id) / "log.txt").write_text("0123456789")
    first = artifacts.read_log(job_id)
    assert first == {"content": "01234567", "next_offset": 8, "eof": False}
    second = artifacts.read_log(job_id, first["next_offset"])
    assert second == {"content": "89", "next_offset": 10, "eof": True}


def test_artifacts_endpoint_serves_live_and_queued_jobs(lab):
    """The console shows the browser for any job status: a running job's files
    are readable while the CLI still writes them, and a queued job (no out/
    yet) is an empty root — not an error."""
    running_ts = _taskset(lab, ["SPAWNCHILD"], name="live")
    queued_ts = _taskset(lab, ["quick"], name="behind")
    running_id = _submit(lab, running_ts).json()["id"]
    queued = _submit(lab, queued_ts).json()
    assert queued["queue_position"] >= 1

    child_file = artifacts.out_root(running_id) / "child_pid.txt"
    deadline = time.monotonic() + 15
    while not child_file.is_file():
        assert time.monotonic() < deadline, "stub never spawned its child"
        time.sleep(0.1)
    try:
        assert lab.get(f"/api/skill-lab/jobs/{running_id}").json()["status"] == "running"
        listing = lab.get(f"/api/skill-lab/jobs/{running_id}/artifacts")
        assert listing.status_code == 200
        assert listing.json()["kind"] == "dir"
        assert [f["name"] for f in listing.json()["files"]] == ["child_pid.txt"]
        read = lab.get(f"/api/skill-lab/jobs/{running_id}/artifacts?path=child_pid.txt").json()
        assert read["kind"] == "text" and read["content"] == child_file.read_text()
        raw = lab.get(f"/api/skill-lab/jobs/{running_id}/artifacts/raw?path=child_pid.txt")
        assert raw.status_code == 200 and raw.content == child_file.read_bytes()

        # queued: nothing written yet → honest empty listing at the root only
        assert not artifacts.out_root(queued["id"]).exists()
        empty = lab.get(f"/api/skill-lab/jobs/{queued['id']}/artifacts")
        assert empty.status_code == 200
        assert empty.json() == {"kind": "dir", "path": "", "dirs": [], "files": []}
        missing = lab.get(f"/api/skill-lab/jobs/{queued['id']}/artifacts?path=results.json")
        assert missing.status_code == 404
        assert missing.json()["code"] == "skill_lab.artifact_not_found"
        sub = lab.get(f"/api/skill-lab/jobs/{queued['id']}/artifacts?path=rollouts")
        assert sub.status_code == 404
    finally:
        lab.post(f"/api/skill-lab/jobs/{queued['id']}/cancel")
        lab.post(f"/api/skill-lab/jobs/{running_id}/cancel")
        _wait(lab, running_id, statuses=("cancelled",))


def test_artifacts_endpoint_is_workspace_scoped(lab):
    """A member of another workspace cannot list or download a job's files — the
    job lookup (not the path guard) is what scopes the tree."""
    from app.core.db import SessionLocal
    from app.models.ledger import Workspace
    from app.routers.workspaces import WORKSPACE_HEADER

    ts = _taskset(lab, ["quick"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    assert job["status"] == "succeeded"
    db = SessionLocal()
    try:
        db.add(
            Workspace(
                id="acct-other",
                name="other",
                account_id="444455556666",
                region="us-west-1",
                bootstrap_status="ready",
                resources={},
            )
        )
        db.commit()
    finally:
        db.close()

    own = lab.get(f"/api/skill-lab/jobs/{job['id']}/artifacts")
    assert own.status_code == 200
    assert "results.json" in [f["name"] for f in own.json()["files"]]
    foreign = {WORKSPACE_HEADER: "acct-other"}
    listing = lab.get(f"/api/skill-lab/jobs/{job['id']}/artifacts", headers=foreign)
    assert listing.status_code == 404
    assert listing.json()["code"] == "skill_lab.job_not_found"
    raw = lab.get(
        f"/api/skill-lab/jobs/{job['id']}/artifacts/raw?path=results.json", headers=foreign
    )
    assert raw.status_code == 404
    assert raw.json()["code"] == "skill_lab.job_not_found"


def test_artifacts_endpoint_guards_paths_and_serves_raw_bytes(lab, monkeypatch):
    """HTTP contract behind the console's browser: escapes are 400 (never a
    500 or a read), binary and over-cap text are classified honestly, and the
    raw download is the exact bytes regardless of the text cap. A Markdown
    file is plain `text` server-side — rendering is the client's decision."""
    ts = _taskset(lab, ["quick"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    job_id = job["id"]
    out = artifacts.out_root(job_id)
    (out / "rollouts").mkdir()
    report = "# Report\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```python\nprint(1)\n```\n"
    (out / "rollouts" / "report.md").write_text(report, encoding="utf-8")
    blob = b"\x89PNG\x00\x01\x02binary"
    (out / "rollouts" / "blob.bin").write_bytes(blob)
    (out / "escape").symlink_to("/etc")

    base = f"/api/skill-lab/jobs/{job_id}/artifacts"
    escapes = (
        "../../secrets", "/etc/passwd", "~/x", "rollouts\\..\\x", "escape", "escape/hostname"
    )
    for bad in escapes:
        response = lab.get(base, params={"path": bad})
        assert response.status_code == 400, (bad, response.text)
        assert response.json()["code"] == "skill_lab.bad_path"
        raw = lab.get(f"{base}/raw", params={"path": bad})
        assert raw.status_code == 400, (bad, raw.text)
    assert lab.get(base, params={"path": "rollouts/nope.md"}).status_code == 404
    assert lab.get(f"{base}/raw", params={"path": "rollouts"}).status_code == 404

    md = lab.get(base, params={"path": "rollouts/report.md"}).json()
    assert md["kind"] == "text" and md["truncated"] is False and md["content"] == report
    binary = lab.get(base, params={"path": "rollouts/blob.bin"}).json()
    assert binary == {"kind": "binary", "path": "rollouts/blob.bin", "size": len(blob)}
    assert lab.get(f"{base}/raw", params={"path": "rollouts/blob.bin"}).content == blob

    monkeypatch.setattr(artifacts, "TEXT_ARTIFACT_CAP", 8)
    capped = lab.get(base, params={"path": "rollouts/report.md"}).json()
    assert capped["truncated"] is True and capped["content"] == report[:8]
    assert capped["size"] == len(report.encode("utf-8"))
    raw = lab.get(f"{base}/raw", params={"path": "rollouts/report.md"})
    assert raw.content == report.encode("utf-8")  # the cap never touches downloads


SECRET = "FAKE-SECRET-outside-out"


@pytest.fixture
def planted(lab, tmp_path):
    """A finished job whose rollout has links in it, a file outside ``out/`` they lead to,
    and the artifacts URL of the job."""
    job = _wait(lab, _submit(lab, _taskset(lab, ["quick"])).json()["id"])
    outside = tmp_path / "outside" / "server"
    outside.mkdir(parents=True)
    (outside / "secret.txt").write_text(SECRET)
    rollout = artifacts.out_root(job["id"]) / "rollouts" / "t1"
    (rollout / "sub").mkdir(parents=True)
    (rollout / "sub" / "note.md").write_text("inside")
    for name, target in {
        "loop": "loop", "up": outside.parent, "server": outside, "file": outside / "secret.txt",
        "alias": "sub", "alias.md": "sub/note.md",
    }.items():
        (rollout / name).symlink_to(target)
    return SimpleNamespace(
        rollout=rollout, outside=outside, url=f"/api/skill-lab/jobs/{job['id']}/artifacts"
    )


@pytest.mark.parametrize("path,status", [
    ("up/server/secret.txt", 400), ("file", 400), ("server", 400),
    # what follows a link loop used to be left unresolved, links included
    ("loop/../up/server/secret.txt", 400), ("loop/../file", 400), ("loop/../server", 400),
    ("loop/../sub/note.md", 400), ("loop", 400), ("loop/x", 400),
    ("missing/../file", 400), ("missing/../loop/../file", 404),
    ("missing/../loop/../up/server/secret.txt", 404), ("missing/../loop/../server", 404),
])
@pytest.mark.parametrize("raw", ["", "/raw"])
def test_artifact_links_cannot_leave_the_job(lab, planted, path, status, raw):
    response = lab.get(f"{planted.url}{raw}", params={"path": f"rollouts/t1/{path}"})
    assert SECRET not in response.text and "secret.txt\"" not in response.text
    assert (response.status_code, response.json()["code"]) == (
        status, {400: "skill_lab.bad_path", 404: "skill_lab.artifact_not_found"}[status]
    )


def test_artifact_links_inside_the_job_keep_working(lab, planted):
    def get(path, raw="", **headers):
        return lab.get(
            f"{planted.url}{raw}", params={"path": f"rollouts/t1/{path}"}, headers=headers)

    # Neither the size of a file outside nor that it exists is in the listing.
    assert get("").json() == {
        "kind": "dir", "path": "rollouts/t1/", "dirs": ["alias", "sub"],
        "files": [{"name": "alias.md", "size": 6}],
    }
    assert get("alias").json()["files"] == [{"name": "note.md", "size": 6}]
    for path in ("alias.md", "alias/note.md", "sub/../sub/note.md", "missing/../sub/note.md"):
        assert get(path).json()["content"] == "inside"
        download = get(path, "/raw")
        assert download.content == b"inside"
        assert download.headers["content-disposition"] == 'attachment; filename="note.md"'
        assert download.headers["content-type"].startswith("text/markdown")
        assert download.headers["content-length"] == "6" and download.headers["etag"]
    part = get("sub/note.md", "/raw", Range="bytes=2-3")
    assert (part.status_code, part.content) == (206, b"si")


@pytest.mark.parametrize("swapped", ["sub/note.md", "sub"])
def test_an_artifact_replaced_after_the_check_is_not_followed(
    lab, planted, monkeypatch, swapped
):
    """A running job rewrites the tree: a link may take the place of what was checked."""
    (planted.outside / "note.md").write_text(SECRET)
    real = artifacts._safe_resolve

    def resolve_then_swap(job_id, rel):
        target = real(job_id, rel)
        entry = planted.rollout / swapped
        if not entry.is_symlink():
            entry.rename(planted.rollout / "moved")
            entry.symlink_to(planted.outside / entry.relative_to(planted.rollout / "sub"))
        return target

    params = {"path": "rollouts/t1/sub/note.md"}
    for url in (planted.url, f"{planted.url}/raw"):
        with monkeypatch.context() as patch:
            patch.setattr(artifacts, "_safe_resolve", resolve_then_swap)
            response = lab.get(url, params=params)
        assert SECRET not in response.text
        assert response.status_code in (400, 404)
        (planted.rollout / swapped).unlink()
        (planted.rollout / "moved").rename(planted.rollout / swapped)


def test_a_download_is_the_file_that_was_checked(lab, planted, monkeypatch):
    """The response is sent later than the check: it must not open the path again."""
    real, opened = artifacts.artifact_file, []

    def check_then_swap(job_id, rel):
        opened.append(real(job_id, rel))
        note = planted.rollout / "sub" / "note.md"
        note.unlink()
        note.symlink_to(planted.outside / "secret.txt")
        return opened[-1]

    monkeypatch.setattr(artifacts, "artifact_file", check_then_swap)
    response = lab.get(f"{planted.url}/raw", params={"path": "rollouts/t1/sub/note.md"})
    assert response.content == b"inside"
    assert opened[0][0].closed


@pytest.mark.parametrize("raw", ["", "/raw"])
def test_a_link_replaced_while_it_is_resolved_is_not_found(lab, planted, monkeypatch, raw):
    """`realpath` sees a link and reads it: what is there by then may be a plain file."""
    real = os.readlink

    def readlink(path, **kwargs):
        if str(path).endswith("alias.md"):
            raise OSError(errno.EINVAL, "Invalid argument", path)
        return real(path, **kwargs)

    monkeypatch.setattr(os, "readlink", readlink)
    response = lab.get(f"{planted.url}{raw}", params={"path": "rollouts/t1/alias.md"})
    assert (response.status_code, response.json()["code"]) == (
        404, "skill_lab.artifact_not_found")
    # the listing leaves it out, as an entry that vanished
    listed = lab.get(planted.url, params={"path": "rollouts/t1"}).json()
    assert (listed["dirs"], listed["files"]) == (["alias", "sub"], [])


@pytest.mark.parametrize("raw", ["", "/raw"])
def test_a_fifo_does_not_hang_the_request(lab, planted, raw):
    fifo = planted.rollout / "fifo"
    os.mkfifo(fifo)
    with ThreadPoolExecutor() as pool:
        answer = pool.submit(lab.get, f"{planted.url}{raw}", params={"path": "rollouts/t1/fifo"})
        try:
            assert answer.result(timeout=10).status_code == 404
        finally:  # a writer lets a request that did wait go on
            writer = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
            pool.shutdown()
            os.close(writer)


# ── large result files ─────────────────────────────────────────────────────


def _results_of(lab, content: bytes):
    job = _wait(lab, _submit(lab, _taskset(lab, ["quick"])).json()["id"])
    (artifacts.out_root(job["id"]) / "results.json").write_bytes(content)
    return lab.get(f"/api/skill-lab/jobs/{job['id']}/results")


@pytest.mark.parametrize("chunk", [1, 2, 7, 64 * 1024])
@pytest.mark.parametrize("indent", [None, 2])
def test_results_are_the_same_wherever_a_read_ends(lab, monkeypatch, chunk, indent):
    monkeypatch.setattr(artifacts, "_JSON_CHUNK_CHARS", chunk)
    rows = [{"id": f"任务{i}", "hard": 1, "response": 'a "]}, [{" b' * i} for i in range(5)]
    content = json.dumps([*rows, 12345, None, [1, 2], 1.25, -2.5e-07, True],
                         ensure_ascii=False, indent=indent)
    shown = _results_of(lab, f" \n{content}\n ".encode()).json()["rows"]
    assert [(r["id"], r["response"]) for r in shown] == [(r["id"], r["response"]) for r in rows]


@pytest.mark.parametrize("content", [
    b"", b"[", b"{}", b"3", b"[{}", b"[{},", b"[{},]", b"[{} {}]", b"[,]", b"[{}] x", b"[{}]]",
    b'[{"id": "\xff"}]',
])
def test_results_that_are_not_an_array_are_pending(lab, content):
    response = _results_of(lab, content)
    assert (response.status_code, response.json()["code"]) == (404, "skill_lab.results_pending")


def test_results_are_read_one_row_at_a_time(lab, monkeypatch):
    """Nothing limits the number of rows; a single row above the cap is not read to its end."""
    monkeypatch.setattr(artifacts, "JSON_CAP", 300_000)
    row = {"id": "t", "hard": 1, "response": "x" * 100_000}
    read = []
    real = artifacts._json_array

    def spy(handle, name):
        original = handle.read

        class Counting:
            def read(self, size):
                read.append(size)
                return original(size)

        return real(Counting(), name)

    monkeypatch.setattr(artifacts, "_json_array", spy)
    many = _results_of(lab, json.dumps([row] * 50).encode())
    assert many.json()["summary"]["tasks"] == 50
    assert max(read) < 1_000_000  # of 5 MB
    read.clear()
    large = _results_of(lab, json.dumps([row, {"response": "x" * 5_000_000}]).encode())
    assert (large.status_code, large.json()["code"]) == (413, "skill_lab.results_too_large")
    assert "results.json" in large.json()["message"] and sum(read) < 2_000_000


# ── ad-hoc upload source ───────────────────────────────────────────────────


def _skill_zip(name: str, extra: dict[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "SKILL.md",
            f"---\nname: {name}\ndescription: a demo skill\nversion: 1.2.3\n---\n\n# demo\n",
        )
        for path, body in (extra or {}).items():
            archive.writestr(path, body)
    return buffer.getvalue()


def _stage_zip(client, data: bytes):
    return client.post(
        "/api/registry/skills/inspect",
        files={"file": ("skill.zip", data, "application/zip")},
    )


def test_uploaded_skill_keeps_support_files(lab):
    staged = _stage_zip(lab, _skill_zip("demo-upload", {"refs/table.csv": "a,b\n1,2\n"}))
    assert staged.status_code == 200, staged.text
    body = staged.json()
    ts = _taskset(lab, ["quick"], name="upload-ts")
    job = _wait(
        lab,
        _submit(
            lab,
            ts,
            skill_source={"kind": "upload", "staging_id": body["staging_id"], "index": 0},
        ).json()["id"],
    )
    assert job["status"] == "succeeded"
    assert job["skill_source"] == {"kind": "upload", "name": "demo-upload", "version": "1.2.3"}
    skill_dir = artifacts.job_dir(job["id"]) / "skills" / "demo-upload"
    # AC: a multi-file bundle reaches the rollout workspace whole
    assert (skill_dir / "SKILL.md").is_file()
    assert (skill_dir / "refs" / "table.csv").read_text() == "a,b\n1,2\n"

    # staging is deliberately kept — the same upload can be scored again
    again = _submit(
        lab, ts, skill_source={"kind": "upload", "staging_id": body["staging_id"], "index": 0}
    )
    assert again.status_code == 201, again.text
    _wait(lab, again.json()["id"])


def test_uploaded_skill_name_cannot_escape_the_job_dir(lab):
    """`name` is caller-supplied SKILL.md frontmatter — and a path segment.

    `skills/../../escaped` would land beside the job dirs, where deleting the
    refused job could never clean it up.
    """
    staged = _stage_zip(lab, _skill_zip("../../escaped"))
    assert staged.status_code == 200, staged.text
    ts = _taskset(lab, ["quick"], name="escape-ts")
    refused = _submit(
        lab,
        ts,
        skill_source={
            "kind": "upload",
            "staging_id": staged.json()["staging_id"],
            "index": 0,
        },
    )
    assert refused.status_code == 422
    assert refused.json()["code"] == "skill_lab.skill_unreadable"
    assert not (artifacts.JOBS_DIR / "escaped").exists()
    assert lab.get("/api/skill-lab/jobs").json() == []  # no row, no job dir


def test_job_dir_layout_and_materialization_log(lab):
    ts = _taskset(lab, ["quick"])
    job = _wait(lab, _submit(lab, ts).json()["id"])
    directory = artifacts.job_dir(job["id"])
    assert (directory / "skills" / "demo-skill" / "SKILL.md").is_file()
    log = lab.get(f"/api/skill-lab/jobs/{job['id']}/log").json()["content"]
    assert log.startswith("materialized stub skill")


def test_eval_submission_uses_immutable_binary_snapshot(lab, monkeypatch):
    from app.skill_lab import task_assets

    data = b"%PDF-eval-snapshot"
    digest = hashlib.sha256(data).hexdigest()
    stage = task_assets.STAGING_DIR / "stage"
    blob = stage / "blob"
    blob.parent.mkdir(parents=True, exist_ok=True)
    blob.write_bytes(data)
    record = {
        "staged_asset": "ta_test",
        "name": "input.pdf",
        "media_type": "application/pdf",
        "size": len(data),
        "sha256": digest,
    }
    monkeypatch.setattr(
        task_assets,
        "resolve_staged",
        lambda _workspace, _token: (record, blob, stage),
    )
    descriptor = {
        "staged_asset": "ta_test",
        "name": "input.pdf",
        "media_type": "application/pdf",
        "size": len(data),
    }
    task = {
        "id": "asset",
        "question": "quick",
        "rubric": "PASS",
        "files": {"data/input.pdf": descriptor},
    }
    created = lab.post(
        "/api/skill-lab/tasksets",
        json={"name": "eval-assets", "mode": "single", "tasks_by_split": {"tasks": [task]}},
    )
    assert created.status_code == 201, created.text
    job = _wait(lab, _submit(lab, created.json()["id"]).json()["id"])
    directory = artifacts.job_dir(job["id"])
    snapshot = directory / "inputs"
    assert (snapshot / "assets" / digest).read_bytes() == data
    log = (directory / "log.txt").read_text()
    assert f"from {snapshot / 'tasks.json'}" in log

    live = taskset_svc.taskset_dir(created.json()["id"])
    (live / "tasks.json").write_text("[]")
    (live / "assets" / digest).write_bytes(b"changed")
    assert json.loads((snapshot / "tasks.json").read_text())[0]["id"] == "asset"
    assert (snapshot / "assets" / digest).read_bytes() == data


def test_submit_snapshot_and_row_visibility_are_serialized_against_delete(lab, monkeypatch):
    import threading

    from app.core.db import SessionLocal
    from app.services.workspace import context_for_workspace

    taskset_id = _taskset(lab, ["quick"])
    entered_snapshot = threading.Event()
    release_snapshot = threading.Event()
    real_snapshot = taskset_svc.snapshot_taskset
    submit_result = {}
    delete_result = {}

    def paused_snapshot(ts_id, destination):
        entered_snapshot.set()
        assert release_snapshot.wait(5)
        return real_snapshot(ts_id, destination)

    monkeypatch.setattr(taskset_svc, "snapshot_taskset", paused_snapshot)

    def submit():
        db = SessionLocal()
        try:
            submit_result["job"] = jobs.submit_eval_job(
                db,
                "default",
                context_for_workspace("default"),
                skill_source={"kind": "registry", "record_id": "rec-1"},
                taskset_id=taskset_id,
            )
        finally:
            db.close()

    def delete():
        db = SessionLocal()
        try:
            taskset_svc.delete_taskset(db, "default", taskset_id)
            delete_result["deleted"] = True
        except Exception as exc:  # expected stable in-use AppError
            delete_result["error"] = exc
        finally:
            db.close()

    submit_thread = threading.Thread(target=submit)
    submit_thread.start()
    assert entered_snapshot.wait(5)
    delete_thread = threading.Thread(target=delete)
    delete_thread.start()
    assert delete_thread.is_alive()
    release_snapshot.set()
    submit_thread.join(5)
    delete_thread.join(5)
    assert not submit_thread.is_alive() and not delete_thread.is_alive()
    assert submit_result["job"]["taskset_id"] == taskset_id
    error = delete_result.get("error")
    assert getattr(error, "code", None) == "skill_lab.taskset_in_use"
    assert taskset_svc.taskset_dir(taskset_id).is_dir()
