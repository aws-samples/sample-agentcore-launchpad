import { describe, expect, it } from "vitest";

import type { AgentInfo, RegistryA2ATraceEntry } from "../../../lib/api";
import { ROUTING_AGENT_WIZARD } from "../../../lib/delegation";
import { demoCandidates, traceParts } from "./a2aDemo";

const agent = (id: string, method: AgentInfo["method"], spec: Record<string, unknown>, status = "active"): AgentInfo =>
  ({ id, name: id, method, status, spec }) as unknown as AgentInfo;

describe("demoCandidates", () => {
  it("keeps deployed agents with Delegation on, of either method", () => {
    const agents = [
      agent("plain", "zip_runtime", {}),
      agent("sdk-router", "container", { delegation: { allow: [] } }),
      agent("strands-router", "zip_runtime", { delegation: { allow: [{ agent_id: "x" }] } }),
      agent("off", "zip_runtime", { delegation: null }),
      agent("draft", "zip_runtime", { delegation: { allow: [] } }, "failed"),
    ];
    expect(demoCandidates(agents).map((a) => a.id)).toEqual(["sdk-router", "strands-router"]);
    expect(demoCandidates([])).toEqual([]);
  });

  it("the empty state's call to action opens the Routing agent preset", () => {
    expect(ROUTING_AGENT_WIZARD).toBe("/v2/agents?view=new&scenario=routing-agent");
  });
});

describe("traceParts", () => {
  it("splits discover and invoke entries and notes a truncated trace", () => {
    const trace: RegistryA2ATraceEntry[] = [
      { stage: "discover", query: "refunds", hits: [] },
      { stage: "invoke", target: "faq", error: true, response_excerpt: "error: boom" },
      { stage: "truncated" },
    ];
    const parts = traceParts(trace);
    expect(parts.discovers).toHaveLength(1);
    expect(parts.invokes.map((v) => v.target)).toEqual(["faq"]);
    expect(parts.truncated).toBe(true);
    expect(traceParts(trace.slice(0, 2)).truncated).toBe(false);
    expect(traceParts(undefined)).toEqual({ discovers: [], invokes: [], truncated: false });
  });
});
