"""Read-side of Skill Lab jobs: log tail, eval results, progress, artifacts.

Ports of skillopt_studio/artifacts.py adapted to the launchpad job layout
(data/skill-lab/jobs/<id>/). Everything here is pure filesystem reading — the
API re-reads per request; nothing is cached or persisted (finished artifacts
are cheap to parse and running ones change under us).
"""

from __future__ import annotations

import difflib
import errno
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from app.core.config import DATA_DIR
from app.core.errors import AppError

JOBS_DIR = DATA_DIR / "skill-lab" / "jobs"
TEXT_ARTIFACT_CAP = 512 * 1024
# Bytes one log poll may return. The child writes without bound, so an
# uncapped read would put the whole log in memory and in one response; the
# caller keeps polling with `next_offset` until `eof`.
LOG_CHUNK_CAP = 512 * 1024
_RESPONSE_EXCERPT_CHARS = 2000
# results.json is read row by row. A row above this, or another JSON file above it, is not
# read: what a job writes now stays far below, one from before the limits may not.
JSON_CAP = 32 * 1024 * 1024
_JSON_CHUNK_CHARS = 64 * 1024

# Per-task projection for the results table (studio _ROW_FIELDS + judge fields
# the UI renders; response is excerpted, artifacts reduced to path+size).
_ROW_FIELDS = (
    "id",
    "task_type",
    "hard",
    "soft",
    "score_valid",
    "duration_s",
    "judge_status",
    "judge_reason",
    "judge_error",
    "error",
    "usage",
    "judge_usage",
)

# A judge worker that cannot start reports the missing binary through a Python
# FileNotFoundError, which otherwise reaches the operator only as a stack trace
# on a row counted as `invalid` — the shape that turned a one-line host
# prerequisite into a long investigation. Only a KNOWN judge CLI is reported as a
# prerequisite: an unrelated FileNotFoundError inside the judge must keep looking
# like the crash it is.
_MISSING_BINARY = re.compile(r"FileNotFoundError:[^']*'([\w.\-/]+)'")

_PROGRESS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\[STEP (\d+) done\]"), "step {0} done"),
    (re.compile(r"STEP (\d+)\b"), "step {0} running"),
    (re.compile(r"\[skilleval\] judging (\d+)"), "judging {0} responses"),
    (re.compile(r"\[skilleval\] tasks: (\d+)"), "rollout {0} tasks"),
    (re.compile(r"(rollout)", re.IGNORECASE), "rollout in progress"),
)


def job_dir(job_id: str) -> Path:
    if not job_id or any(part in job_id for part in ("/", "\\", "..")):
        raise AppError("skill_lab.job_not_found", f"job '{job_id}' not found", status_code=404)
    return JOBS_DIR / job_id


def out_root(job_id: str) -> Path:
    return job_dir(job_id) / "out"


def read_log(job_id: str, offset: int = 0) -> dict[str, Any]:
    """Byte-offset log tailing; errors='replace' makes a mid-multibyte offset safe.

    `eof` is False when the cap cut the chunk short — the caller polls again from
    `next_offset` to catch up rather than waiting for the next tick.
    """
    path = job_dir(job_id) / "log.txt"
    if not path.is_file():
        return {"content": "", "next_offset": 0, "eof": True}
    offset = max(0, int(offset))
    with open(path, "rb") as handle:
        handle.seek(offset)
        data = handle.read(LOG_CHUNK_CAP + 1)
    eof = len(data) <= LOG_CHUNK_CAP
    data = data[:LOG_CHUNK_CAP]
    return {
        "content": data.decode("utf-8", errors="replace"),
        "next_offset": offset + len(data),
        "eof": eof,
    }


