/**
 * Typed client of AWS Greenlight for Agents in Launchpad (`/api/greenlight-steward`,
 * backend `app/greenlight_steward`). A conversation has one scope: a gateway the
 * workspace manages with a policy engine attached (opened from the governance page),
 * or the refund lab in its lab project. Every call pins the project the page shows.
 *
 * The steward proposes; a change (Approve, Enforce, Switch to enforce, …) runs only
 * when its owner confirms it with its one-time code (`confirm`).
 */
import { ApiError, AUTH_UNAUTHORIZED_EVENT, getJson, sendJson } from "../api";
import { PROJECT_HEADER } from "../workspace-header";

export interface GreenlightFacts {
  scope: "refund_lab" | "gateway";
  profile: string;
  region: string;
  account: string;
  gateway_id: string;
  gateway_arn: string;
  policy_engine_arn: string;
  dashboard: string;
  results_bucket: string;
  results_key_prefix: string;
  project_dir: string;
}

/** Whether this account and Region can use the Greenlight preview (no AWS call). */
export interface GreenlightPreview {
  region: string;
  regions: string[];
  region_supported: boolean;
  account: string;
  /** the operator's allowlist: null when the operator did not state one */
  account_allowlisted: boolean | null;
  /** `denied` once a Greenlight call was refused for this account */
  access: "unknown" | "ok" | "denied";
  usable: boolean;
}

/** One scope a conversation may act on (`GET …/gateways/{id}`, or the refund lab). */
export interface GreenlightScopeInfo {
  model_id: string;
  facts: GreenlightFacts;
  preview: GreenlightPreview;
}

/** Whether the operator's plugin folder is the release the console was reviewed for. */
export interface GreenlightPluginCheck {
  installed: boolean;
  version: string | null;
  verified: boolean;
  usable: boolean;
  reason: "missing" | "version" | "scripts_changed" | null;
  expected_version: string;
  allow_unverified: boolean;
}

export type GreenlightStatus =
  | { enabled: false }
  | {
      enabled: true;
      installed: boolean;
      plugin?: GreenlightPluginCheck | null;
      model_id: string;
      preview: GreenlightPreview;
      /** the refund lab's scope, in its lab project only */
      refund_lab: GreenlightScopeInfo | null;
    };

export type GreenlightScopeRequest = { kind: "refund_lab" } | { kind: "gateway"; gateway_id: string };

export type GreenlightChangeKind =
  | "approve" | "enforce" | "deploy_log_only" | "deploy_per_policy" | "back_to_log_only"
  | "switch_to_enforce" | "switch_to_log_only" | "rollback" | "remove" | "accept";
export type GreenlightChangeStatus =
  | "pending" | "running" | "executed" | "failed" | "unknown" | "rejected" | "expired"
  | "superseded" | "stale";

/** A deployment plan as the plugin recorded it (read by the backend, never by the model). */
export interface GreenlightPlan {
  deployment: string;
  kind: string | null;
  mode: string | null;
  stop_enforcing?: boolean;
  /** the policy engine's mode as the plan moves it (absent on a change recorded before 0.2.2 support) */
  engine?: { from: string | null; to: string | null; after: string | null };
  changes: Array<Record<string, unknown>>;
}

export interface GreenlightChange {
  id: string;
  conversation_id: string;
  kind: GreenlightChangeKind;
  label: string;
  /** the exact checked plugin command that runs on confirm */
  command: string;
  /** the JSON it reads on stdin, when it takes `--input -` */
  stdin?: string | null;
  /** an apply's plan, read from the project */
  plan?: GreenlightPlan | null;
  /** what the model says the change does */
  summary: string;
  status: GreenlightChangeStatus;
  /** the one-time code: present only while the change is pending, for its owner */
  code?: string;
  decided_by: string | null;
  decided_at: string | null;
  created_at: string | null;
  expires_at: string | null;
  exit_code: number | null;
  result: unknown;
}

export interface GreenlightTranscriptRow {
  role: "user" | "assistant" | "launchpad";
  text: string;
  at: string;
}

export interface GreenlightConversation {
  id: string;
  scope: { kind: "refund_lab" | "gateway"; gateway_id: string | null };
  owner: string;
  busy: boolean;
  transcript: GreenlightTranscriptRow[];
  pending_changes: GreenlightChange[];
  created_at: string | null;
}

const base = "/api/greenlight-steward";
const conversation = (id: string) => `${base}/conversations/${encodeURIComponent(id)}`;
const change = (id: string) => `${base}/changes/${encodeURIComponent(id)}`;

export const greenlightApi = {
  status: (project: string | null) => getJson<GreenlightStatus>(base, project),
  gateway: (gatewayId: string, project: string | null) =>
    getJson<GreenlightScopeInfo>(`${base}/gateways/${encodeURIComponent(gatewayId)}`, project),
  createConversation: (scope: GreenlightScopeRequest, project: string | null) =>
    sendJson<GreenlightConversation>(`${base}/conversations`, "POST", { scope }, project),
  conversation: (id: string, project: string | null) =>
    getJson<GreenlightConversation>(conversation(id), project),
  change: (id: string, project: string | null) => getJson<GreenlightChange>(change(id), project),
  confirm: (id: string, code: string, project: string | null) =>
    sendJson<GreenlightChange>(`${change(id)}/confirm`, "POST", { code }, project),
  reject: (id: string, project: string | null) =>
    sendJson<GreenlightChange>(`${change(id)}/reject`, "POST", undefined, project),
};

/**
 * `POST …/conversations/{id}/turns` — one learner turn as an SSE stream, pinned to the
 * project. A non-2xx answer throws an `ApiError` (a 401 signs out, as the typed client).
 */
export async function openGreenlightTurn(
  conversationId: string,
  message: string,
  project: string | null,
  signal: AbortSignal,
): Promise<Response> {
  const res = await fetch(`${conversation(conversationId)}/turns`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      ...(project ? { [PROJECT_HEADER]: project } : {}),
    },
    body: JSON.stringify({ message }),
    signal,
  });
  if (!res.ok) {
    if (res.status === 401) window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    const body = (await res.json().catch(() => ({}))) as { code?: string; message?: string };
    throw new ApiError(body.code ?? `http.${res.status}`, body.message ?? res.statusText, null);
  }
  return res;
}
