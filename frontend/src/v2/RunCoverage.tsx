import { useTranslation } from "react-i18next";

import { coverageInfo, type EvaluationRunInfo, type RunCoverage, unparsedTelemetry } from "../lib/evaluation";
import { LinkButton, Tag } from "./ui";

/**
 * How a partially failed batch run is shown — shared by the architect's step 2 run
 * list and the evaluation task detail. A run whose only losses are telemetry gaps
 * (the session's traces never fully reached CloudWatch) reads as completed with its
 * coverage; anything else stays "partially failed". The raw AWS sentence moves into
 * a collapsed detail.
 */

export function RunCoverageTag({ coverage }: { coverage: RunCoverage }) {
  const { t } = useTranslation();
  return (
    <Tag tone={coverageInfo(coverage) ? "blue" : "orange"} testId="v2-run-coverage-tag">
      {coverage.kind === "telemetry_incomplete"
        ? t("v2.runCoverage.tagTelemetry", { scored: coverage.scored, total: coverage.total })
        : t("expPage.readiness.runStatus.completed_with_errors")}
    </Tag>
  );
}

export function RunCoverageNote({
  coverage,
  rawError,
  showRawError = true,
  onReadDetail,
  reading,
}: {
  coverage: RunCoverage;
  rawError: string | null;
  /** the collapsed raw AWS error; the architect's run list leaves it to the task detail */
  showRawError?: boolean;
  /** legacy rows: re-check the batch to backfill the reasons */
  onReadDetail?: () => void;
  reading?: boolean;
}) {
  const { t } = useTranslation();
  const counts = {
    failed: coverage.failed, scored: coverage.scored, total: coverage.total,
    reasons: coverage.kinds.map((k) => t(`v2.runCoverage.reason.${k}`)).join(t("v2.runCoverage.scenarioSep")),
  };
  const raw = coverage.firstError ?? rawError;
  return (
    <div className="v2-run-coverage" data-testid="v2-run-coverage" data-kind={coverage.kind}>
      <div>{t(coverage.legacy ? "v2.runCoverage.legacy" : `v2.runCoverage.${coverage.kind}`, counts)}</div>
      {coverage.kinds.includes("telemetry_unparsed") && <div>{t("v2.runCoverage.unparsedFix")}</div>}
      {coverage.excluded.length > 0 && (
        <div className="v2-muted">
          {t("v2.runCoverage.scenarios", {
            list: coverage.excluded.map((i) => `#${i}`).join(t("v2.runCoverage.scenarioSep")),
          })}
        </div>
      )}
      {coverage.legacy && onReadDetail && (
        <div>
          <LinkButton disabled={reading} title={t("v2.runCoverage.readDetailHint")} onClick={onReadDetail}
            testId="v2-run-coverage-read">
            {t("v2.runCoverage.readDetail")}
          </LinkButton>
        </div>
      )}
      {showRawError && raw && (
        <details>
          <summary className="v2-muted">{t("v2.runCoverage.rawError")}</summary>
          <div className="mono">{raw}</div>
        </details>
      )}
    </div>
  );
}

/**
 * What a run says when AWS could not parse its sessions' traces, where the page shows the
 * raw error rather than a coverage note: a run in which every session failed for that
 * reason (V2, V3), and V3's partial run. Nothing for any other run.
 */
export function UnparsedTelemetryNote({ run }: { run: EvaluationRunInfo }) {
  const { t } = useTranslation();
  const unparsed = unparsedTelemetry(run);
  if (!unparsed) return null;
  const { scope, firstError, ...counts } = unparsed;
  // a mixed run's other sessions failed for another reason: do not count them here
  const mixed = scope === "some" && run.session_failures?.kind === "mixed";
  return (
    <div data-testid="run-unparsed-telemetry" data-scope={scope}>
      <div>{t(`v2.runCoverage.${scope === "all" ? "unparsedAll" : mixed ? "unparsedMixed" : "telemetry_unparsed"}`, counts)}</div>
      <div>{t("v2.runCoverage.unparsedFix")}</div>
      {/* a failed run's own error already carries it */}
      {scope === "some" && firstError && <div className="mono" style={{ overflowWrap: "anywhere" }}>{firstError}</div>}
    </div>
  );
}
