"""A gateway that started over: archive the plugin's project folders, and say so.

The plugin keeps a project's whole history in its project folder (``projects/<account>-
<region>-<scope key>-<owner hash>/.greenlight``) and decides from the version it saved
there whether to ask "Approve as version N?". A full Remove deletes every policy of the
project from the gateway, but nothing used to touch the folder, so the next conversation
asked for "version 2" for a gateway that holds no policy.

After a full Remove has run (exit 0, a ``remove`` / ``reset`` plan that leaves nothing of
the policy set in place), Launchpad therefore:

* moves every owner's project folder for that gateway to
  ``projects/archive/<folder name>-<UTC timestamp>`` (moved, not deleted: the history is
  kept for ``ARCHIVE_RETENTION`` and then purged), so the next conversation starts from
  version 0 and asks Approve again;
* stamps every conversation on that gateway that began before the reset (``reset_at``):
  each can only be read back from then on.

* deletes the one CloudWatch dashboard the plugin made for the gateway
  (``PolicyBuilder-<gateway id>``, ``GreenlightScope.dashboard``; never another name), with the
  console's own identity. A dashboard that cannot be deleted is recorded on the change's
  result and shown on its card; the Remove still counts as done.

A partial removal (the plan still creates or updates policies) or an apply that failed
leaves the folders, the conversations and the dashboard alone. The helpers are idempotent.
"""

from __future__ import annotations

import logging
import re
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.greenlight import GreenlightConversation

from . import binding, runner

logger = logging.getLogger(__name__)

ARCHIVE_DIR = "archive"
ARCHIVE_RETENTION = timedelta(days=90)
# a plan of these kinds, with no change that leaves a policy in place, empties the set.
# Checked against plugin 0.2.2's own plans: a Remove is `remove` with one engineMode and a
# delete per policy (it always removes everything the project put on the gateway), `reset`
# has no changes, and the ops the plugin emits are create, update, delete, engineMode, guard
# and unguard, so only create / update (and the harmless extras below) leave a policy in place
REMOVE_PLAN_KINDS = frozenset({"remove", "reset"})
LEAVES_POLICY = frozenset({"create", "update", "replace", "add", "upsert", "keep"})
LOCK_WAIT_S = 120
STAMP = "%Y%m%dT%H%M%SZ"
_STAMP_SUFFIX = re.compile(r"-(\d{8}T\d{6}Z)$")


def removes_everything(plan: dict[str, Any] | None) -> bool:
    """Whether a change's recorded plan (``state.plan_summary``) is a full removal: a
    ``remove`` / ``reset`` plan none of whose changes creates or updates a policy."""
    if not isinstance(plan, dict) or plan.get("kind") not in REMOVE_PLAN_KINDS:
        return False
    return not any(
        isinstance(c, dict) and str(c.get("op") or "").lower() in LEAVES_POLICY
        for c in plan.get("changes") or []
    )


def _folder_pattern(account: str, region: str, key: str) -> re.Pattern[str]:
    return re.compile(
        rf"^{re.escape(account)}-{re.escape(region)}-{re.escape(key)}-(?:[0-9a-f]{{16}}|any)$"
    )


def project_folders(account: str, region: str, key: str) -> list[Path]:
    """Every owner's project folder for one gateway (exact names only: a gateway whose
    key is a prefix of another's is never matched)."""
    root = binding.STATE_ROOT / "projects"
    if not root.is_dir():
        return []
    pattern = _folder_pattern(account, region, key)
    return sorted(p for p in root.iterdir()
                  if p.is_dir() and not p.is_symlink() and pattern.match(p.name))


@contextmanager
def _locked(folders: list[Path]) -> Iterator[None]:
    """Hold every folder's plugin lock (the one ``runner.run`` takes), in name order, so
    no action runs in a folder while it moves. A lock that stays taken past
    ``LOCK_WAIT_S`` fails the archive: nothing moves."""
    held = []
    try:
        for folder in sorted(folders):
            lock = runner.project_lock(folder)
            if not lock.acquire(timeout=LOCK_WAIT_S):
                raise TimeoutError(f"a plugin action in {folder.name} did not end in time")
            held.append(lock)
        yield
    finally:
        for lock in reversed(held):
            lock.release()


def archive_gateway(
    account: str, region: str, key: str, *, at: datetime | None = None,
) -> list[str]:
    """Move the gateway's project folders to ``projects/archive/<name>-<UTC stamp>``;
    returns the archived names. The private AWS config (``private/``) stays: it holds no
    project state and is rewritten on the next action."""
    folders = project_folders(account, region, key)
    if not folders:
        return []
    stamp = (at or datetime.now(UTC)).strftime(STAMP)
    destination = binding.STATE_ROOT / "projects" / ARCHIVE_DIR
    moved: list[str] = []
    with _locked(folders):
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination.chmod(0o700)
        for folder in folders:
            target = destination / f"{folder.name}-{stamp}"
            n = 1
            while target.exists():  # two resets inside one second
                n += 1
                target = destination / f"{folder.name}-{stamp}-{n}"
            shutil.move(str(folder), str(target))
            moved.append(target.name)
    return moved


