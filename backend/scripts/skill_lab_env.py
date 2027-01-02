"""The packages Skill Lab's scripts run with: compare them with the lock file, or update them.

    uv run python scripts/skill_lab_env.py check     # read-only
    uv run python scripts/skill_lab_env.py update    # the upgrade scripts run this

`check` exits 0 when what is installed is what backend/app/skill_lab/requirements-lock.txt
says, or when this host has no Skill Lab environment (or one of its operator's own, set with
`skill_lab_python`), 1 when it differs, and 2 when it cannot be read or used. It installs,
changes and downloads nothing, and needs no AWS access. `--json` prints the same for a program.

`update` installs a new environment next to the one in use, tries it out and only then uses it
for new jobs; running jobs keep theirs. It does nothing when nothing changed or when Skill Lab
was never installed here (`make bootstrap` installs it). Run it as the user who owns data/, the
one the backend runs as; it refuses any other. It stops after 5 minutes. It exits 2 when it
failed: the environment from before is then still in use.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict
from functools import partial
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.skill_lab import venv  # noqa: E402

SAYS = {
    "matches": "matches the lock file",
    "differs": "differs from the lock file",
    "not_installed": "not installed on this host",
    "unusable": "installed, but it cannot be used by this user; `update` repairs it",
    "custom": "set by skill_lab_python, not managed here",
    "updated": "updated",
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=["check", "update"])
    parser.add_argument("--json", action="store_true", help="for `check`")
    args = parser.parse_args(argv)
    if args.command == "update":
        try:
            print("Skill Lab environment:", SAYS[venv.update(log=partial(print, flush=True))])
            return 0
        except Exception as exc:  # noqa: BLE001 - said below, and nothing was replaced
            python = venv.interpreter()
            print(f"Skill Lab environment: not updated. {exc}\n" + (
                f"The one from before is still in use: {python}" if venv.usable(python)
                else "This host has no environment that works."), file=sys.stderr)
            return 2
    try:
        found = venv.status()
    except (OSError, ValueError) as exc:
        print(f"Skill Lab environment: cannot be read. {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(asdict(found), indent=2))
    else:
        print(f"Skill Lab environment: {SAYS[found.state]} · {found.python}")
        for row in found.differences:
            print(f"  {row['package']}: installed {row['installed'] or '-'}, "
                  f"lock file {row['locked'] or '-'}")
    return {"differs": 1, "unusable": 2}.get(found.state, 0)


if __name__ == "__main__":
    sys.exit(main())
