/**
 * The Greenlight steward page's pure rules: the live transcript a turn's SSE events
 * build, the change list the cards render, and what a card may offer. Nothing here
 * renders or fetches.
 */
import { parseTimestamp } from "./timestamps";
import type {
  GreenlightChange,
  GreenlightChangeStatus,
  GreenlightConversationStatus,
  GreenlightHistoryItem,
  GreenlightReadOnlyReason,
  GreenlightStatus,
  GreenlightTranscriptRow,
} from "./api/greenlight";

export const GREENLIGHT_CHANGE_POLL_MS = 3000;

/** The Greenlight page for one managed gateway (the governance page links here). */
export const greenlightPath = (gatewayId: string) =>
  `/v2/greenlight?gateway=${encodeURIComponent(gatewayId)}`;

/** Greenlight is on here and this caller may use or view it (`admin_only`, `members_read`). */
export function offered(status: GreenlightStatus): boolean {
  return status.enabled && !status.restricted;
}

/** One conversation on its gateway's page, in either console (`page` is its Greenlight path). */
export const conversationPath = (
  page: "/v2/greenlight" | "/v3/greenlight",
  item: Pick<GreenlightHistoryItem, "id" | "scope">,
) => `${page}?${new URLSearchParams({ gateway: item.scope.gateway_id ?? "", conversation: item.id })}`;

export interface GreenlightLiveRow {
  role: "user" | "assistant" | "launchpad" | "tool" | "error";
  text: string;
  streaming?: boolean;
  /** a tool row: whether the call worked (unset while it runs); never its output */
  ok?: boolean;
}

export type GreenlightTurnEvent =
  | { event: "delta"; data: { text: string } }
  | { event: "tool_call"; data: { name: string } }
  | { event: "tool_result"; data: { name: string; ok: boolean } }
  | { event: "tool"; data: { name: string } }
  | { event: "change"; data: GreenlightChange }
  | { event: "heartbeat"; data: Record<string, never> }
  | { event: "error"; data: { code?: string; message?: string } }
  | { event: "done"; data: { conversation_id: string } };

export function rowsFromTranscript(rows: GreenlightTranscriptRow[]): GreenlightLiveRow[] {
  return rows.map((r) => (r.role === "tool" && typeof r.ok === "boolean"
    ? { role: r.role, text: r.text, ok: r.ok }
    : { role: r.role, text: r.text }));
}

/** One SSE event folded into the live rows (a new array; the input is untouched). */
export function applyTurnEvent(rows: GreenlightLiveRow[], ev: GreenlightTurnEvent): GreenlightLiveRow[] {
  const last = rows[rows.length - 1];
  switch (ev.event) {
    case "delta":
      if (last && last.role === "assistant" && last.streaming) {
        return [...rows.slice(0, -1), { ...last, text: last.text + ev.data.text }];
      }
      return [...rows, { role: "assistant", text: ev.data.text, streaming: true }];
    case "tool_call":
      return [...endStreaming(rows), { role: "tool", text: ev.data.name }];
    case "tool_result": {
      // the call that just returned is the last tool row still without an answer
      for (let i = rows.length - 1; i >= 0; i--) {
        if (rows[i].role === "tool" && rows[i].ok === undefined) {
          return [...rows.slice(0, i), { ...rows[i], ok: ev.data.ok }, ...rows.slice(i + 1)];
        }
      }
      return rows;
    }
    case "error":
      return [...endStreaming(rows), { role: "error", text: ev.data.message || ev.data.code || "" }];
    case "done":
      return endStreaming(rows);
    default:
      return rows;
  }
}

function endStreaming(rows: GreenlightLiveRow[]): GreenlightLiveRow[] {
  return rows.map((r) => (r.streaming ? { ...r, streaming: false } : r));
}

/** Changes that still need the learner's eye: awaiting confirmation, running, or stopped
 * with an unknown outcome. They stay on top; every settled change follows by age. */
const NEEDS_ATTENTION: ReadonlySet<GreenlightChangeStatus> = new Set(["pending", "running", "unknown"]);

/** Insert or replace one change; open ones first, then newest first. */
export function upsertChange(list: GreenlightChange[], change: GreenlightChange): GreenlightChange[] {
  const rest = list.filter((c) => c.id !== change.id);
  return sortChanges([...rest, change]);
}

/**
 * Open changes first, then newest first whatever the outcome: a failed attempt must
 * not sit above the newer card that ran after it (the status is not an age).
 */
export function sortChanges(list: GreenlightChange[]): GreenlightChange[] {
  const rank = (c: GreenlightChange) => (NEEDS_ATTENTION.has(c.status) ? 0 : 1);
  return [...list].sort((a, b) =>
    rank(a) - rank(b)
    || (b.created_at ?? "").localeCompare(a.created_at ?? "")
    || b.id.localeCompare(a.id));
}

