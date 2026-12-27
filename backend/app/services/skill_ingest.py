"""Skill ingestion pipeline — acquire skill bundles from diverse sources and
converge them into one ``SkillBundle`` abstraction the registry console uploads
to S3.

AWS Agent Registry stores skill definition and SKILL.md data in the
``agentSkillsDefinition`` descriptor; Launchpad's Registry adapter exposes the
stable ``skillDefinition`` / ``skillMd`` inline contract to this layer. The
multi-file bundle lives in ``s3://{artifacts_bucket}/skills/{name}/`` and the
deploy-time packager (``deployer/zip_runtime.py``) downloads the whole prefix.
This module is the producer side: every source resolves to a staging directory
and metadata, validated once, before ``registry_console.register_skill_bundle``
uploads the files and creates the record.

The acquirer seam (``bundle_from_*``) is designed so later sources — git shallow
clone, url fetch — plug in as new functions returning the same ``SkillBundle``;
only ``inline`` and ``zip`` are implemented here.
"""

import io
import ipaddress
import logging
import os
import re
import shutil
import socket
import stat
import subprocess
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Any, BinaryIO, Literal
from urllib.parse import quote, unquote, unquote_to_bytes

import httpx
import yaml

from app.core.errors import AppError
from app.services.public_fetch import PublicFetchError, resolve_public

_logger = logging.getLogger("launchpad.registry")

# Shared caps — the single source of truth for skill limits. The deploy-time
# consumer (deployer/zip_runtime.py) imports SKILL_BUNDLE_MAX_BYTES so producer
# and consumer never drift.
SKILL_MD_MAX_BYTES = 102_400  # Registry descriptor data cap
SKILL_BUNDLE_MAX_BYTES = 50 * 1024 * 1024  # per-skill S3 bundle cap
SKILL_FILE_COUNT_MAX = 200
# AWS parses the skillMd data server-side and rejects longer descriptions
# with a post-upload ValidationException (hit live 2026-07-12 on claude-api).
SKILL_DESCRIPTION_MAX_CHARS = 1024
SKILL_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,63}$")

_DEFAULT_VERSION = "0.1.0"
_CHUNK = 1024 * 1024
_EXCERPT_CHARS = 4000

# Repo-scale caps for the git-missing archive fallback: the downloaded archive
# is a WHOLE repository, not one skill bundle, so the per-bundle caps don't
# apply at extraction time (validate_bundle enforces them per skill afterwards,
# exactly like the git-clone path). Zip-bomb protection stays, just repo-sized.
_REPO_FILE_COUNT_MAX = 20_000
_REPO_MAX_BYTES = 500 * 1024 * 1024


class SkillValidationError(AppError):
    """A bundle failed validation (bad content, unsafe archive, oversize …).

    Subclasses AppError so it flows through the standard error envelope as a
    422; callers doing per-item import catch it to report failures individually.
    """

    def __init__(self, message: str, detail: Any = None):
        super().__init__("registry.skill_invalid", message, detail=detail, status_code=422)


class GitUnavailableError(AppError):
    """Raised when a git import needs the ``git`` CLI but it is not installed and
    the host has no archive-download fallback. Carries the install hint so the
    frontend can offer an auto-install action or show the manual command.
    """

    def __init__(self, host: str):
        install = git_install_info()
        super().__init__(
            "registry.git_unavailable",
            f"git is not installed on the server and '{host}' is not a known "
            f"archive-download host — install git to import from it ({install['hint']})",
            detail={"host": host, "install": install},
            status_code=503,
        )


class GitProxyConfigError(AppError):
    """The proxy git would use on this server names no host. The value is not shown: it
    may carry a password."""

    def __init__(self) -> None:
        super().__init__(
            "registry.git_proxy_invalid",
            "the server's git proxy setting has no host name — fix or remove http.proxy in its "
            "git configuration, or the HTTPS_PROXY / ALL_PROXY environment variable",
            status_code=503,
        )


class SourceCredentialsRemovedError(AppError):
    """Re-import of a skill whose URL needed a user name or password. Refused before any
    request: without them the server may answer with a sign-in page, which would replace
    the skill's files."""

    def __init__(self) -> None:
        super().__init__(
            "registry.source_credentials_removed",
            "this skill was imported from a URL with a user name or password. They were used "
            "for that download only and not stored, so it cannot be downloaded again. Replace "
            "its files with a .zip on its edit page, or import it again from the URL with "
            "them, under another name or after deleting this record",
            status_code=422,
        )


# Hosts whose HTTPS archive endpoint lets us import without the git CLI. Keep in
# sync with _archive_request below and the capabilities.fallback_hosts field.
GIT_ARCHIVE_HOSTS = ("github.com", "gitlab.com", "gitee.com", "bitbucket.org")

# Restricting to https keeps token handling and SSRF surface simple. Tests widen
# this to include file:// so a local repo fixture can exercise the clone path.
_ALLOWED_GIT_SCHEMES = ("https://",)

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

_GIT_CLONE_TIMEOUT_S = 60
# `http.curloptResolve`, which pins a clone to the checked address. An older git
# ignores the setting without an error, so the version is checked first.
_GIT_PIN_MIN_VERSION = (2, 37)
# Redirect hops one download may take, each checked like the first URL.
_MAX_REDIRECTS = 10
_GIT_INSTALL_TIMEOUT_S = 120
_STDERR_TAIL_CHARS = 2000


@dataclass
class SkillSource:
    """Provenance stamped into ``skillDefinition.inlineContent.source``."""

    # ``system``: a platform preset's published, content-addressed release
    # (``system-skills/<name>/<version>-<digest12>/``) — registered by the platform,
    # never uploaded through the member funnel
    kind: Literal["inline", "zip", "git", "url", "sample", "system"]
    url: str | None = None
    ref: str | None = None
    subdir: str | None = None
    imported_at: str = ""  # ISO8601 UTC, stamped at registration time
    # Full commit SHA the files actually came from. ``ref`` is what the operator
    # asked for and may be a branch, which moves; this is what they got. Skills
    # become deployable code, so without it there is no way to say which revision
    # a deployed agent is carrying. None on records imported before this existed.
    commit: str | None = None
    # A url import whose URL had a user name or password: ``url`` is stored without them, so
    # it cannot be downloaded again (:class:`SourceCredentialsRemovedError`).
    credentials_removed: bool = False


@dataclass
class SkillBundle:
    """A skill staged on local disk plus the metadata the registry needs.

    ``root`` holds ``SKILL.md`` at its top level (after any unwrapping) and any
    supporting files. The owning ``TemporaryDirectory`` is kept alive via
    ``_tmp`` so the staging directory survives between the inspect and import
    requests; ``close()`` releases it.
    """

    root: Path
    name: str
    description: str
    version: str
    files: list[str]  # POSIX-relative paths under root, sorted; plain files only
    skill_md: str
    source: SkillSource
    # Why the bundle cannot be imported: entries that are not plain files
    refused: list[str] = field(default_factory=list)
    _tmp: TemporaryDirectory | None = field(default=None, repr=False, compare=False)

    def close(self) -> None:
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None


