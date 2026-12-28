"""Skill imports connect only to the address that was checked and read only the files that
came with the skill, through the real routes.

Nothing in `skill_ingest` is stubbed. The outside world is a TLS server and a CONNECT
proxy on loopback, a fake resolver for the backend process, and the real `git`, which
resolves names on its own — that second lookup is what the guard has to take away.

For git, `127.0.0.1` stands in for a public server (the resolver judges it public here);
for httpx, `create_connection` maps a public address to the loopback server.
"""

import base64
import contextlib
import datetime
import http.server
import io
import json
import logging
import os
import select
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.routers import registry as registry_router
from app.services import aws_clients, public_fetch, registry_console
from app.services import skill_ingest as si
from app.skill_lab import runner as skill_lab_runner
from tests.conftest import set_default_resources
from tests.test_registry_reimport import FakeS3, _definition_from, _patch_reimport_aws, _record

LOOPBACK = "127.0.0.1"
DEAD = "127.0.0.9"  # judged public here, nobody listens
PRIVATE = "10.1.2.3"
PUBLIC = "93.184.216.34"
PUBLIC_TWO = "93.184.216.35"
SHA = "a" * 40

HOST = "git.example.test"  # .test never resolves, so git reaches it only when pinned
OTHER = "other.example.test"
REBIND = "rebind.localhost"  # git resolves *.localhost to loopback by itself
SKILL = "---\nname: guarded-skill\ndescription: d\n---\n# guarded\n"


def _sh(*args, cwd=None) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    for role in ("AUTHOR", "COMMITTER"):
        env |= {f"GIT_{role}_NAME": "t", f"GIT_{role}_EMAIL": "t@example.com"}
    return subprocess.run(
        args, cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    """(certificate, key) for every host name used here; its own CA."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "skill-guard-test")])
    now = datetime.datetime.now(datetime.UTC)
    names = [HOST, OTHER, REBIND, "github.com", "codeload.github.com"]
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(n) for n in names]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    root = tmp_path_factory.mktemp("tls")
    (root / "ca.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root / "key.pem").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    return root / "ca.pem", root / "key.pem"


@pytest.fixture(scope="module")
def repos(tmp_path_factory):
    """`o/r` on disk: a skill, an LFS-tracked file and a submodule on OTHER."""
    root = tmp_path_factory.mktemp("srv")
    repo = root / "o" / "r"
    repo.mkdir(parents=True)
    _sh("git", "init", "-q", cwd=repo)
    (repo / "SKILL.md").write_text(SKILL)
    (repo / "data.bin").write_text("version https://git-lfs.github.com/spec/v1\n")
    (repo / ".gitattributes").write_text("*.bin filter=lfs\n")
    (repo / ".gitmodules").write_text(
        f'[submodule "sub"]\n\tpath = sub\n\turl = https://{OTHER}/o/sub\n')
    _sh("git", "add", "-A", cwd=repo)
    _sh("git", "update-index", "--add", "--cacheinfo", f"160000,{SHA},sub", cwd=repo)
    _sh("git", "commit", "-qm", "init", cwd=repo)
    return root


class World:
    """The loopback server and proxy, and what they saw."""

    def __init__(self):
        self.requests: list[tuple[str, str, str | None]] = []  # host, path, Authorization
        self.headers: list[dict[str, str]] = []  # of each request
        self.delay = 0.0  # before each answer
        self.redirects: dict[str, str] = {}  # "host/path" prefix → where it moved
        self.bodies: dict[str, tuple[str, bytes]] = {}  # "host/path" → type, body
        self.private = False  # git asks for credentials
        self.connects: list[str] = []  # what the proxy was asked for
        self.proxy_login = False  # the proxy asks for credentials
        self.proxy_auth: list[str] = []  # and what it got
        self.dns: dict[str, list[list[str]]] = {}
        self.dialed: list[tuple[str, int]] = []  # by httpx

    def hosts(self) -> set[str]:
        return {host for host, _, _ in self.requests}

    def resolve(self, name: str, *answers: list[str]) -> None:
        """Each lookup takes the next answer; the last one repeats."""
        self.dns[name] = list(answers)

    def getaddrinfo(self, host, port, *args, **kwargs):
        try:
            answer = [socket.inet_ntoa(socket.inet_aton(host))]  # as the C library does
        except OSError:
            if ":" in host:
                answer = [host]
            elif host not in self.dns:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
            else:
                answers = self.dns[host]
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return [
            (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port))
            for a in answer
        ]


@pytest.fixture
def world(tls, repos, tmp_path, monkeypatch):
    seen = World()
    backend = os.path.join(_sh("git", "--exec-path"), "git-http-backend")

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive, as real servers do

        def do_GET(self):
            host = (self.headers["Host"] or "").split(":")[0]
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.requests.append((host, self.path, self.headers.get("Authorization")))
            seen.headers.append({k.lower(): v for k, v in self.headers.items()})
            time.sleep(seen.delay)
            for prefix, moved in seen.redirects.items():
                if f"{host}{self.path}".startswith(prefix):
                    # a renamed repository keeps the request's tail, a sign-in page does not
                    tail = "" if "sign-in" in moved else f"{host}{self.path}"[len(prefix):]
                    return self.answer(302, {"Location": moved + tail}, b"")
            if f"{host}{self.path}" in seen.bodies:
                kind, content = seen.bodies[f"{host}{self.path}"]
                return self.answer(200, {"Content-Type": kind}, content)
            if seen.private and not self.headers.get("Authorization"):
                return self.answer(401, {"WWW-Authenticate": 'Basic realm="t"'}, b"")
            path, _, query = self.path.partition("?")
            out = subprocess.run([backend], input=body, capture_output=True, env={
                "PATH": os.environ["PATH"], "GIT_PROJECT_ROOT": str(repos),
                "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path, "QUERY_STRING": query,
                "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                "GIT_CONFIG_VALUE_0": "*",
                "REQUEST_METHOD": self.command, "CONTENT_LENGTH": str(len(body)),
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "HTTP_CONTENT_ENCODING": self.headers.get("Content-Encoding", ""),
                "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            }).stdout
            head, _, content = out.partition(b"\r\n\r\n")
            headers = dict(line.split(": ", 1) for line in head.decode().splitlines())
            status = int(headers.pop("Status", "200").split()[0])
            return self.answer(status, headers, content)

        do_POST = do_GET

        def answer(self, status, headers, content):
            self.send_response(status)
            for name, value in {**headers, "Content-Length": str(len(content))}.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args):
            pass

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_CONNECT(self):
            seen.connects.append(self.path)
            if given := self.headers.get("Proxy-Authorization"):
                seen.proxy_auth.append(given)
            if seen.proxy_login:
                self.send_response(407)
                self.send_header("Proxy-Authenticate", 'Basic realm="p"')
                self.send_header("Content-Length", "0")
                return self.end_headers()
            upstream = real_connect(server.server_address[:2])
            self.send_response(200)
            self.end_headers()
            peers = {self.connection: upstream, upstream: self.connection}
            while ready := select.select(list(peers), [], [], 10)[0]:
                for side in ready:
                    data = side.recv(65536)
                    if not data:
                        return upstream.close()
                    peers[side].sendall(data)

        def log_message(self, *args):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*tls)

    class Server(http.server.ThreadingHTTPServer):
        def finish_request(self, request, address):  # handshake off the accept loop
            with context.wrap_socket(request, server_side=True) as secured:
                super().finish_request(secured, address)

        def handle_error(self, request, address):  # a client that refused the certificate
            pass

    real_connect = socket.create_connection
    server = Server((LOOPBACK, 0), Handler)
    proxy = http.server.ThreadingHTTPServer((LOOPBACK, 0), Proxy)
    seen.port = server.server_port
    seen.proxy = f"http://{LOOPBACK}:{proxy.server_port}"

    def dial(address, *args, **kwargs):
        if address[0].endswith((".test", ".com")):  # a name: looked up again, as the OS would
            address = seen.getaddrinfo(*address)[0][4]
        seen.dialed.append(tuple(address[:2]))
        if address[0] not in (PUBLIC, PUBLIC_TWO):
            raise ConnectionRefusedError("nobody listens there")
        return real_connect(server.server_address[:2], *args, **kwargs)

    real_judge = public_fetch.is_public_address
    monkeypatch.setattr(public_fetch, "is_public_address", lambda ip: (
        str(ip) in (LOOPBACK, DEAD) or real_judge(ip)))
    monkeypatch.setattr(socket, "getaddrinfo", seen.getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", dial)
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("GIT_"):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    seen.gitconfig = home / ".gitconfig"
    seen.netrc = home / ".netrc"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_SSL_CAINFO", str(tls[0]))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls[0]))
    threads = [threading.Thread(target=s.serve_forever, args=(0.02,), daemon=True)
               for s in (server, proxy)]
    for thread in threads:
        thread.start()
    yield seen
    for running in (server, proxy):
        running.shutdown()
        running.server_close()


def _inspect(client, url, kind="git", **source):
    return client.post("/api/registry/skills/inspect",
                       json={"source": {"kind": kind, "url": url, **source}})


def _imported(response) -> dict:
    assert response.status_code == 200, response.text
    [skill] = response.json()["skills"]
    assert skill["name"] == "guarded-skill"
    return skill


def _refused(response, *words) -> str:
    assert response.status_code == 422, response.text
    message = response.json()["message"]
    for word in words:
        assert word in message
    return message


# ── git, no proxy: pinned ──────────────────────────────────────────────────────


def test_git_connects_to_the_address_that_was_checked(client, world):
    world.resolve(HOST, [LOOPBACK])
    skill = _imported(_inspect(client, f"https://{HOST}:{world.port}/o/r"))
    assert skill["source"]["url"] == f"https://{HOST}:{world.port}/o/r"
    assert len(skill["source"]["commit"]) == 40


def test_git_does_not_follow_a_name_that_moves_inside_after_the_check(client, world):
    """DNS rebinding: public for the check, the internal server for git's own lookup."""
    world.resolve(REBIND, [DEAD])
    _refused(_inspect(client, f"https://{REBIND}:{world.port}/o/r"), "git clone failed")
    assert world.requests == []


def test_git_refuses_a_name_that_does_not_resolve(client, world):
    # git would have found the server by itself
    _refused(_inspect(client, f"https://{REBIND}:{world.port}/o/r"), "does not resolve")
    assert world.requests == []


@pytest.mark.parametrize("answer", [[PRIVATE], [LOOPBACK, PRIVATE], ["100.64.0.1"], ["fd00::1"]])
def test_git_refuses_any_non_public_answer(client, world, answer):
    world.resolve(HOST, answer)
    message = _refused(_inspect(client, f"https://{HOST}:{world.port}/o/r"), "non-public")
    assert not any(address in message for address in answer)
    assert world.requests == []


@pytest.mark.parametrize("version", ["2.36.9", "2.34.1", None])
def test_a_git_that_cannot_pin_is_refused_with_a_way_out(client, world, monkeypatch, version):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (True, version))
    world.resolve(HOST, [LOOPBACK])
    url = f"https://{HOST}:{world.port}/o/r"
    _refused(_inspect(client, url), "2.37", version or "unknown", ".zip")
    assert world.requests == []
    monkeypatch.setenv("HTTPS_PROXY", world.proxy)  # nothing to pin behind a proxy
    _imported(_inspect(client, url))