export type ChangeTone = "blue" | "green" | "orange" | "red" | "gray";

export function changeTone(status: GreenlightChangeStatus): ChangeTone {
  switch (status) {
    case "pending": return "orange";
    case "unknown": return "orange";
    case "running": return "blue";
    case "executed": return "green";
    case "failed": return "red";
    default: return "gray";
  }
}

/** Whether the code the learner typed is the change's code (the server checks again). */
export function codeMatches(typed: string, code: string | undefined): boolean {
  return !!code && typed.trim().toUpperCase() === code.toUpperCase();
}

/** A change still waiting on the learner (Confirm / Reject are offered). */
export const isPending = (c: GreenlightChange) => c.status === "pending" && !!c.code;
/** A confirmed change the backend is still running (the page polls it). */
export const isRunning = (c: GreenlightChange) => c.status === "running";

/** The plugin's answer as display text (pretty JSON, bounded). */
export function resultText(result: unknown, max = 8000): string {
  if (result === null || result === undefined) return "";
  const text = typeof result === "string" ? result : JSON.stringify(result, null, 2);
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/**
 * What a plan is, before its changes: the deployment, its mode, whether it stops
 * enforcing, and the engine's mode as it moves. Read from the plan itself, so a plan
 * that is not the one the learner picked reads wrong at a glance.
 */
export function planHead(plan: GreenlightChange["plan"]): string {
  if (!plan) return "";
  const parts = [`deployment ${plan.deployment}`, `mode ${plan.mode ?? "-"}`];
  if (plan.stop_enforcing) parts.push("stops enforcing");
  const engine = plan.engine;
  if (engine?.from || engine?.to) parts.push(`engine ${engine.from ?? "?"} → ${engine.to ?? "?"}`);
  else if (engine?.after) parts.push(`engine ${engine.after}`);
  return parts.join(" · ");
}

/** One line per change of an apply's plan: its operation and what it names. */
export function planLines(plan: GreenlightChange["plan"]): string[] {
  if (!plan) return [];
  return plan.changes.map((change) =>
    ["op", "name", "policy", "from", "to"]
      .filter((key) => change[key] !== undefined && change[key] !== null)
      .map((key) => (key === "op" ? String(change[key]) : `${key}=${planValue(change[key])}`))
      .join(" "));
}

/**
 * One value of a plan change as text. The plugin records a policy's state as an object,
 * e.g. a delete's `from` is `{hash, enforcementMode}`: show its mode (and a short hash),
 * never `[object Object]`.
 */
export function planValue(value: unknown): string {
  if (value === null || value === undefined) return "-";
  if (typeof value !== "object") return String(value);
  if (Array.isArray(value)) return `[${value.map(planValue).join(", ")}]`;
  const record = value as Record<string, unknown>;
  const mode = record.enforcementMode ?? record.mode;
  const hash = typeof record.hash === "string" ? record.hash.replace(/^sha256:/, "").slice(0, 8) : null;
  if (mode !== undefined && mode !== null) return hash ? `${String(mode)} (${hash})` : String(mode);
  if (hash) return hash;
  return JSON.stringify(value);
}

/** Whether a change has an outcome to show (it ran, or its run was stopped). */
export function hasOutcome(change: GreenlightChange): boolean {
  return change.status === "executed" || change.status === "failed" || change.status === "unknown";
}

/** What became of the plugin's run once an apply ended, as the backend recorded it. */
export interface GreenlightRun {
  closed: boolean;
  id?: string | null;
  status?: string | null;
  reason?: string;
  message?: string;
}

/** The run record an applied change carries (none for an Approve or a change that has not ended). */
export function changeRun(change: GreenlightChange): GreenlightRun | null {
  const result = change.result;
  if (!result || typeof result !== "object") return null;
  const run = (result as { run?: unknown }).run;
  if (!run || typeof run !== "object" || typeof (run as GreenlightRun).closed !== "boolean") return null;
  return run as GreenlightRun;
}

/** The i18n key and values of the line a card shows about its run (none when unknown). */
export function runNote(change: GreenlightChange): { key: string; values: Record<string, string> } | null {
  const run = changeRun(change);
  if (!run) return null;
  if (run.closed) {
    return { key: "v2.greenlight.runClosed", values: { id: run.id ?? "", status: run.status ?? "complete" } };
  }
  if (run.reason === "not_applied") return { key: "v2.greenlight.runOpenRetry", values: {} };
  return { key: "v2.greenlight.runOpenBlocked", values: { reason: run.reason ?? "unknown" } };
}

// ---------------------------------------------------------------------------
// history
// ---------------------------------------------------------------------------

export type HistoryTone = "orange" | "blue" | "green";

/** The chip a history entry wears: awaiting your confirmation, in progress, completed. */
export function statusTone(status: GreenlightConversationStatus): HistoryTone {
  return status === "awaiting" ? "orange" : status === "completed" ? "green" : "blue";
}

/** The i18n key of the line explaining why a conversation can only be read (none when it can be continued). */
export function readOnlyKey(reason: GreenlightReadOnlyReason | null): string | null {
  return reason ? `v2.greenlight.history.readOnly.${reason}` : null;
}

/** Whether an entry offers Delete: the caller's own, unless they may only view Greenlight. */
export const canDelete = (item: Pick<GreenlightHistoryItem, "owned" | "read_only_reason">) =>
  item.owned && item.read_only_reason !== "view_only";

/** Whether an entry is marked as belonging to a gateway that has started over. */
export const startedOver = (item: Pick<GreenlightHistoryItem, "started_over" | "read_only_reason">) =>
  !!item.started_over || item.read_only_reason === "reset";

/**
 * The texts that tell the reader to act (confirm, ask the steward, delete a dashboard),
 * and what a member who may only view reads instead: the same fact without the request,
 * true also in a conversation nobody can continue or decide any more (one a member
 * started, or one whose gateway started over).
 */
export const VIEWER_TEXT: ReadonlySet<string> = new Set([
  "changesSub", "noChanges", "commandLabel", "emptyThread", "startHint", "pickGateway", "desc", "descGateway",
  "unknownNote", "staleNote", "runOpenRetry", "runOpenBlocked", "resetDone", "resetDashboardFailed",
  "history.status.awaiting", "tool.greenlight_request_change",
]);

/** The key of a `v2.greenlight.*` text as this reader should see it. */
export function readerKey(key: string, viewOnly: boolean): string {
  const name = key.replace(/^v2\.greenlight\./, "");
  return viewOnly && VIEWER_TEXT.has(name) ? `v2.greenlight.viewer.${name}` : key;
}

/** What a member who may only view sees where the opened conversation would be. */
export type ReaderView = "none" | "open" | "missing" | "error" | "loading";

export function readerView(s: {
  conversationId: string | null;
  conversation: Pick<GreenlightHistoryItem, "id"> | null;
  missingId: string | null;
  error: string | null;
}): ReaderView {
  if (!s.conversationId) return "none";
  if (s.missingId === s.conversationId) return "missing";
  // another conversation stays loaded until the one in the URL has been read
  if (s.conversation?.id === s.conversationId) return "open";
  return s.error ? "error" : "loading";
}

/** Whether a card may offer Confirm / Reject: the conversation can be continued by the caller. */
export const canDecide = (conversation: Pick<GreenlightHistoryItem, "read_only"> | null) =>
  !!conversation && !conversation.read_only;

/** An entry's title, or the placeholder key when its conversation has none. */
export const historyTitle = (item: Pick<GreenlightHistoryItem, "title">) => item.title.trim();

/** A start time as the history shows it (the browser's locale; ledger times are UTC). */
export function formatStarted(iso: string | null | undefined): string {
  const date = parseTimestamp(iso);
  return date
    ? date.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })
    : "";
}

