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
  // a single reason is only known for the sessions that are detailed
  const known = coverage.detailed && coverage.kind !== "mixed" ? coverage.detailed : coverage.failed;
  const counts = {
    failed: known, scored: coverage.scored, total: coverage.total,
    reasons: coverage.kinds.map((k) => t(`v2.runCoverage.reason.${k}`)).join(t("v2.runCoverage.scenarioSep")),
  };
  const raw = coverage.firstError ?? rawError;
  return (
    <div className="v2-run-coverage" data-testid="v2-run-coverage" data-kind={coverage.kind}>
      <div>{t(coverage.legacy ? "v2.runCoverage.legacy" : `v2.runCoverage.${coverage.kind}`, counts)}</div>
      <Undetailed detailed={coverage.detailed} failed={coverage.failed} />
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

/** AWS counts more failed sessions than there are details for: say so instead of giving
 *  all of them the reasons of a few. */
function Undetailed({ detailed, failed }: { detailed: number; failed: number }) {
  const { t } = useTranslation();
  return detailed > 0 && detailed < failed ? <div>{t("v2.runCoverage.undetailed", { detailed, failed })}</div> : null;
}

/**
 * What a run says when AWS could not parse sessions' traces, where the page shows the raw
 * error rather than a coverage note: a failed run (V2, V3, the architect), and V3's partial
 * run. Nothing for a run without that reason.
 */
export function UnparsedTelemetryNote({ run }: { run: EvaluationRunInfo }) {
  const { t } = useTranslation();
  const unparsed = unparsedTelemetry(run);
  if (!unparsed) return null;
  const { text, detailed, failed, error, scored, total } = unparsed;
  return (
    <div data-testid="run-unparsed-telemetry" data-text={text}>
      <div>{t(`v2.runCoverage.${text}`, { failed: detailed, scored, total })}</div>
      <Undetailed detailed={detailed} failed={failed} />
      <div>{t("v2.runCoverage.unparsedFix")}</div>
      {/* the run's own error quotes one session, which may have failed for another reason */}
      {!run.error?.includes(error.split(":")[0]) && (
        <div className="mono" style={{ overflowWrap: "anywhere" }}>{error}</div>
      )}
    </div>
  );
}
