// What the Command center says needs someone, read once from every source: the headline,
// the list under it and its counts all come from here, so they cannot disagree.
import type { TFunction } from "i18next";

import type { AgentInfo, InboxEntry, InboxInfo, InboxItem, ObsDashboard, OnlineQuality } from "../../../lib/api";
import { v3TwinOf } from "../../nav";
import { attentionFor } from "../../signals";
import type { Signal } from "../../ui";
import { inboxSignal, qualitySignal } from "./modules";
import type { ReleaseSnapshot } from "./releases";

/** One read, as `useLoad` holds it. */
export interface Read<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
}

export interface HomeSources {
  agents: Read<AgentInfo[]>;
  /** null while the console runs without the release gate */
  releases: Read<ReleaseSnapshot> | null;
  traffic: Read<ObsDashboard>;
  quality: Read<OnlineQuality>;
  /** null for a member: only an administrator reads the inbox */
  inbox: Read<InboxInfo> | null;
  /** the project the page is in; entries of another one say so and switch to it */
  projectId?: string | null;
  /** that project is archived: nobody can change its agents or sign its releases */
  readOnly?: boolean;
}

export type SourceKey = "agents" | "releases" | "traffic" | "quality" | "inbox";

export interface TodoRow {
  key: string;
  /** names the sentence: `v3.home.todo.<kind>`, or an inbox item's / a job type's own */
  kind: "error_rate" | "deploy_failed" | "gate_blocked" | "gate_invalid" | "release_waiting" | "quality_low" | "inbox" | "job";
  /** the inbox item's key, or the job's type */
  of?: string;
  /** what an `inbox` row speaks for: the number it names may be more than it counts */
  item?: InboxItem;
  signal: Signal;
  /** sorts the list: lower first */
  rank: number;
  /** how many things the row stands for; the headline is the sum */
  count: number;
  name?: string;
  detail?: string | null;
  /** why an agent's outside access is paused, as codes */
  reasons?: string[];
  params?: Record<string, number | string>;
  at?: string | null;
  to: string;
  project?: string;
  /** `to` opens only in this other workspace */
  workspace?: { id: string; name: string };
}

export interface Note {
  key: string;
  kind: "deploying" | "leftover" | "inbox";
  of?: string;
  count: number;
  names?: { name: string; to: string }[];
  resources?: string[];
  to: string;
}

export interface HomeState {
  todo: TodoRow[];
  count: number;
  notes: Note[];
  /** sources that failed, or answered for only part of the fleet */
  missing: SourceKey[];
  /** running agents whose release state was not read */
  unreadReleases: number;
  /** sources not yet answered */
  pending: SourceKey[];
  checked: SourceKey[];
}

/** Above this share of failed requests in 24 h the error-rate card is red and the list says so. */
export const ERROR_RATE_RED = 0.05;

export function errorRateSignal(dash: ObsDashboard | null | undefined): Signal | undefined {
  const tiles = dash?.tiles;
  return tiles && tiles.traces.total > 0 && tiles.error_rate > ERROR_RATE_RED ? "act" : undefined;
}

/** A server-provided console path as the V3 page it opens, switching to `project` first. */
export function v3Href(to: string, project?: string | null): string {
  const [path, query = ""] = to.split("?");
  const href = v3TwinOf(path, query ? `?${query}` : "") ?? to;
  return project ? `${href}${href.includes("?") ? "&" : "?"}project=${encodeURIComponent(project)}` : href;
}

const agentHref = (id: string) => `/v3/agents?id=${encodeURIComponent(id)}`;
const gateHref = (id: string) => `/v3/gate?agent=${encodeURIComponent(id)}`;

const RANK = { error_rate: 0, deploy_failed: 1, gate_blocked: 2, alerts_firing: 3, quality_low: 4, action: 5, job: 6, gate_invalid: 7, release_waiting: 8, warn: 9 };

