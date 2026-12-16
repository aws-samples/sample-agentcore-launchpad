"""Run from backend/ with uv. The default path is fully offline."""

import argparse
import fcntl
import os
import sys
from pathlib import Path

from cleanup import Cleanup
from lab import need

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def run(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "cleanup"))
    for field in ("account", "region", "project", "lab"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--private-dir", required=True, type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--preflight", action="store_true", help="Read AWS inventory only")
    options.add_argument("--apply", action="store_true", help="Perform the requested operation")
    parser.add_argument("--confirm", help="Exact confirmation string from the offline plan")
    args = parser.parse_args(argv)
    lab = Cleanup(args.account, args.region, args.project, args.lab, args.private_dir)
    need(not args.private_dir.resolve().is_relative_to(ROOT), "Keep state outside the checkout")
    confirmation = "-".join([args.action, args.lab, args.region, args.account[-4:]])
    if not (args.apply or args.preflight):
        print("OFFLINE PREVIEW:", args.action, "in", args.region)
        print("Scope: private storage, managed KB, connection, dedicated simulation dependencies.")
        print("No Agent Context creation, rule approval, enforcement, refunds or audit deletion.")
        print("Retained on cleanup: buckets, logs, evidence. Confirm separately with", confirmation)
        return
    need(not args.apply or args.confirm == confirmation, "Run preview and confirm its exact scope")
    need(os.environ.get("AWS_PROFILE"), "Use an authorized non-instance AWS profile")
    os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
    need(
        not any(k.startswith("AWS_ENDPOINT_URL") for k in os.environ),
        "Remove AWS endpoint overrides",
    )
    os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    os.umask(0o077)
    from check_template import ROOT as package
    from check_template import verify_fixture, verify_hashes

    verify_hashes(package)
    verify_fixture(package)
    if args.preflight:
        if lab.path.exists() or args.action == "cleanup":
            lab.open()
        lab.connect()
        lab.preflight()
        if args.action == "cleanup":
            lab.guard()
        return
    lab.connect()
    create = args.action == "prepare"
    if create:
        lab.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    need(
        lab.directory.is_dir()
        and not lab.directory.is_symlink()
        and lab.directory.stat().st_uid == os.getuid()
        and not lab.directory.stat().st_mode & 0o077,
        "Private 0700 directory required",
    )
    # Lock the private directory. Never follow a caller-supplied lock-file symlink.
    descriptor = os.open(lab.directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lab.open(create=create)
        lab.preflight()
        if create:
            lab.prepare()
        else:
            lab.cleanup()
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        # No raw API messages, resource ARNs, profiles, signed URLs or request data.
        code = getattr(exc, "response", {}).get("Error", {}).get("Code")
        print(
            "STOP:",
            type(exc).__name__,
            code or "check scope, ownership and current stage",
            file=sys.stderr,
        )
        sys.exit(2)
