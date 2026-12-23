import { useTranslation } from "react-i18next";

import { Markdown } from "../../../components";
import { readerKey, type GreenlightLiveRow } from "../../../lib/greenlight";
import { useFollowBottom } from "../../../lib/useFollowBottom";
import { Alert, Button, Tag } from "../../ui";

const COMPOSER_ID = "greenlight-composer";

/** The conversation with the steward and its composer. */
export function GreenlightThread({
  rows,
  busy,
  input,
  disabled,
  onInput,
  onSend,
}: {
  rows: GreenlightLiveRow[];
  busy: boolean;
  input: string;
  disabled?: boolean;
  onInput: (text: string) => void;
  onSend: () => void;
}) {
  const { t } = useTranslation();
  const sendDisabled = disabled || busy || !input.trim();
  return (
    <div>
      <GreenlightTranscript rows={rows} empty={t("v2.greenlight.emptyThread")} user={t("v2.greenlight.you")} />
      <div className="v2-assistant-composer">
        <label className="v2-muted" style={{ fontSize: 12.5 }} htmlFor={COMPOSER_ID}>
          {t("v2.greenlight.composerLabel")}
        </label>
        <textarea
          id={COMPOSER_ID}
          className="v2-textarea"
          style={{ width: "100%", marginTop: 6 }}
          value={input}
          onChange={(e) => onInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && !sendDisabled) {
              e.preventDefault();
              onSend();
            }
          }}
          placeholder={t("v2.greenlight.composerPlaceholder")}
          disabled={busy || disabled}
          data-testid="greenlight-input"
        />
        <div className="bar">
          <span className="v2-muted">{t("v2.greenlight.composerNote")}</span>
          <Button kind="primary" disabled={sendDisabled} onClick={onSend} testId="greenlight-send">
            {busy ? t("v2.greenlight.sending") : t("v2.greenlight.send")}
          </Button>
        </div>
      </div>
    </div>
  );
}

/** The conversation's rows alone, as a member who may only view reads them. */
export function GreenlightTranscript({ rows, empty, user, viewOnly = false }: {
  rows: GreenlightLiveRow[];
  /** what a conversation without rows says */
  empty: string;
  /** who the questions are labelled with */
  user: string;
  /** a member who may only view: a requested change was not asked of them */
  viewOnly?: boolean;
}) {
  const { t } = useTranslation();
  const last = rows[rows.length - 1];
  const thread = useFollowBottom<HTMLDivElement>(`${rows.length}:${last?.text.length ?? 0}`);
  return (
    <div className="v2-assistant-thread v2-greenlight-thread" data-testid="greenlight-thread"
      ref={thread.ref} onScroll={thread.onScroll}>
      {rows.length === 0 && (
        <div className="v2-muted" style={{ padding: "24px 0" }} data-testid="greenlight-empty">
          {empty}
        </div>
      )}
      {rows.map((row, i) =>
        row.role === "user" ? (
          <div key={i} className="v2-turn user">
            <div className="who">{user}</div>
            <div className="msg">{row.text}</div>
          </div>
        ) : row.role === "assistant" ? (
          <div key={i} className="v2-turn" data-testid={row.streaming ? "greenlight-streaming" : undefined}>
            <div className="who">
              {t("v2.greenlight.steward")}
              {row.streaming && <div><Tag tone="blue">{t("v2.greenlight.streaming")}</Tag></div>}
            </div>
            <div className="msg"><Markdown text={row.text} /></div>
          </div>
        ) : row.role === "tool" ? (
          <div key={i} className="v2-assistant-tool" data-testid="greenlight-tool">
            <span className="mono">⇄ {row.text}</span>
            <Tag tone={row.ok === false ? "red" : "green"} testId={row.ok === false ? "greenlight-tool-failed" : undefined}>
              {t(readerKey(`v2.greenlight.tool.${row.text}`, viewOnly), t("v2.greenlight.toolCalled"))}
              {row.ok === false && ` · ${t("v2.greenlight.toolFailed")}`}
            </Tag>
          </div>
        ) : row.role === "launchpad" ? (
          <div key={i} className="v2-muted v2-greenlight-note" data-testid="greenlight-note">{row.text}</div>
        ) : (
          <div key={i} data-testid="greenlight-error"><Alert tone="error">{row.text}</Alert></div>
        ),
      )}
    </div>
  );
}