def log_tail(job_id: str, size: int = 8192) -> str:
    """Last `size` bytes of the log — the excerpt a failed job's `error` carries
    and the input to the progress phrase. Bounded on purpose: a training log runs
    to tens of MB and neither caller wants it in memory."""
    path = job_dir(job_id) / "log.txt"
    if not path.is_file():
        return ""
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, path.stat().st_size - size))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def job_progress(job_id: str, status: str) -> str:
    """Short phrase for the UI, derived from the log tail — never persisted."""
    if status != "running":
        return status
    for line in reversed(log_tail(job_id).splitlines()):
        for pattern, template in _PROGRESS_PATTERNS:
            match = pattern.search(line)
            if match:
                return template.format(*match.groups())
    if (out_root(job_id) / "results.json").is_file():
        return "finalizing"
    return "running"


def _excerpt(text: Any) -> str:
    value = str(text or "")
    if len(value) > _RESPONSE_EXCERPT_CHARS:
        return value[:_RESPONSE_EXCERPT_CHARS] + " …[truncated]"
    return value


# Token counters the vendored producers report. The target side comes from
# `extract_exec_usage` over the rollout transcript: claude transcripts yield all
# four counters plus their `total`; a codex transcript yields ONLY `total`
# (its four counters are literal zeros). The judge side (`judge_usage`) is
# `{"input", "output"}` only — the agentic judge worker folds cache reads and
# writes into `input`, the chat judge never sees them — so judge cache counters
# are structurally unknown, never zero.
USAGE_COUNTERS = ("input", "cache_write", "cache_read", "output")
_USAGE_SIDES = (("target", "usage"), ("judge", "judge_usage"))


def _counter(value: Any) -> tuple[int | None, bool]:
    """Validate one reported counter → (count, malformed).

    Absent (None) is unknown, not malformed. Accepted: non-negative ints and
    integral finite floats (JSON may carry `12.0`). Rejected as malformed —
    never coerced to a believable zero: bools, negatives, NaN/inf, fractions,
    strings and anything else.
    """
    if value is None:
        return None, False
    if isinstance(value, bool):
        return None, True
    if isinstance(value, int):
        return (value, False) if value >= 0 else (None, True)
    if isinstance(value, float):
        if math.isfinite(value) and value.is_integer() and value >= 0:
            return int(value), False
        return None, True
    return None, True


def usage_record(raw: Any) -> dict[str, Any]:
    """Normalize one side's usage report for one row.

    `status`: `reported` (at least one valid counter), `missing` (no report, or
    a report carrying no counters), `malformed` (a counter failed validation;
    the valid ones are still carried). Each counter is an int or None (=
    unknown). `unattributed` is what the producer reported only as a `total`
    beyond the sum of its counters — the codex total-only form; when every
    counter is a zero placeholder under a positive total, the counters become
    unknown rather than masquerading as real zeros. A `total` smaller than the
    counters is inconsistent and ignored; the counters stand on their own.
    """
    record: dict[str, Any] = {key: None for key in USAGE_COUNTERS}
    record["unattributed"] = None
    if raw is None:
        record["status"] = "missing"
        return record
    if not isinstance(raw, dict):
        record["status"] = "malformed"
        return record
    malformed = False
    for key in USAGE_COUNTERS:
        value, bad = _counter(raw.get(key))
        record[key] = value
        malformed = malformed or bad
    total, bad = _counter(raw.get("total"))
    malformed = malformed or bad
    known = [record[key] for key in USAGE_COUNTERS if record[key] is not None]
    if total is not None and (not known or total > sum(known)):
        # A total with no breakdown is still a report — a total-only zero stays
        # a known zero total, with no breakdown invented for it.
        record["unattributed"] = total - sum(known)
        if not any(known):
            for key in USAGE_COUNTERS:
                record[key] = None
    reported = bool(known) or record["unattributed"] is not None
    record["status"] = "malformed" if malformed else ("reported" if reported else "missing")
    return record


