#!/usr/bin/env python3
"""Set up (and undo) the host side of the isolated Greenlight plugin.

    sudo /usr/bin/python3 -I scripts/greenlight_isolation.py install \\
        --plugin-dir /opt/greenlight/.../skills/agent-policies \\
        --dogwood /opt/policy-builder-deps/bin/dogwood [--uv PATH] [--dry-run]
    sudo /usr/bin/python3 -I scripts/greenlight_isolation.py verify [--region us-east-1]
    sudo /usr/bin/python3 -I scripts/greenlight_isolation.py uninstall [--dry-run]

``install`` is idempotent; run it again after a Launchpad or plugin upgrade. It changes
only the paths it lists (``--dry-run`` prints them):

* a system user for the plugin, with no home, shell or sudo;
* ``/usr/local/libexec/launchpad-greenlight/launcher`` — a copy of
  ``backend/app/greenlight_steward/host/launcher.py``;
* ``launchpad-greenlight.socket`` and ``launchpad-greenlight@.service`` in
  ``/etc/systemd/system``: the socket (mode 0600, the backend's user) through which the
  backend asks for a sandbox. The backend gains no privilege and no sudo rule is added;
* ``/opt/launchpad-greenlight`` — uv, dogwood and the environment of the plugin's locked
  packages, all root-owned and read-only to the plugin;
* ``/var/lib/launchpad-greenlight/root`` — the empty root of the sandbox;
* ``/etc/launchpad-greenlight/sandbox.json``.

No firewall rule is added: each run gets its own address filter from systemd. The IAM
side (the narrowed plugin role) is ``infra/greenlight/plugin-role.yaml``.
Standard library only.
"""

from __future__ import annotations

import argparse
import grp
import importlib.util
import json
import os
import pwd
import shutil
import stat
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
SYSTEMD = Path("/etc/systemd/system")
SOCKET_UNIT = "launchpad-greenlight.socket"
SERVICE_UNIT = "launchpad-greenlight@.service"
SOCKET = Path("/run/launchpad-greenlight/launcher.sock")
RUN_DIRS = (Path("/run/launchpad-greenlight"), Path("/run/launchpad-greenlight-run"))
DEFAULT_USER = "lp-greenlight"
DEFAULT_BACKEND_UNIT = "launchpad-backend"
PROTOCOL = 3
PID_NAMESPACE_SYSTEMD = 257
MIN_SYSTEMD = 255
TOOL_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
# settings of the backend's unit that change what its process can do; ``verify`` runs its
# probe under the same ones
BACKEND_SETTINGS = (
    "NoNewPrivileges", "ProtectSystem", "ProtectHome", "PrivateTmp", "PrivateDevices",
    "PrivateNetwork", "PrivateUsers", "RestrictAddressFamilies", "InaccessiblePaths",
    "TemporaryFileSystem", "ReadOnlyPaths",
)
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


def tool(name: str) -> str:
    found = shutil.which(name, path=TOOL_PATH)
    if not found:
        raise SetupError(f"{name} is missing on this host")
    return found


def systemd_version() -> int:
    out = subprocess.run([tool("systemctl"), "--version"], capture_output=True, text=True,
                         check=True).stdout
    return int(out.split()[1].split(".")[0])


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


def socket_unit(backend_user: str, backend_group: str) -> str:
    return (
        "# written by scripts/greenlight_isolation.py\n"
        "[Unit]\n"
        "Description=AgentCore Launchpad: the Greenlight plugin launcher (backend user only)\n"
        "\n"
        "[Socket]\n"
        f"ListenStream={SOCKET}\n"
        f"SocketUser={backend_user}\n"
        f"SocketGroup={backend_group}\n"
        "SocketMode=0600\n"
        "DirectoryMode=0755\n"
        "Accept=yes\n"
        "MaxConnections=32\n"
        "RemoveOnStop=yes\n"
        "\n"
        "[Install]\n"
        "WantedBy=sockets.target\n"
    )