/** The i18n key of a history entry's status label. */
export const statusKey = (status: GreenlightConversationStatus) => `v2.greenlight.history.status.${status}`;

/**
 * The conversation the page opens by itself when it loads: the one the server named
 * (the caller's own unfinished chat of the last 24 hours), but only when the URL names
 * none and the page has not decided yet; otherwise nothing (a URL always wins).
 */
export function reopenTarget(
  urlConversation: string | null,
  resume: string | null,
  alreadyDecided: boolean,
): string | null {
  return alreadyDecided || urlConversation ? null : resume;
}

/** One line a Remove card shows about the gateway starting over. */
export interface GreenlightResetNote {
  key: string;
  values: Record<string, string>;
  /** the line is a problem (the dashboard could not be deleted): shown as a warning */
  failed: boolean;
}

/**
 * What a full Remove did besides removing the policies, as the backend recorded it on the
 * change's result (`gateway_reset`): the gateway started over, and its CloudWatch dashboard
 * was deleted — or could not be, which never undoes the Remove.
 */
export function resetNotes(change: GreenlightChange): GreenlightResetNote[] {
  const result = change.result;
  if (!result || typeof result !== "object") return [];
  const reset = (result as { gateway_reset?: unknown }).gateway_reset;
  if (!reset || typeof reset !== "object") return [];
  const notes: GreenlightResetNote[] = [
    { key: "v2.greenlight.resetDone", values: {}, failed: false },
  ];
  const dashboard = (reset as { dashboard?: { name?: string; deleted?: boolean; error?: string } }).dashboard;
  if (dashboard?.error) {
    notes.push({
      key: "v2.greenlight.resetDashboardFailed",
      values: { name: dashboard.name ?? "", error: dashboard.error },
      failed: true,
    });
  } else if (dashboard?.deleted) {
    notes.push({ key: "v2.greenlight.resetDashboardDeleted", values: { name: dashboard.name ?? "" }, failed: false });
  }
  return notes;
}
