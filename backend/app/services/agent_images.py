"""Which container image an agent may be deployed from.

`spec.byoc.image_uri` is what a request said, so it is only a name to look up. The platform's
repositories hold the images of every project (and of the platform's own runtimes), and their
tags follow the agents' names. So, before anything uses an address:

* it has to be one image of this workspace's account and Region, in the exact form ECR
  prints (`app.core.ecr_images.parse`);
* in a repository of the platform, the image has to be this project's (`_owner`): an agent of
  the project built it, or a row of `project_images` gives it to the project. What nothing is
  known about is refused;
  Its **content** is then the project's, and the content is all that is taken from the
  address: the agent is deployed from the shared repository or the project's own
  (`pulled_from`), never from another project's, because a role can only be given a whole
  repository. An image that is somewhere else is copied first (`adopt`);
* any other repository is the account owner's. It is open to every project, unless its
  `launchpad:project` tag names another one — the tag the permissions boundary of an isolated
  project already reads.

**An address is resolved once.** `resolve` asks ECR for the digest behind it and all tags of
that digest. The check, the CPU-architecture check, the role and AgentCore all get that one
`Image`, a repository and a digest; none of them reads the address again, so what was checked
is what is granted and deployed, also when the tag moves in between.

`check_spec` runs wherever a spec is saved. The deploy job checks again (`deployer/byoc.py`),
whatever started it. A refusal never says whether the image exists or whose it is.
"""

import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.ecr_images import ImageRef, parse
from app.core.errors import AppError, NotFoundError, aws_error_code, is_not_found
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent, Deployment, SpecSnapshot
from app.models.project_image import COPIED, EARLIER, MOVED, ProjectImage
from app.services import project_storage
from app.services.workspace import WorkspaceContext

logger = logging.getLogger(__name__)

BACKFILL_MARKER = "migration.project_images_v1"

# `container._image_ref`: every build of an agent is pushed as `<name>-v<version>`
_BUILD_TAG = re.compile(r"(?P<name>[a-z][a-z0-9-]*)-v[0-9]+")
_BUILDING_METHODS = ("container", "byoc")
# the runtimes the platform itself runs (skill_lab/worker_build.py, coding/image_build.py)
_PLATFORM_TAGS = ("skill-lab-worker-", "coding-runtime-")
_MISSING = frozenset({"ImageNotFoundException", "RepositoryNotFoundException",
                      "InvalidParameterException"})
_DENIED = frozenset({"AccessDenied", "AccessDeniedException"})
# the clock of ECR against the one that stamped the agent
_SKEW = timedelta(minutes=5)
# IAM names no time after which a changed policy is seen everywhere. Measured from inside a
# running agent (us-west-2, 2026-12-28, 24 grants): the first "allowed" comes after 6 s, then
# answers go back and forth, and the last "denied" was after 13 s in the median and 42 s at
# worst (49 s for a permission taken away). Nothing we can ask proves that it is over: one
# "allowed" does not, and on platform V1 an endpoint moves in seconds without starting the
# version. So: this long before an endpoint moves, and again before each retry of a move that
# failed (`move_endpoint`).
ROLE_CHANGE_S = 60
MOVE_RETRIES = 2
# every attempt of one move together, with the waits between them
MOVE_TIMEOUT_S = 600
_sleep = time.sleep  # injectable in tests

# whose an image of a platform repository is
OWN = "own"
OTHER_PROJECT = "other_project"
IN_USE_EARLIER = "in_use_earlier"  # allowed; only a row from the upgrade says so
UNKNOWN = "unknown"


def error_code(exc: Exception) -> str:
    return (aws_error_code(exc) if isinstance(exc, ClientError) else "") or type(exc).__name__