def service_unit(projects_dir: str) -> str:
    """One instance per connection: root, but held to what lending a project folder and
    starting a transient unit need."""
    if any(c in projects_dir for c in '"%\\\n'):
        raise SetupError(f"the projects folder {projects_dir!r} has a character systemd "
                         "cannot take in a unit file")
    return (
        "# written by scripts/greenlight_isolation.py\n"
        "[Unit]\n"
        "Description=AgentCore Launchpad: one isolated Greenlight plugin request\n"
        "CollectMode=inactive-or-failed\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart=/usr/bin/python3 -I {LAUNCHER} serve %n\n"
        "StandardInput=socket\n"
        "StandardOutput=journal\n"
        "StandardError=journal\n"
        "RuntimeDirectory=launchpad-greenlight-run/%i\n"
        "RuntimeDirectoryMode=0750\n"
        "RuntimeMaxSec=1000\n"
        "TimeoutStopSec=30\n"
        "KillMode=mixed\n"
        "UMask=0022\n"
        "NoNewPrivileges=yes\n"
        "CapabilityBoundingSet=CAP_CHOWN CAP_FOWNER CAP_DAC_OVERRIDE CAP_DAC_READ_SEARCH\n"
        "ProtectSystem=strict\n"
        f'ReadWritePaths=/run/launchpad-greenlight "{projects_dir}"\n'
        "PrivateTmp=yes\n"
        "PrivateDevices=yes\n"
        "ProtectKernelTunables=yes\n"
        "ProtectKernelModules=yes\n"
        "ProtectKernelLogs=yes\n"
        "ProtectControlGroups=yes\n"
        "RestrictNamespaces=yes\n"
        "RestrictSUIDSGID=yes\n"
        "LockPersonality=yes\n"
        "SystemCallArchitectures=native\n"
        # it listens on this host while a sandbox checks that it cannot reach that, so
        # it has no address filter of its own; it connects nowhere
        "RestrictAddressFamilies=AF_UNIX AF_NETLINK AF_INET AF_INET6\n"
    )


def units(config: dict) -> dict[Path, str]:
    group = grp.getgrgid(pwd.getpwnam(config["backend_user"]).pw_gid).gr_name
    return {SYSTEMD / SOCKET_UNIT: socket_unit(config["backend_user"], group),
            SYSTEMD / SERVICE_UNIT: service_unit(config["projects_dir"])}


def check_inputs(args: argparse.Namespace) -> dict:
    if not Path("/run/systemd/system").is_dir():
        raise SetupError("this host does not run systemd")
    if systemd_version() < MIN_SYSTEMD:
        raise SetupError(f"systemd {MIN_SYSTEMD} or newer is needed, this is {systemd_version()}")
    if not Path("/sys/fs/cgroup/cgroup.controllers").exists():
        raise SetupError("cgroup v2 is needed (the address filter is a cgroup filter)")
    tool("ip")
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
    for path in (plugin, projects):
        if any(c.isspace() or c == ":" for c in str(path)):
            raise SetupError(f"{path} holds a space or a colon, which a unit cannot take")
    return {"plugin": plugin, "backend": backend, "uv": uv.resolve(), "dogwood": dogwood,
            "projects": projects}


def readable(tree: Path) -> None:
    """Everyone may read and traverse it, only root may write it (whatever this host's
    ``chmod`` is)."""
    for path in (tree, *tree.rglob("*")):
        if not path.is_symlink():
            mode = path.stat().st_mode
            executable = path.is_dir() or mode & 0o111
            path.chmod((mode | 0o444 | (0o111 if executable else 0)) & ~0o022)


def not_roots(paths: list[Path]) -> list[str]:
    """Which of these files and folders someone other than root can change."""
    found = []
    for path in paths:
        entries = [path, *path.rglob("*")] if path.is_dir() else [path]
        for entry in [*entries, *path.parents]:
            info = entry.lstat()
            if info.st_uid != 0 or (not stat.S_ISLNK(info.st_mode) and info.st_mode & 0o022
                                    and not info.st_mode & stat.S_ISVTX):
                found.append(f"{path} (through {entry})")
                break
    return found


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
        # wheels only: nothing from the package index is built (run) as root
        subprocess.run([str(uv), "sync", "--frozen", "--no-install-project", "--no-build",
                        "--project", str(project)], env=env, check=True, cwd=project)
    readable(VENV)