def parse_frontmatter(markdown: str) -> dict[str, Any]:
    """Parse a leading ``---`` YAML frontmatter block; ``{}`` when absent/broken.

    Shared with registry_console (which re-exports it for backward compat).
    """
    if not markdown.startswith("---"):
        return {}
    try:
        _, frontmatter, _ = markdown.split("---", 2)
    except ValueError:
        return {}
    try:
        loaded = yaml.safe_load(frontmatter)
    except yaml.YAMLError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


# ---------- acquirers (return a bundle whose files are already on disk) ----------

def bundle_from_inline(skill_md: str) -> SkillBundle:
    """A single-file bundle from raw SKILL.md text (the legacy paste path)."""
    tmp = TemporaryDirectory(prefix="skill-inline-")
    root = Path(tmp.name)
    (root / "SKILL.md").write_text(skill_md, encoding="utf-8")
    return _bundle_from_dir(root, SkillSource(kind="inline"), tmp)


def bundle_from_dir(path: Path) -> SkillBundle:
    """A bundle over an existing on-disk skill directory (no copy, no tmp) —
    the vendored-sample seeding path (app/skill_lab/samples.py). The caller
    owns the directory's lifetime; registration only reads from it."""
    return _bundle_from_dir(path, SkillSource(kind="sample"), None)


def bundle_from_zip(data: bytes) -> SkillBundle:
    """Extract a zip bundle safely, unwrap a single top-level dir, and describe
    it. Raises SkillValidationError on any archive-safety violation (bad zip,
    absolute/traversal paths, symlinks, zip bomb, file-count overflow)."""
    tmp = TemporaryDirectory(prefix="skill-zip-")
    try:
        _extract_zip_safely(data, Path(tmp.name))
        root = _unwrap_single_top_dir(Path(tmp.name))
        return _bundle_from_dir(root, SkillSource(kind="zip"), tmp)
    except BaseException:
        tmp.cleanup()
        raise


def bundles_from_git(
    url: str,
    ref: str | None = None,
    subdir: str | None = None,
    token: str | None = None,
) -> list[SkillBundle]:
    """Acquire one or more skill bundles from an https git repository.

    When the ``git`` CLI is present, shallow-clones the repo (``--depth 1``,
    optional ``--branch ref``, ``GIT_TERMINAL_PROMPT=0``, 60s timeout) under the
    address checks of :func:`_git_clone`; an optional token reaches git through a
    private environment and is redacted from every error/log.
    When git is missing, falls back to downloading the host's HTTPS archive zip
    for the known hosts in :data:`GIT_ARCHIVE_HOSTS` (token via Authorization
    header); any other host raises :class:`GitUnavailableError`.

    The materialized tree is scanned (after applying ``subdir``) for every
    ``SKILL.md``; each hit becomes a bundle rooted at that file's directory, so a
    monorepo yields multiple bundles. All bundles share the one staging dir —
    only the first owns it, so ``close()`` on it tears down the whole tree once.
    """
    if not url or not str(url).startswith(_ALLOWED_GIT_SCHEMES):
        raise SkillValidationError("git import requires an https:// repository URL")
    tmp = TemporaryDirectory(prefix="skill-git-")
    try:
        available, _ = git_available()
        if available:
            commit = _git_clone(url, ref, token, Path(tmp.name))
            base = Path(tmp.name)
        else:
            base = _archive_fallback(url, ref, token, Path(tmp.name))
            commit = ref  # guaranteed to be a SHA by _archive_fallback
        return _scan_git_bundles(base, tmp, url, ref, subdir, commit)
    except BaseException:
        tmp.cleanup()
        raise


def bundle_from_url(url: str) -> SkillBundle:
    """Acquire a single skill bundle from a direct https URL.

    The body is downloaded with a 60s timeout and the per-skill 50MB cap (this
    is one skill bundle, not a repo). A zip response — detected by content-type,
    a ``.zip`` path, or the ``PK\\x03\\x04`` magic — goes through the same safe
    extractor as an upload; anything else is treated as raw ``SKILL.md`` text
    (utf-8; an undecodable body is rejected). The stored source is stamped
    ``kind="url"`` regardless of which branch produced the files, and never has the
    ``user:password@`` the URL was fetched with.
    """
    if not url or not url.startswith("https://"):
        raise SkillValidationError("url import requires an https:// URL")
    data, content_type = _fetch_url(url, max_bytes=SKILL_BUNDLE_MAX_BYTES)
    if _looks_like_zip(url, content_type, data):
        bundle = bundle_from_zip(data)  # per-skill caps apply (it IS one bundle)
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SkillValidationError(
                "URL body is neither a zip archive nor valid UTF-8 SKILL.md text"
            ) from exc
        bundle = bundle_from_inline(text)
    stored = _redact_url(url)
    bundle.source = SkillSource(kind="url", url=stored, credentials_removed=stored != url)
    return bundle


def bundle_from_source(source: dict[str, Any]) -> SkillBundle:
    """Reconstruct a single owned bundle from a stored ``skillDefinition.source``
    dict (reimport path). ``url`` sources fetch afresh; ``git`` sources re-clone
    and, because ``source.subdir`` pins the recorded skill's directory in a
    monorepo, resolve to exactly one bundle (the one rooted at that subdir)."""
    kind = source.get("kind")
    url = source.get("url") or ""
    if kind == "url":
        if source.get("credentials_removed"):
            raise SourceCredentialsRemovedError()
        return bundle_from_url(url)
    if kind == "git":
        subdir = source.get("subdir") or None
        bundles = bundles_from_git(url=url, ref=source.get("ref") or None, subdir=subdir)
        return _single_bundle(bundles, subdir)
    raise SkillValidationError(f"cannot reimport a '{kind}' source")


def _single_bundle(bundles: list[SkillBundle], subdir: str | None) -> SkillBundle:
    """Pick the one bundle a reimport expects. Zero → error (defensive; the
    scanner normally raises first). Several → the one rooted at the recorded
    subdir wins; staging-dir ownership is moved onto it so ``close()`` still
    tears the whole shared tree down exactly once."""
    if not bundles:
        raise SkillValidationError("no skill found at the recorded source")
    if len(bundles) == 1:
        return bundles[0]
    chosen = next((b for b in bundles if (b.source.subdir or None) == subdir), None)
    if chosen is None:
        for b in bundles:
            b.close()
        raise SkillValidationError(
            "recorded source resolves to multiple skills — cannot reimport unambiguously"
        )
    for b in bundles:  # transfer staging ownership onto the chosen bundle
        if b is not chosen and b._tmp is not None:
            chosen._tmp, b._tmp = b._tmp, None
    return chosen


def _looks_like_zip(url: str, content_type: str, data: bytes) -> bool:
    ct = (content_type or "").lower()
    if "application/zip" in ct or "application/x-zip" in ct:
        return True
    if _parse_url(url).path.lower().endswith(".zip"):
        return True
    return data[:4] == b"PK\x03\x04"


# ---------- validation ----------