@dataclass(frozen=True)
class Image:
    ref: ImageRef  # by digest
    named: ImageRef  # as the spec names it
    tags: tuple[str, ...] = ()  # every tag of the digest
    pushed_at: datetime | None = None
    # a repository whose tags the workspace's credentials may not read
    tag_unread: bool = False

    @property
    def digest(self) -> str:
        return str(self.ref.digest)

    @property
    def uri(self) -> str:
        return self.ref.uri


def _invalid(workspace: WorkspaceContext, uri: Any) -> AppError:
    shown = ascii(str(uri)[:300])
    return AppError(
        "byoc.image_invalid",
        f"{shown} is not a private ECR image of this workspace — expected "
        f"{workspace.account_id}.dkr.ecr.{workspace.region}.amazonaws.com/<repository>:<tag> "
        "or @sha256:<digest>",
        {"image": shown}, status_code=422,
    )


def not_available(ref: ImageRef) -> NotFoundError:
    # the same for an image of another project, an unknown one and one that does not exist
    return NotFoundError(
        "byoc.image_not_available",
        f"image {ref.uri} is not available in this project — use an image one of the "
        "project's agents built, or push yours to a repository of your own in this account "
        "and Region. The running version of an agent is not affected.",
        {"image": ref.uri},
    )


def read(workspace: WorkspaceContext, uri: Any) -> ImageRef:
    """`parse`, for this workspace's registry; 422 `byoc.image_invalid`."""
    ref = uri if isinstance(uri, ImageRef) else parse(uri)
    if ref is None or (ref.account_id, ref.region) != (workspace.account_id, workspace.region):
        raise _invalid(workspace, uri)
    return ref


def resolve(workspace: WorkspaceContext, uri: Any, ecr: Any = None) -> Image:
    """The image behind an address now. 404 when there is none; a failed read raises."""
    ref = read(workspace, uri)
    client = ecr or workspace.client("ecr")
    try:
        found = client.describe_images(
            repositoryName=ref.repository, imageIds=[ref.image_id]).get("imageDetails") or []
    except Exception as exc:  # noqa: BLE001 — sorted by its code
        code = error_code(exc)
        if code in _MISSING:
            raise not_available(ref) from exc
        raise AppError(
            "byoc.image_unreadable",
            f"image {ref.uri} could not be looked up in ECR ({code}) — try again, or ask an "
            "administrator whether the workspace may read this repository",
            {"image": ref.uri, "reason": code}, status_code=502,
        ) from exc
    digest = str(found[0].get("imageDigest") or "") if found else ""
    pinned = parse(ref.at(digest).uri) if digest else None
    if pinned is None or (ref.digest and ref.digest != digest):
        raise not_available(ref)
    pushed = found[0].get("imagePushedAt")
    return Image(pinned, ref, tuple(found[0].get("imageTags") or ()),
                 pushed if isinstance(pushed, datetime) else None)


# ── whose an image is ────────────────────────────────────────────────────────


def _platform_roots(workspace: WorkspaceContext) -> set[str]:
    # the default name too: another Launchpad in the account pushes to it
    return {project_storage.shared_repo(workspace), project_storage.SHARED_ECR_REPO}


def in_platform_repository(workspace: WorkspaceContext, ref: ImageRef) -> bool:
    return any(ref.repository == root or ref.repository.startswith(f"{root}/")
               for root in _platform_roots(workspace))


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _builders(db: Session, digest: str) -> set[str | None]:
    """The projects whose agents built this digest. `Deployment.image_digest` is written by
    the build only (`container.build_and_push_image`), never for an image that was brought.
    In any workspace: a digest is the same image everywhere."""
    return set(db.scalars(select(Agent.project_id).join(
        Deployment, Deployment.agent_id == Agent.id).where(Deployment.image_digest == digest)))