def stop_launcher(host: Host) -> None:
    """Stop answering requests, and whatever is being answered."""
    systemctl = tool("systemctl")
    if (SYSTEMD / SOCKET_UNIT).exists():
        host.run([systemctl, "stop", SOCKET_UNIT])
    host.run([systemctl, "stop", "launchpad-greenlight@*.service",
              "launchpad-greenlight-sandbox-*.service"])


def install(args: argparse.Namespace) -> int:
    require_root(args.dry_run)
    host = Host(args.dry_run)
    found = check_inputs(args)
    previous = existing_config()
    created_user = bool(previous.get("created_user")) and previous.get("user") == args.user
    inputs = [LAUNCHER_SOURCE, Path(__file__).resolve(), found["uv"], found["plugin"],
               *([found["dogwood"]] if found["dogwood"] else [])]
    open_to_others = not_roots(inputs)
    if open_to_others:
        print("WARNING: root is about to copy, run or build from these, which someone other "
              "than root can change. Check them against what you reviewed first:\n  "
              + "\n  ".join(open_to_others), flush=True)
    host.say(f"use the system user {args.user} for the plugin")
    if not user_exists(args.user):
        host.run([tool("useradd"), "--system", "--no-create-home", "--home-dir",
                  "/nonexistent", "--shell", "/usr/sbin/nologin", args.user])
        created_user = True
    elif not created_user and not args.allow_existing_user:
        raise SetupError(f"the user {args.user} exists and this script did not create it; "
                         "name another with --user, or pass --allow-existing-user")

    dogwood = str(TOOLS / "dogwood") if found["dogwood"] else ""
    config = {
        "protocol": PROTOCOL, "user": args.user, "created_user": created_user,
        "backend_user": found["backend"], "plugin_dir": str(found["plugin"]),
        "projects_dir": str(found["projects"]), "tools_dir": str(TOOLS), "venv": str(VENV),
        "root_dir": str(SANDBOX_ROOT), "dogwood": dogwood, "deny": args.deny,
    }
    # first, so a later failure leaves a record: the next install and uninstall know the
    # user is theirs
    host.mkdir(CONFIG_DIR)
    host.write(CONFIG, json.dumps(config, indent=2) + "\n", 0o644)
    stop_launcher(host)
    for folder in (LIBEXEC, OPT, TOOLS, STATE, SANDBOX_ROOT):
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
    if found["dogwood"]:
        host.install(found["dogwood"], TOOLS / "dogwood", 0o755)
    else:
        print("note: no --dogwood: the plugin's authoring actions will not run")
    build_venv(host, found["uv"], found["plugin"])

    # the projects folder the sandbox lends out, one folder per run
    for folder in (found["projects"].parent.parent, found["projects"].parent, found["projects"]):
        if not folder.exists():
            host.mkdir(folder, 0o700, owner=found["backend"])
    for path, text in units(config).items():
        host.write(path, text, 0o644)
    systemctl = tool("systemctl")
    host.run([systemctl, "daemon-reload"])
    host.run([systemctl, "enable", SOCKET_UNIT])
    host.run([systemctl, "restart", SOCKET_UNIT])
    print("\nInstalled. Now verify:\n"
          "  sudo /usr/bin/python3 -I scripts/greenlight_isolation.py verify")
    return 0


def say(line: str) -> None:
    # in step with the problems on stderr
    print(line, flush=True)


def backend_settings(unit: str) -> dict[str, str] | None:
    """The backend unit's settings that shape its process (``None``: no such unit)."""
    shown = subprocess.run(
        [tool("systemctl"), "show", unit, "--property=LoadState,User,DynamicUser,"
         + ",".join(BACKEND_SETTINGS)], capture_output=True, text=True, check=True).stdout
    values = dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)
    return values if values.get("LoadState") == "loaded" else None