# ── git redirects ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("proxied", [False, True])
@pytest.mark.parametrize("to", [HOST, OTHER])
def test_git_follows_a_redirect_to_a_checked_address(client, world, monkeypatch, proxied, to):
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    else:
        world.resolve(HOST, [LOOPBACK])
        world.resolve(OTHER, [LOOPBACK])
    world.redirects[f"{HOST}/old/r"] = f"https://{to}:{world.port}/o/r"
    _imported(_inspect(client, f"https://{HOST}:{world.port}/old/r"))
    assert to in world.hosts()


@pytest.mark.parametrize("proxied", [False, True])
@pytest.mark.parametrize("moved,words", [
    ("https://inside.example.test:{port}/o/r", "non-public"),
    (f"https://{PRIVATE}/o/r", "non-public"),
    ("https://169.254.169.254/o/r", "non-public"),
    (f"http://{HOST}:{{port}}/o/r", "https"),
    (f"https://{HOST}:{{port}}/sign-in", "repository"),
])
def test_git_refuses_a_redirect_that_fails_the_check(
    client, world, monkeypatch, proxied, moved, words
):
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    world.resolve(HOST, [LOOPBACK])
    world.resolve("inside.example.test", [PRIVATE])
    world.redirects[f"{HOST}/old/r"] = moved.format(port=world.port)
    _refused(_inspect(client, f"https://{HOST}:{world.port}/old/r"), words)
    assert [path.split("?")[0] for _, path, _ in world.requests] == ["/old/r/info/refs"]
    assert set(world.connects) <= {f"{HOST}:{world.port}"}


def test_git_stops_a_redirect_loop(client, world):
    world.resolve(HOST, [LOOPBACK])
    world.redirects[f"{HOST}/old/r"] = f"https://{HOST}:{world.port}/old/r"
    _refused(_inspect(client, f"https://{HOST}:{world.port}/old/r"), "too many redirects")
    assert len(world.requests) == si._MAX_REDIRECTS + 1


def test_all_redirect_hops_share_one_time_limit(client, world, monkeypatch):
    monkeypatch.setattr(si, "_GIT_CLONE_TIMEOUT_S", 2)
    world.resolve(HOST, [LOOPBACK])
    world.delay = 0.5  # each hop alone is well within the limit
    world.redirects[f"{HOST}/old/r"] = f"https://{HOST}:{world.port}/old/r"
    _refused(_inspect(client, f"https://{HOST}:{world.port}/old/r"), "timed out")
    assert len(world.requests) < si._MAX_REDIRECTS


# ── git credentials ────────────────────────────────────────────────────────────


@pytest.mark.parametrize("proxied", [False, True])
@pytest.mark.parametrize("userinfo", ["", "u:s3cret@", "s3cret@"])
def test_git_credentials_stay_on_the_host_they_were_given_for(
    client, world, monkeypatch, proxied, userinfo
):
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    world.resolve(HOST, [LOOPBACK])
    world.resolve(OTHER, [LOOPBACK])
    world.private = True
    base = f"https://{userinfo}{HOST}:{world.port}"
    given = {} if userinfo else {"token": "s3cret"}
    world.redirects[f"{HOST}/renamed/r"] = f"https://{HOST}:{world.port}/o/r"
    world.redirects[f"{HOST}/moved/r"] = f"https://{OTHER}:{world.port}/o/r"

    _imported(_inspect(client, f"{base}/o/r", **given))
    _imported(_inspect(client, f"{base}/renamed/r", **given))

    world.requests.clear()
    message = _refused(_inspect(client, f"{base}/moved/r", **given), "access token")
    assert "s3cret" not in message
    assert OTHER in world.hosts()
    assert [auth for host, _, auth in world.requests if host == OTHER and auth] == []


