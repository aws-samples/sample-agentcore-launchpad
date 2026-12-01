"""ECR digest resolution and the scan gate for the container deploy path (T10).

Two jobs, both about knowing exactly what is being deployed:

* **digest resolution** — the container path tags images `{agent}-v{version}`, a
  mutable tag. Deploying by tag means what a runtime executes can change under it
  without any record. `resolve_digest` turns the tag into the immutable
  `sha256:…` that `CreateAgentRuntime` is given instead.
* **the scan gate** — ECR scans on push (see `infra/stacks/base_stack.py`); this
  reads the result and lets the caller refuse to deploy a vulnerable image.

The client is passed in, not built here: ECR is not an AgentCore service, so it
does not belong behind `services/agentcore/client.py`, and the deployer already
constructs its own `s3`/`codebuild` clients the same way. Injection is what makes
these testable against a stub.
"""

import json
import time
from collections.abc import Callable
from typing import Any

# describe_image_scan_findings status values we care about. Anything else is
# treated as "the gate did not complete" rather than as clean.
SCAN_COMPLETE = "COMPLETE"
SCAN_IN_PROGRESS = "IN_PROGRESS"
SCAN_FAILED = "FAILED"
# Statuses that mean "the scan has not finished yet" — keep polling.
SCAN_PENDING = frozenset({SCAN_IN_PROGRESS, "PENDING"})
# How long a just-pushed image may have no scan record at all. Scan-on-push
# registers the scan a few seconds after the push, and until then
# describe_image_scan_findings raises ScanNotFoundException.
SCAN_NOT_FOUND_GRACE_S = 60


def _is_scan_not_found(exc: Exception) -> bool:
    """ECR's "no scan for this image (yet)" — botocore ClientError or modeled class."""
    code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
    return code == "ScanNotFoundException" or type(exc).__name__ == "ScanNotFoundException"


class ScanUnavailable(RuntimeError):
    """The scan result could not be read (not enabled, image gone, API error).

    Deliberately distinct from "scanned and clean" so a caller cannot mistake an
    absent gate for a passed one.
    """


class ScanTimeout(RuntimeError):
    """The scan was still running when the deadline passed."""


class ImageBlocked(RuntimeError):
    """The image carries findings at or above the configured severities."""


def resolve_digest(client: Any, repository: str, tag: str) -> str:
    """The immutable `sha256:…` digest currently behind `tag`."""
    response = client.describe_images(
        repositoryName=repository, imageIds=[{"imageTag": tag}]
    )
    details = response.get("imageDetails") or []
    if not details or not details[0].get("imageDigest"):
        raise ScanUnavailable(
            f"ECR returned no digest for {repository}:{tag} — cannot pin the "
            "deployment to an image"
        )
    return details[0]["imageDigest"]


def wait_for_scan(
    client: Any,
    repository: str,
    digest: str,
    timeout_s: int = 300,
    interval_s: int = 5,
    sleeper: Callable[[float], None] = time.sleep,
    on_status: Callable[[str], None] | None = None,
    not_found_grace_s: int = SCAN_NOT_FOUND_GRACE_S,
) -> dict[str, int]:
    """Poll until the push scan finishes; return its severity counts.

    Raises `ScanTimeout` if it is still running at the deadline and
    `ScanUnavailable` if the scan failed or the findings cannot be read — never a
    silent empty result, which would read as "clean".

    Right after a push ECR has no scan record yet (ScanNotFoundException); that is
    polled as "not started" for up to `not_found_grace_s` — reading it as "scanning
    unavailable" let freshly pushed images deploy unscanned. Past the grace the
    scan is taken to be missing (scan-on-push off).
    """
    started = time.monotonic()
    deadline = started + timeout_s
    last_status = None
    while True:
        try:
            response = client.describe_image_scan_findings(
                repositoryName=repository, imageId={"imageDigest": digest}
            )
        except Exception as exc:  # noqa: BLE001 — any read failure means no gate
            if _is_scan_not_found(exc) and time.monotonic() - started < min(
                not_found_grace_s, timeout_s
            ):
                if last_status != "NOT_STARTED" and on_status is not None:
                    on_status("NOT_STARTED")
                last_status = "NOT_STARTED"
                sleeper(interval_s)
                continue
            raise ScanUnavailable(
                f"could not read scan findings for {repository}@{digest}: {exc}"
            ) from exc

        status = (response.get("imageScanStatus") or {}).get("status", "UNKNOWN")
        if status != last_status and on_status is not None:
            on_status(status)
        last_status = status

        if status == SCAN_COMPLETE:
            findings = response.get("imageScanFindings") or {}
            return dict(findings.get("findingSeverityCounts") or {})
        if status == SCAN_FAILED:
            description = (response.get("imageScanStatus") or {}).get("description", "")
            raise ScanUnavailable(f"ECR scan failed for {repository}@{digest}: {description}")
        if status not in SCAN_PENDING:
            raise ScanUnavailable(
                f"unexpected ECR scan status {status!r} for {repository}@{digest}"
            )
        if time.monotonic() > deadline:
            raise ScanTimeout(
                f"ECR scan for {repository}@{digest} still {status} after {timeout_s}s"
            )
        sleeper(interval_s)


def blocking_findings(
    counts: dict[str, int], severities: list[str]
) -> dict[str, int]:
    """The subset of severity counts that should stop a deploy."""
    wanted = {severity.upper() for severity in severities}
    return {
        severity: count
        for severity, count in counts.items()
        if severity.upper() in wanted and count
    }