def _usage_side_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum one side over all rows; a counter no row reported stays None.

    Two distinct kinds of completeness, so a partial sum can never read as a run
    total: `reports_complete` (report coverage — every row reported cleanly) and
    `complete` (breakdown completeness — reports complete AND every counter at
    least one row reported was reported by every row). A counter no row
    reported is unknown (None) and does not by itself make the breakdown
    partial; a counter some rows reported and others did not does (e.g. a
    claude row next to a codex total-only row). `counter_rows` / `counter_complete`
    carry that per counter.
    """
    statuses = [record["status"] for record in records]
    rows = len(records)
    side: dict[str, Any] = {
        "rows": rows,
        "reported_rows": statuses.count("reported"),
        "missing_rows": statuses.count("missing"),
        "malformed_rows": statuses.count("malformed"),
    }
    side["reports_complete"] = bool(records) and side["reported_rows"] == rows
    counter_rows: dict[str, int] = {}
    counter_complete: dict[str, bool] = {}
    for key in (*USAGE_COUNTERS, "unattributed"):
        values = [record[key] for record in records if record[key] is not None]
        side[key] = sum(values) if values else None
        counter_rows[key] = len(values)
        counter_complete[key] = len(values) == rows
    side["counter_rows"] = counter_rows
    side["counter_complete"] = counter_complete
    side["complete"] = side["reports_complete"] and all(
        counter_rows[key] in (0, rows) for key in USAGE_COUNTERS
    )
    return side


def _json_safe(value: Any) -> Any:
    """Make a raw producer value serializable without altering the file.

    `json.loads` accepts NaN/Infinity tokens that `JSONResponse` then refuses to
    emit; they become their textual form ("nan", "inf", "-inf") so the raw
    compatibility fields stay visible and honest. Nothing else is touched.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def _too_large(name: str) -> AppError:
    return AppError(
        "skill_lab.results_too_large",
        f"{name} is too large to show — download it from the job's artifacts",
        status_code=413,
    )


def _json_array(handle: TextIO, name: str) -> Iterator[Any]:
    """The items of a JSON array, with one of them in memory at a time. Raises ValueError
    where `json.load` would, after the items before that place."""
    decoder = json.JSONDecoder()
    text = ""
    while not text and (more := handle.read(_JSON_CHUNK_CHARS)):
        text = more.lstrip()
    if text[:1] != "[":
        raise ValueError("not a JSON array")
    text, first = text[1:].lstrip(), True
    while not (first and text[:1] == "]"):
        try:
            item, end = decoder.raw_decode(text)
            rest = text[end:].lstrip()
        except ValueError:
            rest = ""
        # The text ends inside the item (a number may look complete), or before what
        # follows it. Text that is wrong gets here too, and is read to its end.
        if rest[:1] not in (",", "]"):
            if len(text) > JSON_CAP:
                raise _too_large(name)
            more = handle.read(max(_JSON_CHUNK_CHARS, len(text)))
            if not more:
                raise ValueError("the array does not end")
            text = (text + more).lstrip()
            continue
        yield item
        if rest[0] == "]":
            text = rest
            break
        text, first = rest[1:].lstrip(), False
    text = text[1:] or handle.read(_JSON_CHUNK_CHARS)
    while text:
        if text.strip():
            raise ValueError("text after the array")
        text = handle.read(_JSON_CHUNK_CHARS)


def eval_results(job_id: str) -> dict[str, Any] | None:
    """Summary + per-task rows from out/results.json; None until it exists.

    `score_valid is False` rows are infrastructure failures (vendored
    semantics): they are counted as `invalid` and excluded from the pass-rate
    and soft-mean denominators rather than scored as zeros.
    """
    path = out_root(job_id) / "results.json"
    try:
        with open(path, encoding="utf-8") as handle:
            rows = [
                _result_row(item) for item in _json_array(handle, path.name)
                if isinstance(item, dict)
            ]
    except (OSError, ValueError):
        return None

    scored = [r for r in rows if r.get("score_valid") is not False]
    invalid = len(rows) - len(scored)
    passed = sum(1 for r in scored if r.get("hard"))
    # One aggregate so the console can state the fix once instead of per row.
    missing_clis = sorted(
        {str(r["judge_prerequisite"]) for r in rows if r.get("judge_prerequisite")}
    )
    return {
        "summary": {
            "tasks": len(rows),
            "passed": passed,
            "invalid": invalid,
            "judge_prerequisite_missing": missing_clis,
            "pass_rate": round(passed / len(scored), 4) if scored else 0.0,
            "soft_mean": (
                round(sum(float(r.get("soft") or 0.0) for r in scored) / len(scored), 4)
                if scored
                else 0.0
            ),
            "duration_s": round(sum(float(r.get("duration_s") or 0.0) for r in rows), 1),
            # Observed usage as the transcripts reported it — coverage says how
            # much of the run it covers; it is not a billing total.
            "token_usage": {
                "scope": "reported",
                **{
                    side: _usage_side_summary([r["token_usage"][side] for r in rows])
                    for side, _source in _USAGE_SIDES
                },
            },
        },
        "rows": rows,
    }


