#!/usr/bin/env python3
"""Set up (and undo) the host side of the isolated Greenlight plugin.

    sudo /usr/bin/python3 -I scripts/greenlight_isolation.py install \\
        --plugin-dir /opt/greenlight/.../skills/agent-policies \\
        --dogwood /opt/policy-builder-deps/bin/dogwood [--uv PATH] [--dry-run]
    python3 scripts/greenlight_isolation.py verify [--region us-east-1]
    sudo /usr/bin/python3 -I scripts/greenlight_isolation.py uninstall [--dry-run]

``install`` is idempotent; run it again after a Launchpad or plugin upgrade. It changes
only the paths it lists (``--dry-run`` prints them):

* a system user for the plugin, with no home, shell or sudo;
* ``/usr/local/libexec/launchpad-greenlight/launcher`` — a copy of
  ``backend/app/greenlight_steward/host/launcher.py``;
* ``/opt/launchpad-greenlight`` — uv, dogwood and the environment of the plugin's locked
  packages, all root-owned and read-only to the plugin;
* ``/var/lib/launchpad-greenlight/root`` — the empty root of the sandbox;
* ``/etc/launchpad-greenlight/sandbox.json`` and ``/etc/sudoers.d/launchpad-greenlight``
  (the backend's user may run the launcher, nothing else is granted).

No firewall rule is added: each run gets its own address filter from systemd. The IAM
side (the narrowed plugin role) is ``infra/greenlight/plugin-role.yaml``.
Standard library only.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LAUNCHER_SOURCE = REPO_ROOT / "backend" / "app" / "greenlight_steward" / "host" / "launcher.py"

LIBEXEC = Path("/usr/local/libexec/launchpad-greenlight")
LAUNCHER = LIBEXEC / "launcher"
OPT = Path("/opt/launchpad-greenlight")
TOOLS = OPT / "bin"
VENV = OPT / "venv"
STATE = Path("/var/lib/launchpad-greenlight")
SANDBOX_ROOT = STATE / "root"
CONFIG_DIR = Path("/etc/launchpad-greenlight")
CONFIG = CONFIG_DIR / "sandbox.json"
SUDOERS = Path("/etc/sudoers.d/launchpad-greenlight")
DEFAULT_USER = "lp-greenlight"
# the folders of the empty root: mount points, and the usr-merge links
ROOT_DIRS = ("usr", "etc", "proc", "sys", "dev", "run", "tmp", "var/tmp", "home", "opt", "srv",
             "mnt", "data", "root")
ROOT_LINKS = ("bin", "sbin", "lib", "lib64")


class SetupError(SystemExit):
    def __init__(self, message: str) -> None:
        super().__init__(f"greenlight isolation: {message}")


class Host:
    """Every change to the host goes through here, so ``--dry-run`` lists them all."""

    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run

    def say(self, what: str) -> None:
        print(("would " if self.dry_run else "") + what)

    def run(self, argv: list[str], **kwargs) -> None:
        self.say("run: " + " ".join(argv))
        if not self.dry_run:
            subprocess.run(argv, check=True, **kwargs)

    def mkdir(self, path: Path, mode: int = 0o755, owner: str | None = None) -> None:
        self.say(f"create the folder {path} ({oct(mode)[2:]})")
        if not self.dry_run:
            path.mkdir(parents=True, exist_ok=True)
            path.chmod(mode)
            if owner:
                info = pwd.getpwnam(owner)
                os.chown(path, info.pw_uid, info.pw_gid)

    def install(self, source: Path, target: Path, mode: int) -> None:
        self.say(f"copy {source} to {target} ({oct(mode)[2:]}, root)")
        if not self.dry_run:
            staged = target.with_name(target.name + ".new")
            shutil.copyfile(source, staged)
            staged.chmod(mode)
            os.replace(staged, target)

    def write(self, target: Path, text: str, mode: int) -> None:
        self.say(f"write {target} ({oct(mode)[2:]}, root)")
        if not self.dry_run:
            staged = target.with_name(target.name + ".new")
            staged.write_text(text, encoding="utf-8")
            staged.chmod(mode)
            os.replace(staged, target)

    def remove(self, path: Path) -> None:
        if not path.exists() and not path.is_symlink():
            return
        self.say(f"remove {path}")
        if not self.dry_run:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()


def require_root(dry_run: bool) -> None:
    if os.geteuid() != 0 and not dry_run:
        raise SetupError("run this step with sudo")


def existing_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def user_exists(name: str) -> bool:
    try:
        pwd.getpwnam(name)
    except KeyError:
        return False
    return True


def sudoers_text(backend_user: str) -> str:
    commands = ", ".join(f"{LAUNCHER} {mode}" for mode in ("run", "check", "reclaim"))
    return (
        "# written by scripts/greenlight_isolation.py: the console runs the Greenlight\n"
        "# plugin's sandbox launcher as root, and nothing else is granted by this file\n"
        f"{backend_user} ALL=(root) NOPASSWD: {commands}\n"
    )


def check_inputs(args: argparse.Namespace) -> dict:
    if not Path("/run/systemd/system").is_dir():
        raise SetupError("this host does not run systemd")
    if not Path("/usr/sbin/ip").exists():
        raise SetupError("/usr/sbin/ip is missing (the iproute2 package)")
    plugin = Path(args.plugin_dir).resolve()
    for needed in ("SKILL.md", "VERSION", "scripts/run", "scripts/uv.lock",
                   "scripts/pyproject.toml"):
        if not (plugin / needed).is_file():
            raise SetupError(f"{plugin} is not the plugin's skill folder: no {needed}")
    for path in (plugin, *plugin.rglob("*")):
        mode = path.stat().st_mode
        if not mode & 0o004 or (path.is_dir() and not mode & 0o001):
            raise SetupError(f"{path} must be readable by the sandbox user (chmod a+rX)")
    backend = args.backend_user or os.environ.get("SUDO_USER") or ""
    if not backend or backend == "root" or not user_exists(backend):
        raise SetupError("name the backend's system user with --backend-user")
    if args.user in ("root", backend):
        raise SetupError("--user must be neither root nor the backend's user")
    home = Path(pwd.getpwnam(backend).pw_dir)
    uv = Path(args.uv) if args.uv else Path(shutil.which("uv") or home / ".local/bin/uv")
    if not uv.is_file():
        raise SetupError("uv was not found; name it with --uv")
    dogwood = Path(args.dogwood).resolve() if args.dogwood else None
    if dogwood and not dogwood.is_file():
        raise SetupError(f"{dogwood} is not a file")
    projects = Path(args.projects_dir).resolve()
    return {"plugin": plugin, "backend": backend, "uv": uv.resolve(), "dogwood": dogwood,
            "projects": projects}


def build_venv(host: Host, uv: Path, plugin: Path) -> None:
    """The plugin's locked packages (hashes checked by uv), outside the plugin folder."""
    host.say(f"build {VENV} from the plugin's scripts/uv.lock (downloads from PyPI)")
    if host.dry_run:
        return
    host.remove(VENV)
    with tempfile.TemporaryDirectory(prefix="lp-greenlight-") as tmp:
        project = Path(tmp, "project")
        project.mkdir()
        for name in ("pyproject.toml", "uv.lock"):
            shutil.copyfile(plugin / "scripts" / name, project / name)
        env = {"PATH": "/usr/bin:/bin", "HOME": tmp, "UV_CACHE_DIR": str(Path(tmp, "cache")),
               "UV_PROJECT_ENVIRONMENT": str(VENV), "UV_PYTHON": "/usr/bin/python3",
               "UV_PYTHON_DOWNLOADS": "never", "UV_LINK_MODE": "copy", "UV_NO_CONFIG": "1"}
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "UV_INDEX_URL"):
            if os.environ.get(name):
                env[name] = os.environ[name]
        subprocess.run([str(uv), "sync", "--frozen", "--no-install-project", "--project",
                        str(project)], env=env, check=True, cwd=project)
    subprocess.run(["chmod", "-R", "a+rX,go-w", str(VENV)], check=True)


