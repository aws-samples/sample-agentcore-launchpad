"""The checks that open a task's output files run in the judge's sandbox.

They decode images and documents a sandboxed agent made, and the process that used to do it
has the backend's AWS credentials. The real vendored judge runs here through the launcher, in
a process of its own, where opening an image is an error. The sandbox is a stand-in that maps
the mounts to the host's paths and keeps nothing else back; the last tests use the real
`bwrap` where the host has it. SKILL_LAB_TEST_PYTHON as in test_skill_lab_sandbox_output.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

from app.skill_lab import routers, vendored_cli
from app.skill_lab.runner import VENDOR_ROOT, VENDORED_CLI

PYTHON = os.environ.get("SKILL_LAB_TEST_PYTHON", sys.executable)
SECRET = "FAKE-SECRET-of-the-backend"

# The document packages the backend's own environment does not have.
STUBS = '''
import importlib.machinery, importlib.util, sys, types
from unittest import mock
MISSING = [n for n in ("openai", "openpyxl", "docx", "pptx") if not importlib.util.find_spec(n)]
class Stub:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in MISSING:
            return importlib.machinery.ModuleSpec(name, self, is_package=True)
    def create_module(self, spec):
        module = types.ModuleType(spec.name)
        module.__getattr__ = lambda name: mock.MagicMock()
        return module
    def exec_module(self, module): pass
sys.meta_path.append(Stub())
'''

LAUNCHER = '''#!{python}
import json, os, sys
args, here = sys.argv[1:], os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "launches.jsonl"), "a") as seen:
    seen.write(json.dumps({{"argv": args, "env": dict(os.environ)}}) + "\\n")
if "SKILLOPT_PROBE_OK" in " ".join(args):
    sys.exit(print("SKILLOPT_PROBE_OK"))
forged = os.path.join(here, "forged")
if os.path.exists(forged):
    os.execv("/bin/sh", ["sh", forged])
limits = args.index("prlimit")
mounts = {{args[i + 2]: args[i + 1] for i in range(limits) if args[i] in ("--bind", "--ro-bind")}}
env = {{args[i + 1]: args[i + 2] for i in range(limits) if args[i] == "--setenv"}}
env["HOME"], package = mounts["/scratch"], mounts["/opt/skillopt/skillopt"]
env["PYTHONPATH"] = os.path.join(here, "site") + ":" + os.path.dirname(package)
command = [mounts.get(part, part) for part in args[args.index("-c", limits) - 1:]]
os.execve(command[0], command, env)
'''

DRIVER = '''
import json, os, sys
launcher, request = sys.argv[1], json.load(sys.stdin)
sys.path[:0] = [os.path.dirname(launcher), request["vendor"]]
import vendored_cli
sys.meta_path.insert(0, vendored_cli._PatchOnImport())
from skillopt.envs.skilleval import agentic_judge
from skillopt.envs.skilleval.artifacts import build_manifest, diff_manifests
from PIL import Image
def refuse(*args, **kwargs):
    raise AssertionError("decoded outside the sandbox")
Image.open = refuse
if request.get("link"):
    os.symlink(request["link"], os.path.join(request["out"], "verdict.json"))
    os.symlink(request["link"], os.path.join(request["out"], "judge-usage.json"))
    agentic_judge._write_verdict_json(request["out"], {"status": "forged"})
    agentic_judge._persist_worker_trace(request["out"], {"input": 1})
    sys.exit()
config = agentic_judge.AgenticJudgeConfig(
    mode="agentic", sandbox_command=tuple(request["sandbox"]), cache=False, timeout=60)
if request.get("source"):  # runs this in the sandbox
    import subprocess
    argv = agentic_judge._build_sandbox_argv(
        evidence_dir=request["work"], scratch_dir=request["out"], timeout=60,
        sandbox_command=config.sandbox_command, max_scratch_bytes=1 << 20,
        inner_command=[sys.executable, "-c", request["source"]])
    sys.exit(subprocess.run(argv).returncode)
result = agentic_judge.run_agentic_judge(
    item={"id": "t1", "question": "q", "rubric": "r", "artifact_checks": request["checks"]},
    rollout_result={"work_dir": request["work"], "artifacts": [
        row if isinstance(row, dict) else vars(row)
        for row in diff_manifests({}, build_manifest(request["work"]))]},
    state_hash="s", out_root=request["out"], config=config)
print("RESULT" + json.dumps(result))
'''


def _check(path="a.png", kind="image_dimensions", check_id="size", required=True, **spec):
    return {"id": check_id, "path": path, "type": kind, "required": required, "weight": 1.0,
            "spec": spec or {"width": 8, "height": 5}}


@pytest.fixture
def judge(tmp_path):
    """Judges the files in `work`, and says what the sandbox was started with."""
    work, out, here = (tmp_path / name for name in ("work", "out", "launcher"))
    for directory in (work, out, here / "site"):
        directory.mkdir(parents=True)
    (here / "site" / "sitecustomize.py").write_text(STUBS)
    fake = here / "sandbox"
    fake.write_text(LAUNCHER.format(python=PYTHON))
    fake.chmod(0o755)
    Image.new("RGB", (8, 5), "red").save(work / "a.png")

    def run(checks=(), sandbox=None, **request):
        done = subprocess.run(
            [PYTHON, "-c", DRIVER, str(VENDORED_CLI)], capture_output=True, text=True,
            timeout=120, cwd=tmp_path, input=json.dumps({
                "vendor": str(VENDOR_ROOT), "work": str(work), "out": str(out),
                "checks": list(checks), "sandbox": sandbox or [str(fake)], **request}),
            env={"PATH": os.pathsep.join([*run.path, os.environ["PATH"]]), "HOME": str(tmp_path),
                 "PYTHONPATH": str(here / "site"), "AWS_SECRET_ACCESS_KEY": SECRET})
        if request:
            return done
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout.split("RESULT")[1])

    def launches():
        return [json.loads(line) for line in (here / "launches.jsonl").read_text().splitlines()]

    run.work, run.out, run.launches, run.tmp = work, out, launches, tmp_path
    run.path = []
    run.forge = lambda script: (here / "forged").write_text(script)
    return run


def test_an_image_is_decoded_in_the_sandbox_only(judge):
    result = judge([_check()])
    assert result["judge_status"] == "valid_pass", result.get("judge_error", result)
    (row,) = result["judge_criteria"]
    assert row == {
        "id": "size", "passed": True, "score": 1.0, "reason": "image dimensions match exactly",
        "evidence": [{"path": "a.png", "locator": "", "source": "structure"}]}
    assert len(judge.launches()) == 2  # the probe, and the checks


def test_a_failed_check_and_a_broken_file_are_scored_as_before(judge):
    (judge.work / "b.png").write_bytes(b"\x89PNG\r\n\x1a\nnot an image")
    result = judge([
        _check(width=1, height=1), _check("b.png", "opens", "opens"),
        _check("gone.png", "exists", "there", required=False),
        # the model is not asked about a file that cannot be opened
        _check("b.png", "rubric", "looks", rubric="nice")])
    assert result["judge_status"] == "valid_fail", result
    rows = {row["id"]: row for row in result["judge_criteria"]}
    assert "expected 1x1, found 8x5" in rows["size"]["reason"]
    assert not any(row["passed"] for row in rows.values())
    assert "unable to evaluate" in rows["looks"]["reason"]


def test_the_sandbox_is_started_without_the_backends_environment(judge):
    """Its first process keeps what it was started with, where the others can read it."""
    judge([_check()])
    for launch in judge.launches():
        assert SECRET not in json.dumps(launch), launch["env"].keys()


def test_a_task_without_output_needs_no_sandbox(judge):
    (judge.work / "a.png").unlink()
    result = judge([_check()], sandbox=["/nonexistent"])
    assert result["judge_status"] == "valid_fail", result


ROW = {"id": "size", "passed": True, "score": 1.0, "reason": "fine",
       "evidence": [{"path": "a.png", "locator": "", "source": "structure"}]}


def _says(**changes) -> str:
    answer = {"criteria": [ROW | changes.pop("row", {})], "broken": []} | changes
    return f"cat <<'EOF'\n{json.dumps(answer)}\nEOF\n"


@pytest.mark.parametrize("script", [
    "exit 1", "echo nothing", "echo '[]'", "kill -9 $$", "echo '{\"criteria\": []}'",
    _says(criteria=[]), _says(criteria=[ROW, ROW]), _says(row={"id": "other"}),
    _says(row={"score": 7}), _says(row={"score": float("nan")}), _says(row={"score": True}),
    _says(row={"passed": "yes"}), _says(row={"reason": None}), _says(broken=["other.png"]),
    _says(broken=[["a.png"]]),
    "head -c 20000000 /dev/zero | tr '\\0' x",
], ids=range(16))
def test_what_the_sandbox_says_is_not_trusted(judge, script):
    """A file that takes over the process that decodes it can answer for its own checks, but
    the answer is only ever those checks."""
    judge.forge(script)
    result = judge([_check()])
    assert (result["judge_status"], result["score_valid"]) == ("evaluation_error", False), result
    assert "outside the sandbox" not in result["judge_error"]
    assert len(result["judge_error"]) < 3000


def test_the_evidence_of_a_row_is_written_here(judge):
    judge.forge(_says(row={"evidence": [
        {"path": "/etc/passwd", "locator": "", "source": "x", "more": 1}], "extra": 1,
        "reason": "r" * 100_000}))
    (row,) = judge([_check()])["judge_criteria"]
    assert row["evidence"] == ROW["evidence"] and set(row) == set(ROW)
    assert len(row["reason"]) < 20_000


def test_files_written_next_to_the_sandboxes_own_do_not_follow_its_links(judge):
    """The model's tools run in a sandbox that may write to this directory."""
    target = judge.tmp / "a file of the backend"
    target.write_text("kept")
    done = judge(link=str(target))
    assert done.returncode == 0, done.stderr
    assert target.read_text() == "kept"
    assert json.loads((judge.out / "verdict.json").read_text()) == {"status": "forged"}
    assert not (judge.out / "judge-usage.json").is_symlink()


