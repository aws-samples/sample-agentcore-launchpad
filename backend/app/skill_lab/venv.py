"""The Skill Lab environment: the interpreter and the packages the vendored scripts run with.

It is made from `requirements-lock.txt`. Each one is a directory of its own below `ENVS_DIR`,
and `current` links to the one in use. A new one is installed and tried out next to it, and the
link changes only then. A job is started with the directory itself (`interpreter`), so it keeps
its packages when the link changes.

Before this module there was one directory, `LEGACY_DIR`. It is used until there is another one
and is never changed: the version of Launchpad from before uses it after a rollback.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pwd
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from app.core.config import DATA_DIR, get_settings
from app.core.failure_reason import kept_reason
from app.skill_lab.worker_build import VENDOR_ROOT

LOCK_FILE = Path(__file__).with_name("requirements-lock.txt")
LEGACY_DIR = DATA_DIR / "skill-lab-venv"  # the default of `skill_lab_python`
ENVS_DIR = DATA_DIR / "skill-lab-venvs"
_OURS = ".launchpad-skill-lab"  # in every environment made here, from its start
_WORKS = ".works"  # in one that was tried out
# For a whole installation: about 45 MB to download. The version that is already running waits
# for it in an upgrade.
_LIMIT_S = 300
# What the installation gets of this process's environment. The packages are started with the
# first line only; the rest says where uv downloads from, and may have a password for it.
_PASSED = ("PATH", "HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE")
_PASSED_TO_UV = frozenset({
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR",
    "NETRC", "XDG_CONFIG_HOME", "XDG_CONFIG_DIRS", "XDG_CACHE_HOME", "XDG_DATA_HOME",
})

# Opens a file of each kind, and loads what the scripts only import later.
_TRY = """
import importlib, io
import boto3, docx, json_repair, openpyxl, pptx, yaml
from PIL import Image
for name in ("adapter", "artifact_mcp"):
    importlib.import_module(f"skillopt.envs.skilleval.{name}")
def reopened(save, load):
    file = io.BytesIO(); save(file); file.seek(0); return load(file)
assert reopened(lambda f: Image.new("RGB", (8, 5)).save(f, "PNG"), Image.open).size == (8, 5)
reopened(openpyxl.Workbook().save, openpyxl.load_workbook)
reopened(docx.Document().save, docx.Document)
reopened(pptx.Presentation().save, pptx.Presentation)
"""

# "unusable": one was installed, but this process cannot use it, and `python` is the one before
State = Literal["matches", "differs", "not_installed", "unusable", "custom"]


@dataclass(frozen=True)
class Status:
    state: State
    python: str
    # {package, locked, installed}; a version is None on the side that does not have it
    differences: list[dict[str, str | None]] = field(default_factory=list)


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked() -> dict[str, str]:
    return dict(re.findall(r"^([a-z0-9-]+)==(\S+)", LOCK_FILE.read_text(encoding="utf-8"), re.M))


def installed(directory: Path) -> dict[str, str]:
    """The packages of an environment, without running anything in it."""
    return {
        normalized(name): version
        for path in directory.glob("lib/python3.*/site-packages/*.dist-info")
        for name, version in [path.name.removesuffix(".dist-info").split("-", 1)]
    }


def _differences(directory: Path) -> list[dict[str, str | None]]:
    want, have = locked(), installed(directory)
    return [
        {"package": name, "locked": want.get(name), "installed": have.get(name)}
        for name in sorted(want.keys() | have.keys()) if want.get(name) != have.get(name)
    ]


def _python(directory: Path) -> Path:
    return directory / "bin" / "python"


def usable(python: str | Path) -> bool:
    """Whether this process can start it. Another user can have made it unreadable."""
    return os.access(python, os.X_OK)


def _current() -> Path | None:
    """What the link leads to."""
    try:
        return (ENVS_DIR / "current").resolve()
    except (OSError, RuntimeError):  # a loop
        return None


def _in_service() -> Path | None:
    directory = _current()
    return directory if directory and usable(_python(directory)) else None


def interpreter(configured: str | None = None) -> str:
    """What to start a vendored script with. `configured` is the setting `skill_lab_python`;
    a value other than its default is the operator's own environment."""
    configured = configured or get_settings().skill_lab_python
    if configured == str(_python(LEGACY_DIR)) and (directory := _in_service()):
        return str(_python(directory))
    return configured