def install(args: argparse.Namespace) -> int:
    require_root(args.dry_run)
    host = Host(args.dry_run)
    found = check_inputs(args)
    previous = existing_config()
    created_user = bool(previous.get("created_user")) and previous.get("user") == args.user
    host.say(f"use the system user {args.user} for the plugin")
    if not user_exists(args.user):
        host.run(["/usr/sbin/useradd", "--system", "--no-create-home", "--home-dir",
                  "/nonexistent", "--shell", "/usr/sbin/nologin", args.user])
        created_user = True
    elif not created_user and not args.allow_existing_user:
        raise SetupError(f"the user {args.user} exists and this script did not create it; "
                         "name another with --user, or pass --allow-existing-user")

    for folder in (LIBEXEC, OPT, TOOLS, STATE, SANDBOX_ROOT, CONFIG_DIR):
        host.mkdir(folder)
    for name in ROOT_DIRS:
        host.mkdir(SANDBOX_ROOT / name)
    for name in ROOT_LINKS:
        link = SANDBOX_ROOT / name
        if Path("/", name).is_symlink() and not link.is_symlink():
            host.say(f"link {link} to usr/{name}")
            if not host.dry_run:
                link.symlink_to(f"usr/{name}")
    host.install(LAUNCHER_SOURCE, LAUNCHER, 0o755)
    host.install(found["uv"], TOOLS / "uv", 0o755)
    dogwood = ""
    if found["dogwood"]:
        host.install(found["dogwood"], TOOLS / "dogwood", 0o755)
        dogwood = str(TOOLS / "dogwood")
    else:
        print("note: no --dogwood: the plugin's authoring actions will not run")
    build_venv(host, found["uv"], found["plugin"])

    # the projects folder the sandbox lends out, one folder per run
    for folder in (found["projects"].parent.parent, found["projects"].parent, found["projects"]):
        if not folder.exists():
            host.mkdir(folder, 0o700, owner=found["backend"])
    config = {
        "protocol": 1, "user": args.user, "created_user": created_user,
        "backend_user": found["backend"], "plugin_dir": str(found["plugin"]),
        "projects_dir": str(found["projects"]), "tools_dir": str(TOOLS), "venv": str(VENV),
        "root_dir": str(SANDBOX_ROOT), "dogwood": dogwood, "deny": args.deny,
    }
    host.write(CONFIG, json.dumps(config, indent=2) + "\n", 0o644)

    text = sudoers_text(found["backend"])
    host.say(f"check the sudoers rule with visudo, then write {SUDOERS}")
    if not host.dry_run:
        staged = STATE / "sudoers.new"
        staged.write_text(text, encoding="utf-8")
        staged.chmod(0o440)
        subprocess.run(["/usr/sbin/visudo", "-cf", str(staged)], check=True)
        os.replace(staged, SUDOERS)
    print("\nInstalled. Now verify as the backend's user:\n"
          "  python3 scripts/greenlight_isolation.py verify")
    return 0


