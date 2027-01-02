"""Runs a vendored Skill Lab script: `python vendored_cli.py <script> [args…]`.

Also `python vendored_cli.py --unpack <archive> <directory>`, which it starts itself to read
an archive from a sandbox in a process of its own.

`runner` starts every vendored CLI that receives sandbox output through this file, in
the Skill Lab venv, and `tasksets` the validator. It replaces a few vendored functions as
their modules are imported (`_PATCHES`), so the vendored tree stays as it is and the result
does not depend on how strict the tar filter of the host's Python patch release is.
Standard library only: the venv has none of the backend's packages. The limits come from
the backend's settings through the environment (`runner.build_job_env`).

What a sandbox sends back is untrusted, and the vendored code goes on to read and write
in the directory it was extracted to. Only plain files and directories are accepted, up
to a number and a total size. Anything else refuses the whole archive before the first
file is written, and the task fails with the reason in its result row: leaving entries out
would score an incomplete output as if the agent had not produced them. The agent's reply,
token usage and transcript do not come from the archive and are kept.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import gzip
import importlib.abc
import importlib.machinery
import json
import os
import posixpath
import re
import resource
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unicodedata
import zlib
from collections.abc import Iterator
from typing import Any

MIB = 1024 * 1024
_NAMED_IN_ERROR = 5
# Bytes of tar headers, long names included: for one entry, and for each entry on average.
# `tarfile` turns them into objects that are many times larger.
_MAX_HEADER_BYTES = 64 * 1024
_HEADER_BYTES_PER_FILE = 2048
_MAX_NAME_BYTES, _MAX_NAME_PART_BYTES = 4096, 255  # what Linux takes
# For the process that reads an archive, whatever is in it. 200,000 entries, the most the
# setting allows, take about 110 MB.
_UNPACK_MEMORY_BYTES = 512 * MIB
_UNPACK_TIMEOUT_S = 900
# A reply is a model's answer: 256K characters are about 64,000 tokens. A row of
# results.json carries it, and up to 2,000 rows have to fit in one file.
MAX_REPLY_CHARS = 256 * 1024
_MAX_ERROR_CHARS = 16 * 1024
# The transcripts of all the tasks of a batch go to one file.
_MAX_TRANSCRIPTS_BYTES = 256 * MIB
MAX_GENERATED_BYTES = 32 * MIB

_extractall = tarfile.TarFile.extractall
_task = threading.local()  # what is known about the task this thread runs
_transcripts = threading.Lock()
_replies = threading.Lock()


def _limit(name: str) -> int:
    return int(os.environ[f"SKILL_LAB_{name}"])


# ── task ids ───────────────────────────────────────────────────────────────

# A task's id names its directory. These names in the same directory are the harness's own.
_OLD = ".agentcore-old"  # where the vendored runner keeps the previous directory of a task
_HARNESS_FILES = {
    f"{cli}_{what}.txt" for cli in ("claude", "codex") for what in ("raw", "trace_summary")
}
_NEW_ID = re.compile(r"[^\W_][\w.-]*")


def id_problem(task_id: str, *, new: bool = False) -> str | None:
    """Why a task cannot have this id, or None.

    An id a task set already has is refused only if running it does harm or cannot work.
    A new one is also limited to letters and digits of any script, `.`, `_` and `-`.
    """
    if task_id == "." or ".." in task_id or "/" in task_id or "\\" in task_id:
        return "must be filesystem-safe (not '.', no '/', '\\', or '..')"
    if any(unicodedata.category(char) in ("Cc", "Cs") for char in task_id):
        return "must not contain control characters"
    if task_id in _HARNESS_FILES or task_id.endswith(_OLD):
        return "is a name the evaluation uses itself"
    if len(task_id.encode()) + len(_OLD) > 255:
        return "is too long for a directory name"
    if new and not _NEW_ID.fullmatch(task_id):
        return "must start with a letter or digit and have only letters, digits, '.', '_' and '-'"
    return None


# ── the archive a sandbox sends back ───────────────────────────────────────


def _refused(reason: str) -> tarfile.ExtractError:
    return tarfile.ExtractError(f"the sandbox output was refused: {reason}")


def _refusal(member: tarfile.TarInfo) -> str | None:
    if member.name.startswith("/") or ".." in member.name.split("/"):
        return "unsafe name"
    name = os.fsencode(member.name)
    if len(name) > _MAX_NAME_BYTES or max(map(len, name.split(b"/"))) > _MAX_NAME_PART_BYTES:
        return "name too long"
    if member.issym() or member.islnk():
        return "link"
    return None if member.isreg() or member.isdir() else "special file"


def _require_space(needed: int, directory: str) -> None:
    reserve = _limit("MIN_FREE_DISK_MB")
    free = shutil.disk_usage(directory).free
    if free - needed < reserve * MIB:
        raise OSError(
            errno.ENOSPC,
            f"not enough free disk space on the backend host: {free // MIB} MB are free, and "
            f"{-(-needed // MIB)} MB more must leave {reserve} MB (skill_lab_min_free_disk_mb)",
        )


def extract_plain_files(
    self: tarfile.TarFile, path: Any = ".", members: Any = None, **_options: Any
) -> None:
    """`TarFile.extractall` for plain files and directories only, with the `data` filter.

    The entries are counted as they are listed, so an archive over a limit is not read to
    its end. A sparse file counts with its full size, and once for each part it has data in:
    a list of those is all in memory, and a small archive can have millions. A directory
    counts also when it has no entry and is only in the name of a file.
    """
    max_files, max_mb = _limit("MAX_OUTPUT_FILES"), _limit("MAX_OUTPUT_MB")
    accepted: list[tarfile.TarInfo] = []
    refused: list[str] = []
    directories: set[str] = {"", "."}
    count = total = 0
    for member in self if members is None else members:
        if self.pax_headers:
            # They apply to every later entry, and `tarfile` gives each a copy.
            raise _refused("it has headers for the whole archive")
        member.pax_headers = {}  # already applied to the entry, and large
        why = _refusal(member)
        count += max(1, len(member.sparse or ()))
        if why is None:
            path_in_archive = posixpath.normpath(member.name)
            if member.isdir():
                directories.add(path_in_archive)
            parent = posixpath.dirname(path_in_archive)
            while parent not in directories and count <= max_files:
                directories.add(parent)
                count += 1
                parent = posixpath.dirname(parent)
        if count > max_files:
            raise _refused(f"it has more than {max_files} files and directories")
        total += abs(member.size)
        if total > max_mb * MIB:
            raise _refused(f"its files are larger than {max_mb} MB in total")
        if why:
            refused.append(f"{member.name[:200]!r} ({why})")
        accepted.append(member)
    if refused:
        more = len(refused) - _NAMED_IN_ERROR
        raise _refused(
            "only plain files and directories are accepted, not "
            + ", ".join(refused[:_NAMED_IN_ERROR])
            + (f" and {more} more" if more > 0 else "")
        )
    _require_space(total, path)
    _extractall(self, path, accepted, filter="data")


class _BoundedTar:
    """The unpacked archive as `tarfile` reads it. The contents of a file are skipped while
    the entries are listed, so what is read until then is headers."""

    def __init__(self, unpacked: gzip.GzipFile) -> None:
        self._unpacked = unpacked
        self._headers = _MAX_HEADER_BYTES + _limit("MAX_OUTPUT_FILES") * _HEADER_BYTES_PER_FILE
        self._end = _limit("MAX_OUTPUT_MB") * MIB + self._headers
        self.listing = True
        self.entry_starts()
        self.tell = unpacked.tell

    def entry_starts(self) -> None:
        self._entry = _MAX_HEADER_BYTES

    def read(self, size: int) -> bytes:
        if self.listing:
            self._headers -= size
            self._entry -= size
        if min(self._headers, self._entry) < 0 or self.tell() + size > self._end:
            raise _refused("its headers are too large")
        return self._unpacked.read(size)

    def seek(self, position: int) -> int:
        if position > self._end:
            raise _refused(f"it unpacks to more than {_limit('MAX_OUTPUT_MB')} MB")
        return self._unpacked.seek(position)


def _chunks(body: Any, max_mb: int, what: str) -> Iterator[bytes]:
    size = 0
    while chunk := body.read(MIB):
        size += len(chunk)
        if size > max_mb * MIB:
            raise _refused(f"{what} is larger than {max_mb} MB")
        yield chunk


@contextlib.contextmanager
def _one_at_a_time(directory: str) -> Iterator[None]:
    """One archive at a time on this host, over all jobs: each is measured against the free
    space that is really left."""
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        os.close(lock)


def _receive(answer: dict[str, Any], work_dir: str) -> None:
    """Replaces `_extract_tar_over_work_dir`, which takes the archive as bytes in memory."""
    max_mb, staging_root = _limit("MAX_OUTPUT_MB"), os.environ["SKILL_LAB_STAGING_DIR"]
    os.makedirs(staging_root, exist_ok=True)
    with (
        _one_at_a_time(os.path.dirname(os.path.dirname(staging_root))),
        tempfile.TemporaryDirectory(dir=staging_root) as staging,
    ):
        size = int(answer.get("ContentLength") or 0)
        if size > max_mb * MIB:
            raise _refused(f"its archive is larger than {max_mb} MB")
        _require_space(size, staging)
        tree = os.path.join(staging, "tree")
        os.mkdir(tree)
        archive = os.path.join(staging, "out.tar.gz")
        with open(archive, "wb") as packed:
            for chunk in _chunks(answer["Body"], max_mb, "its archive"):
                packed.write(chunk)
        _unpack_apart(archive, tree)
        extracted = os.path.join(tree, "work")
        if not os.path.isdir(extracted):
            raise _refused("its archive is missing the 'work' root directory")
        old = work_dir.rstrip(os.sep) + _OLD
        if os.path.exists(old):
            shutil.rmtree(old)
        os.rename(work_dir, old)
        try:
            shutil.move(extracted, work_dir)
        except Exception:
            os.rename(old, work_dir)
            raise
        shutil.rmtree(old, ignore_errors=True)


def _unpack_apart(archive: str, tree: str) -> None:
    """Unpack in a process of its own, with a limit on its memory: the other tasks of this
    process and the backend are not affected by what an archive makes `tarfile` do."""
    try:
        done = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--unpack", archive, tree],
            stdout=subprocess.PIPE, timeout=_UNPACK_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise _refused("it takes too long to unpack") from None
    if done.returncode == 0:
        return
    try:
        problem = json.loads(done.stdout)
    except ValueError:  # it was killed
        raise _refused("it could not be unpacked") from None
    if problem["no_space"]:
        raise OSError(errno.ENOSPC, problem["reason"])
    raise tarfile.ExtractError(problem["reason"])


def _unpack(archive: str, tree: str) -> int:
    """The body of that process. Says on stdout what is wrong, without a path of the host."""
    resource.setrlimit(resource.RLIMIT_AS, (_UNPACK_MEMORY_BYTES, _UNPACK_MEMORY_BYTES))
    no_space = False
    try:
        with gzip.open(archive) as unpacked:
            reader = _BoundedTar(unpacked)  # type: ignore[arg-type]
            with tarfile.open(fileobj=reader, mode="r:") as tar:  # type: ignore[call-overload]
                extract_plain_files(tar, tree, _listed(tar, reader))
        return 0
    except tarfile.ExtractError as exc:
        reason = str(exc)
    except MemoryError:
        reason = str(_refused("it takes too much memory to read"))
    except (tarfile.TarError, gzip.BadGzipFile, EOFError, zlib.error, ValueError) as exc:
        reason = str(_refused(f"its archive cannot be read ({type(exc).__name__})"))
    except OSError as exc:
        no_space = exc.errno == errno.ENOSPC
        reason = exc.strerror if no_space else str(
            _refused(f"it could not be unpacked ({exc.strerror})"))
    print(json.dumps({"no_space": no_space, "reason": reason}))
    return 1


def _listed(tar: tarfile.TarFile, reader: _BoundedTar) -> Iterator[tarfile.TarInfo]:
    for member in tar:
        yield member
        reader.entry_starts()
    reader.listing = False


# ── the reply ──────────────────────────────────────────────────────────────


def _text(value: Any, max_chars: int | None = None) -> str:
    """`value` as text that can be written as UTF-8, its middle left out if it is too long."""
    text = str(value or "").encode("utf-8", "replace").decode("utf-8")
    if max_chars is None or len(text) <= max_chars:
        return text
    half = max_chars // 2
    return f"{text[:half]}\n…[{len(text) - 2 * half} characters left out]…\n{text[-half:]}"


def _fetch_json(s3: Any, bucket: str, key: str) -> dict[str, Any]:
    """Replaces the function of the same name, which reads the object whatever its size.

    The caller asks again until its deadline when this raises. An object that is there but
    cannot be used will not get better, so it is returned as the error of the run.
    """
    body = s3.get_object(Bucket=bucket, Key=key)["Body"]
    name = key.rsplit("/", 1)[-1]
    try:
        data = b"".join(_chunks(body, _limit("MAX_REPLY_MB"), name))
        with _replies:  # JSON can be 25 times as large in memory: one at a time
            reply = json.loads(data)
            if not isinstance(reply, dict):
                raise ValueError("not an object")
            if name == "result.json":
                reply = _task.reply = {
                    "response": _text(reply.get("response"), MAX_REPLY_CHARS),
                    "raw": _text(reply.get("raw")),
                    "error": _text(reply.get("error"), _MAX_ERROR_CHARS),
                }
            return reply
    except tarfile.ExtractError as exc:
        return {"error": str(exc)}
    except (ValueError, RecursionError):
        return {"error": str(_refused(f"{name} is not a JSON object"))}


class _S3:
    """The runner's S3 client. It calls `.read()` on the body of the archive; that returns
    the answer unread here, and `_receive` writes it to disk."""

    class _Unread:
        def __init__(self, answer: dict[str, Any]) -> None:
            self.read = lambda: answer

    def __init__(self, client: Any) -> None:
        self.put_object = client.put_object
        self._get_object = client.get_object

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803 - boto3's names
        answer = self._get_object(Bucket=Bucket, Key=Key)
        return {"Body": self._Unread(answer)} if Key.endswith("/out.tar.gz") else answer


# ── the checks that open a task's files ────────────────────────────────────

# Runs in the judge's sandbox with the vendored package and no other code of the platform.
# What the libraries print goes to stderr.
_CHECKS = """
import importlib, json, os, sys
out = os.fdopen(os.dup(1), "w")
os.dup2(2, 1)
evidence, scratch = sys.argv[1:]
try:
    verdict = importlib.import_module("skillopt.envs.skilleval.verdict")
    criteria, broken = verdict.run_deterministic_checks(
        json.load(sys.stdin), evidence_dir=evidence, scratch_dir=scratch)
    answer = {"criteria": criteria, "broken": sorted(broken)}
