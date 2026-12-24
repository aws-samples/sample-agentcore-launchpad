import { describe, expect, it } from "vitest";

import {
  coverageDiffers, coverageInfo, type EvaluationRunInfo, type EvaluationSessionFailures, failureReasonPending,
  runCoverage, runRecommendable, type SessionFailureKind, unparsedTelemetry,
} from "./evaluation";

const SIDS = Array.from({ length: 16 }, (_, i) => `s${i + 1}`);

function run(fields: Partial<EvaluationRunInfo>): EvaluationRunInfo {
  return {
    id: "r1", agent_id: "a1", agent_name: "agent", dataset_name: "ds", mode: "evaluators",
    evaluators: [], status: "completed", queue_position: null, scores: [], insights: {},
    session_ids: SIDS, batch_eval_id: "run_r1", error: null, ...fields,
  } as EvaluationRunInfo;
}

function failures(kind: EvaluationSessionFailures["kind"], failed: number, indexes: number[]): EvaluationSessionFailures {
  return {
    total: 16, failed, kind,
    sessions: indexes.map((index) => ({
      session_id: `s${index}`, index, kind: kind === "evaluator_error" ? "evaluator_error" : "telemetry_incomplete",
      error_type: "LogEventMissingException", message: "Session span data is incomplete.",
    })),
  };
}

const PARTIAL = (n: number) => `${n} of 16 sessions failed during batch evaluation.`;

describe("runCoverage", () => {
  it("is null for a clean run", () => {
    expect(runCoverage(run({}))).toBeNull();
  });

  it("reads the stored summary", () => {
    const cov = runCoverage(run({ error: PARTIAL(5), session_failures: failures("telemetry_incomplete", 5, [9, 2, 4, 5, 13]) }));
    expect(cov).toMatchObject({ total: 16, scored: 11, failed: 5, kind: "telemetry_incomplete", legacy: false });
    expect(cov?.excluded).toEqual([2, 4, 5, 9, 13]);
    expect(cov?.firstError).toBe("LogEventMissingException: Session span data is incomplete.");
  });

  it("parses the AWS sentence on a legacy row", () => {
    expect(runCoverage(run({ error: PARTIAL(2) }))).toMatchObject({ total: 16, scored: 14, kind: "unknown", legacy: true });
  });

  it("ignores an unrelated completed-run error", () => {
    expect(runCoverage(run({ error: "insufficient samples for clustering" }))).toBeNull();
  });
});

describe("runRecommendable", () => {
  it("accepts a clean run with a batch", () => {
    expect(runRecommendable(run({})).ok).toBe(true);
    expect(runRecommendable(run({ batch_eval_id: null })).reason).toBe("not_completed");
  });

  it("accepts a telemetry-only partial run that scored at least half", () => {
    const res = runRecommendable(run({ error: PARTIAL(8), session_failures: failures("telemetry_incomplete", 8, [1]) }));
    expect(res.ok).toBe(true);
    expect(res.coverage?.scored).toBe(8);
  });

  it("refuses low coverage, evaluator errors and legacy rows", () => {
    expect(runRecommendable(run({ error: PARTIAL(9), session_failures: failures("telemetry_incomplete", 9, [1]) })).reason).toBe("low_coverage");
    expect(runRecommendable(run({ error: PARTIAL(1), session_failures: failures("evaluator_error", 1, [1]) })).reason).toBe("evaluator_error");
    expect(runRecommendable(run({ error: PARTIAL(1), session_failures: failures("mixed", 1, [1]) })).reason).toBe("evaluator_error");
    expect(runRecommendable(run({ error: PARTIAL(2) })).reason).toBe("legacy");
    expect(runRecommendable(run({ error: PARTIAL(2), session_failures: failures("unknown", 2, []) })).reason).toBe("unknown");
  });
});

describe("coverageDiffers", () => {
  const cov = (indexes: number[]) => runCoverage(run({ error: PARTIAL(indexes.length), session_failures: failures("telemetry_incomplete", indexes.length, indexes) }));

  it("flags runs that left different scenarios unscored", () => {
    expect(coverageDiffers([cov([9, 13]), null, cov([4, 6])])).toBe(true);
  });

  it("is quiet for one partial run or identical gaps", () => {
    expect(coverageDiffers([cov([9, 13]), null])).toBe(false);
    expect(coverageDiffers([cov([2]), cov([2])])).toBe(false);
  });
});

