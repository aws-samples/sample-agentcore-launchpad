"""What Skill Lab accepts from a sandbox: plain files and directories, nothing else.

The jobs go through the real API and run the real vendored scripts in the real child
process. Only three things are replaced, in that process: the AWS clients (the "worker"
answers with an archive this test wrote), the judge model, and the document packages the
backend's own environment does not have. Set SKILL_LAB_TEST_PYTHON to run the scripts on
the interpreter of a real Skill Lab venv.
"""

from __future__ import annotations

import io
import json
import os
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.skill_lab import artifacts, runner
from tests.test_skill_lab_jobs import _submit, _wait, lab  # noqa: F401

SECRET = "FAKE-SECRET-outside-out"
REFUSED = "only plain files and directories are accepted"
PYTHON = os.environ.get("SKILL_LAB_TEST_PYTHON", sys.executable)

DRIVER = '''
import importlib.abc, importlib.machinery, importlib.util, io, os, runpy, sys, types
from unittest import mock

VENDOR, SCRIPT, HERE = {vendor!r}, {script!r}, {here!r}
MISSING = [n for n in ("openai", "openpyxl", "docx", "pptx") if not importlib.util.find_spec(n)]

class Stub(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in MISSING:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
    def create_module(self, spec):
        module = types.ModuleType(spec.name)
        module.__getattr__ = lambda name: mock.MagicMock()
        return module
    def exec_module(self, module): pass

sys.meta_path.append(Stub())
sys.path.insert(0, VENDOR)
import skillopt.model.agentcore_runner as agentcore
from skillopt.envs.skilleval import evaluator

class S3:
    def put_object(self, **kwargs): pass
    def get_object(self, Bucket, Key):
        name = "out.tar.gz" if Key.endswith("out.tar.gz") else "result.json"
        return {{"Body": io.BytesIO(open(os.path.join(HERE, name), "rb").read())}}

class Runtime:
    def invoke_agent_runtime(self, **kwargs):
        return {{"response": io.BytesIO(b'{{"ok": true}}')}}
    def stop_runtime_session(self, **kwargs): pass

def judge(*, system, user, stage):
    with open(os.path.join(HERE, "judge.txt"), "a") as seen:
        seen.write(user)
    return '{{"pass": true, "score": 1.0, "reason": "ok"}}', {{}}

agentcore._make_clients = lambda *args, **kwargs: (Runtime(), S3())
evaluator.chat_optimizer = judge
print("child python", sys.version.split()[0], flush=True)
runpy.run_path(SCRIPT, run_name="__main__")
'''


@pytest.fixture
def sandbox(lab, tmp_path, monkeypatch):  # noqa: F811
    """Runs a job whose sandbox answers with the given archive members."""
    here = tmp_path / "sandbox"
    here.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text(SECRET)
    (outside / "tasks.json").write_text(json.dumps(
        [{"id": f"t{i}", "question": SECRET, "rubric": "PASS"} for i in range(1, 4)]))
    settings = runner.get_settings().model_copy(update={"skill_lab_python": PYTHON})
    monkeypatch.setattr(runner, "get_settings", lambda: settings)
    for name in ("evaluate_skill", "generate_tasks"):
        (here / f"{name}.py").write_text(DRIVER.format(
            vendor=str(runner.VENDOR_ROOT), here=str(here),
            script=str(runner.VENDOR_ROOT / "scripts" / f"{name}.py")))
    monkeypatch.setattr(runner, "EVAL_SCRIPT", here / "evaluate_skill.py")
    monkeypatch.setattr(runner, "TASKGEN_SCRIPT", here / "generate_tasks.py")
    before = {p: p.read_bytes() for p in outside.iterdir()}

    def run(members, *, taskgen=False, task_ids=("task_001",)):
        (here / "out.tar.gz").write_bytes(_archive(members))
        (here / "result.json").write_text(json.dumps({"response": "done", "raw": "raw"}))
        if taskgen:
            job = _submit(lab, None, type="taskgen", params={"count": 3})
        else:
            tasks = [{"id": i, "question": "write a report", "rubric": "PASS"} for i in task_ids]
            created = lab.post("/api/skill-lab/tasksets", json={
                "name": "ts", "mode": "single", "tasks_by_split": {"tasks": tasks}})
            job = _submit(lab, created.json()["id"], params={"workers": 1})
        assert job.status_code == 201, job.text
        job = _wait(lab, job.json()["id"], timeout=60)
        url = f"/api/skill-lab/jobs/{job['id']}"
        out = artifacts.out_root(job["id"])
        special = [p for p in out.rglob("*") if p.is_symlink() or not (p.is_file() or p.is_dir())]
        shared = [p for p in out.rglob("*") if p.is_file() and p.stat().st_nlink > 1]
        judged = here / "judge.txt"
        return SimpleNamespace(
            job=job, out=out, url=url, results=lab.get(f"{url}/results"),
            log=lab.get(f"{url}/log").json()["content"],
            judge=judged.read_text() if judged.is_file() else "",
            not_plain=special + shared,
            outside_changed={p: p.read_bytes() for p in outside.iterdir()} != before,
        )

    return SimpleNamespace(run=run, outside=outside, here=here)


