"""Give every project its own image repository, so that an agent's role pulls no other's.

Usage (from backend/):
    uv run python scripts/scope_agent_images.py [--workspace <id>]              # show only
    uv run python scripts/scope_agent_images.py [--workspace <id>] --apply
    uv run python scripts/scope_agent_images.py [--workspace <id>] --narrow
    uv run python scripts/scope_agent_images.py [--workspace <id>] --platform skill-lab|coding
    uv run python scripts/scope_agent_images.py [--workspace <id>] --restore

Without an option it changes nothing: it prints where the workspace is, what every agent that
runs an image still needs, and what stands in the way. The others CHANGE AWS, one step each:

    --apply      creates one ECR repository per project and sends new builds there. Agents
                 that run are not touched; deploy each listed one again afterwards. Stops
                 when the build role cannot be updated; add --build-role-checked if it may
                 push to the new repositories already
    --narrow     takes the shared repository from the roles of agents that neither run a
                 version from there nor can be rolled back to one
    --platform   moves the image of the Skill Lab worker or the coding runtime to a
                 repository of its own, and updates that runtime (about 5 minutes: AWS has
                 to see the change of its role first). Its role
                 keeps everything else it has: this script never narrows or widens what a
                 Skill Lab worker reaches, see scope_skill_lab_worker.py
    --restore    back to the shared repository; always do it before going back to an older
                 version, and deploy the agents it lists again before that. The policy that
                 --apply put on CodeBuild's role stays; the CDK stack grants the same

Every step can be run again after an interruption or a failure, and completes what is missing.
No image and no repository is deleted.

Exit status: 0 nothing left to do, 1 something is left, stands in the way or failed,
2 unknown workspace.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CHECKLIST = """\
Before --apply, make sure that
  1. the backend runs this version and no older one is in use: an older one builds into the
     shared repository and does not know the others;
  2. in a workspace of another account, its role stack (infra/spoke/) is up to date;
  3. nobody deploys or releases until it is done.
Costs: ECR has no charge per repository. An image layer is stored once per repository, so the
base layers of each project's images are stored again ($0.10 per GB-month in most Regions),
and the images in the shared repository stay until an administrator deletes them. Delete them
only when no agent is listed any more: AgentCore pulls an image again whenever it starts a
version, also for a rollback."""


def _show(workspace) -> int:
    from app.services import image_repositories as repos
    from app.services import project_storage

    on = project_storage.per_project(workspace)
    print("images: one repository per project" if on else
          "images: one shared repository, which every agent that is built from an image can read")
    left = 0
    for state in repos.agents(workspace):
        if state.state != repos.OWN or not on:
            left += 1
            print(f"  agent {state.agent_id} (project {state.project_id}): "
                  f"{repos.STATES[state.state]}")
    for key in repos.installed(workspace):
        name = project_storage.PLATFORM_REPOS[key]
        done = repos.moved(workspace, key)
        left += not done
        print(f"  {name}: " + ("done" if done else "reads the shared repository: --platform"))
    print(CHECKLIST)
    blockers = repos.blockers(workspace)
    for blocker in blockers:
        print(f"IN THE WAY: {blocker}")
    return 1 if left or blockers or not on else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--workspace", metavar="ID", default="default")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--apply", action="store_true", help="one repository per project")
    action.add_argument("--narrow", action="store_true", help="narrow the agents' roles")
    action.add_argument("--platform", choices=("skill-lab", "coding"),
                        help="move one of the platform's own runtimes")
    action.add_argument("--restore", action="store_true", help="back to the shared repository")
    parser.add_argument("--build-role-checked", action="store_true",
                        help="with --apply: CodeBuild may push to the new repositories already")
    args = parser.parse_args(argv)

    # app imports after argparse, so --help works without config or AWS
    from app.services import image_repositories as repos
    from app.services import project_storage
    from app.services.workspace import context_for_workspace

    try:
        workspace = context_for_workspace(args.workspace)
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        if args.apply:
            repos.enable(workspace, print, build_role_checked=args.build_role_checked)
        elif args.narrow:
            repos.narrow(workspace, print)
        elif args.platform:
            key = {"skill-lab": project_storage.SKILL_LAB_REPO,
                   "coding": project_storage.CODING_REPO}[args.platform]
            if key not in repos.installed(workspace):
                raise repos.RepositoryError("this workspace does not have that runtime")
            repos.move_platform(workspace, key, print)
        elif args.restore:
            left = repos.restore(workspace, print)
            for agent_id in left:
                print(f"  agent {agent_id}: deploy it again with THIS version, and sign the "
                      "release if it has a gate, before going back to an older one")
            return 1 if left else 0
        return _show(workspace)
    except Exception as exc:  # noqa: BLE001 — an operator reads this, not a traceback
        print(f"FAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
