/** The task pages of both consoles, mounted for real: what a run says when AWS could not
 *  parse its sessions' trace data, partly or for every session. */
import { act } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { api } from "../lib/api";
import type { EvaluationRunInfo, EvaluationRunResults, EvaluationSessionFailures, SessionFailureKind } from "../lib/evaluation";
import { mount, stubDom } from "../lib/mount-for-tests";
import { TaskDetail as V3TaskDetail } from "../v3/pages/tasks/Detail";
import { NextStepsCard } from "./pages/assistant/NextSteps";
import { TaskDetail as V2TaskDetail } from "./pages/tasks/TaskDetail";

vi.mock("../auth/auth-context", () => ({ useAuth: () => ({ can: () => false }) }));
vi.mock("./pages/tasks/RunRecommendations", () => ({ RunRecommendations: () => null }));
vi.mock("../v3/pages/tasks/CostCard", () => ({ RunCostCard: () => null }));
vi.mock("../v3/story/useNextStep", () => ({ useNextStep: () => ({ show: () => undefined }) }));

const RAW = "ToolSpanMappingException: Failed to parse tool_output from tool-span with spanId: a1 and scope: x";
const failures = (kind: EvaluationSessionFailures["kind"], failed: number, kinds: SessionFailureKind[]): EvaluationSessionFailures => ({
  total: 4, failed, kind,
  sessions: kinds.map((k, i) => ({
    session_id: `s${i + 1}`, index: i + 1, kind: k,
    ...(k === "telemetry_unparsed"
      ? { error_type: "ToolSpanMappingException", message: RAW.slice(26) }
      : k === "telemetry_incomplete"
        ? { error_type: "NO_SPANS", message: "no spans" }
        : { error_type: "ThrottlingException", message: "Rate exceeded" }),
  })),
});
const run = (fields: Partial<EvaluationRunInfo>) => ({
  id: "r1", name: "task", agent_id: "a1", agent_name: "agent", dataset_id: "d1", dataset_name: "ds", mode: "evaluators",
  evaluators: ["Builtin.Correctness"], status: "completed", queue_position: null, scores: [], insights: {},
  session_ids: ["s1", "s2", "s3", "s4"], batch_eval_id: "run_r1", created_at: "2026-12-01T00:00:00Z",
  updated_at: "2026-12-01T00:00:00Z", error: null, ...fields,
}) as unknown as EvaluationRunInfo;
const PARTIAL = run({ error: "1 of 4 sessions failed during batch evaluation.", session_failures: failures("telemetry_unparsed", 1, ["telemetry_unparsed"]) });
const FAILED = run({
  status: "failed", error: `RuntimeError: batch evaluation ended FAILED — All 4 sessions failed · Builtin.Correctness: ${RAW}`,
  session_failures: failures("telemetry_unparsed", 4, ["telemetry_unparsed", "telemetry_unparsed", "telemetry_unparsed", "telemetry_unparsed"]),
});

const getRun = vi.spyOn(api, "getEvaluationRun");
const results = vi.spyOn(api, "evaluationRunResults");
let page: ReturnType<typeof mount>;
beforeAll(stubDom);
beforeEach(() => {
  getRun.mockReset();
  results.mockReset().mockResolvedValue({ run_id: "r1", batch_eval_id: "run_r1", available: true, sessions: [], count: 0, truncated: false });
  page = mount();
});
afterEach(() => page.unmount());

const COPY = {
  en: {
    some: "AWS could not parse the trace data of 1 session(s)", all: "none of its 4 session(s) could be fully scored", fix: "evaluate new sessions",
    evaluator: "hit evaluator errors", mixed: "the trace data of some sessions", detail: "only 1 of the 3 session(s) that failed",
  },
  "zh-CN": {
    some: "AWS 无法解析 1 个会话的追踪数据", all: "全部 4 个会话都未能完整评分", fix: "评估新的会话",
    evaluator: "评估器调用时出错", mixed: "AWS 无法解析部分会话的追踪数据", detail: "失败的 3 个会话中，只有 1 个有明细",
  },
};
/** Every session failed, for more than one reason; the run's own error quotes another one. */
const failedMixed = (other: SessionFailureKind) => run({
  status: "failed", error: "RuntimeError: batch evaluation ended FAILED — All 4 sessions failed · Custom.Code: NO_SPANS: no spans",
  session_failures: failures("mixed", 4, [other, "telemetry_unparsed", "telemetry_unparsed", "telemetry_unparsed"]),
});

