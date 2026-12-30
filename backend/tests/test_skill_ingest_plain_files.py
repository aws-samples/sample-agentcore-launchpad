"""Skill imports take plain files only, through the real routes and the real `git`.

Nothing in `skill_ingest` is stubbed. The outside world is a TLS server on loopback and a
fake resolver for the backend process, which judges the server's names public. git is sent
to the loopback server by its own `http.curloptResolve`; for httpx, `create_connection`
maps the public address to it.
"""

import contextlib
import datetime
import http.server
import inspect
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import zipfile
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.core.config import REPO_ROOT
from app.deployer import zip_runtime
from app.routers import registry as registry_router
from app.services import aws_clients, registry_console
from app.services import skill_ingest as si
from app.services import workspace as workspace_mod
from app.skill_lab import runner as skill_lab_runner
from tests.conftest import set_default_resources
from tests.test_registry_reimport import FakeS3, _patch_reimport_aws, _record

LOOPBACK = "127.0.0.1"
PUBLIC = "93.184.216.34"
SHA = "a" * 40

HOST = "git.example.test"  # .test never resolves: nothing here can reach a real server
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
    names = [HOST, "github.com"]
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
    root = tmp_path_factory.mktemp("srv")
    (root / "o").mkdir()
    return root


class World:
    """The loopback server: what it answers besides repositories."""

    port: int
    bodies: dict[str, tuple[str, bytes]]  # "host/path" → type, body


@pytest.fixture
def world(tls, repos, tmp_path, monkeypatch):
    seen = World()
    seen.bodies = {}
    backend = os.path.join(_sh("git", "--exec-path"), "git-http-backend")

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # keep-alive, as real servers do

        def do_GET(self):
            host = (self.headers["Host"] or "").split(":")[0]
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if f"{host}{self.path}" in seen.bodies:
                kind, content = seen.bodies[f"{host}{self.path}"]
                return self.answer(200, {"Content-Type": kind}, content)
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
    seen.port = server.server_port

    def getaddrinfo(host, port, *args, **kwargs):
        if host == LOOPBACK:  # `dial`, below
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, port))]
        if host not in (HOST, "github.com"):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port or 0))]

    def dial(address, *args, **kwargs):
        if address[0] not in (HOST, "github.com"):
            raise ConnectionRefusedError("nobody listens there")
        return real_connect(server.server_address[:2], *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", dial)
    for name in list(os.environ):
        if name.lower().endswith("_proxy") or name.startswith("GIT_"):
            monkeypatch.delenv(name)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f'[http]\n\tcurloptResolve = "{HOST}:{seen.port}:{LOOPBACK}"\n')
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_SSL_CAINFO", str(tls[0]))
    monkeypatch.setenv("SSL_CERT_FILE", str(tls[0]))
    thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
    thread.start()
    yield seen
    server.shutdown()
    server.server_close()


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

    def get_paginator(self, _operation):
        return self

    def paginate(self, Bucket, Prefix):  # noqa: N803
        return [{"Contents": [{"Key": key, "Size": len(body)}
                              for key, body in self.objects.items() if key.startswith(Prefix)]}]

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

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

    world.bodies[f"{HOST}/s.zip"] = ("application/zip", _zip_with_link(outside / "secret.txt"))
    _refused(_inspect(client, f"https://{HOST}/s.zip", "url"), "symlink")

    monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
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


# ── what still works ───────────────────────────────────────────────────────────

FILES = {"SKILL.md": SKILL, "docs/a/notes.txt": "notes\n", "scripts/run.sh": "echo\n"}


def _zip(folder: str = "") -> bytes:
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w") as archive:
        for rel, text in FILES.items():
            archive.writestr(f"{folder}{rel}", text)
    return packed.getvalue()


@pytest.mark.parametrize("source", ["git", "archive", "url", "zip"])
def test_a_skill_of_plain_files_reaches_the_agent_package_from_every_source(
    client, world, publish, bucket, staging, monkeypatch, tmp_path, source
):
    if source == "git":
        response = _inspect(client, publish(FILES))
    elif source == "archive":
        monkeypatch.setattr(si, "git_available", lambda refresh=False: (False, None))
        world.bodies[f"github.com/o/r/archive/{SHA}.zip"] = ("application/zip", _zip(f"r-{SHA}/"))
        response = _inspect(client, "https://github.com/o/r", ref=SHA)
    elif source == "url":
        world.bodies[f"{HOST}/s.zip"] = ("application/zip", _zip())
        response = _inspect(client, f"https://{HOST}/s.zip", "url")
    else:
        response = client.post("/api/registry/skills/inspect", files={
            "file": ("s.zip", _zip(), "application/zip")})
    assert _imported(response)["files"] == sorted(FILES)

    [skill] = _attach(client, response, 0).json()["skills"]
    assert skill["ok"], skill
    zip_runtime.bundle_skill_paths_into(
        [skill["path"]], tmp_path / "pkg", lambda _line: None,
        workspace_mod.default_workspace_context())
    packed = tmp_path / "pkg" / "skills" / "guarded-skill"
    assert {p.relative_to(packed).as_posix(): p.read_text()
            for p in packed.rglob("*") if p.is_file()} == FILES
    assert list(staging.iterdir()) == []


