import type { AgentContextDoneEvent, AgentContextSource } from "../../../lib/api/awsContext";
import { rankedSources, shortId, sourceKey } from "./playgroundState";

export interface GraphEntry {
  source: AgentContextSource;
  citations: number[];
  missing?: boolean;
}

export interface GraphGroup {
  key: string;
  category: "table" | "docs" | "ontology" | "entities" | "relationships";
  table?: GraphEntry;
  children: GraphEntry[];
}

/** The only structural joins are AWS node IDs. Other groups are display categories. */
export function contextGroups(result: AgentContextDoneEvent, query: string, citedOnly: boolean): GraphGroup[] {
  const groups = new Map<string, GraphGroup>();
  const ranked = rankedSources(result);
  const parents = new Set(ranked.map(({ source }) => source.tableNodeId).filter(Boolean));
  const needle = query.toLowerCase().trim();
  for (const { source, cited } of ranked) {
    if (citedOnly && !cited) continue;
    const table = source.kind === "node" && (source.nodeType === "AWS::CONTEXT::TABLE" || parents.has(source.id));
    const parent = table ? source.id : source.tableNodeId;
    const text = [source.label, source.vendor, source.nodeType, source.databaseName, source.schemaName,
      source.dataType, source.id, parent && shortId(parent)].join(" ").toLowerCase();
    if (needle && !text.includes(needle)) continue;
    const category = parent ? "table" : source.kind === "document" ? "docs"
      : source.kind === "edge" ? "relationships" : source.nodeType?.includes("ONTOLOGY") ? "ontology" : "entities";
    const key = parent ? "table:" + parent : category;
    const group: GraphGroup = groups.get(key) ?? { key, category, children: [] };
    const citations = result.citations.flatMap((c, i) =>
      c.references.some((ref) => sourceKey(ref) === sourceKey(source)) ? [i] : []);
    if (table) group.table = { source, citations };
    else group.children.push({ source, citations });
    groups.set(key, group);
  }
  return [...groups.values()];
}

/** Keep reference-only IDs separate from retrieved evidence. A document and a
 * node can share an ID and one source can support several answer spans. */
export function citationEntries(result: AgentContextDoneEvent): GraphEntry[] {
  const sources = new Map(result.sources.map((source) => [sourceKey(source), source]));
  const entries = new Map<string, GraphEntry>();
  result.citations.forEach((citation, i) => {
    for (const ref of citation.references) {
      const key = sourceKey(ref);
      const entry: GraphEntry = entries.get(key) ?? {
        source: sources.get(key) ?? { ...ref, label: ref.id, snippet: "" },
        citations: [],
        missing: !sources.has(key),
      };
      if (entry.citations.at(-1) !== i) entry.citations.push(i);
      entries.set(key, entry);
    }
  });
  return [...entries.values()];
}
