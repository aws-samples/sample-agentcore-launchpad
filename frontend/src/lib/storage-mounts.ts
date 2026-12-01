/**
 * BYO mounts (S3 Files / EFS) in the wizard — design storage-mounts §3 (S1).
 *
 * Every method mounts them now (`backend/app/schemas/agent.py` `BYO_MOUNT_METHODS`): as
 * a VPC mount inside the agent's network profile, or — with no profile — as an endpoint
 * mount through the regional endpoint (Runtime platform V2 only). Until the storage catalog exists a
 * mount is an inline access point ARN, which only an administrator may add or change
 * (D-2; the backend answers `storage.inline_not_allowed` otherwise): a member sees the
 * rows an administrator set, read-only, and may still re-publish with them.
 */
import type { AgentMethod } from "./agent-spec";
import type { StorageKind } from "./api/storage";
import { runtimeConfigSupported } from "./runtime-config";

/** The wizard's methods plus Studio (published from the canvas, not the wizard). */
export type MountMethod = AgentMethod | "studio";

/** Methods whose spec accepts BYO mounts — kept equal to the backend set. */
export const BYO_MOUNT_METHODS: readonly MountMethod[] = ["harness", "zip_runtime", "studio", "container", "byoc"];

export const byoMethod = (method: MountMethod) => BYO_MOUNT_METHODS.includes(method);

/** What the storage card shows for the BYO rows. */
export type ByoRowsMode = "hidden" | "edit" | "readonly";

/** Hidden where the method mounts none; editable for an administrator; otherwise
 *  read-only, and only when the agent already has some (nothing to show a member). */
export function byoRowsMode(method: MountMethod, isAdmin: boolean, hasRows: boolean): ByoRowsMode {
  if (!byoMethod(method)) return "hidden";
  if (isAdmin) return "edit";
  return hasRows ? "readonly" : "hidden";
}

/** Methods that cannot take an endpoint mount — kept equal to the backend's
 *  `ENDPOINT_MOUNT_UNSUPPORTED` (empty: the Harness takes them too, probed 2026-12-01). */
export const ENDPOINT_MOUNT_UNSUPPORTED: readonly MountMethod[] = [];

/**
 * Why an S3 Files / EFS mount of an agent without a network profile — an endpoint mount,
 * through the regional endpoint — cannot go on this agent: `"needsV2"` when its Runtime
 * platform is not V2 (an unset one too: the server refuses rather than guess),
 * `"unsupported"` for a method that takes none. Null when it can (the Harness has no
 * platform setting of its own).
 */
export function endpointMountIssue(
  method: MountMethod,
  runtimeConfig: { platform_version?: string } | null | undefined,
): "needsV2" | "unsupported" | null {
  if (ENDPOINT_MOUNT_UNSUPPORTED.includes(method)) return "unsupported";
  if (!runtimeConfigSupported(method)) return null;
  return runtimeConfig?.platform_version === "V2" ? null : "needsV2";
}

/** How the agent's S3 Files / EFS mounts are reached: through mount targets in its VPC
 *  (a network profile, or a container's legacy inline subnets) or the regional endpoint. */
export type MountRoute = "vpc" | "endpoint";

export const mountRoute = (form: { networkProfileId: string; inlineVpc?: boolean }): MountRoute =>
  form.networkProfileId || form.inlineVpc ? "vpc" : "endpoint";

/**
 * The network step an NFS-backed (S3 Files / EFS) mount still asks for (§3.2): none when
 * the agent has a profile, or when it can mount over the endpoint instead. An S3 bucket
 * mount needs none, so callers pass `hasByo` for NFS mounts only. A container agent may
 * still carry the legacy inline subnets / security groups instead (they predate
 * profiles), so it is never told to pick a profile here.
 */
export function mountNeedsProfile(form: {
  method: MountMethod;
  networkProfileId: string;
  hasByo: boolean;
  runtimeConfig?: { platform_version?: string } | null;
}): boolean {
  return form.hasByo && !form.networkProfileId && form.method !== "container" &&
    endpointMountIssue(form.method, form.runtimeConfig) !== null;
}

/** Why an S3 bucket mount cannot go on this agent, as the i18n key suffix of
 *  `v3.storage.picker.*`: the managed Harness drops the member (probe 2026-11-23), and a
 *  Runtime needs platform V2 — an agent whose settings are unset ("keep existing") may
 *  be on V1, and the server refuses unless V2 is chosen explicitly. Null for any other
 *  kind of storage, or when nothing stands in the way. */
export function bucketMountIssue(
  kind: StorageKind | undefined,
  method: MountMethod,
  runtimeConfig: { platform_version?: string } | null | undefined,
): "noHarness" | "needsV2" | null {
  if (kind !== "s3bucket") return null;
  if (method === "harness") return "noHarness";
  if (runtimeConfigSupported(method) && runtimeConfig?.platform_version !== "V2") return "needsV2";
  return null;
}
