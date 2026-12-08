import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { ObsSessionRow } from "../../../lib/api";
import { TracesPreviewCard } from "./TracesPreview";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

const row = (id: string): ObsSessionRow =>
  ({ session_id: id, service: "hr.DEFAULT", agent: "hr-bot", traces: 3, llm_calls: 1, errors: 0, tokens: { input: 0, output: 0, total: 0 }, est_cost_usd: null, first: null, last: "2026-12-06T08:00:00Z", platform: true }) as ObsSessionRow;

describe("TracesPreviewCard", () => {
  it("shows each session's input / output and a view action, at most 8 rows", () => {
    const matching = Array.from({ length: 10 }, (_, i) => row(`sess-${i}-aaaaaaaa`));
    const html = renderToStaticMarkup(
      <TracesPreviewCard matching={matching} take={5} agentIds={new Map([["hr-bot", "a1"]])} loading={false} error={null} />,
    );
    expect(html).toContain(">Input<");
    expect(html).toContain(">Output<");
    expect(html).toContain("3 traces");
    expect(html).toContain("10 matching session(s); a run reads up to 5");
    expect(html).toContain("v2-pipeline-traces-view-sess-7-aaaaaaaa");
    expect(html).not.toContain("v2-pipeline-traces-view-sess-8-aaaaaaaa");
  });
});
