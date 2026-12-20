import { describe, expect, it } from "vitest";

import type { AgentContextDoneEvent, ContextGateway } from "../../../lib/api/awsContext";
import {
  answerOf,
  applyEvent,
  failTurn,
  finishTurn,
  historyOf,
  MAX_HISTORY_TURNS,
  MAX_STEPS,
  newSessionId,
  newTurn,
  rankedSources,
  uncitedReferences,
} from "./playgroundState";
import { awsContextView, connectionTypeKey, statusSignal, stepSignal, viewSearch } from "./views";

const params = (q: string) => new URLSearchParams(q);
const AC = "ac-ffe7d5132756480e9cd58ac3e1b0d6b2";

describe("AWS Context views", () => {
  it("routes list, detail and playground, refusing malformed ids", () => {
    expect(awsContextView(params(""))).toEqual({ view: "list" });
    expect(awsContextView(params(`view=detail&id=${AC}`))).toEqual({ view: "detail", id: AC });
    expect(awsContextView(params("view=detail&id=Bad_Id"))).toEqual({ view: "list" });
    expect(awsContextView(params("view=detail"))).toEqual({ view: "list" });
    expect(awsContextView(params(`view=playground&id=${AC}`))).toEqual({ view: "playground", id: AC });
    expect(awsContextView(params("view=playground&id=../x"))).toEqual({ view: "playground", id: null });
  });

  it("round-trips a view through its search params", () => {
    for (const view of [{ view: "list" }, { view: "detail", id: AC }, { view: "playground", id: AC }, { view: "playground", id: null }] as const) {
      expect(awsContextView(params(new URLSearchParams(viewSearch(view)).toString()))).toEqual(view);
    }
  });

  it("maps statuses, steps and source types", () => {
    expect(statusSignal("ACTIVE")).toBe("ok");
    expect(statusSignal("CREATING")).toBe("wait");
    expect(statusSignal("FAILED")).toBe("act");
    expect(statusSignal(null)).toBe("off");
    expect(stepSignal("IN_PROGRESS")).toBe("wait");
    expect(stepSignal("SUCCEEDED")).toBe("ok");
    expect(connectionTypeKey("GLUE_DATA_CATALOG")).toBe("v2.awsContext.type.glue");
    expect(connectionTypeKey("SOMETHING_NEW")).toBeNull();
  });
});

const done: AgentContextDoneEvent = {
  answer: "在职共 54 人。",
  citations: [{ start: 0, end: 8, references: [{ kind: "node", id: "glueTable:employees" }, { kind: "document", id: "s3://b/lost.md" }] }],
  sources: [
    { kind: "document", id: "s3://b/hr-lv-001.md", label: "hr-lv-001.md", snippet: "年假" },
    { kind: "node", id: "glueTable:employees", label: "employees", snippet: "员工主数据" },
  ],
  source_count: 2,
  total_ms: 19000,
};

describe("AWS Context playground turns", () => {
  it("folds steps, tokens and the final result; ignores anything after it", () => {
    let turn = newTurn(1, "q");
    turn = applyEvent(turn, "step", { step: "Planning", status: "IN_PROGRESS", message: "m", actions: [], warnings: [], failures: [] });
    turn = applyEvent(turn, "token", { text: "在职" });
    turn = applyEvent(turn, "token", { text: "共" });
    expect(answerOf(turn)).toBe("在职共");
    turn = applyEvent(turn, "done", done);
    expect(turn.phase).toBe("done");
    expect(answerOf(turn)).toBe("在职共 54 人。");
    expect(applyEvent(turn, "token", { text: "late" })).toBe(turn);
    expect(applyEvent(newTurn(2, "q"), "token", "not an object").text).toBe("");
  });

  it("caps the steps it keeps", () => {
    let turn = newTurn(1, "q");
    for (let i = 0; i < MAX_STEPS + 5; i += 1) turn = applyEvent(turn, "step", { step: "Retrieval", status: "SUCCEEDED", message: String(i), actions: [], warnings: [], failures: [] });
    expect(turn.steps).toHaveLength(MAX_STEPS);
    expect(turn.truncated).toBe(true);
  });

  it("ends a cut-off stream as incomplete, an aborted one as stopped, and keeps a finished one", () => {
    expect(finishTurn(newTurn(1, "q"), false).error?.code).toBe("aws_context.incomplete");
    expect(finishTurn(newTurn(1, "q"), true).phase).toBe("stopped");
    const errored = applyEvent(newTurn(1, "q"), "error", { code: "aws_context.access_denied", message: "no" });
    expect(finishTurn(errored, false)).toBe(errored);
    expect(failTurn(newTurn(1, "q"), "network", "down").error).toEqual({ code: "network", message: "down" });
  });

  it("sends only answered turns as history, the newest ten", () => {
    const turns = Array.from({ length: MAX_HISTORY_TURNS + 2 }, (_, i) => applyEvent(newTurn(i, `q${i}`), "done", { ...done, answer: `a${i}` }));
    turns.push(newTurn(99, "pending"));
    turns.push(failTurn(newTurn(100, "failed"), "x", ""));
    const history = historyOf(turns);
    expect(history).toHaveLength(MAX_HISTORY_TURNS * 2);
    expect(history[0]).toEqual({ role: "user", content: "q2" });
    expect(history.at(-1)).toEqual({ role: "assistant", content: `a${MAX_HISTORY_TURNS + 1}` });
  });

  it("ranks cited sources first and lists cited ids missing from the context", () => {
    expect(rankedSources(done).map((s) => [s.source.label, s.cited])).toEqual([["employees", true], ["hr-lv-001.md", false]]);
    expect(uncitedReferences(done)).toEqual(["s3://b/lost.md"]);
  });

  it("mints a session id AWS Context accepts", () => {
    expect(newSessionId(() => "123e4567-e89b-12d3-a456-426614174000")).toBe("lp-123e4567e89b12d3a456426614174000");
    expect(newSessionId()).toMatch(/^lp-[0-9a-f]{32}$/);
  });
});

