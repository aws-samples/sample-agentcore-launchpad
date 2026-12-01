"""CodeBuild wrapper for the container image path (explicit client, injectable sleep)."""

import time
from collections.abc import Callable
from typing import Any

TERMINAL = {"SUCCEEDED", "FAILED", "FAULT", "TIMED_OUT", "STOPPED"}

# The workspace builder project (`launchpad-agent-builder`) is an ARM_CONTAINER on the
# AL2023 aarch64 standard image. An X86_64 agent's image is built natively on x86 by
# overriding the build environment per StartBuild — the same project, role and buildspec,
# no second project to bootstrap in every workspace. `docker build --platform` follows
# DOCKER_PLATFORM (the platform buildspec defaults it to linux/arm64).
X86_BUILD_ENVIRONMENT = {
    "environmentTypeOverride": "LINUX_CONTAINER",
    "imageOverride": "aws/codebuild/amazonlinux-x86_64-standard:5.0",
    "computeTypeOverride": "BUILD_GENERAL1_SMALL",
}
DOCKER_PLATFORM = {"ARM64": "linux/arm64", "X86_64": "linux/amd64"}


def start_image_build(
    client: Any,
    *,
    project: str,
    s3_bucket: str,
    s3_key: str,
    region: str,
    ecr_registry: str,
    ecr_repo: str,
    image_tag: str,
    cpu_architecture: str = "ARM64",
) -> str:
    """Start a docker build from a source zip on S3 for ``cpu_architecture`` (ARM64 on
    the project's own environment, X86_64 on the x86 override). Returns the build id."""
    if cpu_architecture not in DOCKER_PLATFORM:
        raise ValueError(f"unknown CPU architecture {cpu_architecture!r}")
    build = client.start_build(
        projectName=project,
        sourceTypeOverride="S3",
        sourceLocationOverride=f"{s3_bucket}/{s3_key}",
        environmentVariablesOverride=[
            {"name": "AWS_REGION", "value": region, "type": "PLAINTEXT"},
            {"name": "ECR_REGISTRY", "value": ecr_registry, "type": "PLAINTEXT"},
            {"name": "ECR_REPO", "value": ecr_repo, "type": "PLAINTEXT"},
            {"name": "IMAGE_TAG", "value": image_tag, "type": "PLAINTEXT"},
            {"name": "DOCKER_PLATFORM", "value": DOCKER_PLATFORM[cpu_architecture],
             "type": "PLAINTEXT"},
        ],
        **(X86_BUILD_ENVIRONMENT if cpu_architecture == "X86_64" else {}),
    )["build"]
    return build["id"]


def wait_build(
    client: Any,
    build_id: str,
    timeout_s: int = 1800,
    interval_s: int = 10,
    sleeper: Callable[[float], None] = time.sleep,
    on_phase: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Poll the build, streaming phase transitions; raise on any terminal failure."""
    deadline = time.monotonic() + timeout_s
    last_phase = None
    while True:
        build = client.batch_get_builds(ids=[build_id])["builds"][0]
        phase = build.get("currentPhase", "UNKNOWN")
        if phase != last_phase and on_phase:
            on_phase(phase)
        last_phase = phase
        status = build.get("buildStatus")
        if status in TERMINAL:
            if status != "SUCCEEDED":
                failed = [
                    f"{p.get('phaseType')}: {ctx.get('message', '')}"
                    for p in build.get("phases", [])
                    if p.get("phaseStatus") == "FAILED"
                    for ctx in p.get("contexts", [{}])
                ]
                raise RuntimeError(
                    f"codebuild {build_id} ended {status} — {'; '.join(failed) or 'see logs'}"
                )
            return build
        if time.monotonic() > deadline:
            raise TimeoutError(f"codebuild {build_id} still {phase} after {timeout_s}s")
        sleeper(interval_s)