def bundle_errors(bundle: SkillBundle) -> list[str]:
    """Content-level validation errors (empty list = valid). Used by inspect to
    report per-skill status; ``validate_bundle`` raises on the same set."""
    errors: list[str] = list(bundle.refused)
    skill_md_path = bundle.root / "SKILL.md"
    if skill_md_path.is_symlink() or not skill_md_path.is_file():
        if not errors:
            errors.append("missing SKILL.md at bundle root")
    else:
        md_bytes = skill_md_path.lstat().st_size
        if md_bytes > SKILL_MD_MAX_BYTES:
            errors.append(
                f"SKILL.md is {md_bytes} bytes — exceeds the {SKILL_MD_MAX_BYTES} byte limit"
            )
    if len(bundle.description) > SKILL_DESCRIPTION_MAX_CHARS:
        errors.append(
            f"frontmatter description is {len(bundle.description)} chars — AWS rejects "
            f"skillMd descriptions over {SKILL_DESCRIPTION_MAX_CHARS} chars"
        )
    if len(bundle.files) > SKILL_FILE_COUNT_MAX:
        errors.append(f"{len(bundle.files)} files — exceeds the {SKILL_FILE_COUNT_MAX} file limit")
    total = _dir_size(bundle.root)
    if total > SKILL_BUNDLE_MAX_BYTES:
        errors.append(f"bundle is {total} bytes — exceeds the {SKILL_BUNDLE_MAX_BYTES} byte limit")
    return errors


def validate_bundle(bundle: SkillBundle) -> None:
    """Raise SkillValidationError if the bundle is not importable."""
    errors = bundle_errors(bundle)
    if errors:
        raise SkillValidationError("; ".join(errors), detail=errors)


# ---------- internals ----------

def _bundle_from_dir(
    root: Path, source: SkillSource, tmp: TemporaryDirectory | None
) -> SkillBundle:
    # Our own directories (``sample``) may be hard-linked copies, e.g. of a release.
    hard_links = source.kind == "sample"
    files, refused = _plain_files(root, hard_links=hard_links)
    skill_md = ""
    if "SKILL.md" in files:
        with _open_plain_file(root, "SKILL.md", hard_links=hard_links) as file:
            skill_md = io.TextIOWrapper(file, encoding="utf-8", errors="replace").read()
    meta = parse_frontmatter(skill_md)
    return SkillBundle(
        root=root,
        name=str(meta.get("name", "") or "").strip(),
        description=str(meta.get("description", "") or "").strip(),
        version=str(meta.get("version", "") or "").strip() or _DEFAULT_VERSION,
        files=files,
        skill_md=skill_md,
        source=source,
        refused=refused,
        _tmp=tmp,
    )


# ---------- reading a bundle's files ----------
#
# The files come from a repository someone else controls, and their content is shown,
# stored and uploaded. A link in it could name any file the backend can read, so nothing
# here follows one: a bundle lists plain files only, a link or special file anywhere in it
# makes the skill unimportable (as in a zip upload), and every later read goes through
# `open_bundle_file`, which holds even if an entry is replaced after the check.

_REFUSED_SHOWN = 5
_BAD_NAME = "not a valid UTF-8 name"
_ZIP_BAD_NAME = "a zip entry has a name that is not valid UTF-8 — refused"


def _printable(name: str) -> str:
    """``name``, with the bytes of a file name that are not UTF-8 written as escapes: no JSON
    can carry them as they are."""
    return name.encode("utf-8", "backslashreplace").decode("utf-8")


def _not_plain(info: os.stat_result, hard_links: bool) -> str | None:
    """Why an entry is not a plain file of the bundle, or None when it is one."""
    if stat.S_ISLNK(info.st_mode):
        return "a symbolic link"
    if not stat.S_ISREG(info.st_mode):
        return "not a regular file"
    if info.st_nlink != 1 and not hard_links:
        return "a hard link"
    return None


def _plain_files(root: Path, *, hard_links: bool) -> tuple[list[str], list[str]]:
    """``(files, refused)``: the plain files under ``root``, POSIX-relative and sorted, and
    a message for each entry that is neither one nor a directory."""
    files: list[str] = []
    refused: list[str] = []
    for folder, dirs, names in os.walk(root):  # does not descend into linked directories
        for name in (*dirs, *names):
            path = Path(folder) / name
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                continue
            rel = path.relative_to(root).as_posix()
            problem = _not_plain(info, hard_links)
            shown = _printable(rel)
            if problem is None and shown != rel:
                problem = _BAD_NAME
            if problem is None:
                files.append(rel)
            else:
                refused.append(f"'{shown}' is {problem} — refused")
    refused.sort()
    if len(refused) > _REFUSED_SHOWN:
        more = len(refused) - _REFUSED_SHOWN
        refused = [*refused[:_REFUSED_SHOWN], f"… and {more} more links or special files"]
    return sorted(files), refused


def _open_plain_file(root: Path, rel: str, *, hard_links: bool) -> BinaryIO:
    """Open ``root/rel`` for reading, following no link from ``root`` down."""
    *folders, name = PurePosixPath(rel).parts
    try:
        folder_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for folder in folders:
                inner = os.open(
                    folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder_fd
                )
                os.close(folder_fd)
                folder_fd = inner
            # O_NONBLOCK: opening a FIFO would otherwise wait for a writer
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder_fd)
        finally:
            os.close(folder_fd)
    except OSError as exc:
        raise SkillValidationError(f"'{rel}' changed after it was checked — refused") from exc
    problem = _not_plain(os.fstat(fd), hard_links)
    if problem is not None:
        os.close(fd)
        raise SkillValidationError(f"'{rel}' is {problem} — refused")
    return os.fdopen(fd, "rb")


def open_bundle_file(bundle: SkillBundle, rel: str) -> BinaryIO:
    """The one way to read a bundle's file: opens ``rel`` (from ``bundle.files``) without
    following a link, or raises SkillValidationError."""
    return _open_plain_file(bundle.root, rel, hard_links=bundle.source.kind == "sample")


def copy_bundle(bundle: SkillBundle, dest: Path) -> None:
    """Copy the bundle's files into ``dest``, which must not exist yet."""
    dest.mkdir(parents=True)
    for rel in bundle.files:
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with open_bundle_file(bundle, rel) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
            os.fchmod(out.fileno(), stat.S_IMODE(os.fstat(src.fileno()).st_mode))


def _unwrap_single_top_dir(root: Path) -> Path:
    """Descend into a lone wrapper directory (e.g. GitHub archive ``repo-ref/``)
    when the root has no SKILL.md but its single top-level entry is a directory
    that does."""
    if (root / "SKILL.md").is_file():
        return root
    entries = list(root.iterdir())
    if len(entries) == 1 and entries[0].is_dir() and (entries[0] / "SKILL.md").is_file():
        return entries[0]
    return root


