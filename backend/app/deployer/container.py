"""Claude Agent SDK container path (方式A).

    generate  → assemble the ARM64 build context (Dockerfile + rendered main.py
                + .claude scaffold) from the AgentSpec
    package   → zip context → S3 → CodeBuild (docker build+push, phases streamed
                into the job log) → ECR image
    provision → reuse the shared execution role
    deploy    → CreateAgentRuntime(containerConfiguration) + poll READY
    register  → create/refresh the A2A registry record (auto-submit)
"""

import logging
import shutil
import time
from pathlib import Path
from typing import Any

from app.core.config import get_settings
from app.core.ecr_images import parse as parse_image
from app.core.errors import cleanup_error, is_not_found
from app.deployer import model_profile
from app.deployer.environment import runtime_environment
from app.deployer.filesystem import filesystem_configurations, runtime_update_mounts
from app.deployer.mounts import describe as describe_mounts
from app.deployer.mounts import published_mount_paths, with_mounts_env, with_prompt_note
from app.deployer.network import describe as describe_network
from app.deployer.network import spec_vpc
from app.deployer.pipeline import StageContext, StageResult, register_method
from app.deployer.runtime_config import runtime_config_kwargs
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import agent_iam, cost_tags, delegation, ecr, project_storage
from app.services import inbound_auth as inbound_auth_service
from app.services.agentcore import codebuild as cb
from app.services.agentcore import runtime as rt
from app.services.agentcore.client import control_client
from app.services.workspace import WorkspaceContext
from app.templates.claude_sdk_agent import TEMPLATE_DIR, assemble_build_context
from app.templates.claude_sdk_agent.skill_headers import keep_text_only

from .zip_runtime import bundle_spec_skills_into, sanitize_runtime_name

logger = logging.getLogger(__name__)


def platform_buildspec_path() -> Path:
    """The platform-owned CodeBuild recipe (docker build + push, ARM64).

    The launchpad-agent-builder project has no inline buildspec — it reads
    buildspec.yml from the source zip, so every build context this platform
    submits must ship this exact file. Callers that accept user-supplied build
    contexts (BYOC container_source) must copy it in OVERWRITING any
    buildspec.yml in the upload: the member controls the Dockerfile only,
    never the build recipe."""
    return TEMPLATE_DIR / "buildspec.yml"


def _image_ref(workspace: WorkspaceContext, agent: Agent) -> tuple[str, str, str]:
    """`(registry, repository, tag)` of the agent's image: the shared repository, or
    an isolated project's own once it is provisioned there (projects design §10.10)."""
    registry = f"{workspace.account_id}.dkr.ecr.{workspace.region}.amazonaws.com"
    repo = project_storage.ecr_repo(workspace, getattr(agent, "project_id", None))
    tag = f"{agent.name}-v{agent.version or '1'}"
    return registry, repo, tag


def _build_context(
    spec: AgentSpec, agent: Agent, log, workspace: WorkspaceContext
) -> Path:
    """Template files + rendered main.py, then spec.skills S3 prefixes into
    .claude/skills/{name}/ so the claude CLI discovers them next to agents/."""
    # the rendered prompt names the BYO mounts (storage-mounts §3.2)
    context_dir = assemble_build_context(
        with_prompt_note(spec), Path(f"/tmp/launchpad_ctx_{agent.name}")
    )
    if spec.skills:
        bundle_spec_skills_into(spec, context_dir / ".claude", log, workspace)
        keep_text_only(context_dir / ".claude" / "skills", log)
    return context_dir


def _stage_generate(ctx: StageContext, agent: Agent) -> StageResult:
    # the provision stage re-reads AgentSpec(**agent.spec): the resolved allow-list is
    # stored on the row before it derives the role
    spec = delegation.resolve_for_deploy(agent, AgentSpec(**agent.spec), ctx.log)
    context_dir = _build_context(spec, agent, ctx.log, ctx.workspace)
    files = sorted(str(p.relative_to(context_dir)) for p in context_dir.rglob("*") if p.is_file())
    ctx.scratch["context_dir"] = str(context_dir)
    ctx.log(f"build context assembled: {', '.join(files)}")
    return StageResult(detail=f"container context · {len(files)} files")


