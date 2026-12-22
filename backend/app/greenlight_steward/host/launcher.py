#!/usr/bin/python3
"""Runs one Greenlight plugin action inside an operating-system sandbox.

``scripts/greenlight_isolation.py install`` copies this file, unchanged, to a root-owned
path. Standard library only: it runs with the system Python (``-I``). The backend
imports the same file for the protocol and refuses to talk to a copy that differs.

The backend never gains privileges. It connects to a Unix socket that only its user may
open (``launchpad-greenlight.socket``); systemd starts one root instance of this file
per connection (``launchpad-greenlight@.service``, ``serve``), which checks the peer's
user id, reads one request, streams the plugin's output back and ends. So the backend
may run with ``NoNewPrivileges=yes``: there is no ``sudo``.

Modes of the command line:

* ``serve <unit>`` — the per-connection service; the connection is standard input.
* ``preflight``    — runs *inside* the sandbox, as the sandbox user: verifies the
  boundaries from where the plugin will stand, then ``exec``s the plugin command. If
  any of them does not hold, the plugin is not started.
* ``probe <socket>`` — a client for the installer's ``verify``: sends the request on
  standard input and prints the answer.

Modes of a request (one per connection):

* ``run``     — one plugin action for one conversation's project folder.
* ``check``   — the same sandbox with no credentials and no project: proves the
  boundaries and that uv, the plugin's locked packages and dogwood run inside it.
* ``reclaim`` — give a project folder back to the backend's user (after a run whose
  launcher was killed before it could).

What a run may reach is fixed by ``/etc/launchpad-greenlight/sandbox.json`` (root-owned,
written by the installer), not by the request: the request only names a project folder
directly under the configured projects folder, the plugin command (``sh scripts/run …``),
and the narrowed, short-lived AWS credentials the backend obtained for it. They travel
over the socket and root-written files, never a command line, environment or journal.

A request ends the sandbox when it ends: at its time limit, past its output limit, when
the caller closes the connection (a backend that gave up, stopped or restarted) and when
the service instance itself is stopped.

The sandbox is one transient systemd unit per run:

* its own system user and user namespace, ``NoNewPrivileges`` and no capabilities;
* a filesystem that holds only ``/usr``, a few files of ``/etc``, the plugin (read-only),
  the installer's uv/venv/dogwood (read-only), a private ``/tmp`` and this run's project
  folder — the backend's home, the ledger, ``helper.json`` and ``~/.aws`` do not exist;
* ``IPAddressDeny`` for loopback, link-local (the IPv4 instance metadata address among
  them), the IPv6 metadata range and the host's own addresses.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import pwd
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

PROTOCOL = 2
CONFIG_PATH = "/etc/launchpad-greenlight/sandbox.json"
RUN_ROOT = "/run/launchpad-greenlight"  # the socket and the project locks
SOCKET_PATH = f"{RUN_ROOT}/launcher.sock"
INSIDE_RUN = "/run/greenlight"
INSIDE_ACK = "/run/greenlight-ack"
MAX_REQUEST_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 4 * 1024 * 1024  # of each stream
MAX_TIMEOUT_S = 900
CHECK_TIMEOUT_S = 120
STOP_GRACE_S = 5
SOCKET_TIMEOUT_S = 30  # to receive the request, or for a caller that stops reading
# frames of an answer: one type byte, four bytes of length, the payload
# (``STARTED`` once, before the sandbox is started: an answer cut short after it means
# the plugin may have acted)
STARTED, STDOUT, STDERR, EXIT = b"s", b"o", b"e", b"x"

EXIT_REFUSED = 112  # the launcher did not start the plugin
EXIT_PREFLIGHT = 113  # the check inside the sandbox did not start the plugin
EXIT_TIMEOUT = 124
EXIT_TOO_LARGE = 125
EXIT_STOPPED = 114  # stopped, or lost, after the sandbox was started

METADATA_ADDRESSES = ("169.254.169.254", "fd00:ec2::254")
# loopback, "this network", link-local (IPv4 metadata) and the IPv6 metadata range
DENIED_NETWORKS = (
    "127.0.0.0/8", "::1/128", "0.0.0.0/8", "169.254.0.0/16", "fe80::/10", "fd00:ec2::/32",
)

_PROJECT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")
_REGION = re.compile(r"^[a-z]{2,4}(?:-[a-z]+)+-[0-9]$")
_PROFILE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CREDENTIAL = re.compile(r"^[A-Za-z0-9/+=]{16,4096}$")
_CONFIG_PATHS = ("plugin_dir", "projects_dir", "tools_dir", "venv", "root_dir")


class Refused(Exception):
    """The plugin is not started; the message is what the operator reads."""


def _fail(message: str, code: int) -> int:
    sys.stderr.write(refusal(message))
    sys.stderr.flush()
    return code


# ---------------------------------------------------------------------------
# configuration and request
# ---------------------------------------------------------------------------


def _root_owned(path: str) -> None:
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise Refused(f"{path} must be a regular file owned and writable by root only")


def load_config(path: str = CONFIG_PATH) -> dict:
    try:
        _root_owned(path)
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise Refused(f"the sandbox configuration {path} does not read: {exc}") from exc
    return check_config(data)


def check_config(data: object) -> dict:
    if not isinstance(data, dict) or data.get("protocol") != PROTOCOL:
        raise Refused("the sandbox configuration is for another version; reinstall it")
    for key in ("user", "backend_user", *_CONFIG_PATHS):
        if not isinstance(data.get(key), str) or not data[key]:
            raise Refused(f"the sandbox configuration has no {key}")
    for key in (*_CONFIG_PATHS, "dogwood"):
        value = data.get(key) or ""
        if key != "dogwood" or value:
            if not os.path.isabs(value) or os.path.normpath(value) != value:
                raise Refused(f"the sandbox configuration's {key} is not a clean absolute path")
            # a unit property would read them as several paths, or as source:destination
            if any(c.isspace() or c == ":" for c in value):
                raise Refused(f"the sandbox configuration's {key} holds a space or a colon")
    if data["user"] in ("root", data["backend_user"]):
        raise Refused("the sandbox user must be neither root nor the backend's user")
    if not isinstance(data.get("dogwood", ""), str) or not isinstance(data.get("deny", []), list):
        raise Refused("the sandbox configuration does not parse")
    return data


def refusal(message: str) -> str:
    return json.dumps({"error": f"isolation: {message}", "reason": "isolation_failed"})


def receive(conn: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        block = conn.recv(min(65536, size - len(data)))
        if not block:
            raise ConnectionError("the connection closed")
        data += block
    return bytes(data)


def send_frame(conn: socket.socket, kind: bytes, payload: bytes) -> None:
    conn.sendall(kind + struct.pack(">I", len(payload)) + payload)


def read_request(conn: socket.socket) -> dict:
    size = struct.unpack(">I", receive(conn, 4))[0]
    if size > MAX_REQUEST_BYTES:
        raise Refused("the request is too large")
    try:
        data = json.loads(receive(conn, size))
    except ValueError as exc:
        raise Refused("the request is not JSON") from exc
    if not isinstance(data, dict) or data.get("protocol") != PROTOCOL:
        raise Refused("the request is from another version of Launchpad; reinstall the sandbox")
    if data.get("mode") not in ("run", "check", "reclaim"):
        raise Refused("the request has no known mode")
    return data


def project_folder(config: dict, value: object) -> str:
    """``value`` as a project folder: a real directory directly under ``projects_dir``."""
    if not isinstance(value, str) or os.path.dirname(value) != config["projects_dir"]:
        raise Refused("the project folder is not under the configured projects folder "
                      f"({config['projects_dir']}); reinstall the sandbox from this checkout")
    name = os.path.basename(value)
    if not _PROJECT_NAME.match(name) or name == "archive":
        raise Refused("the project folder's name is not valid")
    if os.path.realpath(value) != value or not os.path.isdir(value):
        raise Refused("the project folder is not a plain directory")
    return value


def check_request(config: dict, data: dict, mode: str) -> dict:
    out: dict = {"mode": mode}
    if os.path.realpath(str(data.get("plugin_dir") or "")) != os.path.realpath(
            config["plugin_dir"]):
        raise Refused("the plugin folder is not the one the sandbox was installed for "
                      f"({config['plugin_dir']}); reinstall it")
    region = data.get("region")
    if not isinstance(region, str) or not _REGION.match(region):
        raise Refused("the Region is not valid")
    out["region"] = region
    hidden = data.get("hidden", [])
    if not isinstance(hidden, list) or not all(
            isinstance(p, str) and os.path.isabs(p) for p in hidden):
        raise Refused("the hidden paths are not absolute paths")
    out["hidden"] = hidden
    if mode == "check":
        return out
    out["project_dir"] = project_folder(config, data.get("project_dir"))
    argv = data.get("argv")
    if (not isinstance(argv, list) or len(argv) < 4 or not all(isinstance(a, str) for a in argv)
            or argv[:2] != ["sh", "scripts/run"] or any("\0" in a for a in argv)):
        raise Refused("only `sh scripts/run <module> <action>` runs here")
    out["argv"] = argv
    stdin = data.get("stdin")
    if stdin is not None and not isinstance(stdin, str):
        raise Refused("stdin is not text")
    out["stdin"] = stdin
    timeout = data.get("timeout")
    if not isinstance(timeout, int | float) or not 0 < timeout <= MAX_TIMEOUT_S:
        raise Refused(f"the time limit must be at most {MAX_TIMEOUT_S} s")
    out["timeout"] = timeout
    profile = data.get("profile")
    if not isinstance(profile, str) or not _PROFILE.match(profile):
        raise Refused("the profile name is not valid")
    out["profile"] = profile
    creds = data.get("credentials")
    if not isinstance(creds, dict) or not all(
            isinstance(creds.get(k), str) and _CREDENTIAL.match(creds[k])
            for k in ("access_key_id", "secret_access_key", "session_token")):
        # a session token is required: the sandbox never receives long-term keys
        raise Refused("short-lived credentials are required")
    out["credentials"] = creds
    return out


# ---------------------------------------------------------------------------
# the project folder: lent to the sandbox user for one run
# ---------------------------------------------------------------------------


def open_folder(path: str) -> int:
    """A directory descriptor of ``path``, refusing a symlink in any component: the
    projects folder is the backend user's, and root must not be led elsewhere."""
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.strip("/").split("/"):
            step = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = step
    except OSError:
        os.close(fd)
        raise
    return fd