def _extract_zip_safely(
    data: bytes,
    dest: Path,
    *,
    max_files: int | None = None,
    max_bytes: int | None = None,
) -> None:
    """Extract every file entry into ``dest`` while enforcing archive safety:
    reject symlinks, absolute paths, and ``..`` traversal; cap file count; and
    abort mid-stream once actually-decompressed bytes exceed ``max_bytes``
    (defends against a zip bomb that lies about its declared sizes). Defaults
    are the per-skill bundle caps; the repo archive fallback passes repo-scale
    caps since per-skill limits are enforced later by validate_bundle."""
    if max_files is None:
        max_files = SKILL_FILE_COUNT_MAX
    if max_bytes is None:
        max_bytes = SKILL_BUNDLE_MAX_BYTES
    dest_root = dest.resolve()
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise SkillValidationError("uploaded file is not a valid zip archive") from exc
    except UnicodeDecodeError as exc:
        raise SkillValidationError(_ZIP_BAD_NAME) from exc

    total = 0
    count = 0
    with archive as zf:
        for info in zf.infolist():
            name = info.filename
            if _is_symlink(info):
                raise SkillValidationError(f"zip entry '{name}' is a symlink — refused")
            _reject_unsafe_name(name)
            if info.is_dir():
                continue
            target = (dest / name).resolve()
            if not _is_within(target, dest_root):
                raise SkillValidationError(f"zip entry '{name}' escapes the bundle root")
            count += 1
            if count > max_files:
                raise SkillValidationError(f"zip has more than {max_files} files")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                entry = zf.open(info)
            except UnicodeDecodeError as exc:  # the name is stored a second time here
                raise SkillValidationError(_ZIP_BAD_NAME) from exc
            with entry as src, open(target, "wb") as out:
                while True:
                    chunk = src.read(_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise SkillValidationError(
                            f"bundle exceeds the {max_bytes} byte uncompressed limit"
                        )
                    out.write(chunk)


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(info.external_attr >> 16)


def _reject_unsafe_name(name: str) -> None:
    norm = name.replace("\\", "/")
    if norm.startswith("/"):
        raise SkillValidationError(f"zip entry '{name}' uses an absolute path")
    if len(norm) >= 2 and norm[1] == ":":  # Windows drive letter (C:/...)
        raise SkillValidationError(f"zip entry '{name}' uses an absolute path")
    if ".." in PurePosixPath(norm).parts:
        raise SkillValidationError(f"zip entry '{name}' escapes the bundle root")


def _is_within(target: Path, root: Path) -> bool:
    return target == root or root in target.parents


def _dir_size(root: Path) -> int:
    sizes = (p.lstat() for p in root.rglob("*"))
    return sum(info.st_size for info in sizes if stat.S_ISREG(info.st_mode))


# ---------- git acquirer internals ----------

def _git_clone(url: str, ref: str | None, token: str | None, dst: Path) -> str | None:
    """Shallow-clone into ``dst`` (already an empty dir) and drop ``.git``.

    Returns the resolved commit SHA. It has to be read here: ``.git`` is removed at
    the end of this function, and that is the only place the SHA exists.

    git resolves and connects on its own, so checking the URL first is not enough:

    - **no proxy**: the host must resolve to public addresses only, and git is pinned
      to them (``http.curloptResolve``), so a DNS answer that changes after the check
      cannot reach inside;
    - **a proxy** (whatever git itself would use, see :func:`_git_proxy`): the proxy
      resolves the name and opens the connection, so **nothing can be pinned and where
      the clone connects is the proxy's decision**. What can be checked still is: https
      only, no non-public IP literal, no name this host resolves to a non-public
      address. A name this host cannot resolve is left to the proxy;
    - git follows no redirect. Each hop comes back here, is checked and pinned like the
      first URL, and gets the credentials only while the host and port stay the same;
    - the server's git configuration is not used, except its ``http.*`` connection
      settings (:func:`_git_http_settings`): a ``url.*.insteadOf`` would rewrite the
      checked URL, and an LFS filter would fetch from an address the repository names.

    Never prompts (``GIT_TERMINAL_PROMPT=0``); a non-zero exit or timeout raises
    SkillValidationError with the token redacted from the message."""
    deadline = time.monotonic() + _GIT_CLONE_TIMEOUT_S
    with TemporaryDirectory(prefix="skill-git-home-") as tmp:
        home = Path(tmp)
        if not url.startswith("https://"):  # file://, a tests-only scheme: no host to check
            _run_git_clone(url, "", ref, token, dst, home, {}, deadline)
        else:
            target = _parse_url(url)
            # quoted: a "/" or "@" in the token would otherwise end the credentials early
            userinfo = (
                f"x-access-token:{quote(token, safe='')}" if token
                else target.userinfo.decode("ascii")
            )
            if userinfo and ":" not in userinfo:  # often a token: https://<token>@host/…
                password = _netrc_password(target.raw_host.decode("ascii"), unquote(userinfo))
                userinfo += f":{quote(password, safe='')}"
            if re.search(r"[\r\n\0]", unquote(userinfo)):
                raise SkillValidationError(
                    "the user name, password or token has a line break or NUL character in it")
            for _ in range(_MAX_REDIRECTS + 1):
                settings = _checked_git_settings(target, home)
                location = _run_git_clone(
                    _git_url(target), userinfo, ref, token, dst, home, settings, deadline
                )
                if location is None:
                    break
                redirected = _redirected_repo(target, location)
                if (redirected.host, redirected.port) != (target.host, target.port):
                    userinfo = ""
                target = redirected
            else:
                raise SkillValidationError("git clone failed: too many redirects")
    commit = _git_head_sha(dst)
    try:
        shutil.rmtree(dst / ".git")  # never part of a skill, and it names the clone URL
    except OSError as exc:
        raise SkillValidationError("git clone failed: cannot remove its .git directory") from exc
    return commit


def _run_git_clone(
    clone_url: str,
    userinfo: str,
    ref: str | None,
    token: str | None,
    dst: Path,
    home: Path,
    settings: dict[str, str | None],
    deadline: float,
) -> str | None:
    """One ``git clone`` with ``settings`` as its only configuration. Returns None when
    it succeeded, or the ``Location`` it was redirected to; any other failure raises.
    ``userinfo`` (``user:password``, URL-quoted, or empty) stays out of the process
    arguments and off the disk: git gets it from its own environment."""
    # A private HOME (mode 0700) rather than GIT_CONFIG_GLOBAL: every git version honours it.
    config = _git_config_text("http", settings)
    (home / ".netrc").unlink(missing_ok=True)
    netrc = Path.home() / ".netrc"
    credentials: dict[str, str] = {}
    if userinfo:
        # git asks the helper only for this host and port: not for a proxy that wants a login.
        origin = "/".join(clone_url.split("/", 3)[:3])
        config += _git_config_text(f'credential "{origin}"', {"helper": _GIT_CREDENTIAL_HELPER})
        user, _, password = userinfo.partition(":")
        credentials = {
            "SKILL_GIT_USERNAME": os.fsdecode(unquote_to_bytes(user)),
            "SKILL_GIT_PASSWORD": os.fsdecode(unquote_to_bytes(password)),
        }
    elif netrc.is_file():  # only without credentials of the user's own: it would win
        (home / ".netrc").symlink_to(netrc)
    (home / ".gitconfig").write_text(config, encoding="utf-8")
    cmd = ["git", "clone", "--depth", "1", "--no-recurse-submodules"]
    if ref:
        cmd += ["--branch", ref]
    # '--' ends git option parsing so a crafted url can never be read as a git
    # option (url is https-validated already; ref is consumed as --branch's
    # value regardless of leading dashes — this is belt-and-suspenders).
    cmd += ["--", clone_url, str(dst)]
    env = {
        name: value for name, value in os.environ.items()
        # GIT_CONFIG*: more configuration. NO_PROXY: `settings` already decided.
        # GIT_TRACE*: would change the trace read below.
        if not name.startswith(("GIT_CONFIG", "GIT_TRACE")) and name.upper() != "NO_PROXY"
    }
    env |= {
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": clone_url.split(":", 1)[0],
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
        "LANGUAGE": "en",  # _GIT_AUTH_FAILURES are git's English messages
        # The only place git reports where a redirect it did not follow points to. To stderr
        # and not to a file: it has the user name, which may be a token.
        "GIT_TRACE_CURL": "2",
        "GIT_TRACE_CURL_NO_DATA": "1",
        **credentials,
    }
    try:
        # URL/ref remain single argv values and '--' terminates git option parsing.
        proc = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env,
            timeout=max(deadline - time.monotonic(), 0.1),
        )
    except subprocess.TimeoutExpired:
        raise SkillValidationError(
            f"git clone timed out after {_GIT_CLONE_TIMEOUT_S}s"
        ) from None
    if proc.returncode == 0:
        return None
    # Only "\n" ends a line of git's: `splitlines` also splits at characters a user name in
    # the trace may contain, and the rest of it would pass for a message.
    lines = proc.stderr.split("\n")
    location = _refused_redirect([line for line in lines if _GIT_TRACE_LINE.match(line)])
    if location:
        return location
    messages = "\n".join(line for line in lines if not _GIT_TRACE_LINE.match(line))
    detail = _redact((messages or proc.stdout or "").strip(), token)
    if any(sign in detail for sign in _GIT_AUTH_FAILURES):
        detail += (
            "\nA private repository needs an access token, which the Registry's git import "
            "takes; or upload the skill as a .zip. The server's git credential helper is not used."
        )
    raise SkillValidationError(f"git clone failed: {detail}")


