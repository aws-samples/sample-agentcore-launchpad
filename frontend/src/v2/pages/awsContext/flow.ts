import type { AgentContextSource, ContextQueryResult } from "../../../lib/api/awsContext";
import { citationEntries } from "./graph";
import type { PlaygroundTurn } from "./playgroundState";

/** The summary is a TSV preview, sometimes cut mid-record. Never fill in missing cells. */
export function previewTable(result: ContextQueryResult) {
  const lines = result.summary.replace(/\r\n/g, "\n").split("\n");
  if (result.truncated) lines.pop();
  else {
    while (lines.at(-1) === "") lines.pop();
    if (/^\(\d+ rows?\)$/.test(lines.at(-1) ?? "")) lines.pop();
  }
  const header = lines.shift()?.split("\t");
  if (!header?.length || !header.every((label) => label.trim()) ||
      (header.length === 1 && result.row_count == null)) return null;
  const rows = lines.map((line) => line.split("\t"));
  if (rows.some((row) => row.length !== header.length) ||
      (result.row_count != null && !result.truncated && result.row_count !== rows.length)) return null;
  return { header, rows };
}

export function sourceCategory(source: AgentContextSource) {
  if (source.kind === "document") return "documents";
  if (source.queryResult) return "results";
  if (source.kind === "edge") return "edges";
  if (source.nodeType === "AWS::CONTEXT::TABLE") return "tables";
  if (source.nodeType === "AWS::CONTEXT::COLUMN") return "columns";
  if (source.ontology || source.nodeType?.includes("ONTOLOGY")) return "terms";
  return "other";
}

export function breakdown(sources: AgentContextSource[]) {
  const counts = new Map<ReturnType<typeof sourceCategory>, number>();
  for (const s of sources) {
    const category = sourceCategory(s);
    counts.set(category, (counts.get(category) ?? 0) + 1);
  }
  return [...counts.entries()].sort((a, b) => b[1] - a[1]);
}

export const isSql = (query: string) => /^\s*(select|with)\b/i.test(query);

export function actionType(query: string) {
  if (isSql(query)) return "sql";
  return /^[\w.-]+:[^\s]+$/.test(query) ? "lookup" : "search";
}

export function describeFlow(turn: PlaygroundTurn) {
  const { steps, result } = turn;
  const sources = result?.sources ?? [];
  const actions = steps.flatMap((s) => s.actions);
  const queries = result?.query_results ?? [];
  const rowCount = queries.length && queries.length === result?.query_result_count &&
    queries.every((q) => q.row_count != null) ? queries.reduce((n, q) => n + (q.row_count ?? 0), 0) : null;
  const docs = sources.filter((s) => s.kind === "document" && (s.fragmentCount ?? s.snippet));
  // DynamoDB may return both a table definition and query results under one ID.
  const metadata = sources.filter((s) => s.kind !== "document" && (!s.queryResult || s.nodeType))
    .map((s) => s.queryResult ? { ...s, queryResult: false } : s);
  const tables = metadata.filter((s) => sourceCategory(s) === "tables");
  const targets = new Set(actions.flatMap((a) => a.sources));
  // Retriever IDs and result IDs can both be table ARNs. A join can name more
  // than one table. Never attach a result to an action by rank or display name.
  const readIds = new Set(queries.map((q) => q.id));
  const sqlTargets = new Set(actions.filter((a) => isSql(a.query)).flatMap((a) => a.sources));
  const dataTables = new Map<string, AgentContextSource | undefined>();
  for (const table of tables) {
    const keys = [table.tableArn, table.id];
    const id = keys.find((key) => key && readIds.has(key)) ?? keys.find((key) => key && sqlTargets.has(key));
    if (id) dataTables.set(id, table);
  }
  for (const id of [...readIds, ...sqlTargets]) {
    if (!dataTables.has(id) && !id.includes(":agent-context/") &&
        !tables.some((table) => table.tableArn === id || table.id === id)) dataTables.set(id, undefined);
  }
  const references = result ? citationEntries(result) : [];
  return {
    plans: steps.filter((s) => s.step === "Planning" && s.status === "SUCCEEDED").length,
    retrievals: steps.filter((s) => s.step === "Retrieval" && s.status === "SUCCEEDED").length,
    actions, queries, targets, docs, metadata, tables, dataTables, references, rowCount,
    prefetch: steps.some((s) => /speculative retrieval/i.test(s.message)),
    fragments: docs.reduce((n, s) => n + (s.fragmentCount ?? 1), 0),
    missing: references.filter((r) => r.missing).length,
    cited: references.filter((r) => !r.missing).map((r) => r.source),
  };
}
