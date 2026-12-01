"""spec.filesystem → the AgentCore ``filesystemConfigurations`` union list.

One mapping for every method that mounts storage: the container runtime, the
Strands zip runtime, BYOC and the managed Harness (inside its
``environment.agentCoreRuntimeEnvironment``). BYO mounts (S3 Files / EFS) are
accepted on every method of ``schemas/agent.BYO_MOUNT_METHODS``, next to the managed
session storage entry: as VPC mounts inside the agent's network profile (storage-mounts
§3), or as endpoint mounts from a PUBLIC agent on platform V2 — ``AgentSpec`` refuses
them on any other method, and on PUBLIC without V2.

Update semantics differ per API (probed live 2026-10-04, us-west-2):
UpdateAgentRuntime *clears* an omitted ``filesystemConfigurations``, while
UpdateHarness *keeps* an omitted ``environment`` and replaces the list wholesale
when one is sent (``[]`` detaches everything).
"""

from app.schemas.agent import AgentSpec, endpoint_mount_refusal
from app.services.agentcore.filesystem_kinds import (  # noqa: F401 — re-exported
    BYO_KINDS,
    NFS_KINDS,
    S3_BUCKET_KIND,
    member_kind,
    needs_vpc,
    outputs_prefix,
    per_session_prefix,
)


def filesystem_configurations(spec: AgentSpec, agent_id: str | None = None) -> list[dict]:
    """The AWS shapes for ``spec.filesystem``; ``[]`` when nothing is mounted.

    ``agent_id`` is the agent the spec belongs to: a per-session S3 bucket mount's
    prefix names it (``<entry prefix><agent_id>/{runtimeSessionId}/``), so every caller
    that has the agent must pass it, and a spec with such a mount raises ``ValueError``
    without one rather than send a wrong prefix."""
    fs = spec.filesystem
    out: list[dict] = []
    if fs.session_storage:
        out.append({"sessionStorage": {"mountPath": fs.session_storage.mount_path}})
    for mount in fs.s3_files:
        out.append({"s3FilesAccessPoint": {
            "accessPointArn": mount.access_point_arn, "mountPath": mount.mount_path,
        }})
    for mount in fs.efs:
        out.append({"efsAccessPoint": {
            "accessPointArn": mount.access_point_arn, "mountPath": mount.mount_path,
        }})
    from app.services.storage_mounts import filesystem_entries

    out.extend(filesystem_entries(spec, agent_id))  # catalog mounts (storage-mounts §4.2)
    outputs = outputs_entry(spec, agent_id)
    if outputs is not None:
        out.append(outputs)
    return out


def outputs_entry(spec: AgentSpec, agent_id: str | None) -> dict | None:
    """The ``s3BucketMount`` of the session output folder (``filesystem.outputs``), or
    ``None`` when the agent has none. The bucket and project segment are stamped on the
    spec when it is stored; an unstamped one raises ``ValueError`` rather than send a
    mount the platform cannot grant (like a per-session mount without its agent)."""
    outputs = spec.filesystem.outputs
    if outputs is None:
        return None
    if not outputs.resolved:
        raise ValueError("the session output folder was not stamped with its bucket — "
                         "re-save the agent")
    if not agent_id:
        raise ValueError("the session output folder needs its agent id")
    return {S3_BUCKET_KIND: {
        "bucket": outputs.bucket, "mountPath": outputs.mount_path,
        "prefix": outputs_prefix(outputs.project_key, agent_id),
    }}


def mount_path(entry: dict) -> str:
    """The ``mountPath`` of one filesystemConfigurations union member ('' if none)."""
    for member in entry.values():
        if isinstance(member, dict) and member.get("mountPath"):
            return str(member["mountPath"]).rstrip("/")
    return ""


def merge_live(live: list[dict] | None, platform_entries: list[dict], *,
               managed_paths=(), on_conflict=None) -> list[dict]:
    """The list an update sends: the platform's entries, plus every live entry made
    outside the platform (design storage-mounts §3.2).

    Both update APIs replace the list wholesale (UpdateAgentRuntime even clears an
    omitted one), so a mount added in the AWS console would be detached by the next
    re-publish unless it is read back and sent again. A live entry is the platform's —
    and dropped — when it is session storage, sits at one of the spec's mount paths,
    or at one of ``managed_paths`` (paths an earlier publish of this agent set, so a
    mount removed from the spec is detached). Any other entry is kept. A live entry at
    a spec path the platform never set that differs from the spec's is a conflict: the
    spec wins and ``on_conflict`` gets one line for the deploy log."""
    spec_paths = {mount_path(fs): fs for fs in platform_entries}
    managed = {str(p).rstrip("/") for p in managed_paths}
    kept = []
    for fs in live or []:
        if "sessionStorage" in fs:
            continue
        path = mount_path(fs)
        if path in spec_paths:
            if path not in managed and fs != spec_paths[path] and on_conflict is not None:
                on_conflict(f"mount {path}: the live entry (set outside the platform) is "
                            "replaced by the spec's")
            continue
        if path in managed:
            continue
        kept.append(fs)
    return [*platform_entries, *kept]


def external_entries(live: list[dict] | None, platform_entries: list[dict],
                     managed_paths=()) -> list[dict]:
    """The live entries ``merge_live`` keeps: those made outside the platform."""
    return merge_live(live, platform_entries, managed_paths=managed_paths)[
        len(platform_entries):]


def runtime_update_mounts(control, runtime_id: str, spec: AgentSpec, *, managed_paths,
                          vpc, log, live_runtime: dict | None = None,
                          agent_id: str | None = None) -> list[dict] | None:
    """``filesystemConfigurations`` for an UpdateAgentRuntime: the spec's entries plus
    the mounts on the live runtime that the platform did not set. Without them the
    update would detach a mount added in the AWS console. On PUBLIC an NFS-backed mount
    (S3 Files / EFS) can only be an endpoint mount, which needs platform V2: a PUBLIC
    runtime the spec keeps on V2 keeps them, any other PUBLIC runtime has them detached
    and the deploy log says so. An external ``s3BucketMount`` works on PUBLIC and is
    kept."""
    from app.services.agentcore import runtime as rt

    platform = filesystem_configurations(spec, agent_id)
    # Reuse the deployer's read for both mounts and Runtime billing preservation.
    # Existing callers without a detail still perform exactly one live read.
    detail = live_runtime if live_runtime is not None else rt.get_runtime(control, runtime_id)
    live = detail.get("filesystemConfigurations") or []
    kept = external_entries(live, platform, managed_paths)
    detach = vpc is None and not endpoint_capable(spec)
    if detach:
        for fs in kept:
            if needs_vpc(fs):
                log(f"mount {mount_path(fs)}: set outside the platform, detached: on the "
                    "PUBLIC network S3 Files / EFS mount through the regional endpoint, "
                    "which needs Runtime platform V2")
        kept = [fs for fs in kept if not needs_vpc(fs)]
    for fs in kept:
        log(f"mount {mount_path(fs)}: set outside the platform, kept on this update")
    merged = merge_live(live, platform, managed_paths=managed_paths, on_conflict=log)
    merged = [*platform, *kept] if detach else merged
    return merged or None


def endpoint_capable(spec: AgentSpec) -> bool:
    """A PUBLIC agent of this spec may carry endpoint mounts (its method and Runtime
    platform take them, `schemas/agent.endpoint_mount_refusal`) — whether or not its own
    spec has any; an external one on the live runtime is kept on that ground."""
    return endpoint_mount_refusal(str(getattr(spec, "method", "") or ""),
                                  getattr(spec, "platform_version", None)) is None