def backend_problems(values: dict[str, str], backend_user: str) -> list[str]:
    """What in the backend unit keeps its process from using the launcher. Privilege
    hardening (``NoNewPrivileges``, ``ProtectSystem``) does not: the socket needs none."""
    problems = []
    user = values.get("User") or "root"
    if values.get("DynamicUser") == "yes" or user != backend_user:
        problems.append(f"the backend unit runs as {user}, the socket is for {backend_user}: "
                        f"install again with --backend-user {user}")
    families = values.get("RestrictAddressFamilies", "").split()
    if families:
        denies = families[0].startswith("~")
        listed = "AF_UNIX" in [f.lstrip("~") for f in families]
        if listed == denies:
            problems.append("the backend unit's RestrictAddressFamilies does not allow "
                            "AF_UNIX, so it cannot open the launcher's socket")
    for key in ("InaccessiblePaths", "TemporaryFileSystem"):
        for path in values.get(key, "").split():
            path = path.lstrip("-+").split(":")[0]
            if path in ("/", "/run") or str(SOCKET).startswith(path.rstrip("/") + "/"):
                problems.append(f"the backend unit's {key}={path} hides the launcher's socket")
    return problems


def probe_command(values: dict[str, str] | None, backend_user: str) -> list[str]:
    """The check, run as the backend's user under the restrictions its unit sets."""
    command = [tool("systemd-run"), "--pipe", "--wait", "--collect", "--quiet",
               f"--property=User={backend_user}"]
    for key in BACKEND_SETTINGS:
        value = (values or {}).get(key, "")
        # a default or unset value restricts nothing ("~": an empty deny list)
        if value not in ("", "no", "~"):
            command.append(f"--property={key}={value}")
    return [*command, "/usr/bin/python3", "-I", str(LAUNCHER), "probe", str(SOCKET)]


def installed_problems(config: dict) -> list[str]:
    problems = []
    if config.get("protocol") != PROTOCOL:
        problems.append("the sandbox configuration is from another release: run install again")
    if not LAUNCHER.is_file() or LAUNCHER.read_bytes() != LAUNCHER_SOURCE.read_bytes():
        problems.append("the installed launcher differs from this checkout: run install again")
    for path, text in units(config).items():
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            problems.append(f"{path} differs from this checkout: run install again")
    systemctl = tool("systemctl")
    if subprocess.run([systemctl, "is-active", "--quiet", SOCKET_UNIT], check=False).returncode:
        problems.append(f"{SOCKET_UNIT} is not active: systemctl status {SOCKET_UNIT}")
    elif not SOCKET.exists():
        problems.append(f"{SOCKET} does not exist")
    else:
        info = SOCKET.stat()
        owner = pwd.getpwnam(config["backend_user"]).pw_uid
        if info.st_uid != owner or info.st_mode & 0o777 != 0o600:
            problems.append(f"{SOCKET} must belong to {config['backend_user']} with mode 0600")
    return problems


def verify(args: argparse.Namespace) -> int:
    """The installed pieces, the backend unit's restrictions, and the sandbox's self-check
    asked for as the backend would: its user, under those restrictions, over the socket."""
    require_root(False)
    config = existing_config()
    if not config:
        raise SetupError(f"{CONFIG} is missing: run install first")
    say(f"host: systemd {systemd_version()}, kernel {os.uname().release}, "
        f"Python {sys.version.split()[0]}")
    problems = installed_problems(config)
    unit = args.backend_unit
    values = backend_settings(unit) if unit else None
    if values is None and unit and unit != DEFAULT_BACKEND_UNIT:
        problems.append(f"there is no loaded unit {unit}")
    elif values is not None:
        shown = [f"{k}={values[k]}" for k in ("User", "NoNewPrivileges", "ProtectSystem",
                                              "ProtectHome", "RestrictAddressFamilies")
                 if values.get(k) not in (None, "", "~")]  # "~": nothing denied
        say(f"backend unit {unit}: {', '.join(shown)}")
        problems += backend_problems(values, config["backend_user"])
    else:
        say("no backend unit: checking as the backend's user without service restrictions "
            "(name yours with --backend-unit)")
    if not problems:
        home = Path(pwd.getpwnam(config["backend_user"]).pw_dir)
        request = {
            "protocol": PROTOCOL, "mode": "check", "plugin_dir": config["plugin_dir"],
            "region": args.region,
            "hidden": [str(REPO_ROOT / "data" / "launchpad.db"),
                       str(REPO_ROOT / "config" / "launchpad.yaml"),
                       str(REPO_ROOT / "data" / "greenlight-steward" / "private"),
                       str(home / ".aws")],
        }
        done = subprocess.run(probe_command(values, config["backend_user"]),
                              input=json.dumps(request), text=True, capture_output=True,
                              timeout=240, cwd="/", check=False)
        if done.returncode != 0:
            problems.append(done.stderr.strip() or done.stdout.strip() or
                            f"the probe ended with status {done.returncode}")
    if problems:
        for problem in problems:
            print(f"NOT verified: {problem}", file=sys.stderr)
        return 1
    say("runs are kept apart by a PID namespace each"
        if systemd_version() >= PID_NAMESPACE_SYSTEMD
        else "this systemd has no PrivatePIDs=: the host runs one plugin action at a time")
    dogwood = ", dogwood" if config.get("dogwood") else ""
    print("verified: the backend's user, under its unit's restrictions, reaches the launcher; "
          "the sandbox hides the backend's files, cannot reach instance metadata or loopback, "
          f"holds no privilege, and uv, the plugin's packages{dogwood} and the regional STS "
          "endpoint work inside it")
    return 0