except Exception as exc:
    answer = {"error": f"{type(exc).__name__}: {exc}"}
json.dump(answer, out)
"""
_MAX_CHECKS_BYTES = 8 * MIB

# What the sandbox has of the host's programs: where it looks, and the trees it can read.
_SANDBOX_PATH = "/usr/bin:/bin:/usr/local/bin"
_SANDBOX_TREES = ("/usr", "/bin", "/lib", "/lib64")
# The files that need a program, and its names
_PROGRAMS = (
    ({".pdf"}, ("pdfinfo",)), ({".pdf"}, ("pdftotext",)), ({".pdf"}, ("pdftoppm",)),
    ({".xls", ".doc", ".ppt"}, ("libreoffice", "soffice")),
)


def unreachable_programs(suffixes: set[str] | None = None) -> list[str]:
    """Programs that this host has and the sandbox cannot run, for these files or for all."""
    hidden = []
    for needs, names in _PROGRAMS:
        if suffixes is not None and not needs & suffixes:
            continue
        here = next(filter(None, map(shutil.which, names)), None)
        inside = (shutil.which(name, path=_SANDBOX_PATH) for name in names)
        if here and not any(
            path and os.path.realpath(path).startswith(tuple(f"{t}/" for t in _SANDBOX_TREES))
            for path in inside
        ):
            hidden.append(here)
    return hidden


def _check_rows(text: bytes, checks: list[dict]) -> tuple[list[dict], frozenset[str]]:
    """The answer of `_CHECKS`. A file that took over the process which decoded it can have
    written anything, so only a result for each of these checks is taken from it."""
    answer = json.loads(text)
    if "error" in answer:
        raise ValueError(_text(answer["error"], 2000))
    rows = []
    for check, row in zip(checks, answer["criteria"], strict=True):
        passed, score, reason = row["passed"], row["score"], row["reason"]
        locator = row["evidence"][0]["locator"]  # the cell, for a check of a workbook
        if (
            row["id"] != check["id"] or type(passed) is not bool or not isinstance(reason, str)
            or type(score) not in (int, float) or not 0 <= score <= 1
        ):
            raise ValueError("it is not a result of the checks")
        rows.append({
            "id": check["id"], "passed": passed, "score": score,
            "reason": _text(reason, _MAX_ERROR_CHARS),
            "evidence": [
                {"path": check["path"], "locator": _text(locator, 1000), "source": "structure"}],
        })
    broken = frozenset(answer["broken"])
    if not broken <= {check["path"] for check in checks if check.get("required", True)}:
        raise ValueError("it names a file that is not checked")
    return rows, broken


# ── what is replaced ───────────────────────────────────────────────────────


def _replace(module: Any, **functions: Any) -> None:
    for name, function in functions.items():
        getattr(module, name)  # fails here if a new vendored version renames it
        setattr(module, name, function)


def _patch_runner(module: Any) -> None:
    make_clients, run = module._make_clients, module.run_remote_exec

    def _make_clients(*args: Any, **kwargs: Any) -> tuple[Any, _S3]:
        runtime, s3 = make_clients(*args, **kwargs)
        return runtime, _S3(s3)

    def run_remote_exec(*, backend: str, work_dir: str, **kwargs: Any) -> tuple[str, str]:
        _task.reply = None
        try:
            _require_space(0, work_dir)  # before the agent is paid for
            return run(backend=backend, work_dir=work_dir, **kwargs)
        except Exception as exc:
            _task.no_space = getattr(exc, "errno", None) == errno.ENOSPC
            if _task.reply and _task.reply["raw"]:  # the caller writes it only on success
                harness = sys.modules["skillopt.model.codex_harness"]
                persist = getattr(harness, f"_persist_{backend.split('_')[0]}_artifacts")
                persist(work_dir, _task.reply["raw"], _task.reply["response"])
            raise

    _replace(
        module, _make_clients=_make_clients, run_remote_exec=run_remote_exec,
        _fetch_json=_fetch_json, _extract_tar_over_work_dir=_receive,
    )


def _patch_harness(module: Any) -> None:
    def _persist_artifacts(
        *, work_dir: str, raw: str, response: str, prefix: str, summary_builder: Any
    ) -> None:
        """Appends. The vendored function reads the transcripts of all the tasks before this
        one and writes them again, and loses one when two tasks finish together."""
        directory = os.path.dirname(work_dir.rstrip(os.sep))
        with _transcripts:
            with open(os.path.join(directory, f"{prefix}_raw.txt"), "a", encoding="utf-8") as file:
                if file.tell():
                    file.write("\n\n===== TURN BREAK =====\n\n")
                full = file.tell() + len(raw) > _MAX_TRANSCRIPTS_BYTES
                file.write("[left out: the transcripts are too large]" if full else raw)
            summary = os.path.join(directory, f"{prefix}_trace_summary.txt")
            with open(summary, "w", encoding="utf-8") as file:
                file.write(summary_builder(raw, response))

    _replace(module, _persist_artifacts=_persist_artifacts)


def _patch_rollout(module: Any) -> None:
    rollout_one = module._rollout_one

    def _rollout_one(*args: Any, **kwargs: Any) -> dict[str, Any]:
        _task.reply, _task.no_space = None, False
        result = rollout_one(*args, **kwargs)
        if result.get("error") and _task.reply:
            result["response"] = result["response"] or _task.reply["response"]
            if usage := module.extract_exec_usage(_task.reply["raw"]):
                result.setdefault("usage", usage)
        if _task.no_space:  # says nothing about the skill: not scored
            result["score_valid"] = False
        return result

    _replace(module, _rollout_one=_rollout_one)


def _patch_dataloader(module: Any) -> None:
    validate_id, load = module._validate_id, module._load_json_or_jsonl
    generated = os.path.basename(sys.argv[0]) == "generate_tasks.py"

    def _validate_id(index: int, item: dict[str, Any]) -> str:
        task_id = validate_id(index, item)
        if problem := id_problem(task_id, new=generated):
            raise ValueError(f"{module._item_label(index, item)}: id {problem}")
        return task_id

    def _load_json_or_jsonl(path: str) -> list[dict]:
        if generated and os.path.getsize(path) > MAX_GENERATED_BYTES:
            raise ValueError(
                f"{os.path.basename(path)} is larger than {MAX_GENERATED_BYTES // MIB} MB")
        return load(path)

    _replace(module, _validate_id=_validate_id, _load_json_or_jsonl=_load_json_or_jsonl)


def _patch_judge(module: Any) -> None:
    """The model's tools open a task's files in a sandbox without network or credentials. The
    vendored judge starts that sandbox once to test it, and then runs the checks that need no
    model in its own process, which has both. They run in the same sandbox instead."""
    judge, run_checks = module._judge_with_snapshot, module.run_deterministic_checks
    build_argv = module._build_sandbox_argv
    write_verdict, write_usage = module._write_verdict_json, module._persist_worker_trace

    def _build_sandbox_argv(**kwargs: Any) -> list[str]:
        # The first process in the sandbox is the launcher, and /proc shows the others what
        # it was started with. `--clearenv` is only for what it starts.
        keep = [f"{name}={os.environ[name]}" for name in ("PATH", "HOME") if name in os.environ]
        argv = build_argv(**kwargs)
        argv[argv.index("PATH") + 1] = _SANDBOX_PATH
        return ["env", "-i", *keep, *argv]

    def _judge_with_snapshot(*, config: Any, **kwargs: Any) -> dict[str, Any]:
        _task.judge = config
        return judge(config=config, **kwargs)

    def run_deterministic_checks(
        checks: list[dict], *, evidence_dir: str, scratch_dir: str
    ) -> tuple[list[dict], frozenset[str]]:
        if not checks or not os.listdir(evidence_dir):  # nothing to open
            return run_checks(checks, evidence_dir=evidence_dir, scratch_dir=scratch_dir)
        if hidden := unreachable_programs(
                {os.path.splitext(check["path"])[1].lower() for check in checks}):
            raise module.EvaluationError(
                f"the judge's sandbox cannot run {', '.join(hidden)}: it has only the programs "
                "below /usr. Install the package of the operating system")
        config = _task.judge
        with (
            tempfile.TemporaryDirectory(
                prefix="skillopt-checks-", ignore_cleanup_errors=True) as scratch,
            tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err,
        ):
            argv = module._build_sandbox_argv(
                evidence_dir=evidence_dir, scratch_dir=scratch,
                sandbox_command=config.sandbox_command, timeout=config.timeout,
                max_scratch_bytes=config.max_scratch_bytes,
                inner_command=[
                    sys.executable, "-c", _CHECKS, module._EVIDENCE_MOUNT, module._SCRATCH_MOUNT],
            )
            try:
                done = subprocess.run(
                    argv, input=json.dumps(checks).encode(), stdout=out, stderr=err,
                    timeout=max(600, 8 * config.timeout),  # as long as its CPU limit
                )
                for file in (out, err):
                    file.seek(0)
                text = out.read(_MAX_CHECKS_BYTES + 1)
                if done.returncode or len(text) > _MAX_CHECKS_BYTES:
                    detail = _text(err.read(2000).decode("utf-8", "replace"))
                    raise ValueError(f"exit {done.returncode}: {detail}")
                return _check_rows(text, checks)
            except (
                OSError, subprocess.SubprocessError, ValueError, LookupError, TypeError,
                AttributeError, RecursionError,
            ) as exc:
                raise module.EvaluationError(
                    f"the checks could not run in the sandbox: {_text(exc, 3000)}") from None

    def _replacing(write: Any, name: str) -> Any:
        """The model's tools can write to this directory: a link there is not followed."""
        def written(scratch_dir: str, content: Any) -> None:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(os.path.join(scratch_dir, name))
            write(scratch_dir, content)
        return written

    _replace(
        module, _judge_with_snapshot=_judge_with_snapshot,
        run_deterministic_checks=run_deterministic_checks,
        _build_sandbox_argv=_build_sandbox_argv,
        _write_verdict_json=_replacing(write_verdict, "verdict.json"),
        _persist_worker_trace=_replacing(write_usage, "judge-usage.json"),
    )


_PATCHES = {
    "skillopt.envs.skilleval.agentic_judge": _patch_judge,
    "skillopt.model.agentcore_runner": _patch_runner,
    "skillopt.model.codex_harness": _patch_harness,
    "skillopt.envs.skilleval.rollout": _patch_rollout,
    "skillopt.envs.skilleval.dataloader": _patch_dataloader,
}


class _PatchOnImport(importlib.abc.MetaPathFinder):
    def find_spec(self, name: str, path: Any, target: Any = None) -> Any:
        spec = importlib.machinery.PathFinder.find_spec(name, path) if name in _PATCHES else None
        if spec is not None and spec.loader is not None:
            execute = spec.loader.exec_module

            def exec_module(module: Any) -> None:
                execute(module)
                _PATCHES[name](module)

            spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


if __name__ == "__main__":
    if sys.argv[1] == "--unpack":
        sys.exit(_unpack(*sys.argv[2:]))
    script = sys.argv[1]
    del sys.argv[0]
    sys.path[0] = os.path.dirname(script)  # as `python <script>` would set it
    tarfile.TarFile.extractall = extract_plain_files  # type: ignore[method-assign]
    sys.meta_path.insert(0, _PatchOnImport())
    runpy.run_path(script, run_name="__main__")
