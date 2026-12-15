import { describe, expect, it } from "vitest";

import type { AgentContextSource, ContextQueryResult } from "../../../lib/api/awsContext";
import { actionType, breakdown, describeFlow, previewTable } from "./flow";
import { applyEvent, finishTurn, newTurn } from "./playgroundState";

const preview: ContextQueryResult = {
  query: "SELECT status, count(*) FROM tickets", id: "tickets", query_truncated: false,
  summary: "status\tcnt\nOPEN\t11\nCLOSED\t126\n(2 rows)", truncated: false, row_count: 2,
};

describe("AWS Context flow", () => {
  it("keeps the headers and complete rows, including single-column totals and empty sets", () => {
    expect(previewTable(preview)).toEqual({ header: ["status", "cnt"], rows: [["OPEN", "11"], ["CLOSED", "126"]] });
    expect(previewTable({ ...preview, summary: "value\r\n14\r\n(1 row)\r\n", row_count: 1 })?.rows).toEqual([["14"]]);
    expect(previewTable({ ...preview, summary: "value\n(0 rows)", row_count: 0 })?.rows).toEqual([]);
    expect(previewTable({ ...preview, summary: "a\tb\n1\t2\n3\t4", truncated: true })?.rows).toEqual([["1", "2"]]);
  });

  it("does not fabricate rows from prose or irregular summaries", () => {
    expect(previewTable({ ...preview, summary: "note\ntext", row_count: null })).toBeNull();
    expect(previewTable({ ...preview, summary: "a\tb\n1\t2\n3" })).toBeNull();
    expect(previewTable({ ...preview, summary: "a\tb\n1\t2\n(2 rows)" })).toBeNull();
  });

  it("counts completed events only and never treats a planned SQL action as a result", () => {
    const step = { step: "Planning", status: "SUCCEEDED", actions: [{ query: " WITH orders AS ...", sources: ["target"] }] };
    const turn = applyEvent(newTurn(1, "q"), "step", step);
    const failed = finishTurn(applyEvent(turn, "step", { ...step, step: "Retrieval", status: "FAILED", actions: [] }), true);
    const flow = describeFlow(failed);
    expect([flow.plans, flow.retrievals, flow.queries.length]).toEqual([1, 0, 0]);
    expect(actionType(step.actions[0].query)).toBe("sql");
    expect(actionType("glueTable:arn%3Atable")).toBe("lookup");
    expect(actionType("find products")).toBe("search");
  });

  it("keeps result sets separate from indexed tables, fragments and cited sources", () => {
    const table: AgentContextSource = { id: "tickets", queryResult: true, kind: "node", label: "tickets",
      nodeType: "AWS::CONTEXT::TABLE", snippet: "", tableArn: "arn:table" };
    const doc = { kind: "document", id: "tickets", label: "rules", snippet: "body", fragmentCount: 3 };
    const refs = [{ kind: "node", id: table.id }, { kind: "document", id: doc.id }, { kind: "node", id: "missing" }];
    const flow = describeFlow(applyEvent(newTurn(1, "test"), "done", {
      answer: "test", sources: [doc, table, { ...doc, fragmentCount: 0, id: "empty" }],
      citations: [{ references: refs }, { references: refs }], query_results: [preview, preview],
    }));
    expect(flow.queries).toHaveLength(2);
    expect(flow.tables).toHaveLength(1);
    expect(flow.dataTables.size).toBe(1);
    expect(flow.fragments).toBe(3);
    expect(flow.docs).toEqual([doc]);
    expect(flow.missing).toBe(1);
    expect(breakdown(flow.cited)).toEqual([["results", 1], ["documents", 1]]);
  });
});