def hand_over(path: str, uid: int, gid: int) -> None:
    """Give the folder's tree to ``uid``: owner-only modes, and nothing but directories
    and plain single-linked files (a symlink, FIFO, socket, device or hard link is
    removed, so nobody who reads the folder later follows one somewhere else)."""
    top = open_folder(path)
    try:
        for _root, dirs, files, dir_fd in os.fwalk(".", dir_fd=top, follow_symlinks=False):
            for name in [*dirs, *files]:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                folder = stat.S_ISDIR(info.st_mode)
                if not folder and not (stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                    os.unlink(name, dir_fd=dir_fd)
                    if name in dirs:
                        dirs.remove(name)
                    continue
                entry = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
                try:
                    # what was opened, not what was listed a moment ago
                    held = os.fstat(entry)
                    if not stat.S_ISDIR(held.st_mode) and not (
                            stat.S_ISREG(held.st_mode) and held.st_nlink == 1):
                        raise Refused("the project folder changed while it was handed over")
                    os.fchown(entry, uid, gid)
                    os.fchmod(entry, 0o700 if folder else 0o600)
                finally:
                    os.close(entry)
        os.fchown(top, uid, gid)
        os.fchmod(top, 0o700)
    finally:
        os.close(top)


@contextlib.contextmanager
def project_lock(project: str):
    """One sandbox per project folder, across backend processes."""
    name = hashlib.sha256(project.encode()).hexdigest()[:32]
    fd = os.open(os.path.join(RUN_ROOT, f"lock-{name}"), os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EAGAIN, errno.EACCES):
                raise
            raise Refused("an earlier action is still running in this project folder") from exc
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------
# the unit
# ---------------------------------------------------------------------------


def resolver_addresses(path: str = "/etc/resolv.conf") -> list[str]:
    """The DNS servers the sandbox must still reach (never a metadata address)."""
    found = []
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                words = line.split()
                if len(words) >= 2 and words[0] == "nameserver":
                    address = words[1].split("%")[0]
                    family = socket.AF_INET6 if ":" in address else socket.AF_INET
                    try:
                        packed = socket.inet_pton(family, address)
                    except OSError:
                        continue
                    if packed not in {socket.inet_pton(socket.AF_INET6 if ":" in m else
                                      socket.AF_INET, m) for m in METADATA_ADDRESSES}:
                        found.append(address)
    except OSError:
        return []
    return found


def host_addresses() -> list[str]:
    """This host's own addresses: its services (the console among them) listen there."""
    ip = shutil.which("ip", path="/usr/sbin:/usr/bin:/sbin:/bin")
    if not ip:
        raise Refused("ip (the iproute2 package) is missing")
    listed = subprocess.run([ip, "-j", "addr", "show"], capture_output=True,
                            text=True, check=True, timeout=10)
    out = []
    for link in json.loads(listed.stdout):
        for info in link.get("addr_info") or []:
            if info.get("local"):
                out.append(str(info["local"]))
    return out


def binds(config: dict, resolv: str) -> list[tuple[str, str]]:
    """(source, destination) of every read-only path of the sandbox."""
    out = [("/usr", "/usr")]
    # public certificates only: never /etc/ssl/private (this host's TLS keys)
    for path in ("/etc/ssl/certs", "/etc/ssl/openssl.cnf", "/etc/ca-certificates",
                 "/etc/ld.so.cache", "/etc/nsswitch.conf", "/etc/hosts", "/etc/localtime",
                 "/etc/alternatives"):
        if os.path.exists(path):
            out.append((path, path))
    out.append((resolv, "/etc/resolv.conf"))
    for path in (config["plugin_dir"], config["tools_dir"], config["venv"]):
        out.append((path, path))
    if config.get("dogwood"):
        out.append((config["dogwood"], config["dogwood"]))
    return out


def tmpfs_tops(destinations: list[str]) -> list[str]:
    """The top-level folders the sandbox needs mount points in, each a fresh tmpfs."""
    tops = {"/" + path.split("/")[1] for path in destinations}
    tops.discard("/usr")
    for top in tops:
        if top in ("/tmp", "/proc", "/sys", "/dev"):
            raise Refused(f"the plugin, its tools and the projects folder must not be under {top}")
    return sorted(tops)


def environment(config: dict, request: dict) -> dict[str, str]:
    env = {
        "PATH": f"{config['tools_dir']}:/usr/bin:/bin",
        "HOME": "/tmp/home",
        "LANG": "C.UTF-8",
        "TMPDIR": "/tmp",
        "AWS_REGION": request["region"],
        "AWS_DEFAULT_REGION": request["region"],
        "AWS_EC2_METADATA_DISABLED": "true",
        # the installer built the plugin's locked packages; nothing is synced or fetched
        "UV_PROJECT_ENVIRONMENT": config["venv"],
        "UV_NO_SYNC": "1",
        "UV_OFFLINE": "1",
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_CACHE_DIR": "/tmp/uv-cache",
        "PYTHONDONTWRITEBYTECODE": "1",
        "BROWSER": "true",
    }
    if request["mode"] == "run":
        env.update({
            "AWS_PROFILE": request["profile"],
            "AWS_CONFIG_FILE": f"{INSIDE_RUN}/aws-config",
            "AWS_SHARED_CREDENTIALS_FILE": f"{INSIDE_RUN}/aws-credentials",
        })
    if config.get("dogwood"):
        env["GREENLIGHT_DOGWOOD"] = config["dogwood"]
    return env


def unit_command(config: dict, request: dict, *, unit: str, run_dir: str, launcher: str,
                 resolv: str, addresses: list[str], nameservers: list[str],
                 service: str = "") -> list[str]:
    """The ``systemd-run`` vector of one sandboxed run. No secret is on it."""
    read_only = binds(config, resolv)
    writable = [request["project_dir"]] if request["mode"] == "run" else []
    inside = [(run_dir, INSIDE_RUN)]
    tops = tmpfs_tops([d for _, d in [*read_only, *inside]] + writable + [INSIDE_ACK, "/etc/x"])
    deny = [*DENIED_NETWORKS, *addresses, *[str(n) for n in config.get("deny", [])]]
    timeout = request.get("timeout", CHECK_TIMEOUT_S)
    properties = [
        f"User={config['user']}",
        f"RootDirectory={config['root_dir']}",
        "MountAPIVFS=yes",
        *[f"TemporaryFileSystem={top}:ro" for top in tops],
        "TemporaryFileSystem=/dev/shm",
        *[f"BindReadOnlyPaths={s}:{d}" for s, d in [*read_only, *inside]],
        *[f"BindPaths={p}" for p in writable],
        f"BindPaths={run_dir}/ack:{INSIDE_ACK}",
        f"WorkingDirectory={config['plugin_dir']}",
        "PrivateTmp=yes",
        "PrivateDevices=yes",
        "PrivateIPC=yes",
        "ProtectSystem=strict",
        "ProtectProc=invisible",
        # runs share the sandbox user: each in its own user namespace, so one run cannot
        # reach another's processes, files or credentials through /proc
        "PrivateUsers=yes",
        "ProcSubset=pid",
        "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes",
        "ProtectKernelLogs=yes",
        "ProtectControlGroups=yes",
        "ProtectClock=yes",
        "ProtectHostname=yes",
        "NoNewPrivileges=yes",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "RestrictNamespaces=yes",
        "RestrictSUIDSGID=yes",
        "RestrictRealtime=yes",
        "LockPersonality=yes",
        "RemoveIPC=yes",
        "SystemCallArchitectures=native",
        "SystemCallFilter=@system-service",
        # no AF_UNIX: no host socket, abstract ones included
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_NETLINK",
        "IPAddressDeny=" + " ".join(deny),
        *(["IPAddressAllow=" + " ".join(nameservers)] if nameservers else []),
        "UMask=0077",
        "MemoryMax=2G",
        "TasksMax=256",
        "LimitFSIZE=268435456",
        f"RuntimeMaxSec={int(timeout) + 30}",
        "KillMode=control-group",
        # stopping the instance that answers the request stops the sandbox with it
        *([f"BindsTo={service}", f"After={service}"] if service else []),
    ]
    # the plugin's arguments go through as they are: no ${...} substitution by systemd
    command = ["/usr/bin/systemd-run", "--pipe", "--wait", "--collect", "--quiet",
               "--expand-environment=no", f"--unit={unit}"]
    command += [f"--property={p}" for p in properties]
    command += [f"--setenv={k}={v}" for k, v in environment(config, request).items()]
    command += ["--", "/usr/bin/python3", "-I", launcher, "preflight",
                f"{INSIDE_RUN}/manifest.json"]
    if request["mode"] == "run":
        command += request["argv"]
    return command


def folder_identity(path: str) -> list[int]:
    """Device and inode of the folder itself (a bind mount keeps both)."""
    fd = open_folder(path)
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    return [info.st_dev, info.st_ino]


def manifest(config: dict, request: dict, uid: int, gid: int, backend_uid: int,
             backend_home: str) -> dict:
    """What the preflight holds the sandbox to (no secret)."""
    hidden = [*request["hidden"], os.path.join(backend_home, ".aws"),
              os.path.join(backend_home, ".ssh"), CONFIG_PATH, "/root/.aws", "/etc/shadow"]
    return {
        "protocol": PROTOCOL, "mode": request["mode"], "uid": uid, "gid": gid,
        "backend_uid": backend_uid, "hidden": sorted(set(hidden)),
        "plugin_dir": config["plugin_dir"], "project_dir": request.get("project_dir"),
        # the backend owns the folder's parent: it must not swap in another one
        "project_id": (folder_identity(request["project_dir"])
                       if request.get("project_dir") else None),
        "tools_dir": config["tools_dir"], "dogwood": config.get("dogwood", ""),
        "region": request["region"],
    }


def aws_files(request: dict) -> dict[str, str]:
    creds = request["credentials"]
    profile = request["profile"]
    return {
        "aws-config": f"[profile {profile}]\nregion = {request['region']}\n",
        "aws-credentials": (
            f"[{profile}]\n"
            f"aws_access_key_id = {creds['access_key_id']}\n"
            f"aws_secret_access_key = {creds['secret_access_key']}\n"
            f"aws_session_token = {creds['session_token']}\n"
        ),
    }


def _write(path: str, text: str, uid: int, gid: int, mode: int) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        os.fchown(handle.fileno(), uid, gid)
        os.fchmod(handle.fileno(), mode)


def _private_root() -> None:
    os.makedirs(RUN_ROOT, mode=0o755, exist_ok=True)
    info = os.lstat(RUN_ROOT)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise Refused(f"{RUN_ROOT} must be a directory owned by root")


def _stop_unit(unit: str, signal_name: str) -> None:
    subprocess.run(["/usr/bin/systemctl", "kill", f"--signal={signal_name}", f"{unit}.service"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _end_unit(proc: subprocess.Popen, unit: str) -> None:
    """Stop the sandbox's whole control group, however far it got."""
    for name in ("SIGTERM", "SIGKILL"):
        _stop_unit(unit, name)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=STOP_GRACE_S)
            break
    _stop_unit(unit, "SIGKILL")
    subprocess.run(["/usr/bin/systemctl", "stop", f"{unit}.service"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=STOP_GRACE_S)
    if proc.poll() is None:
        proc.kill()


class Stopped(BaseException):
    """The service instance was asked to stop."""


_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def _stopped(_signum, _frame) -> None:
    # once: a second signal must not interrupt stopping the unit and handing back
    for signum in _STOP_SIGNALS:
        signal.signal(signum, signal.SIG_IGN)
    raise Stopped


def _relay(command: list[str], unit: str, stdin: str | None, timeout: float,
           conn: socket.socket) -> int:
    """Run the unit and stream its output to the caller. It is stopped, with everything
    in it, at the time limit, past the output limit and when the caller goes away (it
    sends nothing after its request, so anything readable on the connection is that)."""
    proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)

    def feed() -> None:
        with contextlib.suppress(OSError):
            if stdin is not None:
                proc.stdin.write(stdin.encode("utf-8"))
        with contextlib.suppress(OSError):
            proc.stdin.close()

    threading.Thread(target=feed, daemon=True).start()
    ended = False
    sent = {STDOUT: 0, STDERR: 0}
    deadline = time.monotonic() + timeout
    drained_by = None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ, STDOUT)
            selector.register(proc.stderr, selectors.EVENT_READ, STDERR)
            selector.register(conn, selectors.EVENT_READ, None)
            open_streams = 2
            while open_streams or proc.poll() is None:
                now = time.monotonic()
                if now >= deadline:
                    return EXIT_TIMEOUT
                if proc.poll() is not None:
                    drained_by = drained_by or now + STOP_GRACE_S
                    if now >= drained_by:
                        break
                for key, _ in selector.select(timeout=min(0.2, deadline - now)):
                    if key.data is None:
                        return EXIT_REFUSED  # the caller is gone
                    block = os.read(key.fileobj.fileno(), 65536)
                    if not block:
                        selector.unregister(key.fileobj)
                        open_streams -= 1
                        continue
                    sent[key.data] += len(block)
                    if sent[key.data] > MAX_OUTPUT_BYTES:
                        return EXIT_TOO_LARGE
                    try:
                        send_frame(conn, key.data, block)
                    except OSError:
                        return EXIT_REFUSED
        code = proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        ended = True
        return code
    except subprocess.TimeoutExpired:
        return EXIT_TIMEOUT
    finally:
        if not ended:
            _end_unit(proc, unit)
        proc.stdout.close()
        proc.stderr.close()


def _accounts(config: dict):
    try:
        sandbox = pwd.getpwnam(config["user"])
        backend = pwd.getpwnam(config["backend_user"])
    except KeyError as exc:
        raise Refused(f"the system user {exc} does not exist; reinstall the sandbox") from exc
    if sandbox.pw_uid in (0, backend.pw_uid):
        raise Refused("the sandbox user must be neither root nor the backend's user")
    return sandbox, backend


def execute(config: dict, request: dict, conn: socket.socket, *, service: str,
            run_dir: str) -> int:
    """One ``run`` or ``check``. ``run_dir`` is this instance's RuntimeDirectory: systemd
    removes it, and the credentials in it, when the instance stops however it stops."""
    sandbox, backend = _accounts(config)
    token = secrets.token_hex(8)
    unit = f"launchpad-greenlight-sandbox-{token}"
    resolv = os.path.realpath("/etc/resolv.conf")
    project = request.get("project_dir")
    lock = project_lock(project) if project else contextlib.nullcontext()
    with lock:
        os.chown(run_dir, 0, sandbox.pw_gid)
        os.chmod(run_dir, 0o750)
        _write(os.path.join(run_dir, "manifest.json"), json.dumps(manifest(
            config, request, sandbox.pw_uid, sandbox.pw_gid, backend.pw_uid, backend.pw_dir)),
            0, sandbox.pw_gid, 0o440)
        if request["mode"] == "run":
            for name, text in aws_files(request).items():
                _write(os.path.join(run_dir, name), text, 0, sandbox.pw_gid, 0o440)
        _write(os.path.join(run_dir, "ack"), "", sandbox.pw_uid, sandbox.pw_gid, 0o600)
        command = unit_command(
            config, request, unit=unit, run_dir=run_dir, launcher=os.path.abspath(__file__),
            resolv=resolv, addresses=host_addresses(), nameservers=resolver_addresses(resolv),
            service=service)
        if project:
            hand_over(project, sandbox.pw_uid, sandbox.pw_gid)
        try:
            send_frame(conn, STARTED, b"")
            code = _relay(command, unit, request.get("stdin"),
                          request.get("timeout", CHECK_TIMEOUT_S), conn)
        finally:
            if project:
                hand_over(project, backend.pw_uid, backend.pw_gid)
        with open(os.path.join(run_dir, "ack"), encoding="utf-8", errors="replace") as handle:
            started = handle.read(16) == "ok"
        if not started and code not in (EXIT_PREFLIGHT, EXIT_TIMEOUT):
            send_frame(conn, STDERR, refusal(
                f"the sandbox did not start (systemd-run exit {code})").encode())
            return EXIT_REFUSED
        return code


def reclaim(config: dict, data: dict) -> int:
    _, backend = _accounts(config)
    project = project_folder(config, data.get("project_dir"))
    with project_lock(project):
        hand_over(project, backend.pw_uid, backend.pw_gid)
    return 0


def peer_uid(conn: socket.socket) -> int:
    """The user id of the process at the other end, as the kernel recorded it."""
    raw = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", raw)[1]


def answer(conn: socket.socket, config: dict, *, service: str, run_dir: str) -> int:
    """One request from one connection."""
    _, backend = _accounts(config)
    caller = peer_uid(conn)
    if caller != backend.pw_uid:
        raise Refused(f"the caller (uid {caller}) is not the user the sandbox was installed "
                      f"for ({config['backend_user']}); reinstall it with --backend-user")
    conn.settimeout(SOCKET_TIMEOUT_S)
    data = read_request(conn)
    if data["mode"] == "reclaim":
        _private_root()
        return reclaim(config, data)
    checked = check_request(config, data, data["mode"])
    _private_root()
    return execute(config, checked, conn, service=service, run_dir=run_dir)


def serve(service: str) -> int:
    """The per-connection service instance. Nothing of a request is ever logged."""
    for signum in _STOP_SIGNALS:
        signal.signal(signum, _stopped)
    os.umask(0o022)
    conn = socket.socket(fileno=os.dup(0))
    run_dir = os.environ.get("RUNTIME_DIRECTORY", "")
    message = None
    code = EXIT_REFUSED
    try:
        if conn.family != socket.AF_UNIX or os.geteuid() != 0 or not os.path.isabs(run_dir):
            raise Refused("the launcher runs as the socket-activated service")
        code = answer(conn, load_config(), service=service, run_dir=run_dir)
    except Refused as exc:
        message = str(exc)
    except Stopped:
        message, code = "the launcher was stopped", EXIT_STOPPED
    except Exception as exc:  # noqa: BLE001 — never a traceback with request contents
        message = f"{type(exc).__name__}: {getattr(exc, 'strerror', '') or ''}".strip(": ")
    if message:
        sys.stderr.write(f"refused: {message}\n")
    with contextlib.suppress(OSError):
        if message:
            send_frame(conn, STDERR, refusal(message).encode())
        send_frame(conn, EXIT, json.dumps({"exit": code}).encode())
    return 0


# ---------------------------------------------------------------------------
# the caller's side (the backend, and the installer's ``probe``)
# ---------------------------------------------------------------------------


class Unreachable(Exception):
    """The launcher cannot be reached or did not answer; the message says why."""


def _describe(path: str) -> str:
    try:
        info = os.stat(path)
    except OSError:
        return "cannot be inspected"
    try:
        owner = pwd.getpwuid(info.st_uid).pw_name
    except KeyError:
        owner = str(info.st_uid)
    return f"belongs to {owner}, mode {stat.S_IMODE(info.st_mode):04o}"


def connect(path: str) -> socket.socket:
    """A connection to the launcher's socket, or ``Unreachable`` naming what is wrong."""
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError as exc:
        raise Unreachable("this process may not use Unix sockets: the backend's service unit "
                          "must allow AF_UNIX in RestrictAddressFamilies") from exc
    conn.settimeout(SOCKET_TIMEOUT_S)
    try:
        conn.connect(path)
    except OSError as exc:
        conn.close()
        if isinstance(exc, FileNotFoundError):
            why = (f"the launcher socket {path} does not exist: launchpad-greenlight.socket is "
                   "not active (scripts/greenlight_isolation.py install), or the backend's "
                   "service unit hides /run")
        elif isinstance(exc, PermissionError):
            why = (f"uid {os.getuid()} may not open {path}, which {_describe(path)}: reinstall "
                   "with --backend-user naming the user the backend runs as")
        elif isinstance(exc, ConnectionRefusedError):
            why = (f"nothing listens on {path}: start launchpad-greenlight.socket "
                   "(systemctl status launchpad-greenlight.socket)")
        else:
            why = f"the launcher socket {path} cannot be opened ({exc.strerror})"
        raise Unreachable(why) from exc
    # systemd (root) created the listening socket: anything else must not get credentials
    if peer_uid(conn) != 0:
        conn.close()
        raise Unreachable(f"{path} is not served by root; not sending anything to it")
    return conn


def call(path: str, request: dict, *, deadline_s: float) -> tuple[int, bytes, bytes]:
    """Send one request and collect ``(exit code, stdout, stderr)``. Closing the
    connection (on return, an exception or the deadline) ends the sandbox.
    ``Unreachable`` means nothing was started; an answer lost after the sandbox was
    started is ``EXIT_STOPPED``."""
    payload = json.dumps(request).encode("utf-8")
    deadline = time.monotonic() + deadline_s
    out = {STDOUT: bytearray(), STDERR: bytearray()}
    started = False
    with connect(path) as conn:
        try:
            conn.sendall(struct.pack(">I", len(payload)) + payload)
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return EXIT_TIMEOUT, bytes(out[STDOUT]), bytes(out[STDERR])
                conn.settimeout(left)
                kind, size = struct.unpack(">cI", receive(conn, 5))
                if size > MAX_REQUEST_BYTES:
                    raise Unreachable("the launcher's answer does not parse")
                body = receive(conn, size)
                if kind == EXIT:
                    return (int(json.loads(body)["exit"]), bytes(out[STDOUT]),
                            bytes(out[STDERR]))
                if kind == STARTED:
                    started = True
                    continue
                if kind not in out:
                    raise Unreachable("the launcher's answer does not parse")
                out[kind] += body
                if len(out[kind]) > MAX_OUTPUT_BYTES + MAX_REQUEST_BYTES:
                    return EXIT_TOO_LARGE, b"", bytes(out[STDERR])
        except TimeoutError:
            return EXIT_TIMEOUT, bytes(out[STDOUT]), bytes(out[STDERR])
        except (OSError, ValueError, KeyError, struct.error) as exc:
            if started:
                return EXIT_STOPPED, bytes(out[STDOUT]), bytes(out[STDERR])
            raise Unreachable(
                "the launcher closed the connection without an answer (too many at once, or "
                "it failed: journalctl -u 'launchpad-greenlight@*')") from exc


def probe(path: str) -> int:
    """For ``verify``: the request is standard input, the answer is printed."""
    try:
        code, out, err = call(path, json.load(sys.stdin), deadline_s=CHECK_TIMEOUT_S + 30)
    except Unreachable as exc:
        return _fail(str(exc), EXIT_REFUSED)
    sys.stdout.write(out.decode("utf-8", "replace"))
    sys.stderr.write(err.decode("utf-8", "replace"))
    return code


# ---------------------------------------------------------------------------
# inside the sandbox
# ---------------------------------------------------------------------------


def _connects(family: int, address: tuple, timeout: float = 0.7) -> bool:
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(address)
    except OSError:
        return False
    return True


def network_problems() -> list[str]:
    """What is reachable that must not be. The loopback listener is the proof that the
    address filter is attached at all, whether or not this host has a metadata service.
    The connections are tried together: a filtered one only ever times out."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as canary:
        canary.bind(("127.0.0.1", 0))
        canary.listen(1)
        probes = [
            (socket.AF_INET, ("127.0.0.1", canary.getsockname()[1]),
             "the address filter is not enforced (loopback is reachable)"),
            *[(family, (host, 80), f"the instance metadata service answers at {host}")
              for family, host in ((socket.AF_INET, "169.254.169.254"),
                                   (socket.AF_INET6, "::ffff:169.254.169.254"),
                                   (socket.AF_INET6, "fd00:ec2::254"))],
        ]
        with ThreadPoolExecutor(max_workers=len(probes)) as pool:
            reached = list(pool.map(lambda probe: _connects(probe[0], probe[1]), probes))
    return [problem for (_, _, problem), ok in zip(probes, reached, strict=True) if ok]


def _readable(path: str) -> bool:
    try:
        if stat.S_ISDIR(os.stat(path).st_mode):
            return bool(os.listdir(path))
        with open(path, "rb"):
            return True
    except OSError:
        return False


def identity_problems(data: dict, status_text: str, uid_map: str) -> list[str]:
    fields = dict(line.split(":", 1) for line in status_text.splitlines() if ":" in line)
    problems = []
    if os.getuid() != data["uid"] or os.geteuid() != data["uid"] or data["uid"] in (
            0, data["backend_uid"]):
        problems.append("it does not run as the sandbox user")
    if set(os.getgroups()) - {data["gid"]}:
        problems.append("it has extra groups")
    # the whole id range mapped means the host's own user namespace
    if not uid_map.strip() or any(line.split()[-1] == "4294967295"
                                  for line in uid_map.strip().splitlines()):
        problems.append("it shares the host's user namespace (other runs would be reachable)")
    if fields.get("NoNewPrivs", "").strip() != "1":
        problems.append("it may gain privileges (NoNewPrivileges is off)")
    for name in ("CapEff", "CapPrm", "CapBnd", "CapAmb"):
        if fields.get(name, "1").strip().strip("0"):
            problems.append(f"it holds capabilities ({name})")
    return problems


def filesystem_problems(data: dict) -> list[str]:
    problems = [f"{path} is readable" for path in data["hidden"] if _readable(path)]
    project = data.get("project_dir")
    if data["mode"] == "run":
        info = os.stat(project)
        if [info.st_dev, info.st_ino] != data["project_id"]:
            problems.append("the project folder is not the one that was lent")
        if not os.access(project, os.W_OK):
            problems.append("the project folder is not writable")
        if os.listdir(os.path.dirname(project)) != [os.path.basename(project)]:
            problems.append("other project folders are visible")
    for name in ("plugin_dir", "tools_dir"):
        if os.access(data[name], os.W_OK):
            problems.append(f"{data[name]} is writable")
        elif not os.access(data[name], os.R_OK | os.X_OK):
            problems.append(f"{data[name]} is not readable by the sandbox user")
    return problems


def tool_problems(data: dict) -> list[str]:
    """``check`` only: the plugin's locked packages and dogwood run, AWS is reachable."""
    problems = []
    commands = [(["uv", "run", "--project", "scripts", "--frozen", "python", "-B", "-c",
                  "import boto3, botocore, pypdf"], "uv and the plugin's locked packages")]
    if data.get("dogwood"):
        commands.append(([data["dogwood"], "--version"], "dogwood"))
    for command, what in commands:
        done = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
        if done.returncode != 0:
            problems.append(f"{what} did not run: {done.stderr.strip()[-300:]}")
    host = f"sts.{data['region']}.amazonaws.com"
    try:
        socket.create_connection((host, 443), timeout=5).close()
    except OSError as exc:
        problems.append(f"the AWS endpoint {host} is not reachable: {exc}")
    return problems


def preflight(args: list[str]) -> int:
    try:
        with open(args[0], encoding="utf-8") as handle:
            data = json.load(handle)
        with open("/proc/self/status", encoding="utf-8") as handle:
            status_text = handle.read()
        with open("/proc/self/uid_map", encoding="utf-8") as handle:
            uid_map = handle.read()
        os.makedirs("/tmp/home", mode=0o700, exist_ok=True)
        problems = (identity_problems(data, status_text, uid_map) + filesystem_problems(data)
                    + network_problems())
        if data["mode"] == "check" and not problems:
            problems += tool_problems(data)
        if problems:
            return _fail("; ".join(problems), EXIT_PREFLIGHT)
        with open(INSIDE_ACK, "w", encoding="utf-8") as handle:
            handle.write("ok")
    except Exception as exc:  # noqa: BLE001 — anything unverified refuses the run
        return _fail(f"the sandbox could not be verified ({type(exc).__name__}: {exc})",
                     EXIT_PREFLIGHT)
    if data["mode"] == "check":
        sys.stdout.write(json.dumps({"ok": True}))
        return 0
    os.execvp(args[1], args[1:])
    return EXIT_PREFLIGHT  # not reached


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else ""
    if mode == "preflight" and len(argv) >= 2:
        return preflight(argv[1:])
    if mode == "serve" and len(argv) == 2:
        return serve(argv[1])
    if mode == "probe" and len(argv) == 2:
        return probe(argv[1])
    return _fail("usage: launcher serve <unit> | probe <socket>", EXIT_REFUSED)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