def status() -> Status:
    """Whether what is installed is what the lock file says. Changes nothing."""
    python = interpreter()
    if directory := _in_service():
        if python == str(_python(directory)):
            differences = _differences(directory)
            return Status("differs" if differences else "matches", python, differences)
    if python != str(_python(LEGACY_DIR)):
        return Status("custom", python)
    differences = _differences(LEGACY_DIR) if usable(python) else []
    if os.path.lexists(ENVS_DIR / "current") or (
        os.path.lexists(ENVS_DIR) and not os.access(ENVS_DIR, os.R_OK | os.X_OK)
    ):
        return Status("unusable", python, differences)
    if not usable(python):
        return Status("not_installed", python)
    return Status("differs" if differences else "matches", python, differences)


def update(
    *, install: bool = False, log: Callable[[str], None] = lambda _m: None
) -> Literal["updated", "matches", "not_installed", "custom"]:
    """Use an environment that matches the lock file, and make it if there is none. Raises if
    that fails, and the one in use stays. Without `install`, a host that has none gets none."""
    now = status().state
    if now == "matches" or now == "custom" or (now == "not_installed" and not install):
        return now
    _require_owner()
    ENVS_DIR.parent.mkdir(parents=True, exist_ok=True)
    with _one_at_a_time():
        if status().state == "matches":  # another process did it meanwhile
            return "matches"
        _prepare_root(log)
        before = _current()
        directory = next(
            (d for d in _ours() if (d / _WORKS).exists() and usable(_python(d))
             and not _differences(d)), None
        ) or _make(log)
        link = ENVS_DIR / ".next"
        link.unlink(missing_ok=True)
        link.symlink_to(directory.name)
        os.replace(link, ENVS_DIR / "current")
        log(f"Skill Lab environment in use · {directory}")
        for other in _ours():
            unfinished = not (other / _WORKS).exists()
            if other not in (directory, before) and (unfinished or not _in_use(other)):
                shutil.rmtree(other, ignore_errors=True)
    return "updated"


def _require_owner() -> None:
    """The backend runs as the owner of data/. It may not be able to read what another user
    installs: root's own interpreter, for example, is below /root."""
    data = next(path for path in ENVS_DIR.parents if path.exists())
    owner = data.stat().st_uid
    if owner != os.geteuid():
        try:
            name = pwd.getpwuid(owner).pw_name
        except KeyError:
            name = f"#{owner}"
        raise RuntimeError(
            f"run this as {name}, who owns {data} (sudo -u {name} -H …), not as another user. If "
            f"the backend runs as another user, make that one the owner first: "
            f"sudo chown <that user> {data}")


@contextlib.contextmanager
def _one_at_a_time() -> Iterator[None]:
    lock = os.open(ENVS_DIR.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _prepare_root(log: Callable[[str], None]) -> None:
    if ENVS_DIR.is_symlink():
        raise RuntimeError(
            f"{ENVS_DIR} is a link, and nothing is installed or deleted behind it. To keep the "
            "environments on another disk, mount that there")
    if ENVS_DIR.exists() and not os.access(ENVS_DIR, os.R_OK | os.W_OK | os.X_OK):
        aside = ENVS_DIR.with_name(f"{ENVS_DIR.name}.unusable-{int(time.time())}")
        ENVS_DIR.rename(aside)
        log(f"{ENVS_DIR} cannot be used by this user. It is {aside} now; delete it with sudo")
    ENVS_DIR.mkdir(exist_ok=True)


def _ours() -> list[Path]:
    """The environments made here. Only these are used again or deleted, so whatever is not
    clearly one of them is left out: by its name, its owner and the mark in it, and no links."""
    found = []
    for path in ENVS_DIR.resolve().glob("env-*"):
        with contextlib.suppress(OSError):
            directory, mark = path.lstat(), (path / _OURS).lstat()
            if (stat.S_ISDIR(directory.st_mode) and stat.S_ISREG(mark.st_mode)
                    and directory.st_uid == mark.st_uid == os.geteuid()):
                found.append(path)
    return found


def _in_use(directory: Path) -> bool:
    """Whether a process was started from it. Its name is not used twice."""
    processes = Path("/proc")
    if not (processes / "self").exists():
        return True  # cannot tell on this system
    for command in processes.glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):
            if directory.name.encode() in command.read_bytes():
                return True
    return False


