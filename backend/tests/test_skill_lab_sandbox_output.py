"""What Skill Lab accepts from a sandbox: plain files and directories, up to a limit.

The jobs go through the real API and run the real vendored scripts in the real child
process. Only three things are replaced, in that process: the AWS clients (the "worker"
answers with an archive this test wrote, and the judge is a Bedrock client), the free disk
space, and the document packages the backend's own environment does not have. Set
SKILL_LAB_TEST_PYTHON to run the scripts on the interpreter of a real Skill Lab venv.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.skill_lab import artifacts, runner, vendored_cli
from app.skill_lab import tasksets as taskset_svc
from tests.test_skill_lab_jobs import _submit, _wait, lab  # noqa: F401

SECRET = "FAKE-SECRET-outside-out"
REFUSED = "only plain files and directories are accepted"
PYTHON = os.environ.get("SKILL_LAB_TEST_PYTHON", sys.executable)
MIB = 1024 * 1024
USAGE = {"input_tokens": 11, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
         "output_tokens": 7}
RAW = json.dumps({"type": "result", "result": "done", "usage": USAGE})

# The free disk space, in every process of the job.
FREE_SPACE = '''
import shutil, types
shutil.disk_usage = lambda path: types.SimpleNamespace(free={free})
'''

DRIVER = '''
import importlib.abc, importlib.machinery, importlib.util, io, os, runpy, sys, tarfile
import atexit, resource, time, types
from unittest import mock

VENDOR, SCRIPT, HERE = {vendor!r}, {script!r}, {here!r}
PACKAGES = ("openai", "openpyxl", "docx", "pptx")
MISSING = [n for n in PACKAGES if not importlib.util.find_spec(n)]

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
import boto3

def note(name, text):
    with open(os.path.join(HERE, name), "a") as seen:
        seen.write(text)

class Body:
    def __init__(self, data, name):
        self.data, self.name = io.BytesIO(data), name
    def read(self, amount=None):
        if self.name == "out.tar.gz":
            if self.data.tell() == 0:
                note("order.txt", "start ")
                time.sleep(0.1)
            elif self.data.tell() == len(self.data.getvalue()):
                note("order.txt", "end ")
        data = self.data.read(amount)
        note("reads.txt", "%d\\n" % len(data))
        return data

class AWS:
    questions = {{}}
    def put_object(self, Bucket, Key, Body):
        with tarfile.open(fileobj=io.BytesIO(Body)) as tar:
            names = tar.getnames()
            question = tar.extractfile("work/task.md").read().decode() if (
                "work/task.md" in names) else ""
        self.questions[os.path.dirname(Key)] = question
    def get_object(self, Bucket, Key):
        job, name = os.path.split(Key)
        own = os.path.join(HERE, self.questions[job], name)
        data = open(own if os.path.exists(own) else os.path.join(HERE, name), "rb").read()
        return {{"Body": Body(data, name), "ContentLength": len(data)}}
    def invoke_agent_runtime(self, **kwargs):
        note("agent.txt", "ran\\n")
        return {{"response": io.BytesIO(b'{{"ok": true}}')}}
    def stop_runtime_session(self, **kwargs): pass
    def converse(self, **kwargs):
        note("judge.txt", kwargs["messages"][0]["content"][0]["text"])
        text = '{{"pass": true, "score": 1.0, "reason": "ok"}}'
        return {{"output": {{"message": {{"role": "assistant", "content": [{{"text": text}}]}}}},
                "stopReason": "end_turn", "usage": {{"inputTokens": 1, "outputTokens": 1}}}}

def peak():
    own = [line for line in open("/proc/self/status") if line.startswith("VmHWM")][0]
    unpacking = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    note("peak_mb.txt", "%d" % (max(int(own.split()[1]), unpacking) // 1024))

atexit.register(peak)
boto3.client = lambda *args, **kwargs: AWS()
os.environ["PYTHONPATH"] = os.path.join(HERE, "site")  # for the process that unpacks
if os.path.exists(os.path.join(HERE, "free")):
    runpy.run_path(os.path.join(HERE, "site", "sitecustomize.py"))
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
    base = runner.get_settings().model_copy(update={"skill_lab_python": PYTHON})
    for name, attribute in {
        "evaluate_skill": "EVAL_SCRIPT", "generate_tasks": "TASKGEN_SCRIPT",
        "train": "TRAIN_SCRIPT",
    }.items():
        (here / f"{name}.py").write_text(DRIVER.format(
            vendor=str(runner.VENDOR_ROOT), here=str(here),
            script=str(runner.VENDOR_ROOT / "scripts" / f"{name}.py")))
        monkeypatch.setattr(runner, attribute, here / f"{name}.py")
    before = {p: p.read_bytes() for p in outside.iterdir()}

    def answer(members=None, *, question="", archive=None, **reply):
        """What the sandbox sends back for the task with this question, or for all others."""
        directory = here / question
        directory.mkdir(exist_ok=True)
        (directory / "out.tar.gz").write_bytes(_archive(members or []) if archive is None
                                               else archive)
        (directory / "result.json").write_bytes(
            reply["result"] if "result" in reply
            else json.dumps({"response": "done", "raw": RAW} | reply).encode())

    def start(kind="eval", *, task_ids=("task_001",), taskset=None, workers=1, **limits):
        settings = base.model_copy(update={f"skill_lab_{k}": v for k, v in limits.items()})
        monkeypatch.setattr(runner, "get_settings", lambda: settings)
        if kind == "taskgen":
            return _submit(lab, None, type="taskgen", params={"count": 3})
        if taskset is None:
            tasks = [{"id": i, "question": f"ask {i}", "rubric": "PASS"} for i in task_ids]
            created = lab.post("/api/skill-lab/tasksets", json={
                "name": "ts", "mode": "single", "tasks_by_split": {"tasks": tasks}})
            assert created.status_code == 201, created.text
            taskset = created.json()["id"]
        return _submit(lab, taskset, type=kind, params={"workers": workers})

    def finish(job):
        assert job.status_code in (200, 201), job.text
        job = _wait(lab, job.json()["id"], timeout=60)
        url = f"/api/skill-lab/jobs/{job['id']}"
        out = artifacts.out_root(job["id"])
        special = [p for p in out.rglob("*") if p.is_symlink() or not (p.is_file() or p.is_dir())]
        shared = [p for p in out.rglob("*") if p.is_file() and p.stat().st_nlink > 1]
        judged, results = here / "judge.txt", lab.get(f"{url}/results")
        rows = results.json().get("rows", []) if results.status_code == 200 else []
        return SimpleNamespace(
            job=job, out=out, url=url, results=results, rows={row["id"]: row for row in rows},
            log=lab.get(f"{url}/log").json()["content"],
            judge=judged.read_text() if judged.is_file() else "",
            not_plain=special + shared,
            staging=(out.parent / "staging").exists(),
            outside_changed={p: p.read_bytes() for p in outside.iterdir()} != before,
        )

    def run(members, *, taskgen=False, **options):
        answer(members)
        return finish(start("taskgen" if taskgen else "eval", **options))

    def set_free(free):
        (here / "free").touch()
        (here / "site").mkdir()
        (here / "site" / "sitecustomize.py").write_text(FREE_SPACE.format(free=free))

    return SimpleNamespace(
        set_free=set_free, run=run, start=start, finish=finish, answer=answer,
        outside=outside, here=here)


def _archive(members, **options) -> bytes:
    """`members`: (name, bytes) for a file, (name, None) for a directory, (name, tar type,
    link target), or a TarInfo and its bytes."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz", **options) as tar:
        for name, *entry in [("work", None), *members]:
            info = name if isinstance(name, tarfile.TarInfo) else tarfile.TarInfo(name)
            info.mode = info.mode if info is name else 0o755
            data = entry[0] if isinstance(entry[0], bytes) and len(entry) == 1 else b""
            if entry[0] is None:
                info.type = tarfile.DIRTYPE
            elif len(entry) == 2:
                info.type, info.linkname = entry
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _info(name: str, **values) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    for key, value in values.items():
        setattr(info, key, value)
    return info