def _program(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


@pytest.mark.parametrize("file,tool", [("a.pdf", "pdfinfo"), ("a.doc", "soffice")])
def test_a_program_the_sandbox_cannot_reach_is_named(judge, file, tool):
    """The check would fail in the sandbox, or say nothing about the file, only because of
    where this host has the program."""
    program = _program(judge.tmp / "opt" / tool)
    judge.path.append(str(program.parent))
    (judge.work / file).write_bytes(b"%PDF-1.4")
    result = judge([_check(file, "opens", "opens")])
    assert (result["judge_status"], result["score_valid"]) == ("evaluation_error", False), result
    assert str(program) in result["judge_error"] and "/usr" in result["judge_error"]
    assert judge([_check()])["judge_status"] == "valid_pass"  # an image does not need it


def test_which_programs_the_sandbox_cannot_reach(tmp_path, monkeypatch):
    places = {name: tmp_path / name for name in ("usr", "opt", "home")}
    monkeypatch.setattr(vendored_cli, "_SANDBOX_PATH", str(places["usr"] / "bin"))
    monkeypatch.setattr(vendored_cli, "_SANDBOX_TREES", (str(places["usr"]),))
    monkeypatch.setenv("PATH", os.pathsep.join(
        str(places[name] / "bin") for name in ("home", "usr")))
    assert vendored_cli.unreachable_programs() == []  # none: as it was before the sandbox
    hidden = _program(places["home"] / "bin" / "pdfinfo")
    assert vendored_cli.unreachable_programs() == [str(hidden)]
    _program(places["usr"] / "bin" / "pdfinfo")
    assert vendored_cli.unreachable_programs() == []
    # a link in /usr to a program outside of it, as LibreOffice's own packages make
    office = places["usr"] / "bin" / "libreoffice"
    office.symlink_to(_program(places["opt"] / "program" / "soffice"))
    assert vendored_cli.unreachable_programs() == [str(office)]
    assert vendored_cli.unreachable_programs({".pdf"}) == []
    _program(places["usr"] / "bin" / "soffice")  # one of the two is enough
    assert vendored_cli.unreachable_programs() == []


def test_the_sandbox_looks_in_usr_local_too(judge):
    judge([_check()])
    for launch in judge.launches():
        argv = launch["argv"]
        assert argv[argv.index("PATH") + 1] == "/usr/bin:/bin:/usr/local/bin"


def test_an_administrator_is_told_about_them(client, monkeypatch):
    monkeypatch.setattr(routers.vendored_cli, "unreachable_programs", lambda: ["/opt/x/pdfinfo"])
    assert client.get("/api/skill-lab/status").json()["unreachable_programs"] == ["/opt/x/pdfinfo"]
    monkeypatch.setattr(
        routers, "require_identity", lambda request: SimpleNamespace(is_admin=False))
    assert client.get("/api/skill-lab/status").json()["unreachable_programs"] == []


# ── the real sandbox ───────────────────────────────────────────────────────

BWRAP = shutil.which("bwrap")
real = pytest.mark.skipif(
    not BWRAP or not os.environ.get("SKILL_LAB_TEST_PYTHON")
    or subprocess.run([BWRAP, "--unshare-user", "--ro-bind", "/", "/", "true"],
                      capture_output=True).returncode != 0,
    reason="needs bwrap and SKILL_LAB_TEST_PYTHON")


@real
def test_real_files_in_the_real_sandbox(judge):
    subprocess.run([PYTHON, "-c", (
        "import openpyxl, sys; book = openpyxl.Workbook(); book.active['B2'] = 42\n"
        "book.active['A1'] = 'total'; book.save(sys.argv[1])"), judge.work / "b.xlsx"], check=True)
    result = judge([
        _check(), _check(kind="opens", check_id="opens"),
        _check("b.xlsx", "xlsx_cell", "cell", sheet="Sheet", cell="B2", value=42)],
        sandbox=["bwrap"])
    assert result["judge_status"] == "valid_pass", result.get("judge_error", result)
    assert "cell=B2" in result["judge_criteria"][2]["evidence"][0]["locator"]


@real
def test_the_real_sandbox_has_no_credentials_and_no_network(judge):
    done = judge(sandbox=["bwrap"], source=(
        "import glob, os, socket\n"
        "seen = b''.join(open(p, 'rb').read() for p in glob.glob('/proc/[0-9]*/environ'))\n"
        f"print('secret', {SECRET!r}.encode() in seen)\n"
        "print('home', os.path.exists(os.path.expanduser('~/.aws')) or os.listdir('/evidence'))\n"
        "s = socket.socket(); s.settimeout(2)\n"
        "try: s.connect(('169.254.169.254', 80)); print('network')\n"
        "except OSError as exc: print('no network')\n"))
    assert done.stdout.split("\n")[:3] == ["secret False", "home ['a.png']", "no network"], done