def blocking_packages(
    client: Any,
    repository: str,
    digest: str,
    severities: list[str],
    limit: int = 8,
) -> list[str]:
    """`CVE-… (package version)` for the findings that blocked, heaviest first.

    A count alone ("CRITICAL 4") does not tell an operator whether the problem is
    their own dependency or an unpatched OS package in the base image — which in
    practice it usually is, and which decides whether rebuilding can even help.
    Read separately from `wait_for_scan` so its contract stays "counts only", and
    best-effort: a failure here must not replace a real blocking error.
    """
    wanted = {severity.upper() for severity in severities}
    order = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFORMATIONAL", "UNDEFINED"]
    try:
        response = client.describe_image_scan_findings(
            repositoryName=repository, imageId={"imageDigest": digest}
        )
        findings = (response.get("imageScanFindings") or {}).get("findings") or []
    except Exception:  # noqa: BLE001 — advisory detail only
        return []

    def rank(finding: dict) -> int:
        severity = (finding.get("severity") or "").upper()
        return order.index(severity) if severity in order else 99

    out = []
    for finding in sorted(findings, key=rank):
        if (finding.get("severity") or "").upper() not in wanted:
            continue
        attributes = {
            attribute.get("key"): attribute.get("value")
            for attribute in finding.get("attributes") or []
        }
        package = attributes.get("package_name") or "?"
        version = attributes.get("package_version") or "?"
        out.append(f"{finding.get('name', '?')} ({package} {version})")
        if len(out) >= limit:
            break
    return out


def format_counts(counts: dict[str, int]) -> str:
    """Severity counts for a job-log line, heaviest first."""
    order = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFORMATIONAL", "UNDEFINED"]
    ranked = sorted(
        counts.items(),
        key=lambda item: (order.index(item[0].upper()) if item[0].upper() in order else 99),
    )
    return ", ".join(f"{severity} {count}" for severity, count in ranked) or "none"


# ---- image platforms (the CPU architecture a brought image was built for) ----------

# Every manifest shape ECR may return; without acceptedMediaTypes BatchGetImage
# converts an OCI image to a Docker v2 manifest and may hide an index.
MANIFEST_MEDIA_TYPES = [
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
]
_INDEX_TYPES = frozenset({
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
})
# The image-config `architecture` (GOARCH) a Runtime CPU architecture executes.
IMAGE_ARCH = {"ARM64": "arm64", "X86_64": "amd64"}
CONFIG_MAX_BYTES = 4 * 1024 * 1024


class ImagePlatformUnreadable(RuntimeError):
    """The image's manifest or config could not be read (no permission, gone, API
    error). Distinct from "read and mismatched" so a caller can degrade to a warning."""


def _fetch_config(url: str) -> dict[str, Any]:
    """GET a config blob through its presigned layer URL (no AWS credentials)."""
    import httpx

    with httpx.Client(timeout=20, follow_redirects=True) as client:
        res = client.get(url)
        res.raise_for_status()
        if len(res.content) > CONFIG_MAX_BYTES:
            raise ValueError("image config larger than 4 MiB")
        return res.json()


def image_platforms(
    client: Any, repository: str, image_id: dict[str, str],
    fetch: Callable[[str], dict[str, Any]] | None = None,
) -> set[str]:
    """The ``os/architecture`` set an ECR image runs on: every platform of a
    multi-architecture index (attestation entries ``unknown/unknown`` dropped), or the
    one platform in a single image's config blob. ``image_id`` is a BatchGetImage
    ``imageIds`` entry (``{"imageDigest": …}`` or ``{"imageTag": …}``). Raises
    `ImagePlatformUnreadable` when any read fails."""
    try:
        res = client.batch_get_image(repositoryName=repository, imageIds=[image_id],
                                     acceptedMediaTypes=MANIFEST_MEDIA_TYPES)
        images = res.get("images") or []
        if not images:
            failure = (res.get("failures") or [{}])[0]
            raise ImagePlatformUnreadable(
                f"{failure.get('failureCode') or 'ImageNotFound'}: "
                f"{failure.get('failureReason') or 'no manifest returned'}")
        manifest = json.loads(images[0].get("imageManifest") or "{}")
        media = images[0].get("imageManifestMediaType") or manifest.get("mediaType") or ""
        if media in _INDEX_TYPES or "manifests" in manifest:
            platforms = {
                f"{p.get('os')}/{p.get('architecture')}"
                for m in manifest.get("manifests") or []
                if (p := m.get("platform") or {}).get("architecture") not in (None, "unknown")
            }
            if not platforms:
                raise ImagePlatformUnreadable("the image index names no platform")
            return platforms
        config_digest = (manifest.get("config") or {}).get("digest")
        if not config_digest:
            raise ImagePlatformUnreadable("the image manifest has no config")
        url = client.get_download_url_for_layer(
            repositoryName=repository, layerDigest=config_digest)["downloadUrl"]
        config = (fetch or _fetch_config)(url)
    except ImagePlatformUnreadable:
        raise
    except Exception as exc:  # noqa: BLE001 — every read failure is "unreadable"
        code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
        raise ImagePlatformUnreadable(code or f"{type(exc).__name__}: {exc}") from exc
    arch = config.get("architecture")
    if not arch:
        raise ImagePlatformUnreadable("the image config names no architecture")
    return {f"{config.get('os') or 'linux'}/{arch}"}


def runs_on(platforms: set[str], cpu_architecture: str) -> bool:
    """Whether an image with ``platforms`` runs on a Runtime of ``cpu_architecture``."""
    return f"linux/{IMAGE_ARCH[cpu_architecture]}" in platforms


def cpu_architectures(platforms: set[str]) -> list[str]:
    """The Runtime CPU architectures an image with ``platforms`` can run on."""
    return [cpu for cpu in IMAGE_ARCH if runs_on(platforms, cpu)]
