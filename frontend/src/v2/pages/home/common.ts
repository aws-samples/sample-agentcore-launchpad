import type { TFunction } from "i18next";

import type { AgentInfo, InboxItem, OverviewInfo } from "../../../lib/api";
import { parseTimestamp } from "../../../lib/timestamps";

/**
 * Service-health rows (mirrors the classic Overview): "bootstrap" rows come from
 * `make bootstrap` — missing is something to fix; "usage" rows count what the
 * operator has created — missing is the normal state of a fresh account.
 */
export const SERVICES = [
  { id: "runtime", kind: "usage", to: "/v2/agents" },
  { id: "gateway", kind: "bootstrap", to: "/v2/governance" },
  { id: "memory", kind: "bootstrap", to: "/v2/memory" },
  { id: "registry", kind: "bootstrap", to: "/v2/registry" },
  { id: "policy", kind: "usage", to: "/v2/governance" },
  { id: "evaluation", kind: "usage", to: "/v2/eval/tasks" },
  { id: "observability", kind: "bootstrap", to: "/v2/observability" },
] as const;

/** `configured` is as far as an id in the workspace's settings goes: only a service the
 *  backend read from AWS for this answer is `ready`. */
export type ServiceState = "ready" | "configured" | "unknown" | "idle" | "pending";

export function serviceState(
  { id, kind }: Pick<(typeof SERVICES)[number], "id" | "kind">,
  info: OverviewInfo,
  activeAgents: number | null,
): ServiceState {
  if (id === "runtime") return (activeAgents ?? 0) > 0 ? "configured" : "idle";
  switch (info.service_state[id]) {
    case "verified":
      return "ready";
    case "configured":
      return "configured";
    case "unknown":
      return "unknown";
    default:
      return kind === "usage" ? "idle" : "pending";
  }
}

/** The few names an inbox item gives; of accounts about to expire, the soonest when there are more. */
export function sampleLine(t: TFunction, item: InboxItem): string {
  if (item.key !== "accounts_expiring") return item.sample.join(" · ");
  const list = item.sample.join(t("v2.inbox.listSep"));
  return item.count > item.sample.length ? t("v2.inbox.soonest", { list }) : list;
}

/** The period of the average score: its first and last scored run, one date when they agree. */
export function scorePeriod(score: OverviewInfo["eval_score"], lang: string): string {
  const day = (iso: string | null) =>
    parseTimestamp(iso)?.toLocaleDateString(lang, { year: "numeric", month: "short", day: "numeric" }) ?? "";
  const [from, to] = [day(score.from), day(score.to)];
  return from === to ? from : `${from} – ${to}`;
}

/**
 * The first-run hero's three routes to a first agent, in one place. `template`
 * points at the wizard until the scenario-template gallery ships — then only
 * this constant changes.
 */
export const FIRST_AGENT_PATHS = {
  assistant: "/v2/assistant",
  template: "/v2/agents?view=new",
  configure: "/v2/agents?view=new",
} as const;

/** One-line deploy progress for an agent row (same reading as the classic feed). */
export function stageSummary(agent: AgentInfo): string {
  const stages = agent.deployment?.stages ?? [];
  const failed = stages.find((s) => s.status === "failed");
  if (failed) return `${failed.name} ✕`;
  const running = stages.find((s) => s.status === "running");
  if (running) return `${running.name} ◐`;
  const done = stages.filter((s) => s.status === "succeeded" || s.status === "skipped").length;
  if (stages.length > 0 && done === stages.length) return "register ✓";
  return stages.length ? `${done}/${stages.length}` : "—";
}

// Per-viewer "new" marker for announcements: the newest publish time this browser
// has already shown. Browser storage may be unavailable (private mode) — then
// nothing is marked new, which is the safe reading.
const SEEN_KEY = "launchpad.v2.announcements.seenAt";

export function readSeenAt(): string | null {
  try {
    return localStorage.getItem(SEEN_KEY);
  } catch {
    return null;
  }
}

export function writeSeenAt(iso: string): void {
  try {
    localStorage.setItem(SEEN_KEY, iso);
  } catch {
    /* storage blocked — the marker simply stays off */
  }
}
