"""Admin-run trace-delivery backfill — turn on tracing for agents deployed before the
register stage did it, so AgentCore cost visibility prices their Runtime compute,
Gateway, Memory and tool spans (services/resource_traces).

Usage (from backend/):
    uv run python scripts/enable_agent_traces.py [--workspace <id>] [--dry-run]

Every non-deleted agent with a Launchpad runtime is opened: zip / Studio / container /
BYOC agents on their own runtime, a Harness on its backing runtime. A discovered
(imported) runtime is left alone. The workspace's shared memory (``resources.memory_arn``)
is opened too. ``--dry-run`` resolves the targets and writes nothing. Re-runnable:
an agent whose tracing is already on reports ``present``.

Exit status: 0 all good, 1 an agent or a workspace failed, 2 unknown ``--workspace``.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workspace", metavar="ID", help="only this workspace")
    parser.add_argument("--dry-run", action="store_true", help="resolve only, write nothing")
    args = parser.parse_args(argv)

    # app imports after argparse, so --help works without config or AWS
    from app.core.db import SessionLocal
    from app.models.ledger import Agent, Workspace
    from app.services import resource_traces
    from app.services.agentcore.client import control_client
    from app.services.workspace import workspace_context

    db = SessionLocal()
    failed = False
    try:
        rows = db.query(Workspace).order_by(Workspace.id).all()
        if args.workspace:
            rows = [r for r in rows if r.id == args.workspace]
            if not rows:
                print(f"unknown workspace '{args.workspace}'", file=sys.stderr)
                return 2
        for row in rows:
            workspace = workspace_context(row)
            print(f"== {row.id} ({row.account_id}/{row.region})"
                  f"{' · dry run' if args.dry_run else ''}")
            try:
                tx = resource_traces.transaction_search_active(workspace.client("xray"))
                control = control_client(workspace)
                logs = workspace.client("logs")
            except Exception as exc:  # noqa: BLE001 - one workspace must not stop the rest
                print(f"  workspace unreachable: {type(exc).__name__}: {exc}")
                failed = True
                continue
            if not tx:
                print("  Transaction Search is off — nothing can be opened (run make bootstrap)")
                continue
            res = workspace.resources
            if res.get("memory_arn") and res.get("memory_id"):
                failed |= _open(resource_traces, logs, res["memory_arn"], res["memory_id"],
                                "memory", args.dry_run)
            agents = (db.query(Agent)
                      .filter(Agent.workspace_id == row.id, Agent.status != "deleted")
                      .order_by(Agent.name).all())
            for agent in agents:
                try:
                    target = resource_traces.agent_trace_target(agent, control)
                except Exception as exc:  # noqa: BLE001 - e.g. a Harness already gone
                    print(f"  {agent.name}: unresolved ({type(exc).__name__}: {exc})")
                    failed = True
                    continue
                if target is None:
                    continue
                failed |= _open(resource_traces, logs, target[0], target[1],
                                f"agent {agent.name}", args.dry_run)
    finally:
        db.close()
    return 1 if failed else 0


def _open(resource_traces, logs, arn: str, resource_id: str, label: str, dry_run: bool) -> bool:
    """Print one outcome; True when it failed."""
    if dry_run:
        print(f"  {label}: would open {resource_id}")
        return False
    out = resource_traces.ensure_traces(logs, arn, resource_id, transaction_search_enabled=True)
    print(f"  {label}: {resource_traces.stage_note(out)} · {out.get('source')}")
    return out.get("status") == "failed"


if __name__ == "__main__":
    raise SystemExit(main())
