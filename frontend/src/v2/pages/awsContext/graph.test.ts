import { describe, expect, it } from "vitest";

import type { AgentContextDoneEvent } from "../../../lib/api/awsContext";
import { citationEntries, contextGroups } from "./graph";

const result: AgentContextDoneEvent = {
  answer: "Two tables", total_ms: 100, source_count: 5,
  sources: [
    { kind: "node", nodeType: "AWS::CONTEXT::TABLE", vendor: "GLUE", id: "a", label: "history", snippet: "" },
    { kind: "node", nodeType: "AWS::CONTEXT::TABLE", vendor: "REDSHIFT", id: "b", label: "history", snippet: "" },
    { kind: "node", tableNodeId: "b", id: "field", label: "id", snippet: "" },
    { kind: "node", tableNodeId: "other", id: "orphan", label: "id", snippet: "" },
    { kind: "document", id: "a", label: "history", snippet: "" },
  ],
  citations: [
    { start: 0, end: 3, references: [{ kind: "node", id: "field" }, { kind: "document", id: "a" }] },
    { start: 4, end: 10, references: [{ kind: "document", id: "a" }, { kind: "node", id: "a" },
      { kind: "edge", id: "b → a" }, { kind: "edge", id: "b → a" }] },
  ],
};

describe("AWS Context graph", () => {
  it("groups columns only by parent ID, including same-name tables and missing parents", () => {
    const groups = contextGroups(result, "", false);
    expect(groups.find((g) => g.table?.source.id === "a")?.children).toEqual([]);
    expect(groups.find((g) => g.table?.source.id === "b")?.children[0].source.id).toBe("field");
    expect(groups.find((g) => g.key === "table:other")?.table).toBeUndefined();
    expect(groups.find((g) => g.category === "docs")?.children).toHaveLength(1);
  });
  it("preserves the relationship without counting a filtered parent as cited", () => {
    const groups = contextGroups(result, "field", true);
    expect(groups).toHaveLength(1);
    expect(groups[0].table).toBeUndefined();
    expect(groups[0].children[0].citations).toEqual([0]);
    expect(contextGroups(result, "REDSHIFT", true)).toHaveLength(0);
  });
  it("keeps exact source identities and missing references in the citation graph", () => {
    const refs = citationEntries(result);
    expect(refs).toHaveLength(4);
    expect(refs.find((r) => r.source.kind === "document")?.citations).toEqual([0, 1]);
    expect(refs.find((r) => r.source.kind === "edge")).toMatchObject({ missing: true, citations: [1] });
    expect(refs.find((r) => r.source.id === "a" && r.source.kind === "node")?.citations).toEqual([1]);
    expect(citationEntries({ ...result, citations: [] })).toEqual([]);
  });
});

describe("source relationship visibility", () => {
  it("shows only directly cited entities until All sources is selected", () => {
    const visible = (cited: boolean) => contextGroups(result, "", cited).flatMap((group) =>
      group.table ? [group.table, ...group.children] : group.children);
    const cited = visible(true);
    expect(cited).toHaveLength(3);
    expect(cited.every((entry) => entry.citations.length)).toBe(true);
    expect(visible(false)).toHaveLength(result.source_count);
    expect(contextGroups({ ...result, citations: [] }, "", true)).toEqual([]);
  });
});
