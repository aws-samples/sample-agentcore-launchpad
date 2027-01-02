import type { AgentInfo } from "../../../lib/api";
import { parseTimestamp } from "../../../lib/timestamps";
import type { TableSort } from "../../ui";

/**
 * The V2 agents list keeps its filters and its order in the URL so a detail round-trip,
 * a reload or a shared link lands on the same list. `""` is the default — "all", and for
 * `sort` the last updated first — and is never written.
 *
 * Note `method` doubles as the wizard's prefill param under `?view=new`, so these
 * keys are carried into `view=detail|identity` but never into `view=new`.
 */
export interface AgentsListFilters {
  q: string;
  status: AgentInfo["status"] | "";
  method: AgentInfo["method"] | "";
  sort: AgentsSort;
}

/** The column to sort by, `-` for descending. `""` = `-updated`, the time the list shows. */
export type AgentsSort = "" | "updated" | "name" | "-name";

export const LIST_DEFAULTS: AgentsListFilters = { q: "", status: "", method: "", sort: "" };

const LIST_KEYS = ["q", "status", "method", "sort"] as const;

const STATUSES: readonly AgentInfo["status"][] = ["draft", "deploying", "active", "failed", "deleted"];
const METHODS: readonly AgentInfo["method"][] = [
  "harness",
  "zip_runtime",
  "container",
  "studio",
  "byoc",
  "discovered_runtime",
];
const SORTS: readonly AgentsSort[] = ["updated", "name", "-name"];

function pick<T extends string>(allowed: readonly T[], value: string | null): T | "" {
  return allowed.find((v) => v === value) ?? "";
}

/** Filters from the URL; an unknown status, method or sort falls back to its default. */
export function parseListParams(params: URLSearchParams): AgentsListFilters {
  return {
    q: params.get("q") ?? "",
    status: pick(STATUSES, params.get("status")),
    method: pick(METHODS, params.get("method")),
    sort: pick(SORTS, params.get("sort")),
  };
}

/** A copy of `prev` with the filters written (defaults removed); other params such as
 *  `view` / `id` are kept as they are. */
export function writeListParams(prev: URLSearchParams, filters: AgentsListFilters): URLSearchParams {
  const next = new URLSearchParams(prev);
  for (const key of LIST_KEYS) {
    const value = filters[key];
    if (value) next.set(key, value);
    else next.delete(key);
  }
  return next;
}

/** Only the list's own (valid, non-default) filter params: where Back from a sub-view goes. */
export function listOnly(params: URLSearchParams): URLSearchParams {
  return writeListParams(new URLSearchParams(), parseListParams(params));
}

/** A sub-view (`detail`, `identity`) of one agent that keeps the list filters, so its
 *  Back returns to the same filtered list. */
export function withView(params: URLSearchParams, view: string, id: string): URLSearchParams {
  return writeListParams(new URLSearchParams({ view, id }), parseListParams(params));
}

/** `sort` as the table's header shows it. */
export function sortState(sort: AgentsSort): TableSort {
  if (sort === "name" || sort === "-name") return { key: "name", dir: sort === "name" ? "asc" : "desc" };
  return { key: "updated", dir: sort === "updated" ? "asc" : "desc" };
}

/** What a click on a column's header sorts by: names from A, times from the newest, then the reverse. */
export function nextSort(sort: AgentsSort, column: string): AgentsSort {
  if (column === "name") return sort === "name" ? "-name" : "name";
  return sort === "" ? "updated" : "";
}

/** A sorted copy. Names as shown, in the language's own order; an agent without a time is last. */
export function sortAgents(agents: AgentInfo[], sort: AgentsSort, language: string): AgentInfo[] {
  const { key, dir } = sortState(sort);
  const sign = dir === "asc" ? 1 : -1;
  if (key === "name") {
    const { compare } = new Intl.Collator(language, { numeric: true });
    return [...agents].sort((a, b) => sign * compare(a.display_name || a.name, b.display_name || b.name));
  }
  const at = (a: AgentInfo) => parseTimestamp(a.updated_at)?.getTime() ?? null;
  return [...agents].sort((a, b) => {
    const [x, y] = [at(a), at(b)];
    return x === null || y === null ? Number(x === null) - Number(y === null) : sign * (x - y);
  });
}