@pytest.mark.parametrize("userinfo,login", [
    ("", "x-access-token:s3c/r@t"), ("u:s3c%2Fr%40t@", "u:s3c/r@t"), ("s3c%2Fr%40t@", "s3c/r@t:"),
], ids=["token", "user and password", "user only"])  # the id ends up in the environment
def test_credentials_reach_only_the_clone_and_only_through_its_environment(
    client, world, monkeypatch, userinfo, login
):
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    world.netrc.write_text(f"machine {HOST} login other password other\n")  # the given ones win
    world.netrc.chmod(0o600)
    ran, on_disk, real = [], [], subprocess.run

    def record(args, *rest, **kwargs):
        env = kwargs.get("env") or os.environ
        ran.append((" ".join(map(str, args)), any("s3c" in value for value in env.values())))
        done = real(args, *rest, **kwargs)
        if args[:2] == ["git", "clone"]:
            on_disk.extend(p.read_bytes() for p in Path(env["HOME"]).rglob("*") if p.is_file())
        return done

    monkeypatch.setattr(si.subprocess, "run", record)
    url = f"https://{userinfo}{HOST}:{world.port}/o/r"
    _imported(_inspect(client, url, **({} if userinfo else {"token": "s3c/r@t"})))
    assert {line.split()[1] for line, given in ran if given} == {"clone"}
    assert not any("s3c" in line for line, _ in ran)
    assert on_disk and not any(b"s3c" in content for content in on_disk)
    refused = _refused(_inspect(client, url.replace("/o/r", "/o/none"), **(
        {} if userinfo else {"token": "s3c/r@t"})), "git clone failed")
    assert "s3c" not in refused and "http.c" not in refused  # none of git's trace either
    sent = {auth for _, _, auth in world.requests if auth}
    assert [base64.b64decode(a.split()[1]).decode() for a in sent] == [login]


@pytest.mark.parametrize("userinfo", ["", "s3cret@"])
def test_git_credentials_stay_on_the_port_they_were_given_for(
    client, world, monkeypatch, userinfo
):
    monkeypatch.setenv("HTTPS_PROXY", world.proxy)  # it forwards any port to the server
    world.private = True
    world.redirects[f"{HOST}/moved/r"] = f"https://{HOST}:8443/o/r"
    given = {} if userinfo else {"token": "s3cret"}
    _refused(_inspect(client, f"https://{userinfo}{HOST}/moved/r", **given), "access token")
    assert f"{HOST}:8443" in world.connects
    assert [auth for _, path, auth in world.requests if path.startswith("/o/r") and auth] == []


@pytest.mark.parametrize("proxied", [False, True])
def test_a_token_cannot_move_the_clone_to_another_host(client, world, monkeypatch, proxied):
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    token = f"x@{REBIND}:{world.port}/?"
    _imported(_inspect(client, f"https://{HOST}:{world.port}/o/r", token=token))
    assert world.hosts() == {HOST}
    sent = {auth for _, _, auth in world.requests if auth}
    assert [base64.b64decode(a.split()[1]).decode() for a in sent] == [f"x-access-token:{token}"]


def test_a_private_repository_needs_a_token_not_the_servers_helper(client, world, tmp_path):
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    used = tmp_path / "helper-ran"
    world.gitconfig.write_text(
        f'[credential]\n\thelper = "!touch {used}; echo username=u; echo password=p; :"\n')
    _refused(_inspect(client, f"https://{HOST}:{world.port}/o/r"),
             "access token", "credential helper is not used")
    assert not used.exists()


@pytest.mark.parametrize("secret", [
    """a'b"c`d$HOME$(id)""", "%s%n%%41\\n\\", " a  b\t", "-n", "p#/@:?&=;|<>*!", "\u5bc6\u7801",
], ids=range(6))
@pytest.mark.parametrize("how", ["token", "url"])
def test_special_characters_reach_the_server_as_they_are(client, world, secret, how):
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    if how == "token":
        login, sent = "x-access-token", _inspect(
            client, f"https://{HOST}:{world.port}/o/r", token=secret)
    else:
        login, sent = secret, _inspect(
            client, f"https://{quote(secret, safe='')}:{quote(secret, safe='')}"
            f"@{HOST}:{world.port}/o/r")
    _imported(sent)
    got = {base64.b64decode(auth.split()[1]).decode() for _, _, auth in world.requests if auth}
    assert got == {f"{login}:{secret}"}


@pytest.mark.parametrize("userinfo,token", [
    ("", "s3c\nhost=x"), ("", "s3c\r"), ("", "s3c\0"), ("u:s3c%0Ahost%3Dx@", None),
    ("s3c%0Dx:p@", None), ("s3c%00@", None),
], ids=range(6))
def test_a_line_break_in_the_credentials_is_refused(client, world, userinfo, token):
    """It would end the value in what git reads from its helper."""
    world.resolve(HOST, [LOOPBACK])
    message = _refused(
        _inspect(client, f"https://{userinfo}{HOST}:{world.port}/o/r", token=token), "line break")
    assert "s3c" not in message and world.requests == []


def test_a_proxy_that_wants_a_login_does_not_get_the_credentials(client, world, monkeypatch):
    world.proxy_login = True
    monkeypatch.setenv("HTTPS_PROXY", world.proxy.replace("http://", "http://proxy-user@"))
    refused = _refused(_inspect(client, f"https://{HOST}/o/r", token="s3cret"))
    assert "could not read Password for 'http://***@" in refused  # it asked, and got none
    assert "s3cret" not in refused
    assert not any("s3cret" in base64.b64decode(a.split()[1]).decode() for a in world.proxy_auth)


def test_an_empty_password_is_sent(client, world):
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    _imported(_inspect(client, f"https://tok:@{HOST}:{world.port}/o/r"))
    assert base64.b64encode(b"tok:").decode() in {
        auth.split()[1] for _, _, auth in world.requests if auth}


@pytest.mark.parametrize("netrc,password", [
    (None, ""),
    (f"machine {OTHER} login tok password p\n", ""),
    (f"machine {HOST} login other password p\n", ""),
    (f"machine {HOST} login tok password p\n", "p"),
    (f"machine {HOST}\n  # password old\n  login tok\n  password p#/@%\n", "p#/@%"),
    (f'machine {HOST} login tok password "p \\" q"\n', 'p " q'),
    (f"machine {HOST} login other password x\nmachine {HOST} login tok password p\n", "p"),
    (f"machine {HOST} login tok password p\nmachine {HOST} login other password x\n", "p"),
    (f"machine {HOST} password p\n", "p"),
    (f"machine {OTHER} login tok password x\ndefault login tok password p\n", "p"),
])
def test_a_user_name_alone_gets_the_password_git_would_use(client, world, netrc, password):
    """`https://<token>@host/…`: git sends the name with the .netrc password of that login on
    that host, or with an empty one."""
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    if netrc:
        world.netrc.write_text(netrc)
        world.netrc.chmod(0o600)
    skill = _imported(_inspect(client, f"https://tok@{HOST}:{world.port}/o/r"))
    assert skill["source"]["url"] == f"https://{HOST}:{world.port}/o/r"
    sent = {auth for _, _, auth in world.requests if auth}
    assert [base64.b64decode(a.split()[1]).decode() for a in sent] == [f"tok:{password}"]