describe("AWS Context wizard prefill", () => {
  it("reads a well-formed id and a bounded name, ignoring anything else", async () => {
    const { agentContextPrefill, newAgentLink, editAgentLink } = await import("./attach");
    expect(agentContextPrefill(params(`agent_context=${AC}&agent_context_name=HR`))).toEqual({
      id: AC, name: "HR", tools: ["AgenticRetrieveStream"],
    });
    expect(agentContextPrefill(params("agent_context=Bad_Id"))).toBeNull();
    expect(agentContextPrefill(params(""))).toBeNull();
    const link = newAgentLink({ id: AC, name: "HR" });
    expect(link).toBe(`/v2/agents?view=new&method=harness&agent_context=${AC}&agent_context_name=HR`);
    expect(agentContextPrefill(new URLSearchParams(link.split("?")[1]))?.id).toBe(AC);
    expect(editAgentLink("a1", { id: AC, name: "" })).toBe(`/v2/agents?view=edit&id=a1&agent_context=${AC}`);
  });
});

describe("AWS Context evidence", () => {
  it("slices the original answer by character and refuses invalid ranges", async () => {
    const { passage } = await import("./playgroundState");
    expect(passage("📦**退货**", 3, 5)).toBe("退货");
    expect(passage("ab", 0, 3)).toBe("");
    expect(passage("ab", null, 1)).toBe("");
  });

  it("keeps node and document identity separate and discards answer keys", async () => {
    const { shortId, scenarioQuestions } = await import("./playgroundState");
    expect(shortId("glueTable:arn%3Aaws%3Aglue%3Atable%252Freturns")).toBe("returns");
    expect(shortId("a%xy")).toBe("a%xy");
    expect(scenarioQuestions({ scenarios: [null, { query: " ask ", groundTruth: "hidden" }, { query: 3 }] })).toEqual(["ask"]);
    const result = { ...done, sources: [{ ...done.sources[0], id: "glueTable:employees" }] };
    expect(rankedSources(result)[0].cited).toBe(false);
    expect(uncitedReferences(result)).toContain("glueTable:employees");
  });
});

describe("Create an agent with a Context", () => {
  const gateway = (over: Partial<ContextGateway> = {}): ContextGateway => ({
    revision: 1, gateway_id: "gw-0123456789", target_id: "t", owned: true, disabled: false,
    verified: true, visibility: "all", tools: ["AgenticRetrieveStream"], require_user: false, ...over,
  });

  it("is offered with Project access set, and disabled with its reason while Administrators only", async () => {
    const { newAgentState } = await import("./attach");
    expect(newAgentState(undefined)).toBe("open"); // a Context without a Gateway binds directly
    expect(newAgentState(gateway())).toBe("open");
    expect(newAgentState(gateway({ visibility: "selected" }))).toBe("open");
    // the spike: verified, but Project access "Administrators only" hid the button for good
    expect(newAgentState(gateway({ visibility: "admins" }))).toBe("needs_access");
  });

  it("stays hidden while the Gateway is unverified, suspended or waiting for user identity", async () => {
    const { newAgentState } = await import("./attach");
    expect(newAgentState(gateway({ verified: false }))).toBe("hidden");
    expect(newAgentState(gateway({ disabled: true }))).toBe("hidden");
    expect(newAgentState(gateway({ require_user: true }))).toBe("hidden");
    expect(newAgentState(gateway({ visibility: "admins", verified: false }))).toBe("hidden");
  });
});