def _result_row(item: dict[str, Any]) -> dict[str, Any]:
    row = {key: _json_safe(item.get(key)) for key in _ROW_FIELDS}
    row["judge_prerequisite"] = _judge_prerequisite(row)
    # Raw `usage` / `judge_usage` stay on the row for compatibility; this is
    # the validated projection the console renders. Invalid-score rows
    # keep their usage: the tokens were spent whether or not a verdict came.
    row["token_usage"] = {side: usage_record(item.get(source)) for side, source in _USAGE_SIDES}
    row["response"] = _excerpt(item.get("response"))
    row["artifacts"] = [
        {"path": a.get("path"), "size": a.get("size")}
        for a in (item.get("artifacts") or [])
        if isinstance(a, dict)
    ]
    return row


def _judge_prerequisite(row: dict[str, Any]) -> str | None:
    """Name the host judge CLI a judge failure blames, or None.

    `runner` imports this module, so the binary map is fetched locally rather
    than at import time.
    """
    match = _MISSING_BINARY.search(str(row.get("judge_error") or ""))
    if match is None:
        return None
    from app.skill_lab import runner

    binary = match.group(1).rsplit("/", 1)[-1]
    return binary if binary in set(runner.JUDGE_CLI_BINARY.values()) else None


def taskgen_results(job_id: str) -> dict[str, Any] | None:
    """Generated tasks + gen_summary from a taskgen job's out/; None until the
    CLI wrote its validated output. The tasks are returned verbatim (they went
    through load_tasks in the CLI) so the review UI and the import path see
    exactly what will be saved."""
    tasks = _read_json_file(out_root(job_id) / "generated_tasks.json")
    if not isinstance(tasks, list):
        return None
    summary = _read_json_file(out_root(job_id) / "gen_summary.json")
    return {
        "count": len(tasks),
        "tasks": tasks,
        "summary": summary if isinstance(summary, dict) else {},
    }


def _safe_resolve(job_id: str, rel: str) -> Path:
    """Resolve a user-supplied path strictly inside the job's out/ tree.

    Both sides are resolved, so a symlink the CLI (or a rollout artifact) planted
    inside out/ cannot widen the window either — the link's target is what gets
    compared, not the link. Read the result only through `_open`: a path that does
    not exist is returned with what follows the missing part possibly unresolved,
    and the tree may change after this check.
    """
    root = os.path.realpath(out_root(job_id))
    rel = (rel or "").strip()
    # A NUL would raise ValueError out of resolve() and surface as a 500.
    if rel.startswith(("/", "~")) or "\\" in rel or "\0" in rel:
        raise AppError("skill_lab.bad_path", f"invalid artifact path {rel!r}", status_code=400)
    bad_path = AppError("skill_lab.bad_path", f"invalid artifact path {rel!r}", status_code=400)
    path = os.path.join(root, rel)
    try:
        # Strict: otherwise what follows a link loop is left as it is, links included.
        target = os.path.realpath(path, strict=True)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise bad_path from exc
        try:
            target = os.path.realpath(path)
        except OSError as gone:  # a link was replaced while it was resolved
            raise _not_found(rel) from gone
    if not f"{target}{os.sep}".startswith(f"{root}{os.sep}"):
        raise bad_path
    return Path(target)


