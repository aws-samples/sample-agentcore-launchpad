"""Runs a vendored Skill Lab script: `python vendored_cli.py <script> [args…]`.

`runner` starts every vendored CLI that receives sandbox output through this file, in
the Skill Lab venv. It narrows what the process extracts from an archive before the
script starts, so the vendored tree stays as it is and the result does not depend on how
strict the tar filter of the host's Python patch release is. Standard library only: the
venv has none of the backend's packages.

What a sandbox sends back is untrusted, and the vendored code goes on to read and write
in the directory it was extracted to. Only plain files and directories are accepted.
Anything else refuses the whole archive before the first file is written, and the task
fails with the reason in its result row: leaving entries out would score an incomplete
output as if the agent had not produced them.
"""

from __future__ import annotations

import os
import runpy
import sys
import tarfile
from typing import Any

_NAMED_IN_ERROR = 5
_extractall = tarfile.TarFile.extractall


def _refusal(member: tarfile.TarInfo) -> str | None:
    if member.name.startswith("/") or ".." in member.name.split("/"):
        return "unsafe name"
    if member.issym() or member.islnk():
        return "link"
    return None if member.isreg() or member.isdir() else "special file"


def extract_plain_files(
    self: tarfile.TarFile, path: Any = ".", members: Any = None, **_options: Any
) -> None:
    """`TarFile.extractall` for plain files and directories only, with the `data` filter."""
    members = list(self if members is None else members)
    refused = [f"{m.name[:200]!r} ({why})" for m in members if (why := _refusal(m))]
    if refused:
        more = len(refused) - _NAMED_IN_ERROR
        raise tarfile.ExtractError(
            "the sandbox output was refused: only plain files and directories are accepted, not "
            + ", ".join(refused[:_NAMED_IN_ERROR])
            + (f" and {more} more" if more > 0 else "")
        )
    _extractall(self, path, members, filter="data")


if __name__ == "__main__":
    script = sys.argv[1]
    del sys.argv[0]
    sys.path[0] = os.path.dirname(script)  # as `python <script>` would set it
    tarfile.TarFile.extractall = extract_plain_files  # type: ignore[method-assign]
    runpy.run_path(script, run_name="__main__")