def _netrc_password(host: str, login: str) -> str:
    """The password for a URL that names only a user, as git finds it: the first entry of the
    server's ``~/.netrc`` for this host *and* this login, else empty. (The ``netrc`` module
    keeps one login per host.)"""
    try:
        text = (Path.home() / ".netrc").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    text = re.sub(r"(?m)^\s*#.*$", "", text)
    words = iter(
        re.sub(r"\\(.)", r"\1", word[1:-1]) if word.startswith('"') else word
        for word in re.findall(r'"(?:\\.|[^"\\])*"|\S+', text)
    )
    entries: list[dict[str, str]] = [{}]
    for word in words:
        if word == "default" or (word == "machine" and next(words, "").lower() == host):
            entries.append({"login": login})  # an entry without a login fits any
        elif word == "machine":
            entries.append({})  # another host
        elif word in ("login", "password", "account") and (value := next(words, None)):
            if entries[-1]:
                entries[-1][word] = value
    return next(
        (e["password"] for e in entries if e.get("login") == login and "password" in e), "")


# Answers git with the credentials in git's own environment. Fixed text: it must never
# contain a value. `printf` is built into the shell, so they are in no process arguments.
_GIT_CREDENTIAL_HELPER = (
    """!f() { test "$1" = get && printf 'username=%s\\npassword=%s\\n' """
    """"$SKILL_GIT_USERNAME" "$SKILL_GIT_PASSWORD"; }; f"""
)

_GIT_AUTH_FAILURES = ("could not read Username", "could not read Password", "Authentication failed")


def _git_url(target: httpx.URL) -> str:
    """The clone URL rebuilt from its parsed parts, without credentials, so git cannot read
    another host out of it than the one that was checked."""
    return f"https://{target.netloc.decode('ascii')}{target.raw_path.decode('ascii')}"


def _checked_git_settings(target: httpx.URL, home: Path) -> dict[str, str | None]:
    """Check ``target`` and return the ``http.*`` settings that hold git to the result:
    pinned and past any proxy, or through the proxy and nothing else."""
    host = target.raw_host.decode("ascii")
    settings = _git_http_settings(_git_url(target), home)
    proxy = _git_proxy(settings.get("proxy"), host)
    addresses = _public_addresses(target, proxied=bool(proxy))
    if not proxy:
        version = git_available()[1] or "unknown"
        found = re.match(r"(\d+)\.(\d+)", version)
        if not found or (int(found[1]), int(found[2])) < _GIT_PIN_MIN_VERSION:
            raise SkillValidationError(
                "importing from git needs git {}.{} or newer on the server, to connect only "
                "to the address that was checked (found: {}). Upgrade git, or upload the "
                "skill as a .zip".format(*_GIT_PIN_MIN_VERSION, version)
            )
    settings |= {"proxy": proxy, "followredirects": "false"}
    # An IPv6 literal needs no lookup. Behind a proxy this only matters for socks4/socks5,
    # where the name is resolved on this side.
    if addresses and ":" not in host:
        pinned = ",".join(f"[{ip}]" if ":" in ip else ip for ip in addresses)
        settings["curloptresolve"] = f"{host}:{target.port or 443}:{pinned}"
    return settings


# Server-side settings a clone must not inherit: the two decided per hop, and the ones
# that would send the server's own credentials.
_GIT_HTTP_DROPPED = {
    "followredirects", "curloptresolve", "extraheader", "cookiefile", "savecookies",
}