@pytest.mark.parametrize("user", ["", "u@"])
def test_netrc_still_works(client, world, user):
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    world.netrc.write_text(f"machine {HOST} login u password p\n")
    world.netrc.chmod(0o600)
    _imported(_inspect(client, f"https://{user}{HOST}:{world.port}/o/r"))


# ── git through a proxy ────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"])
def test_git_still_uses_an_environment_proxy(client, world, monkeypatch, name):
    """Including for a name only the proxy can resolve."""
    monkeypatch.setenv(name, world.proxy)
    monkeypatch.setenv("NO_PROXY", "localhost,notgit.example.test,example.com")
    _imported(_inspect(client, f"https://{HOST}/o/r"))
    assert set(world.connects) == {f"{HOST}:443"}


def test_git_stays_on_the_proxy_when_it_would_read_no_proxy_differently(
    client, world, monkeypatch
):
    monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    monkeypatch.setenv("NO_PROXY", REBIND)
    monkeypatch.setattr(si, "_bypasses_proxy", lambda host, no_proxy: False)
    _imported(_inspect(client, f"https://{REBIND}:{world.port}/o/r"))
    assert set(world.connects) == {f"{REBIND}:{world.port}"}


@pytest.mark.parametrize("where", ["env", "config"])
@pytest.mark.parametrize("proxy", [
    "http://", "http:///", "https://", "socks5://", "direct://", "http://u:s3cret@", "http://:8080",
    "http://?x", " ", "http://%20",
])
def test_a_proxy_without_a_host_is_refused(client, world, monkeypatch, where, proxy):
    """git takes most of these for "no proxy" and would connect directly, unpinned."""
    if where == "env":
        monkeypatch.setenv("HTTPS_PROXY", proxy)
    else:
        world.gitconfig.write_text(f'[http]\n\tproxy = "{proxy}"\n')
    refused = _inspect(client, f"https://{REBIND}:{world.port}/o/r")
    assert (refused.status_code, refused.json()["code"]) == (503, "registry.git_proxy_invalid")
    assert "s3cret" not in refused.text and "8080" not in refused.text
    assert world.requests == []


@pytest.mark.parametrize("prefix", ["", "http://", "http://u:pa%40ss@", "http://u:@"])
def test_the_usual_ways_to_write_a_proxy_still_work(client, world, monkeypatch, prefix):
    monkeypatch.setenv("HTTPS_PROXY", world.proxy.replace("http://", prefix))
    _imported(_inspect(client, f"https://{HOST}/o/r"))
    assert set(world.connects) == {f"{HOST}:443"}


@pytest.mark.parametrize("section", [
    "[http]", f'[http "https://{HOST}"]', '[http "https://*.example.test"]',
    '[remote "origin"]'])
def test_git_still_uses_a_configured_proxy(client, world, section):
    world.gitconfig.write_text(f"{section}\n\tproxy = {world.proxy}\n")
    _imported(_inspect(client, f"https://{HOST}/o/r"))
    assert set(world.connects) == {f"{HOST}:443"}


def test_the_proxy_is_looked_up_again_for_a_redirect(client, world):
    """`http.<url>.proxy` names one host; the other one is direct, so it is pinned."""
    world.gitconfig.write_text(f'[http "https://{HOST}"]\n\tproxy = {world.proxy}\n')
    world.resolve(OTHER, [LOOPBACK])
    world.redirects[f"{HOST}/old/r"] = f"https://{OTHER}:{world.port}/o/r"
    _imported(_inspect(client, f"https://{HOST}/old/r"))
    assert set(world.connects) == {f"{HOST}:443"}
    assert OTHER in world.hosts()


@pytest.mark.parametrize("env,config", [
    ({"NO_PROXY": HOST}, ""),
    ({"no_proxy": "localhost, .example.test"}, ""),
    ({"NO_PROXY": "EXAMPLE.TEST"}, ""),
    ({"NO_PROXY": "*"}, ""),
    ({"https_proxy": ""}, ""),  # lowercase wins, and empty means none
    ({}, "[http]\n\tproxy =\n"),
    ({}, f'[http "https://{HOST}:{{port}}"]\n\tproxy =\n'),
])
def test_a_host_outside_the_proxy_is_pinned(client, world, monkeypatch, env, config):
    monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    world.gitconfig.write_text(config.format(port=world.port))
    world.resolve(HOST, [LOOPBACK])
    _imported(_inspect(client, f"https://{HOST}:{world.port}/o/r"))  # only a pin gets there
    world.resolve(HOST, [PRIVATE])
    _refused(_inspect(client, f"https://{HOST}:{world.port}/o/r"), "non-public")
    del world.dns[HOST]
    _refused(_inspect(client, f"https://{HOST}:{world.port}/o/r"), "does not resolve")
    assert world.connects == []


@pytest.mark.parametrize("host", [
    PRIVATE, "169.254.169.254", "0x0a010203", "167838211", "10.66051", "10.1.2.3.",
    "[fd00::1]", "[::ffff:10.1.2.3]", "10.1.2.%33", "localhost", "x.internal",
    "inside.example.test",
])
def test_what_can_be_checked_behind_a_proxy_still_is(client, world, monkeypatch, host):
    monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    world.resolve("inside.example.test", [PRIVATE])
    _refused(_inspect(client, f"https://{host}/o/r"))
    assert world.connects == []


# ── the server's git configuration ─────────────────────────────────────────────


@pytest.mark.parametrize("how", ["env", "config", "home", "url"])
def test_a_custom_ca_still_works(client, world, monkeypatch, tls, how):
    world.resolve(HOST, [LOOPBACK])
    url = f"https://{HOST}:{world.port}/o/r"
    if how != "env":
        monkeypatch.delenv("GIT_SSL_CAINFO")
        _refused(_inspect(client, url), "git clone failed")  # not trusted by default
        path = tls[0]
        if how == "home":
            shutil.copy(tls[0], world.gitconfig.parent / "ca.pem")
            path = "~/ca.pem"
        section = f'[http "https://{HOST}:{world.port}"]' if how == "url" else "[http]"
        world.gitconfig.write_text(f"{section}\n\tsslCAInfo = {path}\n")
    _imported(_inspect(client, url))