def build_and_push_image(
    ctx: StageContext, agent: Agent, archive: str, *, cpu_architecture: str = "ARM64"
) -> tuple[str, float]:
    """Upload one build-context archive → CodeBuild (ARM64, or the x86 build environment
    for an X86_64 BYOC agent) → ECR; pin + gate.

    The build/wait/digest/scan sequence shared by the container method and BYOC
    ``container_source``: uploads ``archive`` to ``builds/{agent.name}/source.zip``
    (under ``projects/<pid>/`` for an isolated project),
    runs the workspace's ``launchpad-agent-builder`` project, resolves the pushed
    tag to its immutable digest (recorded on the Deployment row so a resumed job
    re-uses the same image) and runs the scan gate. Returns
    ``(tag, minutes)`` and leaves ``image_digest``/``image_uri`` in scratch.
    """
    settings = get_settings()
    workspace = ctx.workspace
    bucket = workspace.resources.get("artifacts_bucket")
    project = workspace.resources.get("codebuild_project")
    if not bucket or not project:
        raise RuntimeError(
            "artifacts_bucket/codebuild_project missing from this workspace's "
            "resource map — run its bootstrap"
        )

    s3_key = project_storage.artifact_key(
        getattr(agent, "project_id", None), f"builds/{agent.name}/source.zip"
    )
    workspace.client("s3").upload_file(archive, bucket, s3_key)
    ctx.log(f"source zip uploaded → s3://{bucket}/{s3_key}")

    project_storage.ensure_build_repo(workspace, getattr(agent, "project_id", None), ctx.log)
    registry, repo, tag = _image_ref(workspace, agent)
    codebuild = workspace.client("codebuild")
    t0 = time.monotonic()
    build_id = cb.start_image_build(
        codebuild,
        project=project,
        s3_bucket=bucket,
        s3_key=s3_key,
        region=workspace.region,
        ecr_registry=registry,
        ecr_repo=repo,
        image_tag=tag,
        cpu_architecture=cpu_architecture,
    )
    ctx.log(f"codebuild started · {build_id} · {cb.DOCKER_PLATFORM[cpu_architecture]}")
    cb.wait_build(codebuild, build_id, on_phase=lambda p: ctx.log(f"codebuild phase: {p}"))
    mins = (time.monotonic() - t0) / 60

    # Pin the deployment to the image that was just pushed, not to the tag: the tag
    # is mutable, so deploying by it means what the runtime executes can change
    # with no record of it.
    ecr_client = workspace.client("ecr")
    digest = ecr.resolve_digest(ecr_client, repo, tag)
    _record_image_digest(ctx, digest)
    ctx.scratch["image_digest"] = digest
    ctx.scratch["image_uri"] = f"{registry}/{repo}@{digest}"
    ctx.log(f"image pushed · {registry}/{repo}:{tag} · {digest}")

    _run_scan_gate(ctx, ecr_client, repo, digest, settings)
    return tag, mins


def _stage_package(ctx: StageContext, agent: Agent) -> StageResult:
    from app.deployer.input_contract import record_input_contract

    spec = AgentSpec(**agent.spec)
    context_dir = Path(
        ctx.scratch.get("context_dir")
        or assemble_build_context(spec, Path(f"/tmp/launchpad_ctx_{agent.name}"))
    )
    archive = shutil.make_archive(str(context_dir) + "_src", "zip", context_dir)
    tag, mins = build_and_push_image(ctx, agent, archive)
    digest = ctx.scratch["image_digest"]
    record_input_contract(ctx, (context_dir / "main.py").read_text(encoding="utf-8"))
    return StageResult(detail=f"codebuild · arm64 · {mins:.1f}m → :{tag} @ {digest[:19]}…")


def _record_image_digest(ctx: StageContext, digest: str) -> None:
    """Persist the digest on the Deployment row so the console can report exactly
    what is deployed and a resumed job re-uses the same image."""
    from app.models.ledger import Deployment

    db = ctx.session()
    try:
        row = db.get(Deployment, ctx.deployment_id) if ctx.deployment_id else None
        if row is not None:
            row.image_digest = digest
            db.commit()
    finally:
        db.close()


def _run_scan_gate(
    ctx: StageContext, ecr_client: Any, repo: str, digest: str, settings: Any
) -> None:
    """Refuse to deploy an image whose push scan reports blocking findings.

    Runs here rather than in the deploy stage so a blocked image never reaches
    CreateAgentRuntime. Naturally idempotent on resume: reading a scan result does
    not change anything.

    A scan that could not be read (not enabled, API error) or did not finish is
    reported as exactly that — never folded into "clean", which would let an
    absent gate read as a passed one.
    """
    if not settings.image_scan_enabled:
        ctx.log("image scan gate disabled (image_scan_enabled=false) — image NOT scanned")
        return
    severities = settings.image_scan_block_severities
    try:
        counts = ecr.wait_for_scan(
            ecr_client,
            repo,
            digest,
            timeout_s=settings.image_scan_timeout_s,
            on_status=lambda s: ctx.log(f"image scan: {s}"),
        )
    except (ecr.ScanTimeout, ecr.ScanUnavailable) as exc:
        # Deliberately not fatal: an unreadable scan is an infrastructure gap, not
        # evidence of a vulnerable image, and failing every deploy on it would make
        # the platform unusable the moment scanning misbehaves. Loud instead.
        ctx.log(f"image scan gate did NOT complete — {exc}. Deploying unscanned.")
        return

    ctx.log(f"image scan findings · {ecr.format_counts(counts)}")
    blocking = ecr.blocking_findings(counts, severities)
    if blocking:
        packages = ecr.blocking_packages(ecr_client, repo, digest, severities)
        listed = f" — {'; '.join(packages)}" if packages else ""
        raise RuntimeError(
            f"image {repo}@{digest} has blocking vulnerabilities "
            f"({ecr.format_counts(blocking)}) at or above {', '.join(severities)}"
            f"{listed}. Rebuild on a patched base image, or set "
            "image_scan_block_severities / image_scan_enabled=false to deploy anyway."
        )