describe.each([{ name: "V2", Detail: V2TaskDetail }, { name: "V3", Detail: V3TaskDetail }])("$name", ({ Detail }) => {
  const open = () => page.render(<MemoryRouter><Detail id="r1" /></MemoryRouter>);

  it.each(["en", "zh-CN"] as const)("explains a partial and a total failure (%s)", async (lang) => {
    await i18n.changeLanguage(lang);
    const copy = COPY[lang];
    getRun.mockResolvedValue(PARTIAL);
    await open();
    for (const text of [copy.some, copy.fix, RAW]) expect(page.text()).toContain(text);
    expect(page.text()).not.toContain(copy.evaluator);
    await page.unmount();
    page = mount();
    getRun.mockResolvedValue(FAILED);
    await open();
    for (const text of [copy.all, copy.fix, FAILED.error as string]) expect(page.text()).toContain(text);
  });

  it.each(["en", "zh-CN"] as const)("explains the parse errors of a run with several reasons (%s)", async (lang) => {
    await i18n.changeLanguage(lang);
    const copy = COPY[lang];
    for (const other of ["telemetry_incomplete", "evaluator_error"] as const) {
      getRun.mockResolvedValue(failedMixed(other));
      await open();
      for (const text of [copy.mixed, copy.fix, RAW, "NO_SPANS: no spans"]) expect(page.text()).toContain(text);
      expect(page.text()).not.toContain(copy.all);
      await page.unmount();
      page = mount();
    }
    getRun.mockResolvedValue({ ...PARTIAL, session_failures: failures("mixed", 2, ["telemetry_unparsed", "evaluator_error"]) });
    await open();
    const partial = Detail === V3TaskDetail
      ? [copy.mixed]
      : [["telemetry_unparsed", "evaluator_error"].map((k) => i18n.t(`v2.runCoverage.reason.${k}`)).join(i18n.t("v2.runCoverage.scenarioSep"))];
    for (const text of [...partial, copy.fix]) expect(page.text()).toContain(text);
  });

  it.each(["en", "zh-CN"] as const)("does not give all failed sessions the reason of a few (%s)", async (lang) => {
    await i18n.changeLanguage(lang);
    const few = failures("telemetry_unparsed", 3, ["telemetry_unparsed"]);
    for (const r of [{ ...PARTIAL, session_failures: few }, { ...FAILED, session_failures: few }]) {
      getRun.mockResolvedValue(r);
      await open();
      for (const text of [COPY[lang].some, COPY[lang].detail, COPY[lang].fix]) expect(page.text()).toContain(text);
      await page.unmount();
      page = mount();
    }
  });

  it("re-reads the run only after its results were read, and never again when nothing came of it", async () => {
    await i18n.changeLanguage("en");
    let answer: (r: EvaluationRunResults) => void = () => undefined;
    results.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    getRun.mockResolvedValue({ ...FAILED, session_failures: failures("unknown", 4, []) });
    await open();
    expect(getRun).toHaveBeenCalledTimes(1);
    await act(async () => answer({ run_id: "r1", batch_eval_id: "run_r1", available: true, sessions: [], count: 0, truncated: false }));
    expect(getRun).toHaveBeenCalledTimes(2);
    expect(results).toHaveBeenCalledTimes(1);
  });

  it("re-reads a run whose stored reason the results settle, and only once", async () => {
    await i18n.changeLanguage("en");
    const before = failures("evaluator_error", 1, ["telemetry_unparsed"]);
    before.sessions[0].kind = "evaluator_error"; // as stored before the kind existed
    getRun.mockResolvedValueOnce({ ...PARTIAL, session_failures: before }).mockResolvedValue(PARTIAL);
    await open();
    expect(page.text()).toContain(COPY.en.some);
    expect(getRun).toHaveBeenCalledTimes(2);

    await page.unmount();
    page = mount();
    getRun.mockReset().mockResolvedValue({ ...PARTIAL, session_failures: before }); // the records are gone
    await open();
    expect(getRun).toHaveBeenCalledTimes(2);
  });

  it("says nothing of the kind on a run that failed for another reason", async () => {
    await i18n.changeLanguage("en");
    getRun.mockResolvedValue({ ...FAILED, session_failures: failures("evaluator_error", 4, ["evaluator_error"]) });
    await open();
    expect(page.text()).toContain("batch evaluation ended FAILED");
    expect(page.text()).not.toContain(COPY.en.fix);
  });
});

describe("the architect's next steps", () => {
  const scored = (r: EvaluationRunInfo) => ({
    ...r, agent_key: "a1", sessions: 4, scope: "dataset", snapshot: null, created_by_name: null,
    benchmark: { kind: "dataset", key: "ds:d1", label: "ds", dataset_id: "d1", revision: null, size: 4 },
  });
  const open = async (runs: EvaluationRunInfo[]) => {
    vi.spyOn(api, "getAgent").mockResolvedValue({ id: "a1", name: "agent", method: "harness", status: "active" } as never);
    vi.spyOn(api, "listEvaluationRuns").mockResolvedValue({ runs, total: runs.length } as never);
    vi.spyOn(api, "evaluationScorecard").mockResolvedValue({ runs: runs.map(scored), agents: [], truncated: false } as never);
    await page.render(
      <MemoryRouter>
        <NextStepsCard
          operation={{ dataset_id: "d1", resources: [{ kind: "dataset", status: "ready", name: "ds", result: { dataset_id: "d1", item_count: 4 } }] } as never}
          proposal={null}
          deployed={{ agentId: "a1", agentName: "agent", jobStatus: "succeeded", agentStatus: "active" } as never}
        />
      </MemoryRouter>,
    );
  };

  it.each(["en", "zh-CN"] as const)("explain the run and refuse it as a recommendation source (%s)", async (lang) => {
    await i18n.changeLanguage(lang);
    await open([PARTIAL]);
    for (const text of [COPY[lang].some, COPY[lang].fix, i18n.t("assistantNext.recommend.blocked.telemetry_unparsed")])
      expect(page.text()).toContain(text);
    expect(page.text()).not.toContain(i18n.t("assistantNext.recommend.blocked.evaluator_error"));
  });

  it("explain a failed run with several reasons", async () => {
    await i18n.changeLanguage("en");
    await open([failedMixed("telemetry_incomplete")]);
    for (const text of [COPY.en.mixed, COPY.en.fix, RAW]) expect(page.text()).toContain(text);
  });

  it("explain a run in which every session failed", async () => {
    await i18n.changeLanguage("en");
    await open([FAILED]);
    for (const text of [COPY.en.all, COPY.en.fix, FAILED.error as string]) expect(page.text()).toContain(text);
  });
});