def _make(log: Callable[[str], None]) -> Path:
    uv = os.environ.get("UV") or shutil.which("uv")  # `uv run` says where it is
    if not uv:
        raise RuntimeError("uv not found on PATH — required for the Skill Lab environment")
    until = time.monotonic() + _LIMIT_S
    env = {name: os.environ[name] for name in _PASSED if name in os.environ}
    for_uv = env | {
        name: value for name, value in os.environ.items()
        if name.upper() in _PASSED_TO_UV
        or (name.startswith("UV_") and not name.startswith("UV_PUBLISH_"))}
    directory = Path(tempfile.mkdtemp(prefix="env-", dir=ENVS_DIR.resolve()))
    python = str(_python(directory))
    try:
        directory.chmod(0o755)
        (directory / _OURS).touch()
        log("installing the Skill Lab environment")
        _run([uv, "venv", str(directory), "--python", "3.12", "--allow-existing"],
             env=for_uv, until=until)
        _run([uv, "pip", "install", "--python", python, "--require-hashes", "-r", str(LOCK_FILE)],
             env=for_uv, until=until)
        _resolve_interpreter_symlinks(directory)
        if wrong := _differences(directory):
            raise RuntimeError(f"the installed packages are not those of the lock file: {wrong}")
        _run([uv, "pip", "check", "--python", python], env=for_uv, until=until)
        env |= {"PYTHONPATH": str(VENDOR_ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        _run([python, "-c", _TRY], env=env, until=until)
        for name in ("evaluate_skill", "train", "generate_tasks", "validate_tasks"):
            _run([python, str(Path(__file__).with_name("vendored_cli.py")),
                  str(VENDOR_ROOT / "scripts" / f"{name}.py"), "--help"], env=env, until=until)
        os.sync()  # or a power failure now leaves empty files that look installed
        (directory / _WORKS).touch()
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory


def _run(command: list[str], *, env: dict[str, str], until: float) -> None:
    """In the directory of the environments: `uv pip` would take settings from a pyproject.toml
    of the current one. Its output is shown only when it fails."""
    what = " ".join(command[:3])
    try:
        done = subprocess.run(
            command, env=env, cwd=ENVS_DIR, timeout=max(0.1, until - time.monotonic()), text=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            f"{what} … was stopped: an installation may take {_LIMIT_S // 60} minutes. What is "
            "downloaded is kept by uv, so running it again can get further") from None
    if done.returncode:
        raise RuntimeError(f"{what} … failed:\n{kept_reason(done.stdout, 4000)}")


def _resolve_interpreter_symlinks(directory: Path) -> None:
    """Link the interpreter to its final target. uv links one it manages through a directory
    without the patch version (cpython-3.12-… → cpython-3.12.13-…). The judge's sandbox has
    only the final directory, so its probe fails with "prlimit: failed to execute …/bin/python"
    (live on the us-east-1 prod box, 2026-08-20). Links inside the environment stay."""
    for candidate in (directory / "bin").iterdir():
        if candidate.is_symlink() and os.path.isabs(os.readlink(candidate)):
            resolved = candidate.resolve()
            candidate.unlink()
            candidate.symlink_to(resolved)
