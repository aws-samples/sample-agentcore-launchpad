"""The Skill Lab environment: made from the lock file, next to the one in use, and only used
once it works. `uv` is a stand-in that writes what an installation leaves on disk."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.requirements import Requirement

from app.skill_lab import routers, venv
from app.skill_lab.worker_build import VENDOR_ROOT, WORKER_DOCKERFILE

# The versions that fix what was found in these packages.
FIXED = {"pillow": (13, 0, 0), "pyjwt": (2, 15, 0), "urllib3": (2, 8, 0), "mcp": (1, 30, 0),
         "certifi": (2026, 10, 18)}


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


# ── the lock file ──────────────────────────────────────────────────────────


def test_the_lock_has_what_the_vendored_scripts_need():
    locked = venv.locked()
    for line in (VENDOR_ROOT / "requirements-launchpad.txt").read_text().splitlines():
        if line := line.split("#")[0].strip():
            need = Requirement(line)
            assert need.specifier.contains(locked[venv.normalized(need.name)]), line


def test_the_lock_has_a_hash_for_every_package_and_no_condition():
    text = venv.LOCK_FILE.read_text().replace("\\\n", " ")
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    assert len(lines) == len(venv.locked())
    for line in lines:
        assert re.fullmatch(r"[a-z0-9-]+==[0-9][\w.]*( +--hash=sha256:[0-9a-f]{64})+ *", line)


def test_the_lock_and_the_worker_image_have_the_fixed_versions():
    locked = venv.locked()
    for name, fixed in FIXED.items():
        assert _numbers(locked[name]) >= fixed, name
    image = dict(re.findall(r"(Pillow|pypdf)==([\d.]+)", WORKER_DOCKERFILE.read_text()))
    assert _numbers(image["Pillow"]) >= (13, 0, 0) and _numbers(image["pypdf"]) >= (7, 2, 0)


NOT_PASSED = ("AWS_SECRET_ACCESS_KEY", "LAUNCHPAD_AUTH_PASSWORD", "GITHUB_TOKEN",
              "ANTHROPIC_API_KEY", "DATABASE_URL", "UV_PUBLISH_TOKEN", "PYTHONPATH")


# ── installing it ──────────────────────────────────────────────────────────


@pytest.fixture
def host(tmp_path, monkeypatch):
    lock = tmp_path / "lock.txt"
    legacy, envs = tmp_path / "skill-lab-venv", tmp_path / "skill-lab-venvs"
    configured = {"python": str(legacy / "bin" / "python")}
    for name, value in {"LOCK_FILE": lock, "LEGACY_DIR": legacy, "ENVS_DIR": envs}.items():
        monkeypatch.setattr(venv, name, value)
    monkeypatch.setattr(
        venv, "get_settings", lambda: SimpleNamespace(skill_lab_python=configured["python"]))
    monkeypatch.setattr(venv.shutil, "which", lambda name, path=None: f"/usr/bin/{name}")
    calls: list[list[str]] = []
    fail: set[str] = set()
    pause: dict[str, float] = {}

    def packages(directory: Path, versions: dict[str, str]) -> Path:
        site = directory / "lib" / "python3.12" / "site-packages"
        site.mkdir(parents=True, exist_ok=True)
        for name, version in versions.items():
            (site / f"{name.replace('-', '_')}-{version}.dist-info").mkdir()
        (directory / "bin").mkdir(exist_ok=True)
        python = directory / "bin" / "python"
        if not python.exists():
            python.symlink_to(sys.executable)
        return directory

    def run(command, *, env, until):
        calls.append(command)
        assert 0 < until - time.monotonic() <= 300
        time.sleep(pause.get("s", 0))
        step = command[1] if command[0] == "/usr/bin/uv" else "try"
        assert "FAKE" not in [env.get(name) for name in NOT_PASSED], env.keys()
        # where the packages come from, and the password for it, is for uv alone
        assert ("UV_INDEX_URL" in env and "HTTPS_PROXY" in env) == (step != "try")
        assert env["PATH"] and env["HOME"]
        if step == "venv":
            packages(Path(command[2]), {})
            assert "--clear" not in command  # it would remove the mark
        elif command[1:3] == ["pip", "install"]:
            assert "--require-hashes" in command and str(lock) in command
            step = "install"
            packages(Path(command[command.index("--python") + 1]).parents[1], venv.locked())
        if step in fail:
            raise subprocess.CalledProcessError(1, command)

    def set_lock(**versions):
        lock.write_text("# a comment\n" + "".join(
            f"{name}=={version} \\\n    --hash=sha256:{'0' * 64}\n"
            for name, version in versions.items()))

    monkeypatch.setattr(venv, "_run", run)
    monkeypatch.delenv("UV", raising=False)
    for name in (*NOT_PASSED, "UV_INDEX_URL", "HTTPS_PROXY"):
        monkeypatch.setenv(name, "FAKE")
    set_lock(pillow="13.0.0", pyjwt="2.15.0")
    return SimpleNamespace(
        legacy=legacy, envs=envs, calls=calls, fail=fail, packages=packages, set_lock=set_lock,
        configured=configured, pause=pause,
        made=lambda: {p.name for p in envs.iterdir() if p.is_dir() and not p.is_symlink()})


def _old(host) -> Path:
    return host.packages(host.legacy, {"pillow": "13.0.0", "pyjwt": "2.13.0", "six": "1.17.0"})


def _in(python: str) -> dict[str, str]:
    return venv.installed(Path(python).parents[1])


def test_an_installation_without_skill_lab_is_left_alone(host):
    assert venv.status().state == "not_installed"
    assert venv.update() == "not_installed"
    assert not host.calls and not host.envs.exists()


def test_bootstrap_installs_it(host):
    assert venv.update(install=True) == "updated"
    assert venv.status().state == "matches"
    python = Path(venv.interpreter())
    assert python.is_file() and python.parents[2] == host.envs.resolve()
    assert stat.S_IMODE(python.parents[1].stat().st_mode) == 0o755
    # the judge's sandbox has only the final target of this link (see the test of it below)
    assert os.readlink(python) == os.path.realpath(sys.executable) != sys.executable
    made = len(host.calls)
    assert venv.update(install=True) == "matches" and len(host.calls) == made


def test_a_changed_lock_makes_a_new_environment_next_to_the_old_one(host):
    _old(host)
    assert venv.interpreter() == str(host.legacy / "bin" / "python")
    found = venv.status()
    assert found.state == "differs"
    assert found.differences == [
        {"package": "pyjwt", "locked": "2.15.0", "installed": "2.13.0"},
        {"package": "six", "locked": None, "installed": "1.17.0"}]
    assert venv.update() == "updated"
    assert _in(venv.interpreter()) == venv.locked()
    # the version of Launchpad before this one uses the old directory, if you go back to it
    assert _in(str(host.legacy / "bin" / "python"))["pyjwt"] == "2.13.0"


@pytest.mark.parametrize("step", ["venv", "install", "try"])
def test_a_failure_keeps_the_environment_in_use(host, step):
    venv.update(install=True)
    before, made = venv.interpreter(), host.made()
    host.set_lock(pillow="13.0.1", pyjwt="2.15.0")
    host.fail.add(step)
    with pytest.raises(subprocess.CalledProcessError):
        venv.update()
    assert venv.interpreter() == before and host.made() == made
    assert venv.status().state == "differs"
    host.fail.clear()
    assert venv.update() == "updated" and venv.status().state == "matches"


def test_an_installation_that_is_not_the_lock_is_not_used(host, monkeypatch):
    _old(host)
    monkeypatch.setattr(venv, "installed", lambda directory: {"pillow": "1.0"})
    with pytest.raises(RuntimeError, match="pillow"):
        venv.update()
    assert venv.interpreter() == str(host.legacy / "bin" / "python") and not host.made()


def test_a_failed_command_is_named_and_its_credentials_are_not_shown(tmp_path, monkeypatch):
    monkeypatch.setattr(venv, "ENVS_DIR", tmp_path)
    said = {"SAID": "cannot fetch https://user:FAKE-PASSWORD@mirror.example/simple"}
    with pytest.raises(RuntimeError, match="cannot fetch") as failed:
        venv._run(["/bin/sh", "-c", 'echo "$SAID"; exit 1'], env=said,
                  until=time.monotonic() + 60)
    assert "FAKE-PASSWORD" not in str(failed.value)


def test_without_uv_the_environment_in_use_stays(host, monkeypatch):
    _old(host)
    monkeypatch.setattr(venv.shutil, "which", lambda name, path=None: None)
    with pytest.raises(RuntimeError, match="uv"):
        venv.update()
    assert venv.interpreter() == str(host.legacy / "bin" / "python")


def test_going_back_uses_the_previous_environment_again(host):
    venv.update(install=True)
    first = venv.interpreter()
    host.set_lock(pillow="14.0.0", pyjwt="2.15.0")
    venv.update()
    made = len(host.calls)
    host.set_lock(pillow="13.0.0", pyjwt="2.15.0")
    assert venv.update() == "updated"
    assert venv.interpreter() == first and len(host.calls) == made  # nothing is downloaded


def test_a_running_job_keeps_its_environment(host):
    """A job starts more processes, and imports more, while it runs."""
    venv.update(install=True)
    first = venv.interpreter()
    assert "current" not in first  # not through the link that changes
    job = subprocess.Popen([first, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        for major in (14, 15, 16):
            host.set_lock(pillow=f"{major}.0.0", pyjwt="2.15.0")
            venv.update()
        kept = host.made()
        assert Path(first).parents[1].name in kept
        assert len(kept) == 3  # and the one before, to go back to
    finally:
        job.communicate()
    host.set_lock(pillow="17.0.0", pyjwt="2.15.0")
    venv.update()
    assert len(host.made()) == 2 and not Path(first).exists()


def test_what_an_interrupted_installation_left_is_not_used(host):
    _old(host)
    venv.update()
    left = host.packages(host.envs / "env-left", venv.locked())
    (left / venv._OURS).touch()
    host.set_lock(pillow="14.0.0", pyjwt="2.15.0")
    assert venv.update() == "updated"
    assert not left.exists()


def test_a_package_changed_by_hand_is_noticed_and_replaced(host):
    venv.update(install=True)
    site = next(Path(venv.interpreter()).parents[1].glob("lib/*/site-packages"))
    (site / "pillow-13.0.0.dist-info").rename(site / "pillow-12.0.0.dist-info")
    assert [d["installed"] for d in venv.status().differences] == ["12.0.0"]
    assert venv.update() == "updated" and venv.status().state == "matches"


def test_an_interpreter_of_the_operators_own_is_not_touched(host):
    _old(host)
    host.configured["python"] = sys.executable
    assert venv.interpreter() == sys.executable
    assert venv.status().state == "custom" and venv.update(install=True) == "custom"
    assert not host.calls


def test_the_interpreter_is_linked_to_its_final_target(host, tmp_path):
    """uv links it through a directory without the patch version. The judge's sandbox has
    only the final one, so that link leads nowhere in it."""
    store = tmp_path / "store"
    real = store / "cpython-3.12.13" / "bin" / "python3.12"
    real.parent.mkdir(parents=True)
    real.write_text("")
    (store / "cpython-3.12").symlink_to("cpython-3.12.13")
    bin_dir = tmp_path / "env" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(store / "cpython-3.12" / "bin" / "python3.12")
    (bin_dir / "python3").symlink_to("python")
    venv._resolve_interpreter_symlinks(tmp_path / "env")
    assert os.readlink(bin_dir / "python") == str(real)
    assert os.readlink(bin_dir / "python3") == "python"


def test_two_updates_at_once_install_it_once(host):
    _old(host)
    host.pause["s"] = 0.05
    said: list[str] = []
    both = [threading.Thread(target=lambda: said.append(venv.update())) for _ in range(2)]
    for one in both:
        one.start()
    for one in both:
        one.join()
    assert sorted(said) == ["matches", "updated"]
    assert sum("--require-hashes" in command for command in host.calls) == 1
    assert len(host.made()) == 1


def test_it_is_on_the_disk_before_it_counts_as_working(host, monkeypatch):
    _old(host)
    seen: list[bool] = []

    def sync():
        (made,) = (host.envs / name for name in host.made())
        seen.append(venv.installed(made) == venv.locked() and not (made / venv._WORKS).exists())

    monkeypatch.setattr(venv.os, "sync", sync)
    venv.update()
    assert seen == [True]


# ── what is not ours ───────────────────────────────────────────────────────


def test_only_environments_it_made_are_deleted(host, tmp_path):
    """Whatever else is in the directory stays, also what only looks like one of them."""
    venv.update(install=True)
    other = tmp_path / "other"
    (other / "mine").mkdir(parents=True)
    (other / venv._OURS).touch()
    keep = [host.envs / "mine" / "x", host.envs / "env-mine" / "x", other / "mine"]
    for path in keep[:2]:
        path.mkdir(parents=True)
    (host.envs / "env-link").symlink_to(other)
    (host.envs / "env-marked-by-link").mkdir()
    (host.envs / "env-marked-by-link" / venv._OURS).symlink_to(other / venv._OURS)
    (host.envs / "backup").mkdir()
    (host.envs / "backup" / venv._OURS).touch()
    for major in (14, 15, 16):
        host.set_lock(pillow=f"{major}.0.0", pyjwt="2.15.0")
        venv.update()
    assert all(path.is_dir() for path in keep)
    assert (host.envs / "env-link").is_symlink() and (host.envs / "backup").is_dir()
    assert (host.envs / "env-marked-by-link").is_dir()
    assert len(host.made()) == 6  # two of its own, and four that are not


def test_nothing_is_done_in_a_directory_behind_a_link(host, tmp_path):
    _old(host)
    elsewhere = tmp_path / "another disk"
    (elsewhere / "mine" / "x").mkdir(parents=True)
    (elsewhere / "file").write_text("kept")
    host.envs.symlink_to(elsewhere)
    with pytest.raises(RuntimeError, match="is a link"):
        venv.update()
    assert sorted(p.name for p in elsewhere.iterdir()) == ["file", "mine"]
    assert (elsewhere / "mine" / "x").is_dir() and not host.calls
    assert venv.interpreter() == str(host.legacy / "bin" / "python")


# ── another user ───────────────────────────────────────────────────────────

not_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read everything")


@pytest.fixture
def locked_out(host):
    """Takes the rights to a directory away, as if root had made it with a strict umask."""
    taken: list[Path] = []

    def take(path: Path) -> None:
        taken.append(path)
        path.chmod(0)

    yield take
    for path in [*taken, *host.envs.parent.glob("skill-lab-venvs*")]:
        if path.exists():
            path.chmod(0o755)


@pytest.mark.parametrize("had_one", [True, False])
def test_another_user_than_the_owner_of_the_data_is_refused(host, monkeypatch, capsys, had_one):
    """What root installs, the backend may not be able to read."""
    import pwd

    from scripts import skill_lab_env

    if had_one:
        _old(host)
    me = pwd.getpwuid(os.geteuid()).pw_name
    monkeypatch.setattr(venv.os, "geteuid", lambda: 0 if os.getuid() else 1)
    with pytest.raises(RuntimeError, match=f"as {re.escape(me)}, who owns") as refused:
        venv.update(install=True)
    assert f"sudo -u {me}" in str(refused.value)
    assert "sudo chown" in str(refused.value)
    assert not host.calls and not host.envs.exists()
    assert skill_lab_env.main(["update"]) == (2 if had_one else 0)
    if had_one:
        assert me in capsys.readouterr().err


@not_root
@pytest.mark.parametrize("what", ["environment", "directory", "interpreter"])
@pytest.mark.parametrize("had_one", [True, False])
def test_an_unreadable_environment_is_not_used_and_the_next_update_repairs_it(
    host, locked_out, client, monkeypatch, capsys, what, had_one
):
    from app.core.errors import AppError
    from app.skill_lab import runner, tasksets
    from scripts import skill_lab_env

    if had_one:
        _old(host)
    venv.update(install=True)
    used = Path(venv.interpreter())
    if what == "interpreter":  # one of root's own uv, below /root
        target = host.envs.parent / "root" / "python"
        target.parent.mkdir()
        target.symlink_to(sys.executable)
        used.unlink()
        used.symlink_to(target)
        locked_out(target.parent)
    else:
        locked_out(host.envs if what == "directory" else used.parents[1])
    old = str(host.legacy / "bin" / "python")
    assert venv.interpreter() == old
    found = venv.status()
    assert found.state == "unusable"
    assert bool(found.differences) is had_one
    shown = client.get("/api/skill-lab/status")
    assert shown.status_code == 200 and shown.json()["venv_ready"] is had_one
    for module in (runner, tasksets):
        monkeypatch.setattr(module, "get_settings", venv.get_settings)
    if had_one:
        assert tasksets._validator_python(None) == old
    else:
        with pytest.raises(AppError, match="make bootstrap"):
            tasksets._validator_python(None)
    assert skill_lab_env.main(["check"]) == 2
    assert "cannot be used" in capsys.readouterr().out
    assert skill_lab_env.main(["update"]) == 0, capsys.readouterr().err
    assert venv.status().state == "matches" and venv.interpreter() not in (old, str(used))


@not_root
def test_an_unreadable_old_environment_does_not_break_the_page(host, locked_out, client):
    _old(host)
    locked_out(host.legacy)
    shown = client.get("/api/skill-lab/status")
    assert shown.status_code == 200 and shown.json()["venv_ready"] is False


def test_a_failure_does_not_claim_an_environment_there_is_not(host, capsys):
    from scripts import skill_lab_env

    venv.update(install=True)
    shutil.rmtree(Path(venv.interpreter()).parents[1])  # the link leads nowhere now
    host.fail.add("install")
    assert skill_lab_env.main(["update"]) == 2
    said = capsys.readouterr().err
    assert "still in use" not in said and "no environment that works" in said


def test_a_command_is_stopped_at_the_end_of_the_time(tmp_path, monkeypatch):
    monkeypatch.setattr(venv, "ENVS_DIR", tmp_path)
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="5 minutes"):
        venv._run(["/bin/sleep", "30"], env={}, until=started + 0.3)
    assert time.monotonic() - started < 10


# ── who sees it ────────────────────────────────────────────────────────────


def test_the_command_reports_and_changes_nothing(host, capsys):
    from scripts import skill_lab_env

    assert skill_lab_env.main(["check"]) == 0
    _old(host)
    before = sorted(host.legacy.rglob("*"))
    assert skill_lab_env.main(["check"]) == 1
    said = capsys.readouterr().out
    assert "pyjwt" in said and "2.13.0" in said and "2.15.0" in said
    assert skill_lab_env.main(["check", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "differs"
    assert sorted(host.legacy.rglob("*")) == before and not host.envs.exists()
    assert not host.calls
    host.fail.add("install")
    assert skill_lab_env.main(["update"]) == 2
    assert "still in use" in capsys.readouterr().err
    host.fail.clear()
    assert skill_lab_env.main(["update"]) == 0 and skill_lab_env.main(["check"]) == 0


def test_an_administrator_sees_the_difference_and_a_member_does_not(host, client, monkeypatch):
    _old(host)
    shown = client.get("/api/skill-lab/status").json()
    assert shown["venv_ready"] is True
    assert shown["venv"]["state"] == "differs"
    assert {d["package"] for d in shown["venv"]["differences"]} == {"pyjwt", "six"}
    monkeypatch.setattr(
        routers, "require_identity", lambda request: SimpleNamespace(is_admin=False))
    assert client.get("/api/skill-lab/status").json()["venv"] is None


def test_the_page_opens_when_the_environment_cannot_be_read(host, client):
    _old(host)
    venv.LOCK_FILE.unlink()
    shown = client.get("/api/skill-lab/status")
    assert shown.status_code == 200 and shown.json()["venv"] is None
