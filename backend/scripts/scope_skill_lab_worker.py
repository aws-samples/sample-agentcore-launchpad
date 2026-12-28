"""Narrow the Skill Lab worker role, so that a sandbox reaches only its own task's files.

Usage (from backend/):
    uv run python scripts/scope_skill_lab_worker.py [--workspace <id>]            # show only
    uv run python scripts/scope_skill_lab_worker.py [--workspace <id>] --apply
    uv run python scripts/scope_skill_lab_worker.py [--workspace <id>] --restore

Without an option it writes nothing: it prints the state of the role, the policy it has
and the narrow one as a diff, a checklist and what stands in the way. ``--apply`` CHANGES
AWS PERMISSIONS: it moves the worker runtime to platform version V2 if it is on V1, writes
the narrow policy, checks it with a real worker session (no model is called) until the
answers are right several times in a row, and puts the previous policy back if they are not
in five minutes. After an interruption, run it again: it finds out how far it got.
``--restore`` writes the previous policy; always do it before going back to an older version.

Exit status: 0 all good, 1 something stands in the way or failed, 2 unknown workspace.
"""

import argparse
import difflib
import json
import signal
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


CHECKLIST = """\
Before --apply, make sure that
  1. the backend runs this version ({version}) and no older backend is in use: this script
     cannot see that, and an older one loses every job afterwards;
  2. this is the checkout and the ledger of that backend: jobs in progress are read from
     {ledger};
  3. nobody submits a Skill Lab job until it is done, and it runs in tmux or screen;
  4. a worker on V1 may stay on V2: that move is not undone;
  5. the diff above starts from the policy the role has now. --apply saves it in
     {saved_at}
     and puts exactly that back if the check fails.
Afterwards
  6. run --apply once more after a few minutes: it checks the role again;
  7. run one small evaluation with each CLI you use (claude, codex), and check that the
     worker's log group receives new lines."""


def _show(plan: dict, states: dict[str, str]) -> None:
    from app.core.config import REPO_ROOT
    from app.core.db import engine

    print(f"role {plan['role']}: {states[plan['state']]}")
    print(f"worker runtime on platform version {'V2' if plan['v2'] else 'V1 — would move to V2'}")
    if plan["own_policy"]:
        print("the role's policy is not the one this version writes: edited by hand, or older")
    before, after = (
        json.dumps(plan[k], indent=2, sort_keys=True).splitlines() for k in ("before", "after")
    )
    print("\n".join(difflib.unified_diff(before, after, "now", "narrowed", lineterm="", n=30)))
    version = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True).stdout.strip() or "unknown"
    print(CHECKLIST.format(
        version=version, ledger=engine.url.database, saved_at=plan["saved_at"]))
    for blocker in plan["blockers"]:
        print(f"IN THE WAY: {blocker}")


def _stop(number: int, _frame: object) -> None:
    raise SystemExit(f"stopped by {signal.Signals(number).name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workspace", metavar="ID", default="default")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="narrow the role (changes AWS)")
    action.add_argument("--restore", action="store_true", help="write the old policy")
    args = parser.parse_args(argv)

    # app imports after argparse, so --help works without config or AWS
    from app.services.workspace import context_for_workspace
    from app.skill_lab import worker_scope

    try:
        workspace = context_for_workspace(args.workspace)
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 2
    # a lost connection or a kill also puts the previous policy back
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _stop)
    try:
        if args.apply:
            worker_scope.apply(workspace, print)
        elif args.restore:
            worker_scope.restore(workspace, print)
        else:
            plan = worker_scope.plan(workspace)
            _show(plan, worker_scope.STATES)
            return 1 if plan["blockers"] else 0
    except Exception as exc:  # noqa: BLE001 — an operator reads this, not a traceback
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
