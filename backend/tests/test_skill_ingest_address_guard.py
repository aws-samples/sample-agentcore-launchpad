"""Skill downloads connect only to the address that was checked, through the real routes.

Nothing in `skill_ingest` is stubbed. The outside world is a TLS server and a CONNECT
proxy on loopback, a fake resolver for the backend process, and the real `git`, which
resolves names on its own — that second lookup is what the guard has to take away.

For git, `127.0.0.1` stands in for a public server (the resolver judges it public here);
for httpx, `create_connection` maps a public address to the loopback server.
"""

import base64
import datetime
import http.server
import io
import os
import select
import shutil
import socket
import ssl
import subprocess
import threading
import time
import zipfile

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.services import public_fetch, registry_console
from app.services import skill_ingest as si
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
@pytest.mark.parametrize("embedded", [False, True])
def test_git_credentials_stay_on_the_host_they_were_given_for(
    client, world, monkeypatch, proxied, embedded
):
    if proxied:
        monkeypatch.setenv("HTTPS_PROXY", world.proxy)
    world.resolve(HOST, [LOOPBACK])
    world.resolve(OTHER, [LOOPBACK])
    world.private = True
    base = f"https://{'u:s3cret@' if embedded else ''}{HOST}:{world.port}"
    given = {} if embedded else {"token": "s3cret"}
    world.redirects[f"{HOST}/renamed/r"] = f"https://{HOST}:{world.port}/o/r"
    world.redirects[f"{HOST}/moved/r"] = f"https://{OTHER}:{world.port}/o/r"

    _imported(_inspect(client, f"{base}/o/r", **given))
    _imported(_inspect(client, f"{base}/renamed/r", **given))

    world.requests.clear()
    message = _refused(_inspect(client, f"{base}/moved/r", **given), "access token")
    assert "s3cret" not in message
    assert OTHER in world.hosts()
    assert [auth for host, _, auth in world.requests if host == OTHER and auth] == []


def test_git_credentials_stay_on_the_port_they_were_given_for(client, world, monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", world.proxy)  # it forwards any port to the server
    world.private = True
    world.redirects[f"{HOST}/moved/r"] = f"https://{HOST}:8443/o/r"
    _refused(_inspect(client, f"https://{HOST}/moved/r", token="s3cret"), "access token")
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


def test_netrc_still_works(client, world):
    world.resolve(HOST, [LOOPBACK])
    world.private = True
    world.netrc.write_text(f"machine {HOST} login u password p\n")
    world.netrc.chmod(0o600)
    _imported(_inspect(client, f"https://{HOST}:{world.port}/o/r"))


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