def _git_http_settings(url: str, cwd: Path) -> dict[str, str | None]:
    """The server's ``http.*`` git settings as git resolves them for ``url`` (``http.<url>.*``
    and ``remote.origin.proxy`` included): proxy, custom CA, client certificate, TLS
    options. A value is None for a key written without one (git reads that as true)."""
    settings: dict[str, str | None] = {}
    # In git's order: a proxy set for the remote wins.
    for query in (["--get-urlmatch", "http", url], ["--get-regexp", r"^remote\.origin\.proxy"]):
        try:
            proc = subprocess.run(
                ["git", "config", "-z", *query],
                capture_output=True, text=True, timeout=10, cwd=cwd,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise SkillValidationError("cannot read the server's git configuration") from exc
        if proc.returncode not in (0, 1):  # 1 = nothing set
            _logger.warning("git config failed: %s", _redact(proc.stderr.strip(), None))
            raise SkillValidationError("cannot read the server's git configuration")
        for entry in filter(None, proc.stdout.split("\0")):
            name, has_value, value = entry.partition("\n")
            key = name.rsplit(".", 1)[-1].lower()
            if key not in _GIT_HTTP_DROPPED:
                # `~/ca.pem`: git would expand it against the private HOME
                settings[key] = os.path.expanduser(value) if has_value else None
    return settings


def _git_config_text(section: str, settings: dict[str, str | None]) -> str:
    lines = [f"[{section}]"]
    for key, value in settings.items():
        if value is None:
            lines.append(f"\t{key}")
            continue
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        lines.append(f'\t{key} = "{escaped}"')
    return "\n".join(lines) + "\n"


def _git_proxy(configured: str | None, host: str) -> str:
    """The proxy git would use for an https URL on ``host``, or "" for a direct connection.

    git's own order: the configured proxy, then the first of these variables that is set,
    where an empty value turns the proxy off. The caller writes the answer back as
    ``http.proxy``, so git does what was decided here even if it would have read
    ``NO_PROXY`` differently. Raises :class:`GitProxyConfigError` for a value that names
    no host."""
    proxy = configured
    for name in ("https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
        if proxy is None:
            proxy = os.environ.get(name)
    no_proxy = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
    if not proxy or _bypasses_proxy(host, no_proxy):
        return ""
    if not _names_a_host(proxy):
        # git takes `http://` or `direct://` for "no proxy": it would connect directly,
        # with nothing pinned.
        raise GitProxyConfigError()
    return proxy


def _names_a_host(proxy: str) -> bool:
    """Whether git finds a host in a proxy value (``[scheme://][user[:password]@]host[:port]``)."""
    authority = re.split(r"[/?#]", proxy.split("://", 1)[-1], maxsplit=1)[0]
    host = unquote(authority.split("@", 1)[-1])
    return re.fullmatch(r"(\[[^\]\s]+\]|[^:\s\x00-\x1f]+)(:\d*)?", host) is not None


def _bypasses_proxy(host: str, no_proxy: str) -> bool:
    """libcurl's ``NO_PROXY`` rules: ``*``, or a list of names (each covers its
    subdomains) and IP addresses or CIDR ranges (which only match an IP host). A list
    separated by spaces counts too: libcurl took it for years, recent ones no longer do."""
    if no_proxy == "*":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    for token in filter(None, re.split(r"[\s,]+", no_proxy.lower())):
        if address is None:
            name = token.removesuffix(".").removeprefix(".")
            if name and (host == name or host.endswith(f".{name}")):
                return True
            continue
        try:
            if address in ipaddress.ip_network(token, strict=False):
                return True
        except ValueError:
            continue
    return False


# "16:04:31.063066 http.c:889              <= Recv header: HTTP/1.1 302 Found"
_GIT_TRACE_LINE = re.compile(r"\d\d:\d\d:\d\d\.\d+ \S+:\d+ ")


def _refused_redirect(trace: list[str]) -> str | None:
    """The ``Location`` of the last response in the lines of a ``GIT_TRACE_CURL`` log, when
    that response was a redirect."""
    redirected, location = False, None
    for line in trace:
        _, found, header = line.partition("<= Recv header: ")
        if not found:
            continue
        if header.startswith("HTTP/"):  # the status line of a new response
            redirected = re.match(r"\S+ 30[12378]\b", header) is not None
            location = None
        elif redirected and header.lower().startswith("location:"):
            location = header.split(":", 1)[1].strip()
    return location


_GIT_DISCOVERY = "/info/refs?service=git-upload-pack"


def _redirected_repo(target: httpx.URL, location: str) -> httpx.URL:
    """The repository URL behind a redirected discovery request. Like git, accept only a
    redirect that keeps the request's tail: anything else is no repository."""
    asked = httpx.URL(_git_url(target).rstrip("/") + _GIT_DISCOVERY)
    try:
        moved = asked.join(location)
    except httpx.InvalidURL as exc:
        raise SkillValidationError("git clone failed: redirected to an invalid URL") from exc
    if moved.scheme != "https" or not _git_url(moved).endswith(_GIT_DISCOVERY):
        raise SkillValidationError(
            "git clone failed: the server redirected to something other than an https git "
            "repository (a sign-in page, for a private repository without an access token)"
        )
    return _parse_url(_git_url(moved).removesuffix(_GIT_DISCOVERY))


def _git_head_sha(repo: Path) -> str | None:
    """`git rev-parse HEAD` in a freshly cloned tree.

    Best-effort: a missing SHA degrades the record to ref-only provenance rather
    than failing an otherwise good import. Callers that need immutability check the
    result.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=10,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    sha = (proc.stdout or "").strip()
    return sha if proc.returncode == 0 and _COMMIT_SHA_RE.match(sha) else None


def _archive_fallback(url: str, ref: str | None, token: str | None, dst: Path) -> Path:
    """git-missing path: download the host archive zip and extract into ``dst``.
    Returns the tree root (the archive's single wrapper dir stripped). Raises
    GitUnavailableError for hosts without a known archive endpoint."""
    host, owner, repo = _parse_repo(url)
    if host not in GIT_ARCHIVE_HOSTS:
        raise GitUnavailableError(host)
    # A skill becomes deployable code, so its source has to be immutable. This
    # endpoint serves `…/zip/<ref>` and the only place a SHA could surface is the
    # wrapper directory name, which is `repo-<branch>` for a branch — so it can
    # only be immutable when the caller already named a commit. Checked after the
    # host check so an unsupported host still reports the more fundamental problem.
    if not (ref and _COMMIT_SHA_RE.match(ref)):
        raise SkillValidationError(
            "a git import must resolve to an immutable commit. Without the git CLI "
            "this host can only download an archive of a named ref "
            f"({ref or 'the default branch'}), which can move. Install git on the "
            "server (POST /api/registry/skills/capabilities/git-install), or pass a "
            "full 40-character commit SHA as the ref."
        )
    archive_url, headers = _archive_request(host, owner, repo, ref, token)
    # The archive is a WHOLE repo, so cap the download at repo scale too — using
    # the per-skill 50MB cap here would reject large monorepos before extraction
    # even though extraction allows repo scale (mirrors the per-skill/repo split).
    try:
        data = _download_archive(archive_url, headers, max_bytes=_REPO_MAX_BYTES)
    except SkillValidationError as exc:
        # HEAD.zip resolves the default branch reliably only on github; elsewhere
        # a missing ref is the likely cause of a download failure — say so.
        if ref is None and host != "github.com":
            raise SkillValidationError(
                f"{exc.message} — for {host} without the git CLI, specify a "
                "branch or tag (ref)"
            ) from exc
        raise
    _extract_zip_safely(data, dst, max_files=_REPO_FILE_COUNT_MAX, max_bytes=_REPO_MAX_BYTES)
    return _strip_wrapper_dir(dst)


def _scan_git_bundles(
    base: Path,
    tmp: TemporaryDirectory,
    url: str,
    ref: str | None,
    subdir: str | None,
    commit: str | None = None,
) -> list[SkillBundle]:
    """Find every SKILL.md under ``base`` (after applying ``subdir``) and build a
    bundle per hit. Only the first bundle owns ``tmp`` so the shared staging dir
    is cleaned up exactly once. Zero hits → SkillValidationError."""
    base_root = Path(os.path.realpath(base))
    scan_root = f"{base_root}{os.sep}"
    if subdir:
        missing = SkillValidationError(f"subdir '{subdir}' not found in the repository")
        # Resolved before the check, so a link that stays in the repository works and one
        # that leaves it does not. Strict: otherwise what follows a link loop is left as it
        # is, links included. OSError: a loop or no such path; ValueError: a NUL character.
        try:
            scan_root = os.path.realpath(os.path.join(base_root, subdir), strict=True) + os.sep
        except (OSError, ValueError) as exc:
            raise missing from exc
        if not scan_root.startswith(f"{base_root}{os.sep}"):
            raise missing
        if not os.path.isdir(scan_root):
            raise missing

    # A SKILL.md that is a link counts as a hit, so that its bundle can say why it is refused.
    hits = sorted(
        Path(folder) / "SKILL.md"
        for folder, _, names in os.walk(scan_root) if "SKILL.md" in names
    )
    if not hits:
        where = f" under '{subdir}'" if subdir else ""
        raise SkillValidationError(f"no SKILL.md found in the repository{where}")

    redacted_url = _redact_url(url)
    bundles: list[SkillBundle] = []
    for i, md_path in enumerate(hits):
        root = md_path.parent
        rel = root.relative_to(base_root).as_posix()
        shown = _printable(rel)
        source = SkillSource(
            kind="git",
            url=redacted_url,
            ref=ref,
            subdir=None if rel == "." else shown,
            commit=commit,
        )
        bundle = _bundle_from_dir(root, source, tmp if i == 0 else None)
        if shown != rel:
            bundle.refused.insert(0, f"'{shown}' is {_BAD_NAME} — refused")
        bundles.append(bundle)
    return bundles


def _strip_wrapper_dir(base: Path) -> Path:
    """A host archive wraps everything in a single ``repo-ref/`` dir; descend into
    it so subdir/scan see repo contents at top level."""
    entries = list(base.iterdir())
    if len(entries) == 1 and entries[0].is_dir():
        return entries[0]
    return base


def _parse_repo(url: str) -> tuple[str, str, str]:
    parsed = _parse_url(url)
    host = parsed.raw_host.decode("ascii")
    parts = [p for p in parsed.raw_path.decode("ascii").partition("?")[0].split("/") if p]
    if len(parts) < 2:
        raise SkillValidationError("cannot parse owner/repo from the git URL")
    owner, repo = parts[0], parts[1]
    if repo.endswith(".git"):
        repo = repo[:-4]
    return host, owner, repo


def _archive_request(
    host: str, owner: str, repo: str, ref: str | None, token: str | None
) -> tuple[str, dict[str, str]]:
    """Build the archive zip URL + headers per host. ``HEAD`` resolves to the
    default branch on every supported host."""
    r = ref or "HEAD"
    if host == "github.com":
        url = f"https://github.com/{owner}/{repo}/archive/{r}.zip"
    elif host in ("gitlab.com", "gitee.com"):
        url = f"https://{host}/{owner}/{repo}/-/archive/{r}/{repo}-{r}.zip"
    elif host == "bitbucket.org":
        url = f"https://bitbucket.org/{owner}/{repo}/get/{r}.zip"
    else:  # unreachable: _archive_fallback filters unknown hosts first
        raise GitUnavailableError(host)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    return url, headers


_BLOCKED_URL_HOSTS = ("localhost", "metadata.google.internal")


_URL_HOST_RE = re.compile(r"[a-z0-9_.:-]+")


def _parse_url(url: str) -> httpx.URL:
    """``url`` normalized (ASCII host, no trailing dot), refused unless its host is one
    every resolver, proxy and HTTP client reads the same way. For a URL that may have
    credentials, unlike ``urlparse``: that refuses some passwords and quotes them."""
    try:
        parsed = httpx.URL(url)
        host = parsed.raw_host.decode("ascii")
        if host.endswith("."):
            host = host.rstrip(".")
            parsed = parsed.copy_with(host=host)
    except (httpx.InvalidURL, UnicodeError) as exc:
        raise SkillValidationError("not a valid URL") from exc
    if not _URL_HOST_RE.fullmatch(host):
        raise SkillValidationError("the URL has no valid host")
    return parsed


def _public_addresses(url: httpx.URL, *, proxied: bool = False) -> list[str]:
    """SSRF guard for every skill download: the public addresses ``url``'s host resolves
    to, which the caller then connects to. Refuses anything but https, internal host
    names, and a host with ANY non-public address (loopback, RFC1918, CGNAT, link-local
    incl. the 169.254.169.254 cloud-metadata endpoint …, see ``public_fetch``). The host
    is *resolved*, so decimal/hex/IPv6 spellings of an address are judged too.

    A host that does not resolve is refused as well, unless ``proxied``: the proxy may
    know a name this host does not, and gets to decide (empty list)."""
    host = url.raw_host.decode("ascii")
    if url.scheme != "https":
        raise SkillValidationError("refusing to fetch a URL that is not https")
    if host in _BLOCKED_URL_HOSTS or host.endswith(".internal"):
        raise SkillValidationError(f"refusing to fetch from an internal host: {host}")
    try:
        # Looked up at call time, so a stubbed `socket.getaddrinfo` is honoured.
        return resolve_public(host, url.port or 443, socket.getaddrinfo)
    except PublicFetchError as exc:
        if exc.reason == "unresolvable":
            if proxied:
                return []
            raise SkillValidationError(f"host '{host}' does not resolve") from exc
        raise SkillValidationError(
            f"refusing to fetch from a non-public address (host '{host}')"
        ) from exc


class _PinnedTransport(httpx.BaseTransport):
    """Checks every request and connects it to an address that passed: the URL host is
    swapped for the IP, with the original Host header and TLS SNI / certificate name.
    httpx routes each redirect hop through the transport, so ``follow_redirects=True``
    stays safe (the github→codeload archive redirect still works), and drops the
    Authorization header itself when a hop leaves the host."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = _parse_url(str(request.url))
        addresses = _public_addresses(url)
        host = url.raw_host.decode("ascii")
        for address in addresses:
            pinned = httpx.Request(
                request.method,
                url.copy_with(host=address),
                headers=request.headers,  # carries the original Host
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": host},
            )
            try:
                return self._inner.handle_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if address == addresses[-1]:
                    raise
        raise httpx.ConnectError("no address")  # unreachable: there is at least one

    def close(self) -> None:
        self._inner.close()


def _stream_download(
    url: str, headers: dict[str, str], max_bytes: int
) -> tuple[bytes, str]:
    """Stream a GET with a 60s timeout, aborting once ``max_bytes`` bytes have
    arrived (streamed cap, not post-hoc). Every hop is checked and pinned by the
    transport; an explicit transport also keeps httpx off an environment proxy, which
    would connect past the pinned address. Returns (body, content-type)."""
    buf = bytearray()
    content_type = ""
    try:
        # `user:password@` moves to the auth argument, which httpx sends as it did from the
        # URL: its log lines and errors quote the URL.
        target = _parse_url(url)
        auth = httpx.BasicAuth(target.username, target.password) if target.userinfo else None
        target = target.copy_with(userinfo=b"")
        # No keep-alive: pooled by IP, a connection could serve another host's request.
        transport = _PinnedTransport(
            httpx.HTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))
        )
        with httpx.Client(
            timeout=60.0,
            follow_redirects=True,
            max_redirects=_MAX_REDIRECTS,
            transport=transport,
        ) as client, client.stream("GET", target, headers=headers, auth=auth) as resp:
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            for chunk in resp.iter_bytes(_CHUNK):
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise SkillValidationError(
                        f"download exceeds the {max_bytes} byte limit"
                    )
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        raise SkillValidationError(f"failed to download: {exc}") from exc
    return bytes(buf), content_type


def _download_archive(
    url: str, headers: dict[str, str], max_bytes: int = SKILL_BUNDLE_MAX_BYTES
) -> bytes:
    """Download a repo archive zip; content-type is irrelevant here (always a
    zip), so only the bytes are returned."""
    data, _ = _stream_download(url, headers, max_bytes)
    return data


def _fetch_url(url: str, max_bytes: int = SKILL_BUNDLE_MAX_BYTES) -> tuple[bytes, str]:
    """Downloader seam for the url acquirer — returns (body, content-type) so
    ``bundle_from_url`` can tell a zip archive from a raw SKILL.md."""
    return _stream_download(url, {}, max_bytes)


_USERINFO_RE = re.compile(r"://[^/\s@]+@")


def _redact(text: str, token: str | None) -> str:
    """Mask the injected token AND any ``scheme://user:pass@`` credentials that a
    user may have pasted into the URL field, so neither ends up in an error line
    (git usually masks the password itself, but not every version/host does)."""
    if not text:
        return text
    if token:
        text = text.replace(token, "***")
    return _USERINFO_RE.sub("://***@", text)


def _redact_url(url: str) -> str:
    """``url`` as it may be stored and shown: without its ``user:password@``."""
    return re.sub(r"^([^:/?#]+://)[^/?#]*@", r"\1", url)


def mask_url_credentials(url: str) -> str:
    """``url`` with ``***`` for its ``user:password``: shows that the stored value has one."""
    shown = _redact_url(url)
    return url if shown == url else shown.replace("://", "://***@", 1)


# ---------- git environment: probe, capabilities, install ----------

# Cached git probe; None until first probed. install_git() invalidates it after a
# successful install so the next capabilities read reflects the new binary.
_git_probe: dict[str, Any] | None = None

_PACKAGE_MANAGERS: tuple[tuple[str, list[str]], ...] = (
    ("apt-get", ["apt-get", "install", "-y", "git"]),
    ("dnf", ["dnf", "install", "-y", "git"]),
    ("yum", ["yum", "install", "-y", "git"]),
    ("apk", ["apk", "add", "git"]),
    ("brew", ["brew", "install", "git"]),
)


def git_available(refresh: bool = False) -> tuple[bool, str | None]:
    """(available, version) for the ``git`` CLI, memoized. ``version`` is the
    numeric part of ``git --version`` (e.g. ``"2.43.0"``) or None."""
    global _git_probe
    if _git_probe is None or refresh:
        path = shutil.which("git")
        version: str | None = None
        if path:
            try:
                # shutil.which supplies the executable; no command shell is involved.
                out = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
                    [path, "--version"], capture_output=True, text=True, timeout=10
                )
                raw = (out.stdout or "").strip()
                version = raw.replace("git version ", "").strip() or None
            except (OSError, subprocess.SubprocessError):
                version = None
        _git_probe = {"available": bool(path), "version": version}
    return _git_probe["available"], _git_probe["version"]


