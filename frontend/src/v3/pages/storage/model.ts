import type { StorageEntry } from "../../../lib/api/storage";
import type { Signal } from "../../ui";

/** A check row's lamp: block → act, warn → wait; `info` rows are informational. */
export const SEVERITY_SIGNAL: Record<string, Signal> = { ok: "ok", warn: "wait", block: "act", info: "info" };
/** An entry's check status chip. */
export const STATUS_SIGNAL: Record<string, Signal> = { ok: "ok", warn: "wait", blocked: "act", unchecked: "off" };

/** Which mount routes an S3 Files / EFS entry offers (GLOSSARY): `endpoint` when its file
 *  system has no mount target — only PUBLIC agents on platform V2 can mount it, through the
 *  regional endpoint (an endpoint-only create, or a file system made outside a VPC);
 *  `both` once it has mount targets — VPC agents mount through them, PUBLIC V2 agents
 *  through the endpoint. None for an S3 bucket entry, or before a check read the targets. */
export function mountRouteOf(entry: StorageEntry): "endpoint" | "both" | null {
  if (entry.kind === "s3bucket" || !entry.checked_at) return null;
  return entry.mount_targets.length ? "both" : "endpoint";
}
