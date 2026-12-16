"""Bind one new private Launchpad database. Run from the backend directory."""

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from lab import Lab, need

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "backend"))


def configure(lab, config, path):
    """Override even inherited app settings, using only the inspected local fixture."""
    from app.services.refund_workshop import Lab as Binding

    b = Binding.model_validate(config["refund_workshop"])
    need(
        config["run_mode"] == "dev"
        and lab.account == b.account_id
        and lab.region == b.region
        and lab.project == b.project_id
        and lab.prefix == b.prefix
        and b.knowledge_base_id == lab.state["kb"]
        and b.gateway_id == lab.state["gateway"]
        and b.engine_id == lab.state["engine"]
        and b.connection_id == lab.state["connection"]
        and not lab.cleaning,
        "Bindings do not match this lab",
    )
    need(
        config["resources"] == {"artifacts_bucket": lab.bucket, "kb_role_arn": lab.iam + "reader"},
        "Resource mismatch",
    )
    os.environ.update(
        {
            "LAUNCHPAD_ACCOUNT_ID": lab.account,
            "LAUNCHPAD_REGION": lab.region,
            "LAUNCHPAD_RUN_MODE": "dev",
            "LAUNCHPAD_DATABASE_URL": "sqlite:///" + str(path),
            "LAUNCHPAD_RESOURCES": json.dumps(config["resources"]),
            "LAUNCHPAD_REFUND_WORKSHOP": b.model_dump_json(),
            "LAUNCHPAD_PER_AGENT_EXECUTION_ROLES": "true",
            "LAUNCHPAD_AGENT_TRACE_DELIVERY": "false",
            "LAUNCHPAD_PROJECT_INFERENCE_PROFILES": "false",
            "LAUNCHPAD_AGENT_DEFAULT_MODEL_ID": "global.amazon.nova-2-lite-v1:0",
            "LAUNCHPAD_PUBLIC_BASE_URL": "http://127.0.0.1:5199",
            "AWS_EC2_METADATA_DISABLED": "true",
        }
    )
    # The service import above may have instantiated Settings indirectly.
    from app.core.config import get_settings

    get_settings.cache_clear()
    need(get_settings().database_url == "sqlite:///" + str(path), "Database mismatch")


def seed(lab):
    from app.core.db import SessionLocal
    from app.core.project_scope import project_context
    from app.models.projects import Department, Project
    from app.routers.auth import Identity
    from app.services import creators, project_groups, projects

    actor = Identity(username="workshop-installer", role="admin")
    with SessionLocal() as db:
        if db.get(Department, lab.prefix) is None:
            project_groups.create_department(
                db, actor, department_id=lab.prefix, name="Refund workshop"
            )
        project = db.get(Project, lab.project)
        if project is None:
            project = projects.create_project(
                db,
                actor,
                project_id=lab.project,
                name="Refund lab",
                department_id=lab.prefix,
                workspaces=["default"],
            )
        need(project.department_id == lab.prefix, "Unexpected project")
        db.commit()
        with project_context(lab.project):
            creators.record(db, "default", creators.KB, lab.state["kb"], None)
            need(
                not creators.outside_current_project(db, "default", creators.KB, [lab.state["kb"]]),
                "KB belongs to a different project",
            )


def run():
    parser = argparse.ArgumentParser(description=__doc__)
    for field in ("account", "region", "project", "lab"):
        parser.add_argument("--" + field, required=True)
    parser.add_argument("--private-dir", type=Path, required=True)
    parser.add_argument("--serve", action="store_true")
    args = parser.parse_args()
    lab = Lab(args.account, args.region, args.project, args.lab, args.private_dir)
    need(
        Path.cwd() == ROOT / "backend" and not args.private_dir.resolve().is_relative_to(ROOT),
        "Run from the backend with private state outside the checkout",
    )
    need(not (ROOT / "config" / "launchpad.yaml").exists(), "Use a clean workshop checkout")
    if not args.serve:
        print("PREVIEW: private lab DB, business project and KB ownership, loopback API 8011.")
        return
    os.umask(0o077)
    need(
        os.environ.get("AWS_PROFILE") and os.environ.get("LAUNCHPAD_AUTH_PASSWORD"),
        "Provide a dedicated non-instance profile and a local password outside files",
    )
    lab.open()
    bindings = lab.directory / (lab.prefix + ".bindings.json")
    database = lab.directory / (lab.prefix + ".db")
    for path in (bindings, database):
        need(not path.is_symlink(), "Link refused")
        if path.exists():
            info = path.stat()
            need(
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and not info.st_mode & 0o077
                and info.st_nlink == 1,
                "Check private state",
            )
    configure(lab, json.loads(bindings.read_bytes()), database)
    lab.connect()
    lab.own_bucket()
    lab.check_engine()
    lab.check_kb()
    lab.check_connection()
    lab.check_gateway()
    lab.check_target()
    import uvicorn

    from app.main import app

    seed(lab)
    uvicorn.run(app, host="127.0.0.1", port=8011, access_log=False)


if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        print("STOP:", type(exc).__name__, "Check the private lab configuration.", file=sys.stderr)
        sys.exit(2)