def _vpc(spec: AgentSpec, workspace_id: str | None = None) -> dict | None:
    """networkModeConfig input: the spec's network profile resolved (design §12.6),
    None = PUBLIC. BYO mounts require a network (the spec refuses them without), on
    this method as on every other (storage-mounts §3.2)."""
    return spec_vpc(spec, workspace_id)


def _stage_provision(ctx: StageContext, agent: Agent, iam_client: Any = None) -> StageResult:
    spec = AgentSpec(**agent.spec)
    role_arn, detail = agent_iam.provision_execution_role(
        agent, spec, get_settings(), ctx.workspace, ctx.log, iam=iam_client,
        image=parse_image(built_image_uri(ctx, agent)),
    )
    ctx.scratch["execution_role_arn"] = role_arn
    return StageResult(detail=detail)


def built_image_uri(ctx: StageContext, agent: Agent) -> str:
    """The image this job built: what the role is given and what is deployed."""
    registry, repo, tag = _image_ref(ctx.workspace, agent)
    return (
        ctx.scratch.get("image_uri")
        or _recorded_digest_uri(ctx, registry, agent)
        # Only reached for a deployment created before digests were recorded; the tag is
        # mutable, so this is a fallback, not a path to rely on.
        or f"{registry}/{repo}:{tag}"
    )


def _recorded_digest_uri(ctx: StageContext, registry: str, agent: Agent) -> str | None:
    """`registry/repo@sha256:…` from the Deployment row, for a resumed job whose
    package stage already ran and left nothing in scratch. The repository new builds go to
    can have changed since (a project's own became ready): it is the one that has the
    digest."""
    from app.models.ledger import Deployment
    from app.services.artifact_copy import image_present

    db = ctx.session()
    try:
        row = db.get(Deployment, ctx.deployment_id) if ctx.deployment_id else None
        digest = row.image_digest if row is not None else None
    finally:
        db.close()
    if not digest:
        return None
    repos = project_storage.ecr_repos(ctx.workspace, getattr(agent, "project_id", None))
    repo = repos[0]
    if len(repos) > 1:
        ecr_client = ctx.workspace.client("ecr")
        repo = next((r for r in repos if image_present(ecr_client, r, digest)), repo)
    return f"{registry}/{repo}@{digest}"


