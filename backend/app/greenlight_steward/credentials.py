"""``credential_process`` for the steward's one AWS profile.

The plugin signs only with a named profile (``--profile``) and never with credentials
in its environment. ``runner`` writes a private AWS config whose one profile runs this
module with the path of a private settings file (0600, outside the plugin's project
folder). The module prints the console's own credentials for one workspace
(``aws_clients.credential_process_output``: the hub's ambient session, or the spoke
role the hub assumes for that workspace) to the plugin's botocore — never to the model,
the ledger or a log. The account and Region are checked against the workspace, so a
config written for one workspace can never sign for another.

    python -m app.greenlight_steward.credentials <settings file>
"""

import json
import os
import re
import sys
from pathlib import Path

# what the plugin's environment sets for itself and the console's must not inherit
_PLUGIN_ONLY = ("AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
                "AWS_EC2_METADATA_DISABLED", "AWS_REGION", "AWS_DEFAULT_REGION")
_ALLOWED_ENV = frozenset({"AWS_PROFILE", "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE",
                          "LAUNCHPAD_DATABASE_URL"})


def _settings(path: str) -> dict | None:
    try:
        file = Path(path)
        if not file.is_absolute() or file.stat().st_mode & 0o077:
            return None
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("env"), dict):
        return None
    if (
        not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", str(data.get("workspace_id")))
        or not re.fullmatch(r"[0-9]{12}", str(data.get("account")))
        or not re.fullmatch(r"[a-z]{2,4}(?:-[a-z]+)+-[0-9]", str(data.get("region")))
        or set(data["env"]) - _ALLOWED_ENV
    ):
        return None
    return data


def main(argv: list[str]) -> int:
    data = _settings(argv[0]) if len(argv) == 1 else None
    if data is None:
        print("usage: credentials <private settings file>", file=sys.stderr)
        return 2
    for name in _PLUGIN_ONLY:
        os.environ.pop(name, None)
    os.environ.update({k: str(v) for k, v in data["env"].items()})
    from app.services.aws_clients import credential_process_output
    from app.services.workspace import context_for_workspace

    ctx = context_for_workspace(data["workspace_id"])
    if (ctx.account_id, ctx.region) != (data["account"], data["region"]):
        print("the workspace is not in that account and Region", file=sys.stderr)
        return 3
    # AWS requires a credential_process to write the credentials to stdout; the plugin's
    # botocore reads them through the pipe. They never reach a log, the chat or the ledger.
    sys.stdout.write(json.dumps(credential_process_output(ctx)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