def launcher_module():
    spec = importlib.util.spec_from_file_location("launchpad_greenlight_launcher",
                                                  LAUNCHER_SOURCE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def holds(folder: Path, uid: int, gid: int) -> bool:
    """Whether a run that was killed left this folder with the sandbox's user (or kept by
    root for it). The folder itself says so: a hand-over takes it first and gives it away
    last. Nothing below is walked — the sandbox may have left a tree too deep for that."""
    info = folder.lstat()
    return info.st_uid == uid or (info.st_uid == 0 and info.st_gid == gid)


def hand_back(host: Host, config: dict) -> list[str]:
    """Project folders a run that was killed left with the sandbox's user, back to the
    backend's; what could not be."""
    projects = Path(config.get("projects_dir") or "/nonexistent")
    user, backend = config.get("user"), config.get("backend_user")
    if not projects.is_dir() or not (user and backend and user_exists(user)
                                     and user_exists(backend)):
        return []
    sandbox, owner = pwd.getpwnam(user), pwd.getpwnam(backend)
    launcher = launcher_module()
    left = []
    folders = [*projects.iterdir(), *(projects / "archive").glob("*")]
    for folder in folders:
        if folder.name == "archive" or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            if not holds(folder, sandbox.pw_uid, sandbox.pw_gid):
                continue
            host.say(f"hand {folder} back to {backend}")
            if not host.dry_run:
                launcher.hand_over(str(folder), owner.pw_uid, owner.pw_gid,
                                   owners={owner.pw_uid, sandbox.pw_uid},
                                   keeper=(0, sandbox.pw_gid))
        except Exception as exc:  # noqa: BLE001 — reported; the user is then kept
            left.append(f"{folder}: {exc}")
    return left


def uninstall(args: argparse.Namespace) -> int:
    require_root(args.dry_run)
    host = Host(args.dry_run)
    config = existing_config()
    systemctl = tool("systemctl")
    stop_launcher(host)
    if (SYSTEMD / SOCKET_UNIT).exists():
        host.run([systemctl, "disable", SOCKET_UNIT])
    left = hand_back(host, config)
    for path in (SYSTEMD / SOCKET_UNIT, SYSTEMD / SERVICE_UNIT, CONFIG_DIR, LIBEXEC, OPT,
                 STATE, *RUN_DIRS):
        host.remove(path)
    host.run([systemctl, "daemon-reload"])
    user = config.get("user")
    if left:
        print(f"\nWARNING: not handed back to the backend's user, so the user {user} is kept "
              "(its id must not be given to another):\n  " + "\n  ".join(left))
    elif user and config.get("created_user") and user_exists(user):
        host.run([tool("userdel"), user])
    print(f"\n{'Nothing was changed.' if args.dry_run else 'Removed.'} Also delete "
          "`greenlight_steward.isolation` from the backend's settings (while it is set, the "
          "plugin does not run).")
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
    step.add_argument("--backend-unit", default=DEFAULT_BACKEND_UNIT,
                      help="the backend's systemd unit, whose restrictions the check "
                           "reproduces (\"\" for none)")
    step = sub.add_parser("uninstall")
    step.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    os.umask(0o022)
    return {"install": install, "verify": verify, "uninstall": uninstall}[args.step](args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