def not_plain(job_id: str) -> list[str]:
    """Links, files with a second name (hard links) and special files under the job's out/,
    named relative to the job's directory. An unreadable directory raises OSError."""
    found: list[str] = []
    pending = [out_root(job_id)]
    while pending:
        path = pending.pop()
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            found.append(repr(str(path.relative_to(job_dir(job_id)))[:200]))
    return sorted(found)


def _open(job_id: str, rel: str, target: Path) -> int:
    """Descriptor of a `_safe_resolve` result, opened one name at a time from out/ without
    following a link: one that is there now was not there, or not resolved, at the check."""
    root = os.path.realpath(out_root(job_id))
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        for name in target.relative_to(root).parts:
            parent = fd
            try:  # O_NONBLOCK: a FIFO must not hang the request
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            finally:
                os.close(parent)
    except OSError as exc:
        raise _not_found(rel) from exc
    return fd


def _not_found(rel: str) -> AppError:
    return AppError("skill_lab.artifact_not_found", f"no artifact at {rel!r}", status_code=404)


def list_artifacts(job_id: str, rel: str = "") -> dict[str, Any]:
    """Directory listing or file read under the job's out/ tree.

    A job that has not written anything yet (queued, or running before the CLI
    creates out/) has an honestly empty root — that is a listing, not a 404, so
    the console can show the browser for a live job. A *sub*-path that is gone
    stays a 404: the tree is written under us, and a vanished directory is real
    news, not an empty one.
    """
    target = _safe_resolve(job_id, rel)
    if target == out_root(job_id).resolve() and not target.exists():
        return {"kind": "dir", "path": "", "dirs": [], "files": []}
    directory = _open(job_id, rel, target)
    try:
        if not stat.S_ISDIR(os.fstat(directory).st_mode):
            return read_artifact(job_id, rel)
        dirs: list[str] = []
        files: list[dict[str, Any]] = []
        with os.scandir(directory) as entries:
            for entry in entries:
                try:  # a running job writes under us — a vanished entry is not an error
                    if entry.is_symlink():  # one that leads out of out/ is not listed
                        info = _stat_link(job_id, os.path.join(rel, entry.name))
                    else:
                        info = entry.stat(follow_symlinks=False)
                except (OSError, AppError):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    dirs.append(entry.name)
                elif stat.S_ISREG(info.st_mode):
                    files.append({"name": entry.name, "size": info.st_size})
    finally:
        os.close(directory)
    dirs.sort()
    files.sort(key=lambda f: f["name"])
    return {"kind": "dir", "path": rel, "dirs": dirs, "files": files}


def _stat_link(job_id: str, rel: str) -> os.stat_result:
    fd = _open(job_id, rel, _safe_resolve(job_id, rel))
    try:
        return os.fstat(fd)
    finally:
        os.close(fd)


def read_artifact(job_id: str, rel: str) -> dict[str, Any]:
    handle, _name = artifact_file(job_id, rel)
    with handle:  # read the cap, not the file: an artifact can be a multi-GB rollout dump
        size = os.fstat(handle.fileno()).st_size
        data = handle.read(TEXT_ARTIFACT_CAP)
    truncated = size > TEXT_ARTIFACT_CAP
    if b"\0" in data:
        return {"kind": "binary", "path": rel, "size": size}
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        if not truncated:
            return {"kind": "binary", "path": rel, "size": size}
        # The cap can land mid-codepoint — that alone doesn't make a big text
        # file binary.
        content = data.decode("utf-8", errors="replace")
    return {
        "kind": "text",
        "path": rel,
        "size": size,
        "truncated": truncated,
        "content": content,
    }


def artifact_file(job_id: str, rel: str) -> tuple[BinaryIO, str]:
    """The open file and its name; the caller closes it. Not a path: what is at the path
    may be something else by the time it is read."""
    target = _safe_resolve(job_id, rel)
    fd = _open(job_id, rel, target)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise _not_found(rel)
    return os.fdopen(fd, "rb"), target.name


