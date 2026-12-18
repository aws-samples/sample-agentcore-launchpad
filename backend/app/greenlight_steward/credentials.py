"""``credential_process`` for the steward's one AWS profile.

The plugin signs only with a named profile (``--profile``) and never with credentials
in its environment. ``runner`` writes a private AWS config whose one profile runs this
module, which prints the console's own credentials for the lab's account and Region
(``aws_clients.credential_process_output``) to the plugin's botocore — never to the
model, the ledger or a log.

    python -m app.greenlight_steward.credentials <account> <region>
"""

import json
import re
import sys

from app.services.aws_clients import credential_process_output


def main(argv: list[str]) -> int:
    if (
        len(argv) != 2
        or not re.fullmatch(r"[0-9]{12}", argv[0])
        or not re.fullmatch(r"[a-z]{2}(?:-gov)?-[a-z]+-[0-9]", argv[1])
    ):
        print("usage: credentials <account> <region>", file=sys.stderr)
        return 2
    sys.stdout.write(json.dumps(credential_process_output(argv[0], argv[1])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