def mark_reset(
    db: Session, workspace_id: str, scope_kind: str, scope_ref: str, at: datetime | None = None,
) -> int:
    """Stamp every conversation on the scope that began before ``at`` (any member's, any
    project's): they are read-only from now on. Returns how many were stamped."""
    moment = at or datetime.now(UTC)
    count = db.execute(
        update(GreenlightConversation)
        .where(GreenlightConversation.workspace_id == workspace_id,
               GreenlightConversation.scope_kind == scope_kind,
               GreenlightConversation.scope_ref == scope_ref,
               GreenlightConversation.reset_at.is_(None),
               GreenlightConversation.created_at <= moment)
        .values(reset_at=moment)
    ).rowcount
    db.commit()
    return int(count or 0)


def delete_dashboard(steward: binding.Steward, cloudwatch: Any = None) -> dict[str, Any]:
    """Delete ``PolicyBuilder-<gateway id>`` (the scope's own dashboard, by exact name) as
    the console. ``{"name", "deleted"}``; ``deleted`` is false when it was already gone, and
    a failure comes back as ``{"name", "deleted": False, "error"}`` (the error's type and
    AWS code only), never raised: the Remove has run."""
    name = steward.scope.dashboard
    out: dict[str, Any] = {"name": name, "deleted": False}
    try:
        if cloudwatch is None:
            from app.services.workspace import context_for_workspace

            cloudwatch = context_for_workspace(steward.workspace_id).client("cloudwatch")
        cloudwatch.delete_dashboards(DashboardNames=[name])
        out["deleted"] = True
    except Exception as exc:  # noqa: BLE001
        code = str((getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or "")
        if code in ("ResourceNotFound", "ResourceNotFoundException", "DashboardNotFoundError"):
            return out  # nothing to delete
        out["error"] = f"{type(exc).__name__}{' ' + code if code else ''}"
        logger.warning("greenlight: dashboard %s was not deleted (%s)", name, out["error"])
    return out


def after_full_remove(
    steward: binding.Steward, db: Session, *, at: datetime | None = None,
    cloudwatch: Any = None,
) -> dict[str, Any]:
    """Everything a full Remove sets in motion; the record kept on the change's result.
    The folders move first (they are what makes the next conversation start at version
    0), then the conversations are stamped; a failure in either is reported, not raised
    (the Remove itself has already run). The gateway's dashboard is deleted last."""
    moment = at or datetime.now(UTC)
    scope = steward.scope
    out: dict[str, Any] = {"archived": [], "conversations": 0}
    try:
        out["archived"] = archive_gateway(steward.account, steward.region, scope.key, at=moment)
    except Exception as exc:  # noqa: BLE001
        logger.exception("greenlight: project folders of %s were not archived", scope.key)
        out["error"] = f"project folders not archived: {type(exc).__name__}"
    try:
        scope_ref = scope.gateway_id if scope.kind == "gateway" else ""
        out["conversations"] = mark_reset(db, steward.workspace_id, scope.kind, scope_ref, moment)
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        logger.exception("greenlight: conversations of %s were not marked", scope.key)
        out["error"] = (out.get("error", "") + f" conversations not marked: {type(exc).__name__}"
                        ).strip()
    out["dashboard"] = delete_dashboard(steward, cloudwatch)
    return out


# ---------------------------------------------------------------------------
# retention of the archive
# ---------------------------------------------------------------------------


def archived_at(path: Path) -> datetime:
    """When a folder was archived: the stamp in its name, else its modification time."""
    match = _STAMP_SUFFIX.search(re.sub(r"-\d+$", "", path.name)) or _STAMP_SUFFIX.search(
        path.name)
    if match:
        try:
            return datetime.strptime(match.group(1), STAMP).replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.fromtimestamp(path.stat().st_mtime, UTC)


def purge_archive(*, now: datetime | None = None) -> list[str]:
    """Delete the archived folders older than ``ARCHIVE_RETENTION``; returns their names."""
    root = binding.STATE_ROOT / "projects" / ARCHIVE_DIR
    if not root.is_dir():
        return []
    cutoff = (now or datetime.now(UTC)) - ARCHIVE_RETENTION
    gone: list[str] = []
    for folder in sorted(root.iterdir()):
        if not folder.is_dir() or folder.is_symlink():
            continue
        try:
            if archived_at(folder) < cutoff:
                shutil.rmtree(folder)
                gone.append(folder.name)
        except OSError:
            logger.warning("greenlight: archived folder %s was not removed", folder.name)
    return gone
