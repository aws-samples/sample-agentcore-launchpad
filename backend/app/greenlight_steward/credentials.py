"""``credential_process`` for the steward's one AWS profile.

The plugin signs only with a named profile (``--profile``) and never with credentials
in its environment. ``runner`` writes a private AWS config whose one profile runs this
module, which prints the console's own credentials for one workspace
(``aws_clients.credential_process_output``: the hub's ambient session, or the spoke
role the hub assumes for that workspace) to the plugin's botocore — never to the model,
the ledger or a log. The account and Region are checked against the workspace, so a
config written for one workspace can never sign for another.

    python -m app.greenlight_steward.credentials <workspace id> <account> <region>
"""

import json
import re
import sys


def main(argv: list[str]) -> int:
    if (
        len(argv) != 3
        or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", argv[0])
        or not re.fullmatch(r"[0-9]{12}", argv[1])
        or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", argv[2])
    ):
        print("usage: credentials <workspace id> <account> <region>", file=sys.stderr)
        return 2
    from app.services.aws_clients import credential_process_output
    from app.services.workspace import context_for_workspace

    ctx = context_for_workspace(argv[0])
    if (ctx.account_id, ctx.region) != (argv[1], argv[2]):
        print("the workspace is not in that account and Region", file=sys.stderr)
        return 3
    sys.stdout.write(json.dumps(credential_process_output(ctx)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
