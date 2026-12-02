"""Admin-run Agent card backfill — rewrite every active agent's Registry record so
existing cards pick up the current card shape (``launchpad.agent_id``, inbound mode,
derived skills, resolvable url) without a redeploy (ADR-0002).

Usage (from backend/):
    uv run python scripts/refresh_a2a_cards.py [--workspace <id>] [--dry-run]

Every workspace with a Registry (``resources.registry_id``) is refreshed, each
agent's card written into its own workspace's Registry. Approval is preserved:
a record that was APPROVED before is published again after the update sends it
back to DRAFT; a DRAFT / PENDING_APPROVAL record is never approved, and a REJECTED
or DEPRECATED one is left alone (``registry_console.refresh_agent_cards``).
``--dry-run`` reads the Registry but writes nothing.

Exit status: 0 all good, 1 an agent or a workspace failed, 2 unknown ``--workspace``.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workspace", metavar="ID", help="refresh only this workspace")
    parser.add_argument("--dry-run", action="store_true", help="read only, write nothing")
    parser.add_argument(
        "--only-status", metavar="STATUS", action="append",
        help="refresh only records in this status (repeatable, e.g. --only-status APPROVED)")
    args = parser.parse_args(argv)

    # app imports after argparse, so --help works without config or AWS
    from app.core.db import SessionLocal
    from app.models.ledger import Workspace
    from app.services import registry_console
    from app.services.workspace import workspace_context

    db = SessionLocal()
    try:
        rows = db.query(Workspace).order_by(Workspace.id).all()
        if args.workspace:
            rows = [r for r in rows if r.id == args.workspace]
            if not rows:
                print(f"unknown workspace '{args.workspace}'", file=sys.stderr)
                return 2
        failed = False
        for row in rows:
            workspace = workspace_context(row)
            if not workspace.resources.get("registry_id"):
                print(f"== {row.id}: no Registry — skipped")
                continue
            print(f"== {row.id} ({row.account_id}/{row.region})"
                  f"{' · dry run' if args.dry_run else ''}")
            try:
                results = registry_console.refresh_agent_cards(
                    db, workspace, dry_run=args.dry_run, log=print,
                    only_status=frozenset(args.only_status) if args.only_status else None)
            except Exception as exc:  # noqa: BLE001 - one workspace must not stop the rest
                print(f"   workspace failed: {type(exc).__name__}: {exc}")
                failed = True
                continue
            failed = failed or any(r["action"] == "failed" for r in results)
        return 1 if failed else 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