def _named_by(
    db: Session, workspace_id: str, tags: Iterable[str], pushed_at: datetime | None,
) -> set[str | None]:
    """The projects whose agents' builds these tags can be: for images from before digests
    were recorded. A name can be used again after its agent was deleted, so every holder
    counts that existed when the image was pushed."""
    names = {m["name"] for tag in tags if (m := _BUILD_TAG.fullmatch(tag))}
    if not names:
        return set()
    holders = db.execute(select(Agent.project_id, Agent.created_at).where(
        Agent.workspace_id == workspace_id, Agent.name.in_(names),
        Agent.method.in_(_BUILDING_METHODS)))
    return {project for project, created in holders
            if pushed_at is None or created is None
            or _utc(created) <= _utc(pushed_at) + _SKEW}


def _rows(db: Session, workspace_id: str, project_id: str | None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for reference, source in db.execute(select(
            ProjectImage.reference, ProjectImage.source).where(
                ProjectImage.workspace_id == workspace_id,
                ProjectImage.project_id == project_id, ProjectImage.source != COPIED)):
        out.setdefault(reference, set()).add(source)
    return out


def owner(
    db: Session, workspace: WorkspaceContext, image: Image, project_id: str | None,
) -> str:
    """Whose an image of a platform repository is, for this project. The strongest evidence
    decides: rows for the digest, the project's own repository, the agents that built the
    digest, the agents its tags are named after, and last the rows of the upgrade."""
    roots = _platform_roots(workspace)
    with project_context(None):
        rows = _rows(db, workspace.id, project_id)
        if rows.get(image.digest, set()) - {EARLIER}:
            return OWN
        if image.ref.repository == f"{project_storage.shared_repo(workspace)}/{project_id}":
            return OWN
        if builders := _builders(db, image.digest):
            return OWN if project_id in builders else OTHER_PROJECT
        if named := _named_by(db, workspace.id, image.tags, image.pushed_at):
            return OWN if named == {project_id} else OTHER_PROJECT
    if image.ref.repository not in roots or any(
            tag.startswith(_PLATFORM_TAGS) for tag in image.tags):
        return OTHER_PROJECT
    named_as = (f"{image.ref.repository}:{tag}" for tag in image.tags)
    if any(reference in rows for reference in (image.digest, *named_as)):
        return IN_USE_EARLIER
    return UNKNOWN


def _another_projects_repository(
    db: Session, workspace: WorkspaceContext, ref: ImageRef, project_id: str | None, ecr: Any,
) -> bool | None:
    """Whether the repository is tagged for another project; None when its tags may not be
    read (a workspace role from before `ecr:ListTagsForResource` on every repository)."""
    from app.services import access
    from app.services.project_iam import PLATFORM_PROJECT
    from app.services.project_telemetry import SHARED_PROJECT, TAG_PROJECT

    if len(access.workspace_bindings(db, workspace.id)) < 2:
        return False
    arn = (f"arn:{workspace.partition}:ecr:{ref.region}:{ref.account_id}:repository/"
           f"{ref.repository}")
    try:
        tags = ecr.list_tags_for_resource(resourceArn=arn).get("tags") or []
    except Exception as exc:  # noqa: BLE001 — sorted by its code
        code = error_code(exc)
        if code in _DENIED:
            return None
        if code in _MISSING:
            return False  # nothing left to read; asked for a version that ran from it
        raise AppError(
            "byoc.image_unreadable",
            f"the tags of the repository of {ref.uri} could not be read ({code}) — try again",
            {"image": ref.uri, "reason": code}, status_code=502,
        ) from exc
    named = {t.get("Value") for t in tags if t.get("Key") == TAG_PROJECT} - {None, ""}
    return bool(named - {project_id, SHARED_PROJECT, PLATFORM_PROJECT})


def check(
    db: Session, workspace: WorkspaceContext, uri: Any, *, project_id: str | None = None,
    ecr: Any = None,
) -> Image:
    """The image behind ``uri``, which the project may use: else 422 `byoc.image_invalid`,
    404 `byoc.image_not_available`, or 502 `byoc.image_unreadable` when ECR does not
    answer. Nothing is written."""
    pid = project_id or current_project()
    client = ecr or workspace.client("ecr")
    try:
        image = resolve(workspace, uri, client)
    except NotFoundError:
        image = _copy_of(db, workspace, read(workspace, uri), pid, client)
        if image is None:
            raise
    if in_platform_repository(workspace, image.ref):
        if owner(db, workspace, image, pid) not in (OWN, IN_USE_EARLIER):
            raise not_available(image.named)
        return image
    foreign = _another_projects_repository(db, workspace, image.ref, pid, client)
    if foreign:
        raise not_available(image.named)
    if foreign is None:
        logger.info("workspace %s: the tags of repository %s cannot be read, so its project "
                    "is not checked", workspace.id, image.ref.repository)
    return replace(image, tag_unread=foreign is None)


def brought(spec: Any) -> str | None:
    """The address a spec (`AgentSpec` or its stored dict) brings; None when it names none."""
    get = spec.get if isinstance(spec, dict) else lambda key: getattr(spec, key, None)
    byoc = get("byoc")
    if get("method") != "byoc" or not byoc:
        return None
    read_ = byoc.get if isinstance(byoc, dict) else lambda key: getattr(byoc, key, None)
    return read_("image_uri") if read_("artifact_kind") == "container_image" else None


def check_spec(
    db: Session, workspace: WorkspaceContext, spec: Any, *, project_id: str | None = None,
) -> None:
    """`check` for a spec that is about to be saved. The spec keeps the address as it was
    written: a tag means "what it points to at the next deploy"."""
    if (uri := brought(spec)) is not None:
        check(db, workspace, uri, project_id=project_id)


# ── where a brought image is deployed from ───────────────────────────────────


def pulled_from(workspace: WorkspaceContext, ref: ImageRef, project_id: str | None) -> str:
    """The repository a checked image is deployed from, and the only one its agent's role is
    given for it. Of the platform's repositories these are the shared one and the project's
    own; the others are another project's, or another installation's. Where every project has
    its own (`project_storage.per_project`), the shared one still holds images of all of them,
    and it is not given to a role either."""
    shared = project_storage.shared_repo(workspace)
    own = f"{shared}/{project_id}"
    if not in_platform_repository(workspace, ref) or ref.repository == own:
        return ref.repository
    if project_id and project_storage.per_project(workspace):
        return own
    if ref.repository == shared:
        return shared
    return project_storage.ecr_repo(workspace, project_id)


def of_another_project(
    workspace: WorkspaceContext, refs: Iterable[ImageRef], project_id: str | None,
) -> list[ImageRef]:
    """Those of the images whose repository no role of this project is given: any of the
    platform's but the shared one and the project's own, and one tagged for another project."""
    from app.core.db import SessionLocal

    shared = project_storage.shared_repo(workspace)
    found: dict[str, bool] = {}
    refs = list(refs)
    db = SessionLocal()
    try:
        for ref in refs:
            if ref.repository not in found:
                found[ref.repository] = (
                    ref.repository not in (shared, f"{shared}/{project_id}")
                    if in_platform_repository(workspace, ref)
                    else (ref.account_id, ref.region) == (workspace.account_id, workspace.region)
                    and bool(_another_projects_repository(
                        db, workspace, ref, project_id, workspace.client("ecr"))))
    finally:
        db.close()
    return [ref for ref in refs if found[ref.repository]]


def _named_as(ref: ImageRef) -> str:
    return f"{ref.repository}:{ref.tag}"


def _copy_of(
    db: Session, workspace: WorkspaceContext, ref: ImageRef, project_id: str | None, ecr: Any,
) -> Image | None:
    """The copy `adopt` made of an image that is gone from the repository it is named in."""
    home = pulled_from(workspace, ref, project_id)
    if home == ref.repository:
        return None
    digest = ref.digest
    if digest is None:
        with project_context(None):
            digest = db.scalars(select(ProjectImage.digest).where(
                ProjectImage.workspace_id == workspace.id,
                ProjectImage.project_id == project_id, ProjectImage.source == COPIED,
                ProjectImage.reference == _named_as(ref))).first()
    if digest is None:
        return None
    try:
        return replace(resolve(workspace, replace(ref, repository=home).at(digest), ecr),
                       named=ref)
    except NotFoundError:
        return None


def adopt(
    db: Session, workspace: WorkspaceContext, image: Image, project_id: str | None, log: Any,
) -> Image:
    """The checked image in the repository `pulled_from` says, copied there when it is not."""
    home = pulled_from(workspace, image.ref, project_id)
    if home == image.ref.repository:
        return image
    from app.services import artifact_copy

    project_storage.ensure_build_repo(workspace, project_id, log)
    client = workspace.client("ecr")
    try:
        status = artifact_copy.copy_image(
            client, client, src_repo=image.ref.repository, dst_repo=home, digest=image.digest,
            tag=f"brought-{image.digest.removeprefix('sha256:')[:12]}")
    except ClientError as exc:
        raise AppError(
            "byoc.image_unreadable",
            f"image {image.named.uri} could not be copied to {home} ({error_code(exc)}) — the "
            "workspace's role may not read or write there; use an image that is there already, "
            "or release the agent again",
            {"image": image.named.uri, "reason": error_code(exc)}, status_code=502,
        ) from exc
    log(f"image {image.digest[:19]}… {status} in {home}")
    if image.named.tag:
        with project_context(None):
            row = db.scalars(select(ProjectImage).where(
                ProjectImage.workspace_id == workspace.id,
                ProjectImage.project_id == project_id, ProjectImage.source == COPIED,
                ProjectImage.reference == _named_as(image.named))).first()
            if row is not None:
                row.digest = image.digest
            elif project_id is not None:
                db.add(ProjectImage(
                    workspace_id=workspace.id, project_id=project_id, source=COPIED,
                    reference=_named_as(image.named), digest=image.digest))
            db.commit()
    return replace(image, ref=replace(image.ref, repository=home))


# ── what a role has to pull ──────────────────────────────────────────────────


def in_use(control_client: Any, runtime_id: str, *also: str | None) -> list[ImageRef]:
    """The images of `versions_in_use`."""
    return list(dict.fromkeys(
        ref for ref, _ in versions_in_use(control_client, runtime_id, *also)))


def versions_in_use(
    control_client: Any, runtime_id: str, *also: str | None,
) -> list[tuple[ImageRef, str]]:
    """The images, and the names of the roles, of the versions a runtime's endpoints serve or
    are moving to and of the versions ``also``: AgentCore pulls again whenever it starts one,
    with the role that version was published with."""
    from app.services.agentcore import runtime as rt

    versions: dict[str, None] = {}
    try:
        for endpoint in rt.list_runtime_endpoints(control_client, runtime_id):
            for key in ("liveVersion", "targetVersion"):
                if endpoint.get(key):
                    versions[str(endpoint[key])] = None
    except Exception as exc:  # noqa: BLE001 — a runtime that is gone serves nothing
        if not is_not_found(exc):
            raise
    versions.update({str(version): None for version in also if version})
    found: dict[tuple[ImageRef, str], None] = {}
    for version in versions:
        try:
            detail = rt.get_runtime(control_client, runtime_id, version=version)
        except Exception as exc:  # noqa: BLE001
            if is_not_found(exc):
                continue
            raise
        artifact = detail.get("agentRuntimeArtifact") or {}
        ref = parse((artifact.get("containerConfiguration") or {}).get("containerUri"))
        if ref is not None:
            found[(ref, str(detail.get("roleArn") or "").rsplit("/", 1)[-1])] = None
    return list(found)


def rollback_versions(agent: Any) -> list[str]:
    """The versions a rollback goes to next: of the release gate, with the one that serves by
    the ledger (it is next when a sign-off could not be recorded), and of an MCP server's tool
    review. Going back further gives the repository back first (`before_rollback`)."""
    from app.core.db import SessionLocal
    from app.dlc.releases import versions_to_keep
    from app.services import mcp_reviews

    db = SessionLocal()
    try:
        with project_context(None):
            found = sorted(versions_to_keep(db, agent))
            if (agent.spec or {}).get("protocol") == "mcp":
                # the newest two: one of them can be the one that serves
                found += [r.version for r in mcp_reviews.approved_versions(db, agent.id)[:2]]
    finally:
        db.close()
    return [str(version) for version in found if version]


def before_rollback(agent: Any, workspace: WorkspaceContext, control: Any, version: str) -> bool:
    """An endpoint is about to go back to ``version``: its role has what that one needs. True
    when the role was changed for it (`move_endpoint`)."""
    from app.services import agent_iam

    changed = agent_iam.allow_version(agent, workspace, control, version)
    if changed:
        _sleep(ROLE_CHANGE_S)
    return changed


def move_endpoint(move: Callable[[int], Any], *, role_changed: bool = False) -> Any:
    """``move(seconds it may take)``. After a change of the role a move that fails is tried
    again: AWS may not have seen the change yet (platform V2 starts the version to prepare its
    snapshot, so there a missing permission ends the move). One that takes too long is not."""
    from app.services.agent_iam import is_iam_propagation_error

    deadline = time.monotonic() + MOVE_TIMEOUT_S
    for left in range(MOVE_RETRIES if role_changed else 0, -1, -1):
        try:
            return move(max(1, int(deadline - time.monotonic())))
        except Exception as exc:
            again = isinstance(exc, RuntimeError) or is_iam_propagation_error(exc)
            if not left or not again or time.monotonic() + ROLE_CHANGE_S >= deadline:
                raise
            logger.warning("an endpoint did not move after its role was changed, trying again: %s",
                           exc)
            _sleep(ROLE_CHANGE_S)


# ── who else may use an image ────────────────────────────────────────────────


def remember(
    db: Session, workspace_id: str, project_id: str | None, references: Iterable[str],
    source: str,
) -> None:
    """Give these images to a project; the caller commits."""
    if project_id is None:
        return
    with project_context(None):
        rows = _rows(db, workspace_id, project_id)
    for reference in dict.fromkeys(references):
        if source not in rows.get(reference, set()):
            db.add(ProjectImage(workspace_id=workspace_id, project_id=project_id,
                                reference=reference, source=source))


def move(db: Session, workspace: WorkspaceContext, agent: Any, to_project_id: str) -> None:
    """An administrator moves an agent to another project. The images its settings name, also
    the ones it can be rolled back to, stay usable there; the ones it built stay usable for
    the project it leaves, whose other agents may run them. The caller commits.

    An image that cannot be looked up now, or that was not the project's, is left out: the
    move goes on, and the next deploy says so."""
    with project_context(None):
        built = set(db.scalars(select(Deployment.image_digest).where(
            Deployment.agent_id == agent.id, Deployment.image_digest.is_not(None))))
        specs = [agent.spec, *db.scalars(select(SpecSnapshot.spec).where(
            SpecSnapshot.agent_id == agent.id))]
    remember(db, workspace.id, agent.project_id, sorted(built), MOVED)
    named = {ref for spec in specs if (ref := parse(brought(spec or {})))
             and in_platform_repository(workspace, ref)}
    digests = set()
    for ref in named:
        try:
            digests.add(check(db, workspace, ref, project_id=agent.project_id).digest)
        except AppError as exc:
            logger.warning("agent %s moves without one of its images: %s", agent.id, exc.code)
    remember(db, workspace.id, to_project_id, sorted(digests), MOVED)


# ── once: what agents used before anything was checked ───────────────────────


def backfill(bind: Any) -> int:
    """Keep agents deployable that run an image somebody pushed to a platform repository by
    hand, or that a release copied there. Runs once (`BACKFILL_MARKER`), from the ledger
    alone. An image the ledger knows to be another project's is not recorded, and a recorded
    one loses against such evidence later (`owner`): using an image never made it one's own.

    An agent an administrator had moved keeps the image it was moved with, if the project it
    came from built it."""
    from sqlalchemy import insert, text

    from app.core.db import Base, _now_sql

    tables = Base.metadata.tables
    agents, snapshots, settings = (
        tables[t] for t in ("agents", "spec_snapshots", "platform_settings"))
    workspaces, deployments, audit = (
        tables[t] for t in ("workspaces", "deployments", "audit_events"))
    with bind.begin() as conn:
        if conn.scalar(select(settings.c.key).where(settings.c.key == BACKFILL_MARKER)):
            return 0
        roots = {wid: {str((resources or {}).get("ecr_repo") or ""),
                       project_storage.SHARED_ECR_REPO} - {""}
                 for wid, resources in conn.execute(
                     select(workspaces.c.id, workspaces.c.resources))}
        built: dict[str, set[str]] = {}
        for digest, project in conn.execute(select(
                deployments.c.image_digest, agents.c.project_id).join(
                    agents, agents.c.id == deployments.c.agent_id).where(
                        deployments.c.image_digest.is_not(None))):
            built.setdefault(digest, set()).add(project)
        holders: dict[tuple[str, str], set[str]] = {}
        for wid, name, project in conn.execute(select(
                agents.c.workspace_id, agents.c.name, agents.c.project_id).where(
                    agents.c.method.in_(_BUILDING_METHODS))):
            holders.setdefault((wid, name), set()).add(project)
        came_from: dict[str, set[str]] = {}
        for target in conn.scalars(select(audit.c.target).where(
                audit.c.action == "project.transfer")):
            agent_part, _, projects = str(target).partition(" project:")
            came_from.setdefault(agent_part.removeprefix("agent:"), set()).add(
                projects.partition("->")[0])

        rows: dict[tuple[str, str, str], str] = {}

        def add(agent_id: str, wid: str, project: str | None, spec: Any) -> None:
            ref = parse(brought(spec)) if isinstance(spec, dict) else None
            if ref is None or not project or ref.repository not in roots.get(wid, ()):
                return
            digest = ref.digest or str(
                ((spec.get("byoc") or {}).get("provenance") or {}).get("sha256") or "")
            builders = built.get(digest, set())
            if builders & came_from.get(agent_id, set()):
                rows[(wid, project, digest)] = MOVED
                return
            match = _BUILD_TAG.fullmatch(ref.tag or "")
            if builders or (match and holders.get((wid, match["name"]))) \
                    or (ref.tag or "").startswith(_PLATFORM_TAGS):
                return  # known: `owner` answers for it
            rows.setdefault((wid, project, ref.digest or f"{ref.repository}:{ref.tag}"), EARLIER)

        place = (agents.c.id, agents.c.workspace_id, agents.c.project_id)
        for *where, spec in conn.execute(select(*place, agents.c.spec)):
            add(*where, spec)
        for *where, spec in conn.execute(select(*place, snapshots.c.spec).join(
                snapshots, snapshots.c.agent_id == agents.c.id)):
            add(*where, spec)
        for (wid, project, reference), source in sorted(rows.items()):
            conn.execute(insert(ProjectImage).values(
                workspace_id=wid, project_id=project, reference=reference, source=source))
        conn.execute(text(
            "INSERT INTO platform_settings (key, value, updated_by, updated_at)"
            " VALUES (:k, 'done', 'migration', :now)"),
            {"k": BACKFILL_MARKER, "now": _now_sql()})
    if rows:
        logger.info("project images: recorded %d image(s) that agents already use", len(rows))
    return len(rows)


