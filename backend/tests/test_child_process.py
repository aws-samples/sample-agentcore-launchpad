"""Isolation of the platform's own child processes (services/child_process.py), and that
Skill Lab — its only user — spawns through it with its own ceilings."""

import json
import os
import resource
import subprocess
import sys
import time

from app.services import child_process
from app.skill_lab import runner

KWARGS = {"memory_mb": 512, "cpu_seconds": 7, "max_file_mb": 9}


def _ceilings(kwargs) -> dict:
    """The (rlimit, value) pairs the spawn hook would apply, via its closure."""
    for cell in kwargs["preexec_fn"].__closure__:
        if isinstance(cell.cell_contents, list):
            return dict(cell.cell_contents)
    raise AssertionError("limit list not found in preexec_fn closure")


def test_the_child_gets_its_own_session_and_keeps_the_backends_uid():
    kwargs = child_process.spawn_kwargs(**KWARGS)
    assert kwargs["start_new_session"] is True  # kill_process_group depends on it
    assert set(kwargs) == {"start_new_session", "preexec_fn"}


def test_nproc_is_never_capped():
    """RLIMIT_NPROC counts processes+threads per *uid*, and the child shares the
    backend's: any ceiling makes every Thread.start() in it fail."""
    limits = _ceilings(child_process.spawn_kwargs(**KWARGS))
    assert limits == {
        resource.RLIMIT_AS: 512 * 1024 * 1024,
        resource.RLIMIT_CPU: 7,
        resource.RLIMIT_FSIZE: 9 * 1024 * 1024,
    }


def test_the_ceilings_are_applied_and_threads_still_start():
    probe = (
        "import json,resource,threading;"
        "t = threading.Thread(target=lambda: None); t.start(); t.join();"
        "print(json.dumps([resource.getrlimit(r) for r in "
        "(resource.RLIMIT_AS, resource.RLIMIT_CPU, resource.RLIMIT_FSIZE)]))"
    )
    out = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True,
        **child_process.spawn_kwargs(**KWARGS),
    )
    rlimit_as, rlimit_cpu, rlimit_fsize = json.loads(out.stdout)
    if sys.platform != "darwin":  # macOS does not enforce RLIMIT_AS; the hook skips it
        assert rlimit_as == [512 * 1024 * 1024] * 2
    assert rlimit_cpu == [7, 7]
    assert rlimit_fsize == [9 * 1024 * 1024] * 2


def test_kill_process_group_reaches_grandchildren():
    child = subprocess.Popen(
        [sys.executable, "-c",
         "import subprocess,sys,time;"
         "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']);"
         "print(p.pid, flush=True); time.sleep(60)"],
        stdout=subprocess.PIPE, text=True, **child_process.spawn_kwargs(**{
            **KWARGS, "memory_mb": 2048}),
    )
    grandchild = int(child.stdout.readline())
    child_process.kill_process_group(child)
    assert child.wait(timeout=10) < 0
    for _ in range(100):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        # an unreaped zombie still answers signal 0; its state says it is dead
        try:
            with open(f"/proc/{grandchild}/stat") as fh:
                if fh.read().rsplit(")", 1)[1].split()[0] == "Z":
                    break
        except OSError:
            break
        time.sleep(0.05)
    else:
        raise AssertionError("the grandchild survived the group kill")
    child_process.kill_process_group(child)  # already gone: never raises


def test_skill_lab_spawns_with_its_own_ceilings(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: seen.update(kw))
    with open(tmp_path / "log.txt", "wb") as log:
        runner.spawn(["true"], {"PATH": "/usr/bin"}, log)
    assert seen["start_new_session"] is True
    assert "user" not in seen and "group" not in seen
    assert _ceilings(seen) == {
        resource.RLIMIT_AS: 8192 * 1024 * 1024,
        resource.RLIMIT_CPU: 24 * 3600,
        resource.RLIMIT_FSIZE: 1024 * 1024 * 1024,
    }
