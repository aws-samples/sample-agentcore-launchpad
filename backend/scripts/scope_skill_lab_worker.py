"""Narrow the Skill Lab worker role, so that a sandbox reaches only its own task's files.

Usage (from backend/):
    uv run python scripts/scope_skill_lab_worker.py [--workspace <id>]            # show only
    uv run python scripts/scope_skill_lab_worker.py [--workspace <id>] --apply
    uv run python scripts/scope_skill_lab_worker.py [--workspace <id>] --restore

Without an option it writes nothing: it prints what stands in the way and the two
policies as a diff. ``--apply`` CHANGES AWS PERMISSIONS: it moves the worker runtime to
platform version V2 if it is on V1, writes the narrow policy, checks it with a real
worker session (no model is called) and puts the old policy back if the check fails.
Restart the backend on this version first; an older one loses every job afterwards.
``--restore`` writes the old policy; do it before going back to an older version.

Exit status: 0 all good, 1 something stands in the way or failed, 2 unknown workspace.
"""

import argparse
import difflib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _show(plan: dict) -> None:
    print(f"role {plan['role']} · scope: {plan['scope']}")
    print(f"worker runtime on platform version {'V2' if plan['v2'] else 'V1 — would move to V2'}")
    before, after = (
        json.dumps(plan[k], indent=2, sort_keys=True).splitlines() for k in ("before", "after")
    )
    print("\n".join(difflib.unified_diff(before, after, "prefix", "session", lineterm="", n=30)))
    for blocker in plan["blockers"]:
        print(f"IN THE WAY: {blocker}")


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
    try:
        if args.apply:
            worker_scope.apply(workspace, print)
        elif args.restore:
            worker_scope.restore(workspace, print)
        else:
            plan = worker_scope.plan(workspace)
            _show(plan)
            return 1 if plan["blockers"] else 0
    except Exception as exc:  # noqa: BLE001 — an operator reads this, not a traceback
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