# ── training reads ─────────────────────────────────────────────────────────

_STEP_FIELDS = (
    "step",
    "epoch",
    "action",
    "selection_hard",
    "selection_soft",
    "current_score",
    "best_score",
    "best_step",
    "skill_len",
    "wall_time_s",
    "gate_reasons",
    "excluded_failures",
)


def _read_json_file(path: Path) -> Any:
    try:
        with open(path, "rb") as handle:
            data = handle.read(JSON_CAP + 1)
        if len(data) > JSON_CAP:
            raise _too_large(path.name)
        return json.loads(data)
    except (OSError, ValueError):
        return None


def train_summary(job_id: str) -> dict[str, Any] | None:
    """Timeline + totals from out/history.json (grows step by step — usable
    MID-RUN) and out/summary.json (written once, at the end). None until the
    first step record lands."""
    out = out_root(job_id)
    history = _read_json_file(out / "history.json")
    summary = _read_json_file(out / "summary.json")
    finished = isinstance(summary, dict)
    if not isinstance(history, list):
        # No step file: either nothing has landed yet (or a torn mid-write read),
        # or the run ended before its first step — the latter still has totals.
        if not finished:
            return None
        history = []
    steps = [
        {key: record.get(key) for key in _STEP_FIELDS}
        for record in history
        if isinstance(record, dict)
    ]
    if finished:
        totals = {
            "steps": summary.get("total_steps"),
            "accepts": summary.get("total_accepts"),
            "rejects": summary.get("total_rejects"),
            "skips": summary.get("total_skips"),
            "wall_time_s": summary.get("total_wall_time_s"),
        }
        baseline = summary.get("baseline_selection_hard")
        best_step = summary.get("best_step")
        best_score = summary.get("best_selection_hard")
        # `final` is the score of the skill this job actually hands over —
        # best_skill.md, i.e. the trainer's `test_hard` (what train.py itself
        # prints as "Final test"). `final_test_hard` grades the LAST accepted
        # skill, which with the gate on need not be the best one, so it is only
        # the fallback.
        best_test = summary.get("test_hard")
        test_scores = {
            "baseline": summary.get("baseline_test_hard"),
            "final": summary.get("final_test_hard") if best_test is None else best_test,
        }
    else:
        actions = [str(step.get("action") or "") for step in steps]
        totals = {
            "steps": len(steps),
            "accepts": sum("accept" in a for a in actions),
            "rejects": sum("reject" in a for a in actions),
            "skips": sum("skip" in a for a in actions),
            "wall_time_s": round(
                sum(float(step.get("wall_time_s") or 0.0) for step in steps), 1
            ),
        }
        baseline = None
        best_step = steps[-1].get("best_step") if steps else None
        best_score = steps[-1].get("best_score") if steps else None
        test_scores = {"baseline": None, "final": None}
    return {
        "steps": steps,
        "finished": finished,
        "baseline_selection_hard": baseline,
        "best_step": best_step,
        "best_score": best_score,
        "test_scores": test_scores,
        "totals": totals,
    }


def skill_diff(job_id: str) -> dict[str, Any] | None:
    """SEED (skills/skill_v0000.md, re-written every run) vs best_skill.md.
    None until both exist; `changed` False means no edit was ever accepted."""
    out = out_root(job_id)
    seed_path = out / "skills" / "skill_v0000.md"
    best_path = out / "best_skill.md"
    if not (seed_path.is_file() and best_path.is_file()):
        return None
    seed = seed_path.read_text(encoding="utf-8")
    best = best_path.read_text(encoding="utf-8")
    diff = "".join(
        difflib.unified_diff(
            seed.splitlines(keepends=True),
            best.splitlines(keepends=True),
            fromfile="SEED skill_v0000.md",
            tofile="BEST best_skill.md",
        )
    )
    return {"seed": seed, "best": best, "changed": seed != best, "diff": diff}