def invalidate_git_probe() -> None:
    global _git_probe
    _git_probe = None


def _detect_package_manager() -> tuple[str | None, list[str] | None]:
    for name, args in _PACKAGE_MANAGERS:
        if shutil.which(name):
            return name, args
    return None, None


def _has_root_or_sudo() -> bool:
    if getattr(os, "geteuid", lambda: 1)() == 0:
        return True
    if not shutil.which("sudo"):
        return False
    try:
        return subprocess.run(
            ["sudo", "-n", "true"], capture_output=True, timeout=10
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _install_hint(pm: str | None, needs_root: bool) -> str:
    if pm is None:
        return (
            "no supported package manager (apt-get/dnf/yum/apk/brew) found — "
            "install git manually: https://git-scm.com/downloads"
        )
    args = dict(_PACKAGE_MANAGERS)[pm]
    cmd = " ".join(args)
    return f"sudo {cmd}" if needs_root else cmd


def git_install_info() -> dict[str, Any]:
    """The ``install`` sub-object shared by capabilities and GitUnavailableError.
    ``auto_installable`` is true only when a package manager is present AND we
    have the privilege to use it (root, passwordless sudo, or brew which needs
    neither)."""
    pm, _ = _detect_package_manager()
    needs_root = pm not in (None, "brew")
    has_priv = _has_root_or_sudo() if needs_root else pm is not None
    return {
        "auto_installable": pm is not None and has_priv,
        "package_manager": pm,
        "hint": _install_hint(pm, needs_root),
    }


def git_capabilities() -> dict[str, Any]:
    available, version = git_available()
    return {
        "available": available,
        "version": version,
        "fallback_hosts": list(GIT_ARCHIVE_HOSTS),
        "install": git_install_info(),
    }


def install_git() -> dict[str, Any]:
    """Explicit, user-triggered best-effort install via the detected package
    manager (non-interactive, ``sudo -n`` when not root, 120s timeout). Never
    attempts when not auto_installable — returns the manual hint instead. On
    success invalidates the probe cache and returns the new version."""
    info = git_install_info()
    pm = info["package_manager"]
    if not info["auto_installable"]:
        _logger.info("git-install requested but not auto-installable (pm=%s)", pm)
        return {"ok": False, "hint": info["hint"], "package_manager": pm}

    args = dict(_PACKAGE_MANAGERS)[pm]
    is_root = getattr(os, "geteuid", lambda: 1)() == 0
    cmd = args if (pm == "brew" or is_root) else ["sudo", "-n", *args]
    _logger.info("git-install invoked: %s", " ".join(cmd))
    try:
        # cmd comes from the fixed package-manager table; no shell is involved.
        proc = subprocess.run(  # nosemgrep: dangerous-subprocess-use-audit
            cmd, capture_output=True, text=True, timeout=_GIT_INSTALL_TIMEOUT_S
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"install timed out after {_GIT_INSTALL_TIMEOUT_S}s",
                "hint": info["hint"]}
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc)[-_STDERR_TAIL_CHARS:], "hint": info["hint"]}

    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-_STDERR_TAIL_CHARS:]
        _logger.warning("git-install failed (rc=%s)", proc.returncode)
        return {"ok": False, "error": tail, "hint": info["hint"]}

    available, version = git_available(refresh=True)
    if not available:
        tail = (proc.stdout or "").strip()[-_STDERR_TAIL_CHARS:]
        return {"ok": False, "error": tail or "git still not found after install",
                "hint": info["hint"]}
    _logger.info("git-install succeeded: git %s", version)
    return {"ok": True, "git_version": version}
