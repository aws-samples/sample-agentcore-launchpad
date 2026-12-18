/**
 * Typed client of the refund lab's Greenlight steward (`/api/greenlight-steward`,
 * backend `app/greenlight_steward`). Every call pins the project the page shows: the
 * steward only answers inside the configured refund lab project.
 *
 * The steward proposes; a change (Approve, Enforce, Switch to enforce, …) runs only
 * when its owner confirms it with its one-time code (`confirm`).
 */
import { ApiError, AUTH_UNAUTHORIZED_EVENT, getJson, sendJson } from "../api";
import { PROJECT_HEADER } from "../workspace-header";

export interface GreenlightFacts {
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

export type GreenlightStatus =
  | { enabled: false }
  | { enabled: true; installed: boolean; model_id: string; facts: GreenlightFacts };

export type GreenlightChangeKind =
  | "approve" | "enforce" | "switch_to_enforce" | "rollback" | "remove" | "accept";
export type GreenlightChangeStatus =
  | "pending" | "running" | "executed" | "failed" | "rejected" | "expired" | "superseded";

export interface GreenlightChange {
  id: string;
  conversation_id: string;
  kind: GreenlightChangeKind;
  label: string;
  /** the exact checked plugin command that runs on confirm */
  command: string;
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
  createConversation: (project: string | null) =>
    sendJson<GreenlightConversation>(`${base}/conversations`, "POST", undefined, project),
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
