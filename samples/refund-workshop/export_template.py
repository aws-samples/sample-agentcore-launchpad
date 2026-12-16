"""Export only the immutable teaching fixture. Run locally with uv."""

import argparse
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from check_template import FILES, ROOT, verify_fixture, verify_hashes


def export_recipe(destination: Path) -> None:
    """Produce the exact bytes offered by the wizard from the same trusted inputs."""
    from app.services.refund_workshop import portable_recipe

    verify_hashes(ROOT)
    verify_fixture(ROOT)
    data = json.dumps(portable_recipe(), ensure_ascii=False, indent=2) + "\n"
    with destination.open("xb") as output:
        output.write(data.encode("utf-8"))


def export_template(destination: Path) -> None:
    verify_hashes(ROOT)
    verify_fixture(ROOT)
    with ZipFile(destination, "x") as archive:
        for name in (*FILES, "SHA256SUMS"):
            info = ZipInfo(name, date_time=(2026, 12, 16, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (ROOT / name).read_bytes(), compress_type=ZIP_DEFLATED)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument(
        "--recipe", action="store_true", help="Export the learner JSON instead of an inspection ZIP"
    )
    args = parser.parse_args()
    if args.recipe:
        export_recipe(args.destination)
    else:
        export_template(args.destination)
