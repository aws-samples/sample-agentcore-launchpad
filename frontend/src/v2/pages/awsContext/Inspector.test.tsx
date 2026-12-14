import { createRef } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { Inspector, type Panel } from "./Inspector";
import { applyEvent, newTurn, type PlaygroundTurn } from "./playgroundState";

const trace = applyEvent(newTurn(2, "How many tickets?", 1), "step", {
  id: "plan-1", elapsed_ms: 400, step: "Planning", status: "SUCCEEDED",
  message: "Planned two actions", warnings: ["Partial coverage"], failures: [],
  actions: [
    { query: "SELECT count(*) FROM tickets", sources: ["table:tickets"] },
    { query: "Other search", sources: ["table:elsewhere"] },
  ],
});
const turn = applyEvent(trace, "done", {
  answer: "📦 200 tickets. Next.", total_ms: 812, source_count: 2,
  sources: [
    { id: "table:tickets", label: "tickets", kind: "node", vendor: "DYNAMODB", snippet: "Ticket data" },
    { id: "sheet", label: "sheet", kind: "document", snippet: "Uncited text" },
  ],
  citations: [{ start: 2, end: 14, references: [
    { id: "table:tickets", kind: "node" }, { id: "missing", kind: "document" },
  ] }],
});

const render = (panel: Panel, data: PlaygroundTurn = turn, target?: string) => renderToStaticMarkup(
  <Inspector turn={data} id="ac-example" name="sample" selection={{ panel, turnId: 2, target }}
    containerRef={createRef<HTMLDivElement>()} select={() => {}} />,
);

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

afterAll(() => vi.unstubAllGlobals());

describe("Chat with context inspector", () => {
  it("shows recorded actions, timing and warnings and only links an exact target", () => {
    const html = render("trace");
    expect(html).toContain("SELECT count(*) FROM tickets");
    expect(html).toContain("Partial coverage");
    expect(html).toContain("+400ms");
    expect(html).toContain("1 prior turn included");
    expect(html.match(/Inspect retriever/g)).toHaveLength(1);
    expect(html).toContain("ac-replay");
    expect(render("trace", trace)).not.toContain("ac-replay");
  });

  it("filters source details by exact ID and links them to the right citation", () => {
    const html = render("evidence", turn, "table:tickets");
    expect(html).toContain("DYNAMODB");
    expect(html).toContain("Citation 1");
    expect(html).not.toContain("Uncited text");
    expect(render("evidence")).toContain("Uncited text");
  });

  it("quotes only a cited range and keeps references missing from the retrieved set", () => {
    const html = render("citations");
    expect(html).toContain("200 tickets.");
    expect(html).not.toContain("Next.");
    expect(html).toContain("Ticket data");
    expect(html).toContain("Only the reference ID is available.");
    expect(html).not.toContain("Uncited text");
  });
});