def _archive(members) -> bytes:
    """`members`: (name, bytes) for a file, (name, None) for a directory, or
    (name, tar type, link target)."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, *entry in [("work", None), *members]:
            info = tarfile.TarInfo(name)
            info.mode = 0o755
            data = entry[0] if isinstance(entry[0], bytes) and len(entry) == 1 else b""
            if entry[0] is None:
                info.type = tarfile.DIRTYPE
            elif len(entry) == 2:
                info.type, info.linkname = entry
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


SYM, HARD = tarfile.SYMTYPE, tarfile.LNKTYPE
DEEP = "work/" + "/".join("d" * 30)
UP = "/".join([".."] * 30)


def _hardlinked(name: str, target: str) -> list[tuple]:
    """A link that is inside where it is made, and leads out where it is linked to."""
    return [(DEEP, None), (f"{DEEP}/s", SYM, UP + target), (f"work/{name}", HARD, f"{DEEP}/s")]


# name → members, what the task's error names
REFUSALS = {
    "absolute link": lambda o: ([("work/a", SYM, str(o))], "'work/a' (link)"),
    "relative link out": lambda o: ([("work/a", SYM, "../../../x")], "'work/a' (link)"),
    "hard link to a link": lambda o: (_hardlinked("a", str(o)), "'work/a' (link)"),
    "hard link out": lambda o: ([("work/a", HARD, str(o / "secret.txt"))], "'work/a' (link)"),
    "loop": lambda o: ([("work/a", SYM, "a")], "'work/a' (link)"),
    "link through a later link": lambda o: (
        [(DEEP, None), ("work/a", SYM, DEEP[5:] + "/x/" + UP + str(o)), (f"{DEEP}/x", SYM, UP)],
        "'work/a' (link)"),
    "chain of links": lambda o: (
        [("work/a", SYM, "b"), ("work/b", SYM, "c"), ("work/c", SYM, ".")], "'work/c' (link)"),
    "link inside": lambda o: ([("work/f", b"x"), ("work/a", SYM, "f")], "'work/a' (link)"),
    "hard link inside": lambda o: ([("work/f", b"x"), ("work/a", HARD, "work/f")],
                                   "'work/a' (link)"),
    "file through a link": lambda o: ([("work/a", SYM, str(o)), ("work/a/new", b"x")],
                                      "'work/a' (link)"),
    "root is a link": lambda o: ([("work", SYM, str(o))], "'work' (link)"),
    "fifo": lambda o: ([("work/a", tarfile.FIFOTYPE, "")], "'work/a' (special file)"),
    "device": lambda o: ([("work/a", tarfile.CHRTYPE, "")], "'work/a' (special file)"),
    "name out": lambda o: ([("work/../../new", b"x")], "'work/../../new' (unsafe name)"),
    "absolute name": lambda o: ([(f"{o}/new", b"x")], "/new' (unsafe name)"),
}


@pytest.mark.parametrize("case", REFUSALS)
def test_an_evaluation_refuses_everything_but_plain_files(lab, sandbox, case):  # noqa: F811
    members, named = REFUSALS[case](sandbox.outside)
    ran = sandbox.run([("work/report.md", b"plain"), *members])
    (row,) = ran.results.json()["rows"]
    assert REFUSED in row["error"] and named in row["error"]
    assert (row["hard"], row["score_valid"]) == (0, True)  # the task failed, and says why
    assert ran.job["status"] == "succeeded"  # the other tasks of a job are still scored
    assert ran.not_plain == [] and not ran.outside_changed
    assert not (ran.out / "rollouts/task_001/report.md").exists()  # not even the plain file
    assert SECRET not in ran.results.text + ran.log + ran.judge


def test_plain_output_is_accepted_and_judged(lab, sandbox):  # noqa: F811
    ran = sandbox.run([
        ("work/report.md", b"# Report"), ("work/empty", None), ("work/a", None),
        ("work/a/data..v2.csv", b"1,2"), ("work/run.sh", b"#!/bin/sh"),
    ])
    (row,) = ran.results.json()["rows"]
    assert (row["error"], row["hard"]) == (None, 1)
    assert [a["path"] for a in row["artifacts"]] == ["a/data..v2.csv", "report.md", "run.sh"]
    assert "# Report" in ran.judge
    tree = f"{ran.url}/artifacts"
    listing = lab.get(tree, params={"path": "rollouts/task_001"}).json()
    assert {"a", "empty"} <= set(listing["dirs"])
    raw = lab.get(f"{tree}/raw", params={"path": "rollouts/task_001/a/data..v2.csv"})
    assert raw.content == b"1,2"
    assert os.access(ran.out / "rollouts/task_001/run.sh", os.X_OK)


def test_the_transcript_is_not_written_outside(lab, sandbox):  # noqa: F811
    """The vendored runner writes it beside the task's directory. The id "." makes that
    directory the parent of the next task's."""
    ran = sandbox.run(
        _hardlinked("claude_raw.txt", str(sandbox.outside / "secret.txt")), task_ids=(".", "t2"))
    assert not ran.outside_changed
    assert all(REFUSED in row["error"] for row in ran.results.json()["rows"])