def verify(args: argparse.Namespace) -> int:
    """The launcher's self-check: the sandbox with no credentials, checked from inside."""
    config = existing_config()
    if not config:
        raise SetupError(f"{CONFIG} is missing: run install first")
    if LAUNCHER.read_bytes() != LAUNCHER_SOURCE.read_bytes():
        raise SetupError("the installed launcher differs from this checkout: run install again")
    home = Path(pwd.getpwnam(config["backend_user"]).pw_dir)
    request = {
        "protocol": 1, "plugin_dir": config["plugin_dir"], "region": args.region,
        "hidden": [str(REPO_ROOT / "data" / "launchpad.db"),
                   str(REPO_ROOT / "config" / "launchpad.yaml"),
                   str(REPO_ROOT / "data" / "greenlight-steward" / "private"),
                   str(home / ".aws")],
    }
    argv = [str(LAUNCHER), "check"]
    if os.geteuid() != 0:
        argv = ["/usr/bin/sudo", "-n", "--", *argv]
    done = subprocess.run(argv, input=json.dumps(request), text=True, capture_output=True,
                          timeout=180, cwd="/", check=False)
    if done.returncode == 0:
        print("verified: the sandbox hides the backend's files, cannot reach instance "
              "metadata or loopback, holds no privilege, and uv, the plugin's packages, "
              "dogwood and the regional STS endpoint work inside it")
        return 0
    print(f"NOT verified (exit {done.returncode}): {done.stderr.strip() or done.stdout.strip()}",
          file=sys.stderr)
    return 1


def uninstall(args: argparse.Namespace) -> int:
    require_root(args.dry_run)
    host = Host(args.dry_run)
    config = existing_config()
    for path in (SUDOERS, CONFIG_DIR, LIBEXEC, OPT, STATE, Path("/run/launchpad-greenlight")):
        host.remove(path)
    user = config.get("user")
    if user and config.get("created_user") and user_exists(user):
        host.run(["/usr/sbin/userdel", user])
    print("\nRemoved. Also delete `greenlight_steward.isolation` from the backend's settings "
          "(while it is set, the plugin does not run).")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="step", required=True)
    step = sub.add_parser("install")
    step.add_argument("--plugin-dir", required=True)
    step.add_argument("--dogwood", default="")
    step.add_argument("--uv", default="")
    step.add_argument("--backend-user", default="")
    step.add_argument("--user", default=DEFAULT_USER)
    step.add_argument("--allow-existing-user", action="store_true")
    step.add_argument("--projects-dir",
                      default=str(REPO_ROOT / "data" / "greenlight-steward" / "projects"))
    step.add_argument("--deny", action="append", default=[],
                      help="one more address or CIDR the plugin must not reach (repeatable)")
    step.add_argument("--dry-run", action="store_true")
    step = sub.add_parser("verify")
    step.add_argument("--region", default="us-east-1")
    step = sub.add_parser("uninstall")
    step.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o022)
    return {"install": install, "verify": verify, "uninstall": uninstall}[args.step](args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