describe("telemetry AWS could not parse", () => {
  const TYPE: Record<SessionFailureKind, string> = {
    telemetry_incomplete: "LogEventMissingException",
    telemetry_unparsed: "ToolSpanMappingException",
    evaluator_error: "ThrottlingException",
  };
  const of = (kind: EvaluationSessionFailures["kind"], ...kinds: SessionFailureKind[]): EvaluationSessionFailures => ({
    total: 16, failed: kinds.length, kind,
    sessions: kinds.map((k, i) => ({ session_id: `s${i + 1}`, index: i + 1, kind: k, error_type: TYPE[k], message: `m${i + 1}` })),
  });
  const partial = (f: EvaluationSessionFailures) => run({ error: PARTIAL(f.failed), session_failures: f });

  it("is a warning, never the informational telemetry gap", () => {
    const cov = runCoverage(partial(of("telemetry_unparsed", "telemetry_unparsed")));
    expect(cov?.kinds).toEqual(["telemetry_unparsed"]);
    expect(coverageInfo(cov)).toBe(false);
  });

  it("cannot seed a recommendation, whatever the coverage, and says why", () => {
    expect(runRecommendable(partial(of("telemetry_unparsed", "telemetry_unparsed")))).toMatchObject({ ok: false, reason: "telemetry_unparsed" });
    expect(runRecommendable(partial(of("mixed", "telemetry_incomplete", "telemetry_unparsed"))).reason).toBe("telemetry_unparsed");
    expect(runRecommendable(partial(of("mixed", "telemetry_unparsed", "evaluator_error"))).reason).toBe("evaluator_error");
  });

  it("tells a partial run from one where every session failed for it", () => {
    expect(unparsedTelemetry(partial(of("mixed", "evaluator_error", "telemetry_unparsed")))).toMatchObject({
      text: "unparsedMixed", failed: 2, scored: 14, error: "ToolSpanMappingException: m2",
    });
    expect(unparsedTelemetry(partial(of("telemetry_unparsed", "telemetry_unparsed")))?.text).toBe("telemetry_unparsed");
    const failed = (f: EvaluationSessionFailures) => run({ status: "failed", error: "ended FAILED", session_failures: f });
    expect(unparsedTelemetry(failed({ ...of("telemetry_unparsed", "telemetry_unparsed", "telemetry_unparsed"), total: 2 }))?.text).toBe("unparsedAll");
    // AWS gave no count of failed sessions, or one below the total: only the detailed ones are known
    expect(unparsedTelemetry(failed({ ...of("telemetry_unparsed", "telemetry_unparsed"), total: 2 }))).toMatchObject({ text: "unparsedSome", failed: 1, detailed: 1 });
    for (const other of ["evaluator_error", "telemetry_incomplete"] as const)
      expect(unparsedTelemetry(failed(of("mixed", other, "telemetry_unparsed")))?.text).toBe("unparsedMixed");
    expect(unparsedTelemetry(failed(of("evaluator_error", "evaluator_error")))).toBeNull();
    expect(unparsedTelemetry(partial(of("telemetry_incomplete", "telemetry_incomplete")))).toBeNull();
    expect(unparsedTelemetry(run({}))).toBeNull();
  });

  it("claims no more sessions than the summary details", () => {
    const few = { ...of("telemetry_unparsed", "telemetry_unparsed"), failed: 3 };
    expect(runCoverage(partial(few))).toMatchObject({ detailed: 1, failed: 3 });
    expect(unparsedTelemetry(run({ status: "failed", error: "ended FAILED", session_failures: few }))).toMatchObject({ text: "unparsedSome", detailed: 1 });
  });

  it("asks for the reason once more only where reading the results can settle it", () => {
    const misfiled = of("evaluator_error", "evaluator_error");
    misfiled.sessions[0].error_type = "AgentSpanMappingException";
    expect(failureReasonPending(partial(misfiled))).toBe(true);
    misfiled.sessions[0].error_type = "NO_SPANS"; // the first of several errors, as older rows kept it
    expect(failureReasonPending(partial(misfiled))).toBe(true);
    Object.assign(misfiled.sessions[0], { error_type: "error", message: "Session span data is incomplete." });
    expect(failureReasonPending(partial(misfiled))).toBe(true);
    expect(failureReasonPending(partial({ ...of("unknown"), failed: 2 }))).toBe(true);
    expect(failureReasonPending(run({ status: "failed", error: "ended FAILED" }))).toBe(true);
    expect(failureReasonPending(run({ error: PARTIAL(2) }))).toBe(true);
    expect(failureReasonPending(run({ status: "failed", error: "no batch", batch_eval_id: null }))).toBe(false);
    expect(failureReasonPending(partial(of("evaluator_error", "evaluator_error")))).toBe(false);
    expect(failureReasonPending(run({}))).toBe(false);
  });
});