@pytest.mark.parametrize("how", ["hard link to a link", "link inside"])
def test_task_generation_reads_only_what_the_sandbox_wrote(lab, sandbox, how):  # noqa: F811
    name = "generated_tasks.json"
    tasks = (sandbox.outside / "tasks.json").read_bytes()
    ran = sandbox.run({
        "hard link to a link": _hardlinked(name, str(sandbox.outside / "tasks.json")),
        "link inside": [("work/real.json", tasks), (f"work/{name}", SYM, "real.json")],
    }[how], taskgen=True)
    assert ran.job["status"] == "failed" and REFUSED in ran.job["error"]
    assert SECRET not in ran.results.text + ran.log + json.dumps(ran.job)
    assert ran.not_plain == []


def test_task_generation_accepts_plain_output(lab, sandbox):  # noqa: F811
    tasks = (sandbox.outside / "tasks.json").read_bytes()
    ran = sandbox.run([("work/generated_tasks.json", tasks)], taskgen=True)
    assert ran.job["status"] == "succeeded", ran.log
    assert ran.results.json()["count"] == 3


def test_every_script_that_gets_sandbox_output_starts_through_the_launcher(lab, tmp_path):  # noqa: F811
    commands = [
        runner.build_eval_command(
            skill_dir=tmp_path, tasks_file=tmp_path, out_dir=tmp_path,
            params=runner.clamp_params({})),
        runner.build_train_command(config_file=tmp_path, out_dir=tmp_path),
        runner.build_taskgen_command(
            skill_dirs=[tmp_path], out_root=tmp_path, params=runner.clamp_taskgen_params({})),
    ]
    assert {c[1] for c in commands} == {str(runner.VENDORED_CLI)}
    assert [Path(c[2]).name for c in commands[1:]] == ["train.py", "generate_tasks.py"]
