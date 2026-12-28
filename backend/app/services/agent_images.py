"""Which container image an agent may be deployed from.

`spec.byoc.image_uri` is what a request said, so it is only a name to look up. The platform's
repositories hold the images of every project (and of the platform's own runtimes), and their
tags follow the agents' names. So, before anything uses an address:

* it has to be one image of this workspace's account and Region, in the exact form ECR
  prints (`app.core.ecr_images.parse`);
* in a repository of the platform, the image has to be this project's (`_owner`): an agent of
  the project built it, or a row of `project_images` gives it to the project. What nothing is
  known about is refused;
* any other repository is the account owner's. It is open to every project, unless its
  `launchpad:project` tag names another one — the tag the permissions boundary of an isolated
  project already reads.

**An address is resolved once.** `resolve` asks ECR for the digest behind it and all tags of
that digest; the check, the CPU-architecture check and AgentCore get that `Image`, so what
was checked is what is deployed, also when the tag moves in between.

`check_spec` runs wherever a spec is saved. The deploy job checks again (`deployer/byoc.py`),
whatever started it. A refusal never says whether the image exists or whose it is.
"""

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from botocore.exceptions import ClientError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.ecr_images import ImageRef, parse
from app.core.errors import AppError, NotFoundError, aws_error_code
from app.core.project_scope import current_project, project_context
from app.models.ledger import Agent, Deployment, SpecSnapshot
from app.models.project_image import EARLIER, MOVED, ProjectImage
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

# whose an image of a platform repository is
OWN = "own"
OTHER_PROJECT = "other_project"
IN_USE_EARLIER = "in_use_earlier"  # allowed; only a row from the upgrade says so
UNKNOWN = "unknown"


def _code(exc: Exception) -> str:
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
        code = _code(exc)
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
                ProjectImage.project_id == project_id)):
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
        if image.ref.repository in {f"{root}/{project_id}" for root in roots}:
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
        code = _code(exc)
        if code in _DENIED:
            return None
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
    image = resolve(workspace, uri, client)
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


# ── what a role has to pull ──────────────────────────────────────────────────


def in_use(control_client: Any, runtime_id: str) -> list[ImageRef]:
    """The images of the versions a runtime's endpoints serve, or are moving to."""
    from app.services.agentcore import runtime as rt

    versions: dict[str, None] = {}
    for endpoint in rt.list_runtime_endpoints(control_client, runtime_id):
        for key in ("liveVersion", "targetVersion"):
            if endpoint.get(key):
                versions[str(endpoint[key])] = None
    found: dict[ImageRef, None] = {}
    for version in versions:
        artifact = rt.get_runtime(
            control_client, runtime_id, version=version).get("agentRuntimeArtifact") or {}
        ref = parse((artifact.get("containerConfiguration") or {}).get("containerUri"))
        if ref is not None:
            found[ref] = None
    return list(found)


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