def test_other_git_configuration_cannot_redirect_the_clone(client, world, monkeypatch, tmp_path):
    world.resolve(HOST, [LOOPBACK])
    ran = tmp_path / "filter-ran"
    world.gitconfig.write_text(
        f'[url "https://{REBIND}:{world.port}/"]\n\tinsteadOf = https://{HOST}:{world.port}/\n'
        f'[filter "lfs"]\n\tsmudge = "touch {ran}; cat"\n\trequired = true\n'
        "[submodule]\n\trecurse = true\n"
        f"[http]\n\tcurloptResolve = {HOST}:{world.port}:{DEAD}\n\tfollowRedirects = true\n"
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.https://{REBIND}:{world.port}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", f"https://{HOST}:{world.port}/")
    skill = _imported(_inspect(client, f"https://{HOST}:{world.port}/o/r"))
    assert world.hosts() == {HOST}  # neither the rewrite nor the submodule
    assert "data.bin" in skill["files"] and not ran.exists()  # the LFS pointer, as is


def test_the_servers_own_headers_and_cookies_are_not_sent(client, world, tmp_path):
    world.resolve(HOST, [LOOPBACK])
    jar = tmp_path / "jar"
    jar.write_text(f"{HOST}\tFALSE\t/\tFALSE\t0\tsession\ts3cret\n")
    world.gitconfig.write_text(
        f"[http]\n\textraHeader = X-Server-Secret: s3cret\n\tcookieFile = {jar}\n")
    _imported(_inspect(client, f"https://{HOST}:{world.port}/o/r"))
    assert world.headers
    assert not any("s3cret" in value for sent in world.headers for value in sent.values())


def test_reimport_is_pinned_too(client, world, monkeypatch):
    url = f"https://{REBIND}:{world.port}/o/r"
    s3 = FakeS3()
    captured = _patch_reimport_aws(
        monkeypatch, s3, _record({"kind": "git", "url": url}, name="guarded-skill"))
    monkeypatch.setattr(registry_console, "registry_control_client", lambda _ws: object())
    world.resolve(REBIND, [DEAD])
    refused = client.post("/api/registry/records/r1/reimport")
    assert refused.status_code == 422, refused.text
    assert world.requests == [] and s3.ops == []

    world.resolve(REBIND, [LOOPBACK])
    assert client.post("/api/registry/records/r1/reimport").status_code == 200
    assert len(_definition_from(captured)["source"]["commit"]) == 40


# ── url import and the archive download ────────────────────────────────────────


def test_url_connects_to_the_address_that_was_checked(client, world, monkeypatch):
    for name in ("HTTPS_PROXY", "all_proxy"):  # never used for a url import
        monkeypatch.setenv(name, world.proxy)
    world.resolve(HOST, [PUBLIC], [PRIVATE])  # a second lookup would lead inside
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    _imported(_inspect(client, f"https://{HOST}/SKILL.md", "url"))
    assert world.dialed == [(PUBLIC, 443)]
    assert world.hosts() == {HOST} and world.connects == []


def test_url_tries_the_next_checked_address(client, world):
    world.resolve(HOST, ["93.184.216.99", PUBLIC])
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    _imported(_inspect(client, f"https://{HOST}/SKILL.md", "url"))
    assert world.dialed == [("93.184.216.99", 443), (PUBLIC, 443)]


def test_url_checks_and_pins_every_redirect_hop(client, world):
    world.resolve(HOST, [PUBLIC], [PRIVATE])
    world.resolve(OTHER, [PUBLIC_TWO], [PRIVATE])
    world.redirects[f"{HOST}/latest"] = f"https://{OTHER}/SKILL.md"
    world.bodies[f"{OTHER}/SKILL.md"] = ("text/markdown", SKILL.encode())
    _imported(_inspect(client, f"https://{HOST}/latest", "url"))
    assert world.dialed == [(PUBLIC, 443), (PUBLIC_TWO, 443)]


@pytest.mark.parametrize("moved,words", [
    ("https://inside.example.test/x", "non-public"),
    ("https://169.254.169.254/latest", "non-public"),
    ("https://gone.example.test/x", "does not resolve"),
    (f"http://{HOST}/x", "https"),
    (f"https://{HOST}/latest", "redirect"),
])
def test_url_refuses_a_redirect_that_fails_the_check(client, world, moved, words):
    world.resolve(HOST, [PUBLIC])
    world.resolve("inside.example.test", [PRIVATE])
    world.redirects[f"{HOST}/latest"] = moved
    _refused(_inspect(client, f"https://{HOST}/latest", "url"), words)
    assert set(world.dialed) == {(PUBLIC, 443)}
    assert len(world.dialed) <= si._MAX_REDIRECTS + 1


def test_url_credentials_are_sent_but_not_repeated(client, world, caplog):
    caplog.set_level("DEBUG")
    world.resolve(HOST, [PUBLIC])
    world.resolve(OTHER, [PUBLIC])
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    world.bodies[f"{OTHER}/SKILL.md"] = ("text/markdown", SKILL.encode())
    world.redirects[f"{HOST}/moved"] = f"https://{OTHER}/SKILL.md"
    basic = "Basic " + base64.b64encode(b"u:s3c/ret").decode()
    skill = _imported(_inspect(client, f"https://u:s3c%2Fret@{HOST}/SKILL.md", "url"))
    assert skill["source"]["url"] == f"https://{HOST}/SKILL.md"
    assert skill["source"]["credentials_removed"] is True
    _imported(_inspect(client, f"https://u:s3c%2Fret@{HOST}/moved", "url"))
    assert [(host, auth) for host, _, auth in world.requests] == [
        (HOST, basic), (HOST, basic), (OTHER, None)]
    world.private = True
    failed = _refused(_inspect(client, f"https://u:s3c%2Fret@{HOST}/o/none", "url"), "404")
    assert "s3c" not in failed and "s3c" not in caplog.text
    # an unquoted "/" ends the host part, and "s3c" would be its port
    failed = _refused(_inspect(client, f"https://u:s3c/ret@{HOST}/SKILL.md", "url"))
    assert "s3c" not in failed and "s3c" not in caplog.text


@pytest.fixture
def registry(monkeypatch):
    """registry(source) → the registry holding one skill record with that source; its
    `saved` is what was last written."""

    class Registry:
        def __init__(self, source):
            self.s3 = FakeS3()
            self.saved = _patch_reimport_aws(
                monkeypatch, self.s3, _record(source, name="guarded-skill"))
            record = registry_console.reg.get_record(None, None, "r1")
            monkeypatch.setattr(registry_console, "registry_control_client", lambda _ws: object())
            monkeypatch.setattr(registry_console.reg, "list_records", lambda *a, **k: [record])
            monkeypatch.setattr(registry_console.reg, "find_record", lambda *a, **k: None)
            monkeypatch.setattr(  # answers with what was written, as the service does
                registry_console.reg, "wait_record_settled",
                lambda c, r, rid: {**record, "descriptors": self.saved["descriptors"]})

    return Registry


@pytest.mark.parametrize("userinfo,basic", [
    ("u:s3c%2Fret@", b"u:s3c/ret"), ("s3cret@", b"s3cret:"), (":s3cret@", b":s3cret")])
def test_a_password_in_a_url_is_used_once_and_kept_nowhere(
    client, world, registry, caplog, userinfo, basic
):
    caplog.set_level("DEBUG")
    records = registry({"kind": "inline"})
    world.resolve(HOST, [PUBLIC])
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    inspected = _inspect(client, f"https://{userinfo}{HOST}/SKILL.md", "url")
    clean = f"https://{HOST}/SKILL.md"
    assert inspected.status_code == 200, inspected.text
    assert [auth for _, _, auth in world.requests] == [
        "Basic " + base64.b64encode(basic).decode()]
    staging_id = inspected.json()["staging_id"]
    staged = repr(registry_router._staging[staging_id])
    imported = client.post("/api/registry/skills/import", json={
        "staging_id": staging_id, "selections": [{"index": 0}]})
    assert imported.json()["records"][0]["ok"], imported.text
    source = _definition_from(records.saved)["source"]
    assert (source["url"], source["credentials_removed"]) == (clean, True)
    for kept in (inspected.text, staged, imported.text, str(records.saved), caplog.text):
        assert "s3c" not in kept


# "：" and "℀" become ":" and "a/c" when normalized, so `urlparse` refuses them, and a lone
# bracket; httpx sends all of them.
ODD_PASSWORDS = [
    "s3c\uff1aret", "s3c\uff20ret", "s3c\uff0fret", "s3c\uff1fret", "s3c\uff03ret", "s3c\u2100ret",
    "[s3c]", "[s3c", "s3c]", "s3c@ret",
]


@pytest.fixture
def server(client):
    """The client as under uvicorn: an unhandled error is a 500, and its traceback is logged."""

    class Server:
        def post(self, path, **kwargs):
            try:
                return client.post(path, **kwargs)
            except Exception:
                logging.getLogger("uvicorn.error").exception("Exception in ASGI application")
                return httpx.Response(500, text="Internal Server Error")

    return Server()


@pytest.mark.parametrize("password", ODD_PASSWORDS, ids=range(len(ODD_PASSWORDS)))
@pytest.mark.parametrize("kind", ["url", "git"])
def test_an_unquoted_password_imports_and_is_logged_nowhere(
    server, client, world, registry, caplog, kind, password
):
    caplog.set_level("DEBUG")
    records = registry({"kind": "inline"})
    path = f"{HOST}/SKILL.md" if kind == "url" else f"{HOST}:{world.port}/o/r"
    world.resolve(HOST, [PUBLIC if kind == "url" else LOOPBACK])
    world.private = kind == "git"
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    inspected = _inspect(server, f"https://u:{password}@{path}", kind)
    assert "s3c" not in caplog.text
    assert inspected.status_code == 200, inspected.text
    assert {base64.b64decode(a.split()[1]).decode() for _, _, a in world.requests if a} == {
        f"u:{password}"}
    imported = client.post("/api/registry/skills/import", json={
        "staging_id": inspected.json()["staging_id"], "selections": [{"index": 0}]})
    assert imported.json()["records"][0]["ok"], imported.text
    assert _definition_from(records.saved)["source"]["url"] == f"https://{path}"
    for kept in (inspected.text, imported.text, str(records.saved), caplog.text):
        assert "s3c" not in kept


@pytest.mark.parametrize("with_git", [True, False])
@pytest.mark.parametrize("kind", ["url", "git"])
@pytest.mark.parametrize("host", [
    "[bad", "bad]", "ho\uff1ast.test", "\u2100.test", "host:s3c", "SURROGATE.test", "",
], ids=range(7))
def test_a_url_that_cannot_be_parsed_is_refused_without_its_password(
    server, world, monkeypatch, caplog, host, kind, with_git
):
    caplog.set_level("DEBUG")
    if not with_git:
        monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    body = json.dumps({"source": {"kind": kind, "url": f"https://u:s3c\uff1aret@{host}/o/r"}})
    body = body.replace("SURROGATE", "\\ud800")  # half a character: pytest cannot report one
    refused = server.post("/api/registry/skills/inspect", content=body,
                          headers={"Content-Type": "application/json"})
    # without git, a host that is not one of the known archive hosts gets the install hint
    assert refused.status_code in ((422,) if with_git or kind == "url" else (422, 503))
    assert "s3c" not in refused.text and "s3c" not in caplog.text
    assert world.requests == []


def test_an_archive_download_accepts_an_unquoted_password(server, world, monkeypatch, caplog):
    caplog.set_level("DEBUG")
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    world.resolve("github.com", [PUBLIC])
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr(f"r-{SHA}/SKILL.md", SKILL)
    world.bodies[f"github.com/o/r/archive/{SHA}.zip"] = ("application/zip", packed.getvalue())
    done = _inspect(server, "https://u:s3c\uff1aret@github.com/o/r", ref=SHA)
    assert "s3c" not in caplog.text
    assert _imported(done)["source"]["url"] == "https://github.com/o/r"
    assert "s3c" not in done.text


@pytest.mark.parametrize("kind", ["url", "git"])
def test_a_url_with_half_a_character_in_its_path_is_refused(server, world, caplog, kind):
    """httpx reports it with a UnicodeError, not as an invalid URL."""
    body = json.dumps({"source": {"kind": kind, "url": f"https://u:s3cret@{HOST}/o/r\ud800"}})
    refused = server.post("/api/registry/skills/inspect", content=body,
                          headers={"Content-Type": "application/json"})
    assert refused.status_code == 422, refused.text
    assert "s3cret" not in refused.text and "s3cret" not in caplog.text
    assert world.requests == []


@pytest.mark.parametrize("separator", ["%0B", "%0C", "%1C", "%1D", "%1E", "%C2%85", "%E2%80%A8"])
def test_a_user_name_does_not_get_into_an_error(client, world, caplog, separator):
    """`str.splitlines` splits at these; the user name is in git's trace, which is left out."""
    caplog.set_level("DEBUG")
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    failed = _refused(_inspect(
        client, f"https://first{separator}s3cret@{HOST}:{world.port}/o/none"), "git clone failed")
    assert any(auth for _, _, auth in world.requests)  # so it was in the trace
    assert "s3cret" not in failed and "s3cret" not in caplog.text


def test_reimport_without_the_password_says_so_and_changes_nothing(client, world, registry):
    records = registry(
        {"kind": "url", "url": f"https://{HOST}/SKILL.md", "credentials_removed": True})
    world.resolve(HOST, [PUBLIC])
    world.bodies[f"{HOST}/SKILL.md"] = ("text/html", b"<h1>Sign in</h1>")
    refused = client.post("/api/registry/records/r1/reimport")
    assert (refused.status_code, refused.json()["code"]) == (
        422, "registry.source_credentials_removed")
    assert ".zip" in refused.json()["message"]
    assert world.requests == [] and records.s3.ops == [] and records.saved == {}


def test_reimport_of_a_public_url_still_works(client, world, registry):
    records = registry({"kind": "url", "url": f"https://{HOST}/SKILL.md"})
    world.resolve(HOST, [PUBLIC])
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    for _ in range(2):
        assert client.post("/api/registry/records/r1/reimport").status_code == 200
        assert _definition_from(records.saved)["source"]["credentials_removed"] is False


@pytest.mark.parametrize("kind", ["url", "git"])
def test_a_password_stored_before_is_hidden_and_gone_after_a_reimport(
    client, world, registry, caplog, kind
):
    caplog.set_level("DEBUG")
    path = f"{HOST}/SKILL.md" if kind == "url" else f"{HOST}:{world.port}/o/r"
    records = registry({"kind": kind, "url": f"https://u:s3cret@{path}"})
    world.resolve(HOST, [PUBLIC if kind == "url" else LOOPBACK])
    world.private = kind == "git"
    world.bodies[f"{HOST}/SKILL.md"] = ("text/markdown", SKILL.encode())
    for read in ("/api/registry/records/r1", "/api/registry/records"):
        shown = client.get(read)
        assert shown.status_code == 200 and f"https://***@{path}" in shown.text
        assert "s3cret" not in shown.text

    done = client.post("/api/registry/records/r1/reimport")
    assert done.status_code == 200, done.text
    assert "Basic " + base64.b64encode(b"u:s3cret").decode() in {a for _, _, a in world.requests}
    assert _definition_from(records.saved)["source"]["url"] == f"https://{path}"
    assert not any("s3cret" in kept for kept in (done.text, str(records.saved), caplog.text))


def test_archive_download_is_pinned_and_keeps_the_token_on_its_host(client, world, monkeypatch):
    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    world.resolve("github.com", [PUBLIC], [PRIVATE])
    world.resolve("codeload.github.com", [PUBLIC], [PRIVATE])  # same address, other host
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr(f"r-{SHA}/SKILL.md", SKILL)
    world.redirects[f"github.com/o/r/archive/{SHA}"] = f"https://codeload.github.com/zip/{SHA}"
    world.bodies[f"codeload.github.com/zip/{SHA}.zip"] = ("application/zip", packed.getvalue())
    _imported(_inspect(client, "https://github.com/o/r", ref=SHA, token="s3cret"))
    assert world.dialed == [(PUBLIC, 443)] * 2
    assert [(host, auth) for host, _, auth in world.requests] == [
        ("github.com", "Bearer s3cret"), ("codeload.github.com", None)]


# ── links and special files ────────────────────────────────────────────────────

SECRET = "only-the-server-may-read-this"
MD = SKILL.replace("guarded-skill", "{}")


class Bucket:
    """S3 that keeps what was uploaded."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def upload_fileobj(self, file, bucket, key):
        self.objects[key] = file.read()

    def upload_file(self, path, bucket, key):
        self.objects[key] = Path(path).read_bytes()

    def delete_object(self, Bucket, Key):  # noqa: N803 (boto3 kwarg names)
        self.objects.pop(Key, None)

    def holds(self, text: str) -> bool:
        return any(text.encode() in body for body in self.objects.values())


@pytest.fixture
def outside(tmp_path):
    """A directory of the server that no import may read."""
    folder = tmp_path / "server"
    folder.mkdir()
    (folder / "secret.txt").write_text(SECRET)
    (folder / "SKILL.md").write_text(MD.format("outside-skill") + SECRET)
    return folder


@pytest.fixture
def bucket(monkeypatch):
    s3 = Bucket()
    set_default_resources({"artifacts_bucket": "bkt"})
    monkeypatch.setattr(aws_clients, "client", lambda *args, **kwargs: s3)
    return s3


@pytest.fixture
def staging(tmp_path, monkeypatch):
    """Where imports are staged; empty again once a refused one is over."""
    folder = tmp_path / "staging"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    registry_router._staging.clear()
    yield folder
    for sid in list(registry_router._staging):
        registry_router._drop_staging(sid)


@pytest.fixture
def publish(world, repos):
    """publish({path: text | Path (a link to it)}) → the URL of a repository with these."""
    world.resolve(HOST, [LOOPBACK])
    made = []

    def make(entries) -> str:
        repo = repos / "o" / f"made-{len(made)}"
        shutil.rmtree(repo, ignore_errors=True)
        made.append(repo)
        repo.mkdir()
        for rel, content in entries.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(content) if isinstance(content, Path) else path.write_text(content)
        _sh("git", "init", "-q", cwd=repo)
        _sh("git", "add", "-A", cwd=repo)
        _sh("git", "commit", "-qm", "init", cwd=repo)
        return f"https://{HOST}:{world.port}/o/{repo.name}"

    yield make
    for repo in made:
        shutil.rmtree(repo, ignore_errors=True)


def _attach(client, response, *indexes):
    """The create wizard's import of staged skills."""
    return client.post("/api/agent-skills/import", json={
        "staging_id": response.json()["staging_id"],
        "selections": [{"index": index} for index in indexes],
    })


LINKS = {
    "SKILL.md": lambda out: {"SKILL.md": out / "SKILL.md"},
    "notes.txt": lambda out: {"SKILL.md": SKILL, "notes.txt": out / "secret.txt"},
    "a/b/notes.txt": lambda out: {"SKILL.md": SKILL, "a/b/notes.txt": out / "secret.txt"},
    "relative.txt": lambda out: {
        "SKILL.md": SKILL, "relative.txt": Path("../" * 30 + str(out / "secret.txt")[1:])},
    "folder": lambda out: {"SKILL.md": SKILL, "folder": out},
    "first.txt": lambda out: {
        "SKILL.md": SKILL, "first.txt": Path("second"), "second": out / "secret.txt"},
    "loop": lambda out: {"SKILL.md": SKILL, "loop": Path("loop")},
    "gone": lambda out: {"SKILL.md": SKILL, "gone": out / "no-such-file"},
    "config": lambda out: {"SKILL.md": SKILL, "config": Path(".git/config")},
    "inside.txt": lambda out: {"SKILL.md": SKILL, "inside.txt": Path("SKILL.md")},
}


@pytest.mark.parametrize("entry", LINKS)
def test_a_link_in_a_skill_is_refused_and_its_target_never_read(
    client, publish, outside, bucket, staging, caplog, entry
):
    caplog.set_level("DEBUG")
    response = _inspect(client, publish(LINKS[entry](outside)))
    seen = [response.text]
    if response.status_code == 200:  # what an importer would get out of it
        seen.append(_attach(client, response, 0).text)
    assert SECRET not in "".join(seen) and SECRET not in caplog.text
    assert not bucket.holds(SECRET)
    _refused(response, f"'{entry}' is a symbolic link")
    assert bucket.objects == {} and list(staging.iterdir()) == []


def test_a_link_stops_only_the_skill_it_is_in(client, publish, outside, bucket, staging):
    response = _inspect(client, publish({
        "AGENTS.md": "a", "CLAUDE.md": Path("AGENTS.md"),  # common, and outside any skill
        "skills/good/SKILL.md": MD.format("good-skill"),
        "skills/linked/SKILL.md": outside / "SKILL.md",
        "skills/notes/SKILL.md": MD.format("notes-skill"),
        "skills/notes/n.txt": outside / "secret.txt",
    }))
    assert response.status_code == 200, response.text
    skills = response.json()["skills"]
    assert [(s["source"]["subdir"], s["valid"]) for s in skills] == [
        ("skills/good", True), ("skills/linked", False), ("skills/notes", False)]
    assert skills[1]["errors"] == ["'SKILL.md' is a symbolic link — refused"]
    assert (skills[1]["files"], skills[1]["skill_md_excerpt"]) == ([], "")

    attached = _attach(client, response, 0, 1, 2)
    assert [s["ok"] for s in attached.json()["skills"]] == [True, False, False]
    registered = client.post("/api/registry/skills/import", json={
        "staging_id": response.json()["staging_id"], "selections": [{"index": 2}]})
    assert "symbolic link" in registered.json()["records"][0]["error"]
    assert [key.rsplit("/", 2)[-2:] for key in bucket.objects] == [["good-skill", "SKILL.md"]]
    assert not any(SECRET in r.text for r in (response, attached, registered))


@pytest.mark.parametrize("subdir,ok", [
    ("skills/good", True), ("alias", True), ("loop", False), ("out", False),
    ("skills/good/out", False), ("alias/../../..", False), (".git", False), ("a\0b", False),
    ("loop/../out", False), ("loop/../up/server", False), ("up/server", False),
    ("skills/good/SKILL.md", False), ("/etc", False),
    ("./skills//good/", True), ("skills/good/../good", True),
])
def test_the_subdirectory_stays_in_the_repository(
    client, publish, outside, staging, subdir, ok
):
    url = publish({
        "skills/good/SKILL.md": SKILL, "alias": Path("skills/good"), "loop": Path("loop"),
        "out": outside, "up": outside.parent, "skills/other/SKILL.md": MD.format("other-skill"),
    })
    response = _inspect(client, url, subdir=subdir)
    assert SECRET not in response.text
    if ok:
        assert _imported(response)["source"]["subdir"] == "skills/good"
    else:
        _refused(response, "not found in the repository")


@pytest.fixture
def release_readers():
    """release_readers(fifo): whoever blocks on opening it gets an end of file after 5 s, so
    that code that would wait for a writer forever fails its test instead of hanging it."""
    done, threads = threading.Event(), []

    def watch(fifo):
        def run():
            while not done.wait(5):
                with contextlib.suppress(OSError):  # nobody reads it, or it is gone
                    os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        threads.append(threading.Thread(target=run, daemon=True))
        threads[-1].start()

    yield watch
    done.set()
    for thread in threads:
        thread.join()


@pytest.mark.parametrize("swap", ["link", "folder", "hard link", "fifo"])
def test_an_entry_replaced_after_the_check_is_not_read(
    client, publish, outside, bucket, staging, tmp_path, release_readers, swap
):
    response = _inspect(client, publish({"SKILL.md": SKILL, "docs/secret.txt": "harmless"}))
    [bundle] = registry_router._staging[response.json()["staging_id"]]["bundles"]
    docs = bundle.root / "docs"
    if swap == "folder":
        shutil.rmtree(docs)
        docs.symlink_to(outside)
    else:
        (docs / "secret.txt").unlink()
        if swap == "link":
            (docs / "secret.txt").symlink_to(outside / "secret.txt")
        elif swap == "hard link":
            os.link(outside / "secret.txt", docs / "secret.txt")
        else:
            os.mkfifo(docs / "secret.txt")
            release_readers(docs / "secret.txt")
    [skill] = _attach(client, response, 0).json()["skills"]
    assert not skill["ok"] and "refused" in skill["error"]
    with pytest.raises(si.SkillValidationError):
        skill_lab_runner.materialize_staged_skill(
            response.json()["staging_id"], 0, tmp_path / "lab")
    assert not bucket.holds(SECRET)
    assert not any(SECRET in p.read_text() for p in (tmp_path / "lab").rglob("*") if p.is_file())


def test_special_files_and_hard_links_are_not_listed(tmp_path, outside):
    """Neither git nor a zip can carry these; the listing refuses them all the same."""
    root = tmp_path / "skill"
    root.mkdir()
    (root / "SKILL.md").write_text(SKILL)
    os.mkfifo(root / "pipe")
    os.link(outside / "secret.txt", root / "hard.txt")
    assert si._plain_files(root, hard_links=False) == (
        ["SKILL.md"],
        ["'hard.txt' is a hard link — refused", "'pipe' is not a regular file — refused"])


def test_skill_lab_gets_the_staged_files_and_refuses_a_link(
    client, publish, outside, staging, tmp_path
):
    response = _inspect(client, publish({
        "a/SKILL.md": MD.format("good-skill"), "a/scripts/run.sh": "echo\n",
        "b/SKILL.md": MD.format("linked-skill"), "b/folder": outside}))
    sid = response.json()["staging_id"]
    folder, _ = skill_lab_runner.materialize_staged_skill(sid, 0, tmp_path / "lab")
    assert sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()) == [
        "SKILL.md", "scripts/run.sh"]
    with pytest.raises(si.SkillValidationError, match="symbolic link"):
        skill_lab_runner.materialize_staged_skill(sid, 1, tmp_path / "lab")