@pytest.mark.parametrize("kind", ["git", "url"])
def test_reimport_of_plain_files_still_replaces_the_stored_ones(
    client, world, publish, bucket, staging, monkeypatch, kind
):
    bucket.objects = {f"skills/guarded-skill/{rel}": b"old" for rel in ("SKILL.md", "old.txt")}
    if kind == "git":
        url = publish(FILES)
    else:
        url = f"https://{HOST}/s.zip"
        world.bodies[f"{HOST}/s.zip"] = ("application/zip", _zip())
    _patch_reimport_aws(
        monkeypatch, bucket, _record({"kind": kind, "url": url}, name="guarded-skill"))
    monkeypatch.setattr(registry_console, "registry_control_client", lambda _ws: object())
    response = client.post("/api/registry/records/r1/reimport")
    assert response.status_code == 200, response.text
    assert bucket.objects == {
        f"skills/guarded-skill/{rel}": text.encode() for rel, text in FILES.items()}
    assert list(staging.iterdir()) == []


# ── a directory of the server (`bundle_from_dir`) ───────────────────────────────
# Provisioning scripts register Skills from a local directory: bundle_from_dir(path), then
# register_skill_bundle(bundle, workspace).

DEMO = REPO_ROOT / "vendor" / "skillopt" / "data" / "skilleval_demo"
PROVISIONED = {
    "expense-report-writer": registry_console.SKILLS_DIR / "expense-report-writer",
    "logtriage-one": DEMO / "logtriage_skill",
    "logtriage-two": DEMO / "logtriage_skill_v2",
    "home-safety-check": None,  # made below: every kind of content a directory can have
}


def _made_skill(folder: Path) -> Path:
    for rel, content in {
        "SKILL.md": MD.format("home-safety-check").encode() + "# 家庭安全\r\n".encode(),
        "references/规范/steps.md": "一、检查\n".encode(),
        "scripts/run.sh": b"#!/bin/sh\necho ok\n",
        "assets/picture.png": bytes(range(256)) * 300,
        "assets/empty.txt": b"",
        ".hidden": b"x",
    }.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_bytes(content)
    (folder / "scripts/run.sh").chmod(0o755)
    return folder


@pytest.mark.parametrize("hard_links", [False, True])
@pytest.mark.parametrize("name", PROVISIONED)
def test_a_local_directory_registers_with_the_same_bytes(
    bucket, monkeypatch, tmp_path, name, hard_links
):
    folder = PROVISIONED[name] or _made_skill(tmp_path / "made")
    on_disk = {p.relative_to(folder).as_posix(): p.read_bytes()
               for p in folder.rglob("*") if p.is_file()}
    if hard_links:
        linked = tmp_path / "linked"
        kept = tmp_path / "kept"
        shutil.copytree(folder, kept)  # not of the checkout: it may be another file system
        shutil.copytree(kept, linked, copy_function=os.link)
        os.link(linked / "SKILL.md", linked / "same.md")  # and within the directory
        on_disk["same.md"] = on_disk["SKILL.md"]
        folder = linked
    saved = _patch_reimport_aws(monkeypatch, bucket, {})
    monkeypatch.setattr(registry_console, "registry_control_client", lambda _ws: object())
    monkeypatch.setattr(registry_console.reg, "find_record", lambda *a, **k: None)

    bundle = si.bundle_from_dir(folder)
    try:
        registry_console.register_skill_bundle(
            bundle, workspace_mod.default_workspace_context(),
            name_override=name, description_override="d")
    finally:
        bundle.close()

    assert bucket.objects == {f"skills/{name}/{rel}": body for rel, body in on_disk.items()}
    skill = saved["descriptors"]["agentSkills"]
    assert skill["skillMd"]["inlineContent"] == (folder / "SKILL.md").read_text(encoding="utf-8")
    definition = json.loads(skill["skillDefinition"]["inlineContent"])
    assert definition["files"] == sorted(on_disk) and definition["source"]["kind"] == "sample"


def test_the_interface_provisioning_scripts_use_is_unchanged(tmp_path):
    assert str(inspect.signature(si.bundle_from_dir)) == "(path: pathlib.Path) -> " + (
        "app.services.skill_ingest.SkillBundle")
    folder = _made_skill(tmp_path / "made")
    bundle = si.bundle_from_dir(folder)
    assert (bundle.root, bundle.name, bundle.description) == (folder, "home-safety-check", "d")
    assert (bundle.version, bundle.source.kind) == ("0.1.0", "sample")
    bundle.close()
    assert folder.is_dir()  # the caller's directory, not a staged one


def test_a_link_in_a_local_directory_is_refused(tmp_path, outside):
    folder = _made_skill(tmp_path / "made")
    (folder / "notes.txt").symlink_to(outside / "secret.txt")
    bundle = si.bundle_from_dir(folder)
    assert "notes.txt" not in bundle.files
    with pytest.raises(si.SkillValidationError, match="'notes.txt' is a symbolic link"):
        si.validate_bundle(bundle)
