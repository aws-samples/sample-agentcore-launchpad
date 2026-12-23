import { useState } from "react";
import { useTranslation } from "react-i18next";

import type { GreenlightChange } from "../../../lib/api/greenlight";
import {
  changeTone, codeMatches, hasOutcome, isPending, isRunning, planHead, planLines, readerKey, resetNotes, resultText,
  runNote,
} from "../../../lib/greenlight";
import { Alert, Button, Tag } from "../../ui";

/**
 * One change the steward asked the learner to decide: its kind, what the model says it
 * does, the exact command that runs on Confirm, and — while it waits — the one-time
 * code the learner types to confirm it. After it runs, the plugin's answer.
 */
export function ChangeCard({
  change,
  busy,
  error,
  readOnly = false,
  viewOnly = false,
  onConfirm,
  onReject,
}: {
  change: GreenlightChange;
  busy: "confirm" | "reject" | null;
  error: string | null;
  /** a read-only conversation (or the "all changes" list): no Confirm / Reject */
  readOnly?: boolean;
  /** a member who may only view: nothing on the card asks the reader to act */
  viewOnly?: boolean;
  onConfirm?: (code: string) => void;
  onReject?: () => void;
}) {
  const { t } = useTranslation();
  const [typed, setTyped] = useState("");
  const pending = isPending(change) && !readOnly && !viewOnly;
  const text = (key: string, values?: Record<string, string>) => t(readerKey(key, viewOnly), values);
  const matches = codeMatches(typed, change.code);
  const result = resultText(change.result);
  const run = runNote(change);
  const inputId = `greenlight-code-${change.id}`;
  return (
    <div className={`v2-greenlight-change ${change.status}`} data-testid={`greenlight-change-${change.id}`}>
      <div className="head">
        <strong>{t(`v2.greenlight.kind.${change.kind}`, change.label)}</strong>
        <Tag tone={changeTone(change.status)} dot={isRunning(change)} testId="greenlight-change-status">
          {change.status === "pending" && (viewOnly || !change.code)
            ? text("v2.greenlight.history.status.awaiting") // someone else's: not waiting for you
            : t(`v2.greenlight.status.${change.status}`)}
        </Tag>
        {change.decided_by && change.status !== "pending" && change.status !== "stale" && (
          <span className="v2-muted">{t("v2.greenlight.decidedBy", { name: change.decided_by })}</span>
        )}
      </div>
      {change.summary && (
        <div className="summary">
          <span className="v2-muted">{t("v2.greenlight.summaryLabel")}</span>
          <p data-testid="greenlight-change-summary">{change.summary}</p>
        </div>
      )}
      <div className="v2-muted">{text("v2.greenlight.commandLabel")}</div>
      <pre className="mono command" data-testid="greenlight-change-command">{change.command}</pre>
      {change.stdin && (
        <>
          <div className="v2-muted">{t("v2.greenlight.stdinLabel")}</div>
          <pre className="mono command" data-testid="greenlight-change-stdin">{change.stdin}</pre>
        </>
      )}
      {change.plan && (
        <>
          <div className="v2-muted">{t("v2.greenlight.planLabel")}</div>
          <div className="mono" data-testid="greenlight-change-plan-head"><strong>{planHead(change.plan)}</strong></div>
          <pre className="mono command" data-testid="greenlight-change-plan">{planLines(change.plan).join("\n")}</pre>
        </>
      )}
      {pending && (
        <div className="confirm" data-testid="greenlight-change-confirm">
          <div>
            {t("v2.greenlight.codeLabel")}{" "}
            <span className="mono code" data-testid="greenlight-change-code">{change.code}</span>
          </div>
          <label className="v2-muted" htmlFor={inputId}>{t("v2.greenlight.typeCode")}</label>
          <div className="row">
            <input
              id={inputId}
              className="v2-input mono"
              value={typed}
              autoComplete="off"
              maxLength={16}
              onChange={(e) => setTyped(e.target.value)}
              data-testid="greenlight-code-input"
            />
            <Button
              kind="primary"
              disabled={!matches || busy !== null}
              onClick={() => onConfirm?.(typed.trim())}
              testId="greenlight-confirm"
            >
              {busy === "confirm" ? t("v2.greenlight.confirming") : t("v2.greenlight.confirm")}
            </Button>
            <Button kind="soft" disabled={busy !== null} onClick={onReject} testId="greenlight-reject">
              {t("v2.greenlight.reject")}
            </Button>
          </div>
          <span className="v2-muted hint">{t("v2.greenlight.confirmHint")}</span>
        </div>
      )}
      {isRunning(change) && <div className="v2-muted">{t("v2.greenlight.runningNote")}</div>}
      {error && <Alert tone="error">{error}</Alert>}
      {change.status === "stale" && (
        <Alert tone="info"><span data-testid="greenlight-change-stale">{text("v2.greenlight.staleNote")}</span></Alert>
      )}
      {change.status === "unknown" && (
        <Alert tone="warn"><span data-testid="greenlight-change-unknown">{text("v2.greenlight.unknownNote")}</span></Alert>
      )}
      {run && (
        <Alert tone={run.key === "v2.greenlight.runClosed" ? "info" : "warn"}>
          <span data-testid="greenlight-change-run">{text(run.key, run.values)}</span>
        </Alert>
      )}
      {resetNotes(change).map((note) => (
        <Alert key={note.key} tone={note.failed ? "warn" : "info"}>
          <span data-testid={note.failed ? "greenlight-change-reset-failed" : "greenlight-change-reset"}>
            {text(note.key, note.values)}
          </span>
        </Alert>
      ))}
      {hasOutcome(change) && (
        <div className="result" data-testid="greenlight-change-result">
          <div className="v2-muted">
            {t("v2.greenlight.resultLabel", { code: change.exit_code ?? "-" })}
          </div>
          {result && <pre className="mono">{result}</pre>}
        </div>
      )}
    </div>
  );
}