def test_reimport_refuses_a_link_before_touching_the_stored_files(
    client, publish, outside, staging, monkeypatch
):
    s3 = FakeS3(existing=["skills/guarded-skill/SKILL.md"])
    url = publish({"SKILL.md": SKILL, "notes.txt": outside / "secret.txt"})
    _patch_reimport_aws(monkeypatch, s3, _record({"kind": "git", "url": url}, name="guarded-skill"))
    monkeypatch.setattr(registry_console, "registry_control_client", lambda _ws: object())
    _refused(client.post("/api/registry/records/r1/reimport"), "'notes.txt' is a symbolic link")
    assert s3.ops == [] and list(staging.iterdir()) == []


def _zip_with_link(target: Path, folder: str = "") -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr(f"{folder}SKILL.md", SKILL)
        link = zipfile.ZipInfo(f"{folder}notes.txt")
        link.external_attr = 0o120777 << 16
        archive.writestr(link, str(target))
    return packed.getvalue()


def test_every_zip_path_refuses_a_link(client, world, outside, staging, monkeypatch):
    uploaded = client.post("/api/registry/skills/inspect", files={
        "file": ("s.zip", _zip_with_link(outside / "secret.txt"), "application/zip")})
    _refused(uploaded, "symlink")

    world.resolve(HOST, [PUBLIC])
    world.bodies[f"{HOST}/s.zip"] = ("application/zip", _zip_with_link(outside / "secret.txt"))
    _refused(_inspect(client, f"https://{HOST}/s.zip", "url"), "symlink")

    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
    world.resolve("github.com", [PUBLIC])
    world.bodies[f"github.com/o/r/archive/{SHA}.zip"] = (
        "application/zip", _zip_with_link(outside / "secret.txt", f"r-{SHA}/"))
    _refused(_inspect(client, "https://github.com/o/r", ref=SHA), "symlink")
    assert list(staging.iterdir()) == []


