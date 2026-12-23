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

/** Whether the plugin runs sandboxed with narrowed credentials (opt-in), and whether the
 *  sandbox verifies: while it is configured and not ready, nothing of the plugin runs. */
export type GreenlightIsolation =
  | { configured: false }
  | {
      configured: true;
      ready: boolean;
      reason: string | null;
      /** the last attempt to assume the plugin role: `unknown`, `ok` or an error code */
      credentials: string;
    };

export type GreenlightStatus =
  | { enabled: false; restricted?: undefined; read_only?: undefined }
  /** `admin_only` is set and the caller is not an administrator: nothing else is said */
  | { enabled: true; restricted: true; read_only?: undefined }
  /** `members_read` too: the caller reads the page and operates nothing */
  | {
      enabled: true;
      restricted?: undefined;
      read_only: true;
      /** the page's project is the refund lab's (its history has no gateway in the URL) */
      refund_lab: boolean;
    }
  | {
      enabled: true;
      restricted?: undefined;
      read_only?: undefined;
      admin_only?: boolean;
      /** members can read what is written on this page */
      members_read?: boolean;
      isolation?: GreenlightIsolation;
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
  role: "user" | "assistant" | "launchpad" | "tool";
  text: string;
  at: string;
  /** a tool row only: whether the call worked (its output is never stored) */
  ok?: boolean;
}

/** Derived from the conversation's changes, never stored (there is no "abandoned"). */
export type GreenlightConversationStatus = "awaiting" | "in_progress" | "completed";
/** Why a conversation can only be read: the gateway started over, or it is someone else's
 *  (a completed conversation of the caller's own can still be continued), or the caller is
 *  a member who may only view Greenlight, whoever started it (`members_read`). */
export type GreenlightReadOnlyReason = "reset" | "not_owner" | "view_only";

/** One entry of the gateway's history (and the head of an opened conversation). */
export interface GreenlightHistoryItem {
  id: string;
  /** the first user question; not editable */
  title: string;
  /** who started it */
  owner: string;
  /** the caller started it */
  owned: boolean;
  status: GreenlightConversationStatus;
  read_only: boolean;
  read_only_reason: GreenlightReadOnlyReason | null;
  /** its gateway started over since it began (also when another reason is given above) */
  started_over?: boolean;
  /** the assistant does not remember the earlier part (its session was reclaimed, no Memory events) */
  context_lost: boolean;
  scope: { kind: "refund_lab" | "gateway"; gateway_id: string | null };
  created_at: string | null;
  last_activity_at: string;
}

export interface GreenlightConversation extends GreenlightHistoryItem {
  busy: boolean;
  transcript: GreenlightTranscriptRow[];
  pending_changes: GreenlightChange[];
  /** its turns are written to the steward's dedicated Memory */
  memory_backed: boolean;
}

/** Whether the steward can resume a conversation after its Runtime session is reclaimed. */
export interface GreenlightMemoryState {
  wanted: boolean;
  configured: boolean;
  ready: boolean;
}

export interface GreenlightHistory {
  items: GreenlightHistoryItem[];
  /** the caller's own unfinished conversation active in the last 24 h, the page reopens it */
  resume: string | null;
  /** not sent to a member who may only view */
  memory?: GreenlightMemoryState;
}

/** The current project's conversations on every gateway (`kind=project`), from the ledger
 *  alone: nothing to reopen, no Memory state. */
export interface GreenlightProjectHistory extends GreenlightHistory {
  resume: null;
  memory?: undefined;
  /** older conversations were left out */
  capped: boolean;
}

/**
 * The backend's definite answers that Greenlight cannot act on a gateway: deleted, no
 * longer managed, its policy engine detached or (isolated) shared, or not an MCP gateway of
 * this workspace. Anything else (AWS refused, throttled or did not answer) says nothing
 * about the gateway.
 */
const GATEWAY_GONE: ReadonlySet<string> = new Set([
  "gateway_not_found", "gateway_not_managed", "no_policy_engine", "engine_shared", "gateway_unsupported",
].map((code) => `greenlight_steward.${code}`));

/** A gateway's scope, or why Greenlight cannot act on it. A failed read is neither: it throws. */
export type GreenlightGatewayRead = { scope: GreenlightScopeInfo; gone?: undefined } | { scope?: undefined; gone: string };

export async function readGreenlightGateway(gatewayId: string, project: string | null): Promise<GreenlightGatewayRead> {
  try {
    return { scope: await greenlightApi.gateway(gatewayId, project) };
  } catch (err) {
    if (err instanceof ApiError && GATEWAY_GONE.has(err.code)) return { gone: err.message };
    throw err;
  }
}

/** A change of the gateway's "all changes" list, with the conversation that produced it. */
export interface GreenlightScopeChange extends GreenlightChange {
  conversation: { id: string; exists: boolean; title: string; owner: string | null };
}

const base = "/api/greenlight-steward";
const scopeQuery = (scope: GreenlightScopeRequest) =>
  scope.kind === "gateway" ? `?kind=gateway&gateway_id=${encodeURIComponent(scope.gateway_id)}` : "?kind=refund_lab";
const conversation = (id: string) => `${base}/conversations/${encodeURIComponent(id)}`;
const change = (id: string) => `${base}/changes/${encodeURIComponent(id)}`;

export const greenlightApi = {
  status: (project: string | null) => getJson<GreenlightStatus>(base, project),
  gateway: (gatewayId: string, project: string | null) =>
    getJson<GreenlightScopeInfo>(`${base}/gateways/${encodeURIComponent(gatewayId)}`, project),
  history: (scope: GreenlightScopeRequest, project: string | null) =>
    getJson<GreenlightHistory>(`${base}/conversations${scopeQuery(scope)}`, project),
  projectHistory: (project: string | null) =>
    getJson<GreenlightProjectHistory>(`${base}/conversations?kind=project`, project),
  scopeChanges: (scope: GreenlightScopeRequest, project: string | null) =>
    getJson<GreenlightScopeChange[]>(`${base}/changes${scopeQuery(scope)}`, project),
  deleteConversation: (id: string, project: string | null) =>
    sendJson<{ deleted: string; memory_events: number }>(conversation(id), "DELETE", undefined, project),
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