/** Requests failing now come first, then what is broken, then what waits on a decision. */
export function readHome(src: HomeSources): HomeState {
  const todo: TodoRow[] = [];
  const notes: Note[] = [];
  const agents = src.agents.data ?? [];
  const foreign = (e: InboxEntry) => (e.project && e.project.id !== src.projectId ? e.project : null);

  const tiles = src.traffic.data?.tiles;
  if (tiles && errorRateSignal(src.traffic.data)) {
    todo.push({
      key: "error_rate", kind: "error_rate", signal: "act", rank: RANK.error_rate, count: 1, to: "/v3/observability",
      params: { rate: `${(tiles.error_rate * 100).toFixed(1)}%`, total: tiles.traces.total, failed: tiles.traces.error },
    });
  }
  const q = src.quality.data;
  if (q && qualitySignal(q.mean) === "act") {
    todo.push({
      key: "quality_low", kind: "quality_low", signal: "act", rank: RANK.quality_low, count: 1, to: "/v3/tasks?tab=online",
      params: { score: `${Math.round((q.mean ?? 0) * 100)}%`, sessions: q.sessions },
    });
  }

  const deploying: { name: string; to: string }[] = [];
  for (const a of agents) {
    for (const hit of attentionFor(a, src.releases?.data?.states[a.id]?.pending ?? null)) {
      if (hit.kind === "deploying") {
        deploying.push({ name: hit.agentName, to: agentHref(a.id) });
        continue;
      }
      if (src.readOnly) continue;
      const deploy = hit.kind === "deploy_failed";
      todo.push({
        key: `${hit.kind}:${a.id}`, kind: hit.kind, signal: hit.signal, rank: RANK[hit.kind], count: 1, name: hit.agentName,
        detail: deploy ? a.error_summary : null, at: hit.at, to: deploy ? agentHref(a.id) : gateHref(a.id),
      });
    }
  }
  if (deploying.length > 0) {
    notes.push({ key: "deploying", kind: "deploying", count: deploying.length, names: deploying, to: "/v3/agents?status=wait" });
  }

  const listed = new Set(agents.map((a) => a.id));
  for (const item of src.inbox?.data?.items ?? []) {
    const entries = item.entries ?? [];
    if (item.key === "network_leftovers") {
      for (const e of entries) {
        notes.push({ key: `leftover:${e.id}`, kind: "leftover", count: 1, names: [{ name: e.name ?? e.id, to: "" }], resources: e.resources, to: v3Href(e.to) });
      }
    } else if (item.severity === "info") {
      notes.push({ key: item.key, kind: "inbox", of: item.key, count: item.count, to: v3Href(item.to) });
    } else if (item.key === "deploys_failed") {
      // the agent list, read with the page, speaks for this project; the inbox adds the others
      for (const e of entries.filter((row) => !listed.has(row.id))) {
        const other = foreign(e);
        todo.push({
          key: `deploy_failed:${e.id}`, kind: "deploy_failed", signal: "act", rank: RANK.deploy_failed, count: 1, name: e.name ?? e.id,
          detail: e.reason, at: e.at, to: v3Href(e.to, other?.id), project: other?.name,
        });
      }
    } else if (entries.length > 0) {
      for (const e of entries) {
        // in another workspace the project switcher remembers another project: always say which
        const other = e.workspace ? e.project : foreign(e);
        todo.push({
          key: `${item.key}:${e.id}`, kind: "job", of: e.type, signal: inboxSignal(item.severity),
          rank: item.key === "jobs_failed" ? RANK.job : item.severity === "action" ? RANK.action : RANK.warn,
          count: 1, name: e.name ?? undefined, params: e.target && { target: e.target.name },
          detail: e.reason, reasons: e.reasons, at: e.at, project: foreign(e)?.name, workspace: e.workspace ?? undefined,
          // on its own tab of the V3 detail page
          to: e.type === "external_entry_paused"
            ? `${agentHref(e.id)}&tab=access${other ? `&project=${encodeURIComponent(other.id)}` : ""}` : v3Href(e.to, other?.id),
        });
      }
    } else {
      const rank = item.key === "alerts_firing" ? RANK.alerts_firing : item.severity === "action" ? RANK.action : RANK.warn;
      todo.push({
        key: item.key, kind: "inbox", of: item.key, item, signal: inboxSignal(item.severity), rank,
        count: item.as_one ? 1 : item.count, to: v3Href(item.to),
      });
    }
  }
  todo.sort((a, b) => a.rank - b.rank || (b.at ?? "").localeCompare(a.at ?? ""));

  const sources = (["agents", "releases", "traffic", "quality", "inbox"] as const).flatMap((key) => {
    const r = src[key];
    return r ? [{ key, r }] : [];
  });
  const unreadReleases = (src.releases?.data?.unavailable ?? 0) + (src.releases?.data?.unchecked ?? 0);
  const missing = sources.filter(({ key, r }) => r.error !== null || (key === "releases" && unreadReleases > 0)).map((s) => s.key);
  return {
    todo,
    count: todo.reduce((n, row) => n + row.count, 0),
    notes,
    missing,
    unreadReleases,
    pending: sources.filter(({ key, r }) => r.data === null && !missing.includes(key)).map((s) => s.key),
    checked: sources.map((s) => s.key),
  };
}

/** The page's title. "All is well" needs every source to have answered. */
export function headline(t: TFunction, home: Pick<HomeState, "count" | "missing" | "pending">): string {
  if (home.count > 0) return t(home.missing.length > 0 ? "v3.home.atLeast" : "v3.home.needs", { count: home.count });
  if (home.missing.length > 0) return t("v3.home.unsure");
  return t(home.pending.length > 0 ? "v3.home.checking" : "v3.home.quiet");
}

/** "deploys, error rate and …" in the page's language. */
export function sourceNames(t: TFunction, keys: readonly SourceKey[], unreadReleases = 0): string {
  return keys.map((k) => (k === "releases" && unreadReleases > 0 ? t("v3.home.source.releasesOf", { count: unreadReleases }) : t(`v3.home.source.${k}`))).join(t("v3.home.listSep"));
}
