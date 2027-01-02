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
import re
import shutil
import subprocess
import tempfile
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
_WORKS = ".works"  # in an environment that was tried out
_TIMEOUT_S = 900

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

State = Literal["matches", "differs", "not_installed", "custom"]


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


def interpreter(configured: str | None = None) -> str:
    """What to start a vendored script with. `configured` is the setting `skill_lab_python`;
    a value other than its default is the operator's own environment."""
    configured = configured or get_settings().skill_lab_python
    if configured == str(_python(LEGACY_DIR)):
        directory = (ENVS_DIR / "current").resolve()
        if _python(directory).exists():
            return str(_python(directory))
    return configured


def status() -> Status:
    """Whether what is installed is what the lock file says. Changes nothing."""
    python = interpreter()
    directory = Path(python).parent.parent
    if directory not in (LEGACY_DIR, (ENVS_DIR / "current").resolve()):
        return Status("custom", python)
    if not Path(python).exists():
        return Status("not_installed", python)
    differences = _differences(directory)
    return Status("differs" if differences else "matches", python, differences)


def update(
    *, install: bool = False, log: Callable[[str], None] = lambda _m: None
) -> Literal["updated", "matches", "not_installed", "custom"]:
    """Use an environment that matches the lock file, and make it if there is none. Raises if
    that fails, and the one in use stays. Without `install`, a host that has none gets none."""
    now = status()
    if now.state in ("matches", "custom") or (now.state == "not_installed" and not install):
        return now.state  # type: ignore[return-value]
    ENVS_DIR.mkdir(parents=True, exist_ok=True)
    with _one_at_a_time():
        if status().state == "matches":  # another process did it meanwhile
            return "matches"
        before = (ENVS_DIR / "current").resolve()
        directory = next(
            (d for d in _directories() if (d / _WORKS).exists() and not _differences(d)), None
        ) or _make(log)
        link = ENVS_DIR / ".next"
        link.unlink(missing_ok=True)
        link.symlink_to(directory.name)
        os.replace(link, ENVS_DIR / "current")
        log(f"Skill Lab environment in use · {directory}")
        for other in _directories():
            unfinished = not (other / _WORKS).exists()
            if other not in (directory, before) and (unfinished or not _in_use(other)):
                shutil.rmtree(other, ignore_errors=True)
    return "updated"


@contextlib.contextmanager
def _one_at_a_time() -> Iterator[None]:
    lock = os.open(ENVS_DIR, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _directories() -> list[Path]:
    return [p for p in ENVS_DIR.resolve().iterdir() if p.is_dir() and not p.is_symlink()]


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
    directory = Path(tempfile.mkdtemp(prefix="env-", dir=ENVS_DIR.resolve()))
    # The packages get nothing of the backend's: neither credentials nor settings.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "LAUNCHPAD_"))}
    python = str(_python(directory))
    try:
        log("installing the Skill Lab environment")
        _run([uv, "venv", str(directory), "--python", "3.12", "--clear"], env=env)
        _run([uv, "pip", "install", "--python", python, "--require-hashes", "-r", str(LOCK_FILE)],
             env=env)
        _resolve_interpreter_symlinks(directory)
        if wrong := _differences(directory):
            raise RuntimeError(f"the installed packages are not those of the lock file: {wrong}")
        _run([uv, "pip", "check", "--python", python], env=env)
        env |= {"PYTHONPATH": str(VENDOR_ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        _run([python, "-c", _TRY], env=env)
        for name in ("evaluate_skill", "train", "generate_tasks", "validate_tasks"):
            _run([python, str(Path(__file__).with_name("vendored_cli.py")),
                  str(VENDOR_ROOT / "scripts" / f"{name}.py"), "--help"], env=env)
        (directory / _WORKS).touch()
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory


def _run(command: list[str], *, env: dict[str, str]) -> None:
    """In the directory of the environments: `uv pip` would take settings from a pyproject.toml
    of the current one. Its output is shown only when it fails."""
    done = subprocess.run(
        command, env=env, cwd=ENVS_DIR, timeout=_TIMEOUT_S, text=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if done.returncode:
        raise RuntimeError(f"{' '.join(command[:3])} … failed:\n{kept_reason(done.stdout, 4000)}")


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