def _stage_deploy(ctx: StageContext, agent: Agent) -> StageResult:
    workspace = ctx.workspace
    client = control_client(workspace)
    mode = ctx.scratch.get("mode", "create")
    db = ctx.session()
    try:
        row = db.get(Agent, agent.id)
        resolved_auth = inbound_auth_service.resolve_for_agent(row, db)
        authorizer = inbound_auth_service.authorizer_configuration(resolved_auth)
        vpc = _vpc(AgentSpec(**row.spec), row.workspace_id)
        ctx.log(f"network: {describe_network(vpc)}")
        if mounts := describe_mounts(AgentSpec(**row.spec)):
            ctx.log(mounts)
        # §10.8: an isolated project's model through its inference profile
        model_env = model_profile.model_environment(
            row.project_id, AgentSpec(**row.spec), workspace, ctx.log
        )

        def _kwargs() -> dict:
            spec = AgentSpec(**row.spec)
            environment = with_mounts_env(
                runtime_environment(spec, workspace.resources, agent_id=agent.id,
                                    workspace_id=agent.workspace_id or ""), spec
            )
            environment.update(model_env)
            return {
                "container_uri": built_image_uri(ctx, row),
                "role_arn": ctx.scratch.get("execution_role_arn")
                or workspace.resources.get("execution_role_arn", ""),
                "environment": environment,
                "filesystem_configurations": filesystem_configurations(spec, row.id) or None,
                "vpc": vpc,
                # Echoed on every update; omitting (None = IAM) resets a JWT
                # runtime back to SigV4 — that IS the JWT→IAM transition.
                "authorizer_configuration": authorizer,
                # cost-tags §1.2: the full set (agent id, workspace) on create and update
                "tags": cost_tags.agent_tags(row, row.workspace_id),
                **runtime_config_kwargs(spec),
            }

        if mode == "update" and row.resource_id:  # re-publish → UpdateAgentRuntime (new version)
            runtime_id = row.resource_id
            # keep the mounts added outside the platform (UpdateAgentRuntime would
            # detach them): the spec's entries + the live runtime's foreign ones
            live = rt.get_runtime(client, runtime_id)
            spec = AgentSpec(**row.spec)
            update_kwargs = {
                **_kwargs(),
                **runtime_config_kwargs(spec, updating=True, live=live),
                "filesystem_configurations": runtime_update_mounts(
                    client, runtime_id, spec, live_runtime=live, agent_id=row.id,
                    managed_paths=published_mount_paths(db, row.id), vpc=vpc, log=ctx.log),
            }
            updated = agent_iam.retry_iam_propagation(
                lambda: rt.update_container_runtime(client, runtime_id=runtime_id,
                                                    **update_kwargs),
                ctx.log,
            )
            row.version = str(updated.get("agentRuntimeVersion", row.version or "1"))
            db.commit()
            ctx.log(
                f"UpdateAgentRuntime accepted · runtimeId {runtime_id} · "
                f"new version {row.version} · inbound auth {resolved_auth.mode}"
            )
        elif row.resource_id:
            runtime_id = row.resource_id
            ctx.log(f"resuming — runtime {runtime_id} already created, polling status")
        else:
            created = agent_iam.retry_iam_propagation(
                lambda: rt.create_container_runtime(
                    client, runtime_name=sanitize_runtime_name(row.name), **_kwargs()
                ),
                ctx.log,
            )
            runtime_id = created["agentRuntimeId"]
            row.resource_id = runtime_id
            row.arn = created["agentRuntimeArn"]
            row.version = str(created.get("agentRuntimeVersion", "1"))
            db.commit()
            ctx.log(
                f"CreateAgentRuntime accepted · runtimeId {runtime_id} · "
                f"inbound auth {resolved_auth.mode}"
            )

        ready = rt.wait_runtime_ready(
            client, runtime_id, on_status=lambda s: ctx.log(f"runtime status: {s}")
        )
        row.arn = ready["agentRuntimeArn"]
        # The inbound-auth snapshot lands only once the runtime is READY on the
        # version that carries it: a Create/Update that is accepted and then
        # fails leaves the ledger on the mode the live runtime still serves.
        # A resumed job (create already accepted, or an update re-issued)
        # reaches this line too, so the snapshot is never skipped.
        inbound_auth_service.record_deployed_auth(row, resolved_auth)
        from app.deployer.input_contract import stamp_input_contract

        stamp_input_contract(ctx, db, row)
        db.commit()
        return StageResult(detail=f"READY · {ready['agentRuntimeArn']}")
    finally:
        db.close()


def _stage_register(ctx: StageContext, agent: Agent) -> StageResult:
    from app.deployer.registration import register_stage

    return register_stage(ctx, agent)


STAGES = {
    "generate": _stage_generate,
    "package": _stage_package,
    "provision": _stage_provision,
    "deploy": _stage_deploy,
    "register": _stage_register,
}

register_method("container", STAGES)


def delete_agent_resources(
    agent: Agent, workspace: WorkspaceContext, iam_client: Any = None
) -> None:
    if not agent.resource_id:
        return
    client = control_client(workspace)
    # a gated agent serves through named endpoints; AgentCore refuses to delete a
    # runtime that still has them (Agent-DLC §6)
    from app.dlc.releases import delete_endpoints, delete_runtime_or_defer

    delete_endpoints(agent, client)
    delete_runtime_or_defer(agent, client)
    # With per-agent roles the whole role goes away (routers/agents.py), which takes
    # its inline policies with it. This cleanup is only still needed for the
    # shared-role fallback, where a stale launchpad-fs-<agent> policy would otherwise
    # accumulate on a principal every agent assumes — the exact problem T3 is about.
    settings = get_settings()
    if settings.per_agent_execution_roles:
        return
    role_arn = agent_iam.shared_role_arn(workspace)
    if role_arn:
        role_name = role_arn.rsplit("/", 1)[-1]
        policy_name = agent_iam.fs_policy_name(agent.name)
        try:
            iam = iam_client or workspace.client("iam")
            iam.delete_role_policy(RoleName=role_name, PolicyName=policy_name)
        except Exception as exc:  # noqa: BLE001 — absent on most agents
            if not is_not_found(exc):
                logger.warning(
                    "container delete %s: inline policy %s left on role %s: %s",
                    agent.name, policy_name, role_name, cleanup_error(exc),
                )