@pytest.mark.parametrize("name,shown", [
    (b"a\xff.txt", "a\\udcff.txt"), (b"d\xff/a.txt", "d\\udcff/a.txt"), (b"s\xff/SKILL.md", None),
])
def test_a_file_name_that_is_not_utf8_is_refused(client, publish, repos, staging, name, shown):
    """Git carries any bytes; a response could not name such a file."""
    url = publish({"good/SKILL.md": SKILL, **({"SKILL.md": SKILL} if shown else {})})
    repo = repos / "o" / url.rsplit("/", 1)[1]
    path = os.path.join(os.fsencode(repo), name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as file:
        file.write(SKILL)
    _sh("git", "add", "-A", cwd=repo)
    _sh("git", "commit", "-qm", "name", cwd=repo)
    response = _inspect(client, url)
    assert response.status_code == 200, response.text  # the other skill still imports
    [bad] = [s for s in response.json()["skills"] if not s["valid"]]
    where = shown or "s\\udcff"
    assert bad["errors"] == [f"'{where}' is not a valid UTF-8 name — refused"]
    shutil.rmtree(repo / "good")
    _sh("git", "add", "-A", cwd=repo)
    _sh("git", "commit", "-qm", "alone", cwd=repo)
    _refused(_inspect(client, url), "not a valid UTF-8 name")


@pytest.mark.parametrize("copies", [1, 2])
def test_a_zip_entry_name_that_is_not_utf8_is_refused(client, staging, copies):
    """A zip stores each name twice: before the data, and in the list at its end."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        archive.writestr("SKILL.md", SKILL)
        archive.writestr("é.txt", "x")
    data = packed.getvalue().replace("é".encode(), b"\xff\xfe", copies)
    _refused(client.post("/api/registry/skills/inspect", files={
        "file": ("s.zip", data, "application/zip")}), "not valid UTF-8")
    assert list(staging.iterdir()) == []


def test_the_git_directory_is_never_part_of_a_skill(client, publish, staging, monkeypatch):
    url = publish({"SKILL.md": SKILL})
    assert _imported(_inspect(client, url))["files"] == ["SKILL.md"]
    real = shutil.rmtree

    def keeps_git(path, *args, **kwargs):
        if Path(path).name == ".git":
            if kwargs.get("ignore_errors"):
                return
            raise PermissionError("busy")
        real(path, *args, **kwargs)

    monkeypatch.setattr(si.shutil, "rmtree", keeps_git)
    _refused(_inspect(client, url), "cannot remove its .git directory")