def _sparse(name: str, size: int) -> tuple[tarfile.TarInfo, bytes]:
    """A file that is `size` long and has no data in the archive."""
    return _info("work/GNUSparseFile.0/f", pax_headers={
        "GNU.sparse.major": "1", "GNU.sparse.minor": "0", "GNU.sparse.name": name,
        "GNU.sparse.realsize": str(size)}), b"1\n0\n0\n".ljust(512, b"\0")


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


def _reply_is_kept(ran, task_id="task_001") -> None:
    row = ran.rows[task_id]
    assert row["response"] == "done"
    usage = row["token_usage"]["target"]
    assert (usage["status"], usage["input"], usage["output"]) == ("reported", 11, 7)
    assert RAW in (ran.out / "rollouts/claude_raw.txt").read_text()


@pytest.mark.parametrize("case", REFUSALS)
def test_an_evaluation_refuses_everything_but_plain_files(lab, sandbox, case):  # noqa: F811
    members, named = REFUSALS[case](sandbox.outside)
    ran = sandbox.run([("work/report.md", b"plain"), *members])
    (row,) = ran.rows.values()
    assert REFUSED in row["error"] and named in row["error"]
    assert (row["hard"], row["score_valid"]) == (0, True)  # the task failed, and says why
    assert ran.job["status"] == "succeeded"  # the other tasks of a job are still scored
    assert ran.not_plain == [] and not ran.outside_changed and not ran.staging
    assert not (ran.out / "rollouts/task_001/report.md").exists()  # not even the plain file
    assert SECRET not in ran.results.text + ran.log + ran.judge
    _reply_is_kept(ran)
    assert ran.judge == ""


