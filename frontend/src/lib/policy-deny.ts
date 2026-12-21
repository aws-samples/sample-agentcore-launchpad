// Governance policy-deny card (V2 Chat): a Gateway tool call a Cedar policy denied.
import type { ChatHistoryMessage, ChatStreamPayload } from "./api";

/** One denied call, from the live `policy_denied` event or a restored `policy` row. */
export interface PolicyDeny {
  /** catalog tool name, e.g. `hr-database___create_payout` */
  tool: string;
  /** the Gateway's bracketed reason */
  reason: string;
  policyId: string | null;
  /** the denying gateway when the call went through the workspace gateway; a
   *  restored row has none (history keeps tool + reason only) */
  gatewayId: string | null;
  /** `output`: the call ran and a guardrail (interruptOutput / suppressOutput)
   *  blocked its result — not a refused call */
  stage: "input" | "output";
  /** when the call was blocked (ms since the epoch): a live card is as of now, a
   *  restored one as of its saved row. Sets the window of the decisions link. */
  at: number | null;
}

// mirrors backend app/services/policy_denials._OUTPUT_BLOCK_RE
const OUTPUT_BLOCKED_RE = /Output blocked by policy/i;

// mirrors backend app/services/policy_denials.DETERMINING_POLICY_RE
const DETERMINING_POLICY_RE = /Policy evaluation denied due to ([A-Za-z0-9][A-Za-z0-9_-]*)/i;

export function policyIdFrom(reason: string): string | null {
  return DETERMINING_POLICY_RE.exec(reason)?.[1] ?? null;
}

export function livePolicyDeny(
  payload: Partial<ChatStreamPayload>,
  now: number = Date.now(),
): PolicyDeny {
  const reason = payload.reason ?? "";
  return {
    tool: payload.tool ?? "",
    reason,
    policyId: payload.policy_id ?? policyIdFrom(reason),
    gatewayId: payload.gateway_id || null,
    stage: payload.stage ?? "input",
    at: now,
  };
}

export function restoredPolicyDeny(
  row: Pick<ChatHistoryMessage, "text" | "name"> & Partial<Pick<ChatHistoryMessage, "gateway_id" | "at">>,
): PolicyDeny {
  // the ledger stores UTC and serialises it without a zone: read it as UTC, not local time
  const at = row.at ? Date.parse(/(Z|[+-]\d\d:?\d\d)$/i.test(row.at) ? row.at : `${row.at}Z`) : NaN;
  return {
    tool: row.name ?? "",
    reason: row.text,
    policyId: policyIdFrom(row.text),
    gatewayId: row.gateway_id || null,
    stage: OUTPUT_BLOCKED_RE.test(row.text) ? "output" : "input",
    at: Number.isNaN(at) ? null : at,
  };
}

// the Decisions tab's windows (v2/format.ts RANGES), narrowest first
const WINDOWS: readonly (readonly [string, number])[] = [
  ["1h", 1],
  ["6h", 6],
  ["24h", 24],
];

/** The narrowest Decisions window that still reaches back to the blocked call. */
export function rangeAround(at: number | null, now: number = Date.now()): string {
  const ageHours = at === null ? 0 : Math.max(0, now - at) / 3_600_000;
  return WINDOWS.find(([, hours]) => ageHours < hours)?.[0] ?? "7d";
}

/** That gateway's 决策 (Decisions) tab, over a window around the blocked call; the
 *  Governance landing page when the gateway is not known. */
export function policyDenyHref(deny: PolicyDeny, now: number = Date.now()): string {
  if (!deny.gatewayId) return "/v2/governance";
  const params = new URLSearchParams({
    view: "gateway",
    gateway: deny.gatewayId,
    section: "decisions",
    range: rangeAround(deny.at, now),
  });
  return `/v2/governance?${params.toString()}`;
}