def test_plain_output_is_accepted_and_judged(lab, sandbox):  # noqa: F811
    ran = sandbox.run([
        ("work/report.md", b"# Report"), ("work/empty", None), ("work/a", None),
        ("work/a/data..v2.csv", b"1,2"), ("work/run.sh", b"#!/bin/sh"),
    ])
    (row,) = ran.rows.values()
    assert (row["error"], row["hard"]) == (None, 1)
    assert [a["path"] for a in row["artifacts"]] == ["a/data..v2.csv", "report.md", "run.sh"]
    assert "# Report" in ran.judge
    tree = f"{ran.url}/artifacts"
    listing = lab.get(tree, params={"path": "rollouts/task_001"}).json()
    assert {"a", "empty"} <= set(listing["dirs"])
    raw = lab.get(f"{tree}/raw", params={"path": "rollouts/task_001/a/data..v2.csv"})
    assert raw.content == b"1,2"
    assert os.access(ran.out / "rollouts/task_001/run.sh", os.X_OK)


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


# ── limits ─────────────────────────────────────────────────────────────────

NOISE = os.urandom(3 * MIB // 2)  # does not compress
# name → what the sandbox sends back, what the task's error says. The limits: 1 MB, 5 entries
OVER_LIMIT = {
    "entries": lambda: (_archive([(f"work/{i}", b"") for i in range(5)]),
                        "more than 5 files and directories"),
    "one file": lambda: (_archive([("work/f", bytes(2 * MIB))]), "larger than 1 MB in total"),
    "sum of the files": lambda: (_archive([(f"work/{i}", bytes(700_000)) for i in (1, 2)]),
                                 "larger than 1 MB in total"),
    "sparse file": lambda: (_archive([_sparse("work/f", 2 * MIB)]), "larger than 1 MB in total"),
    "archive": lambda: (_archive([("work/f", NOISE)]), "its archive is larger than 1 MB"),
    "header": lambda: (
        _archive([(_info("work/f", pax_headers={"comment": "x" * (3 * MIB // 2)}), b"")]),
        "headers are too large"),
    "headers in sum": lambda: (
        _archive([(_info(f"work/{i}", pax_headers={"comment": "x" * 50_000}), b"")
                  for i in range(2)]), "headers are too large"),
    "header for all entries": lambda: (
        _archive([("work/f", b"")], pax_headers={"comment": "x"}), "headers for the whole archive"),
    "directories in a name": lambda: (_archive([("work/a/b/c/d/f", b"")]),
                                      "more than 5 files and directories"),
    "long name": lambda: (_archive([("work/" + "x" * 256, b"")]), "(name too long)"),
    "not an archive": lambda: (b"plain text", "cannot be read (BadGzipFile)"),
    "cut archive": lambda: (_archive([("work/f", NOISE[:9999])])[:-5000], "cannot be read"),
    "file as a directory": lambda: (
        _archive([("work/f", b""), ("work/f/g", b"")]), "could not be unpacked ("),
    "sparse parts": lambda: (  # 6 empty parts
        _archive([(_sparse("work/f", 1)[0], b"6\n" + b"0\n0\n" * 6 + bytes(486))]),
        "more than 5 files and directories"),
    "skipped data": lambda: (  # an entry whose real size hides how much there is to unpack
        _archive([(_info("work/f", pax_headers={"GNU.sparse.realsize": "1",
                                               "GNU.sparse.name": "work/f"}), bytes(4 * MIB)),
                  ("work/g", b"")]), "unpacks to more than 1 MB"),
}


@pytest.mark.parametrize("case", OVER_LIMIT)
def test_a_task_over_a_limit_fails_alone(lab, sandbox, case):  # noqa: F811
    archive, reason = OVER_LIMIT[case]()
    sandbox.answer([("work/report.md", b"fine")])
    sandbox.answer(question="ask big", archive=archive)
    ran = sandbox.finish(sandbox.start(
        task_ids=("first", "big", "last"), max_output_mb=1, max_output_files=5))
    assert reason in ran.rows["big"]["error"]
    assert "the sandbox output was refused" in ran.rows["big"]["error"]
    assert str(sandbox.here.parent) not in ran.rows["big"]["error"]  # no path of the host
    assert (ran.rows["big"]["hard"], ran.rows["big"]["score_valid"]) == (0, True)
    assert [ran.rows[i]["hard"] for i in ("first", "last")] == [1, 1]
    assert ran.job["status"] == "succeeded" and not ran.staging
    assert not (ran.out / "rollouts/big/f").exists()
    if case == "archive":  # its size is known before it is downloaded
        assert sum(map(int, (sandbox.here / "reads.txt").read_text().split())) < MIB
    _reply_is_kept(ran, "big")


def _many_keys(size: int) -> dict[str, str]:
    """Headers of about this size that take the most memory: many short ones."""
    return {f"{i:x}": "" for i in range(size // 9)}


@pytest.mark.parametrize("case", ["for all entries", "of each entry"])
def test_headers_do_not_take_much_memory(lab, sandbox, case):  # noqa: F811
    """A few hundred KB used to take from 500 MB to several GB, by the number of entries."""
    names = [f"work/{i}" for i in range(150)]
    archive = (
        _archive([(name, b"") for name in names], pax_headers=_many_keys(900_000))
        if case == "for all entries" else
        _archive([(_info(n, pax_headers=_many_keys(900_000)), b"") for n in names[:12]]))
    assert len(archive) < 3 * MIB
    sandbox.answer([("work/report.md", b"fine")])
    sandbox.answer(question="ask big", archive=archive)
    ran = sandbox.finish(sandbox.start(task_ids=("big", "other")))
    assert "headers" in ran.rows["big"]["error"] and ran.rows["other"]["hard"] == 1
    assert int((sandbox.here / "peak_mb.txt").read_text()) < 250


def test_the_process_that_unpacks_has_a_memory_limit(tmp_path):
    """Behind the other limits: whatever an archive makes `tarfile` do."""
    (tmp_path / "a.tgz").write_bytes(_archive([(f"work/{i}", b"") for i in range(20_000)]))
    (tmp_path / "tree").mkdir()
    program = (
        "import resource, sys; sys.path.insert(0, sys.argv[1]); import vendored_cli as v\n"
        "used = int(open('/proc/self/statm').read().split()[0]) * resource.getpagesize()\n"
        "v._UNPACK_MEMORY_BYTES = used + 8 * v.MIB\n"
        "sys.exit(v._unpack(*sys.argv[2:]))")
    ran = subprocess.run(
        [PYTHON, "-c", program, str(runner.VENDORED_CLI.parent), str(tmp_path / "a.tgz"),
         str(tmp_path / "tree")],
        capture_output=True, text=True, timeout=60, env={
            "SKILL_LAB_MAX_OUTPUT_MB": "1", "SKILL_LAB_MAX_OUTPUT_FILES": "30000",
            "SKILL_LAB_MIN_FREE_DISK_MB": "0"})
    assert ran.returncode == 1, ran.stderr
    assert "takes too much memory" in json.loads(ran.stdout)["reason"]


def test_one_entry_cannot_have_the_headers_of_all(lab, sandbox):  # noqa: F811
    header = _info("work/f", pax_headers={"comment": "x" * (3 * MIB // 2)})
    ran = sandbox.run([(header, b"")], max_output_files=2000)
    assert "headers are too large" in ran.rows["task_001"]["error"]


def test_output_at_the_limits_is_accepted(lab, sandbox):  # noqa: F811
    ran = sandbox.run([("work/a", None), ("work/a/f", bytes(MIB - 1)), ("work/b", b"1"),
                       ("work/c", b"")], max_output_mb=1, max_output_files=5)
    assert ran.rows["task_001"]["error"] is None
    assert (ran.out / "rollouts/task_001/a/f").stat().st_size == MIB - 1


def test_the_archive_is_not_read_into_memory(lab, sandbox):  # noqa: F811
    ran = sandbox.run([("work/f", os.urandom(5 * MIB))])
    assert ran.rows["task_001"]["error"] is None
    assert max(map(int, (sandbox.here / "reads.txt").read_text().split())) <= MIB


def test_archives_are_unpacked_one_at_a_time(lab, sandbox):  # noqa: F811
    """Or each would be measured against space that another one is about to take."""
    sandbox.answer([("work/f", b"x")])
    ran = sandbox.finish(sandbox.start(task_ids=[f"t{i}" for i in range(4)], workers=4))
    assert [row["hard"] for row in ran.rows.values()] == [1] * 4
    assert (sandbox.here / "order.txt").read_text().split() == ["start", "end"] * 4


def test_task_generation_has_the_same_limit(lab, sandbox):  # noqa: F811
    ran = sandbox.run([("work/f", bytes(2 * MIB))], taskgen=True, max_output_mb=1)
    assert ran.job["status"] == "failed" and "larger than 1 MB in total" in ran.job["error"]
    assert RAW in (ran.out / "claude_raw.txt").read_text()


def test_special_permissions_are_not_taken_over(lab, sandbox):  # noqa: F811
    ran = sandbox.run([
        (_info("work/tool", mode=0o6777), b"x"), (_info("work/s", mode=0o1777), b"x")])
    assert ran.rows["task_001"]["error"] is None
    for name in ("tool", "s"):
        mode = stat.S_IMODE((ran.out / "rollouts/task_001" / name).stat().st_mode)
        assert mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX | stat.S_IWOTH) == 0, oct(mode)


# ── free disk space ────────────────────────────────────────────────────────


def test_a_job_is_refused_without_enough_disk(lab, sandbox, monkeypatch):  # noqa: F811
    sandbox.answer()
    monkeypatch.setattr(
        runner.shutil, "disk_usage", lambda path: SimpleNamespace(free=99 * MIB + 1))
    refused = sandbox.start(min_free_disk_mb=100)
    assert (refused.status_code, refused.json()["code"]) == (507, "skill_lab.disk_low")
    assert "99 MB" in refused.json()["message"]
    assert lab.get("/api/skill-lab/jobs").json() == []


@pytest.mark.parametrize("free,ran_agent", [(99 * MIB, False), (100 * MIB + 5000, True)])
def test_a_task_does_not_fill_the_disk(lab, sandbox, free, ran_agent):  # noqa: F811
    """Too little before the agent runs, or for what it sent back."""
    sandbox.set_free(free)
    ran = sandbox.run([("work/f", bytes(MIB))], min_free_disk_mb=100)
    (row,) = ran.rows.values()
    assert "not enough free disk space" in row["error"]
    assert row["score_valid"] is False  # it says nothing about the skill
    assert (sandbox.here / "agent.txt").exists() is ran_agent
    assert not (ran.out / "rollouts/task_001/f").exists() and not ran.staging


# ── the reply ──────────────────────────────────────────────────────────────

BAD_REPLIES = {
    "too large": (json.dumps({"response": "x" * 2 * MIB}).encode(),
                  "result.json is larger than 1 MB"),
    "not JSON": (b"{", "result.json is not a JSON object"),
    "not an object": (b"[]", "result.json is not a JSON object"),
    "nested": (b'{"response":' + b"[" * 200_000, "result.json is not a JSON object"),
}


@pytest.mark.parametrize("case", BAD_REPLIES)
def test_a_reply_that_cannot_be_used_fails_its_task_at_once(lab, sandbox, case):  # noqa: F811
    result, reason = BAD_REPLIES[case]
    sandbox.answer()
    sandbox.answer(question="ask big", result=result)
    started = time.monotonic()
    ran = sandbox.finish(sandbox.start(task_ids=("big", "other"), max_reply_mb=1))
    assert time.monotonic() - started < 50  # it is not asked for until the deadline
    assert reason in ran.rows["big"]["error"] and ran.rows["big"]["hard"] == 0
    assert ran.rows["other"]["hard"] == 1
    assert max(map(int, (sandbox.here / "reads.txt").read_text().split())) <= MIB


def test_a_long_reply_is_cut_and_a_broken_character_replaced(lab, sandbox):  # noqa: F811
    limit = vendored_cli.MAX_REPLY_CHARS
    sandbox.answer(response="START" + "x" * limit + "END")
    sandbox.answer(question="ask odd", response="half \ud800 a character", raw="\ud800")
    ran = sandbox.finish(sandbox.start(task_ids=("long", "odd")))
    assert ran.job["status"] == "succeeded", ran.log
    rows = {row["id"]: row for row in json.loads((ran.out / "results.json").read_text())}
    reply = rows["long"]["response"]
    assert reply.startswith("START") and reply.endswith("END") and len(reply) < limit + 100
    assert "[8 characters left out]" in reply and reply in ran.judge
    assert rows["odd"]["response"] == "half ? a character"


def test_the_transcripts_of_all_tasks_are_kept(lab, sandbox):  # noqa: F811
    ids = [f"t{i}" for i in range(6)]
    for task_id in ids:
        sandbox.answer(question=f"ask {task_id}", raw=f"transcript of {task_id}")
    ran = sandbox.finish(sandbox.start(task_ids=ids))
    assert (ran.out / "rollouts/claude_raw.txt").read_text() == (
        "\n\n===== TURN BREAK =====\n\n".join(f"transcript of {i}" for i in ids))


# ── task ids ───────────────────────────────────────────────────────────────

HARMFUL_IDS = [".", "..", "a/b", "a\\b", "a..b", "claude_raw.txt", "codex_trace_summary.txt",
               "task_001.agentcore-old", "a\nb", "a\0b", "\ud800", "x" * 242, "任" * 81]
UNUSUAL_IDS = ["case 1: 登录", ".hidden", "-x", "a?b", " padded "]
NORMAL_IDS = ["task_001", "a", "v1.2-b", "登录_1", "x" * 241]


def _stored(lab, task_ids):  # noqa: F811
    """A task set from before ids were checked."""
    tasks = [{"id": f"t{i}", "question": f"ask {i}", "rubric": "PASS"}
             for i, _ in enumerate(task_ids)]
    created = lab.post("/api/skill-lab/tasksets", json={
        "name": "old", "mode": "single", "tasks_by_split": {"tasks": tasks}}).json()["id"]
    for task, task_id in zip(tasks, task_ids, strict=True):
        task["id"] = task_id
    (taskset_svc.taskset_dir(created) / "tasks.json").write_text(json.dumps(tasks))
    return created, tasks


@pytest.mark.parametrize("task_id", HARMFUL_IDS + UNUSUAL_IDS, ids=ascii)
def test_a_new_task_set_refuses_unsafe_ids(lab, task_id):  # noqa: F811
    refused = lab.post("/api/skill-lab/tasksets", content=json.dumps({
        "name": "ts", "mode": "single",
        "tasks_by_split": {"tasks": [{"id": task_id, "question": "q", "rubric": "r"}]}}),
        headers={"Content-Type": "application/json"})
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "skill_lab.taskset_invalid"
    assert "item #0" in refused.json()["message"]
    assert lab.get("/api/skill-lab/tasksets").json() == []


def test_the_ids_of_an_old_task_set_keep_working(lab, sandbox):  # noqa: F811
    ids = UNUSUAL_IDS + NORMAL_IDS
    taskset, tasks = _stored(lab, ids)
    sandbox.answer([("work/report.md", b"fine")])
    ran = sandbox.finish(sandbox.start(taskset=taskset))
    assert {i: row["hard"] for i, row in ran.rows.items()} == dict.fromkeys(ids, 1)
    for task_id in ids:
        assert (ran.out / "rollouts" / task_id / "report.md").read_bytes() == b"fine"
    url = f"/api/skill-lab/tasksets/{taskset}"
    edited = [{**tasks[0], "question": "better"}, *tasks[1:]]
    assert lab.put(url, json={"tasks_by_split": {"tasks": edited}}).status_code == 200
    added = [*edited, {"id": "case 2: new", "question": "q", "rubric": "r"}]
    refused = lab.put(url, json={"tasks_by_split": {"tasks": added}})
    assert refused.status_code == 422 and "case 2: new" in refused.json()["message"]


@pytest.mark.parametrize(
    "task_id", [".", "claude_raw.txt", "good.agentcore-old", "a\nb"], ids=ascii)
def test_an_old_id_that_does_harm_is_refused_before_the_job(lab, sandbox, task_id):  # noqa: F811
    taskset, tasks = _stored(lab, ["good", task_id])
    refused = sandbox.start(taskset=taskset)
    assert refused.status_code == 422 and repr(task_id) in refused.json()["message"]
    assert lab.get("/api/skill-lab/jobs").json() == []
    url = f"/api/skill-lab/tasksets/{taskset}"
    assert lab.put(url, json={"tasks_by_split": {"tasks": tasks}}).status_code == 422
    tasks[1]["id"] = "renamed"
    assert lab.put(url, json={"tasks_by_split": {"tasks": tasks}}).status_code == 200


@pytest.mark.parametrize("task_id", [".", "claude_raw.txt", "case 1"])
def test_the_script_checks_the_ids_itself(lab, sandbox, monkeypatch, task_id):  # noqa: F811
    """A training job that resumes brings the tasks it was submitted with."""
    monkeypatch.setattr(taskset_svc, "id_problem", lambda *args, **kwargs: None)
    taskset, _ = _stored(lab, ["good", task_id])
    sandbox.answer()
    ran = sandbox.finish(sandbox.start(taskset=taskset))
    if task_id == "case 1":
        assert ran.rows[task_id]["hard"] == 1
    else:
        assert ran.job["status"] == "failed" and repr(task_id) in ran.job["error"]


@pytest.mark.parametrize("task_id", [".", "claude_raw.txt", "case 1"])
def test_generated_ids_are_checked(lab, sandbox, task_id):  # noqa: F811
    tasks = [{"id": i, "question": "q", "rubric": "r"} for i in ("t1", "t2", task_id)]
    ran = sandbox.run([("work/generated_tasks.json", json.dumps(tasks).encode())], taskgen=True)
    assert ran.job["status"] == "failed"
    assert f"item #2 (id={task_id!r}): id " in ran.job["error"]
    assert ran.log.count("validation failed") == 2  # the agent was told and asked again


# ── training ───────────────────────────────────────────────────────────────


def test_training_runs_with_the_limits_and_resumes_only_plain_files(lab, sandbox):  # noqa: F811
    from app.core.db import SessionLocal
    from app.skill_lab.models import SkillLabJob

    ids = [f"t{i}" for i in range(6)]
    sandbox.answer([("work/report.md", b"fine")])
    sandbox.answer([("work/a", SYM, "report.md")], question="ask t1")
    ran = sandbox.finish(sandbox.start("train", task_ids=ids))
    assert ran.job["status"] == "succeeded", ran.log
    talks = {p.parent.name: p.read_text() for p in ran.out.rglob("conversation.json")}
    if "t1" in talks:  # the optimizer sees why it failed and what the agent said
        assert REFUSED in talks["t1"] and "done" in talks["t1"]
    assert ran.not_plain == []
    assert lab.get(f"{ran.url}/train-summary").json()["finished"] is True

    def interrupt():
        with SessionLocal() as db:
            db.get(SkillLabJob, ran.job["id"]).status = "interrupted"
            db.commit()

    note = next(ran.out.rglob("conversation.json"))
    for name, plant in {
        "link": lambda path: path.symlink_to(sandbox.outside / "secret.txt"),
        "directory": lambda path: path.symlink_to(sandbox.outside),
        "hardlink": lambda path: path.hardlink_to(sandbox.outside / "secret.txt"),
        "fifo": os.mkfifo,
    }.items():
        interrupt()
        planted = note.with_name(name)
        plant(planted)
        refused = lab.post(f"{ran.url}/resume")
        assert (refused.status_code, refused.json()["code"]) == (
            400, "skill_lab.job_not_resumable")
        assert str(planted.relative_to(ran.out.parent)) in refused.json()["message"]
        assert lab.get(ran.url).json()["status"] == "interrupted"
        assert os.path.lexists(planted)  # reported, not removed
        planted.unlink()
    again = sandbox.finish(lab.post(f"{ran.url}/resume"))
    assert again.job["status"] == "succeeded", again.log
    assert not again.outside_changed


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
