import "./chat.css";
import "./greenlight.css";

import { ArrowUp, Plus, ShieldCheck } from "lucide-react";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, useSearchParams } from "react-router-dom";

import { Markdown } from "../../components/Markdown";
import { useFollowBottom } from "../../lib/useFollowBottom";
import {
  greenlightApi,
  readGreenlightGateway,
  type GreenlightChange,
  type GreenlightChangeStatus,
  type GreenlightConversation,
  type GreenlightPreview,
  type GreenlightScopeChange,
  type GreenlightScopeInfo,
  type GreenlightScopeRequest,
  type GreenlightStatus,
} from "../../lib/api/greenlight";
import {
  codeMatches, hasOutcome, isPending, isRunning, planHead, planLines, readerKey, readerView, readOnlyKey, resetNotes,
  resultText, runNote,
  type GreenlightLiveRow,
} from "../../lib/greenlight";
import { useGreenlightSession, type GreenlightAction } from "../../lib/useGreenlightSession";
import { useProject } from "../../workspace/project-context";
import { useLoad } from "../hooks";
import { Reasoned } from "../reason";
import { Btn, Chip, Filters, Notice, PageHead, Panel, type Signal, Skeleton } from "../ui";
import { V3GreenlightHistory, V3GreenlightNotices, V3GreenlightProjectList } from "./greenlight-history";

/**
 * Greenlight (V3) — AWS Greenlight for Agents for one gateway, the V3 twin of
 * `/v2/greenlight` (same URL contract: `?gateway=<id>`, `?conversation=<id>`; the same
 * session hook and API); without a gateway, the refund lab in its project and the
 * project's conversations on all gateways in any other. The user owns the gateway's
 * policies: every change the steward proposes waits here with its exact command, the
 * model's explanation and a one-time code, and runs only when the user confirms it. A
 * member under `members_read` gets the read-only page instead (`V3GreenlightReader`).
 */
export function V3Greenlight() {
  const { t } = useTranslation();
  const { current } = useProject();
  const project = current?.id ?? null;
  const [params] = useSearchParams();
  const gatewayId = params.get("gateway");
  const status = useLoad(() => greenlightApi.status(project), `greenlight:${project}`);
  const sub = readerKey(`v2.greenlight.${gatewayId ? "descGateway" : "desc"}`, !!status.data?.read_only);
  return (
    <div data-testid="v3-greenlight">
      <PageHead
        eyebrow={t("v3.greenlight.eyebrow")}
        title={t("v2.greenlight.title")}
        sub={t(sub, { gateway: gatewayId })}
      />
      {status.loading && !status.data ? (
        <Skeleton />
      ) : status.error ? (
        <Notice s="act">{status.error}</Notice>
      ) : status.data ? (
        <V3GreenlightGate status={status.data} project={project} gatewayId={gatewayId} />
      ) : null}
    </div>
  );
}

export function V3GreenlightGate({
  status,
  project,
  gatewayId,
}: {
  status: GreenlightStatus;
  project: string | null;
  gatewayId?: string | null;
}) {
  const { t } = useTranslation();
  if (!status.enabled) {
    return <Notice><span data-testid="v3-greenlight-disabled">{t("v2.greenlight.disabled")}</span></Notice>;
  }
  if (status.restricted) {
    return <Notice><span data-testid="v3-greenlight-admin-only">{t("v2.greenlight.adminOnly")}</span></Notice>;
  }
  if (status.read_only) {
    return <V3GreenlightReader gatewayId={gatewayId} refundLab={status.refund_lab} project={project} />;
  }
  const isolation = status.isolation;
  if (isolation?.configured && !isolation.ready) {
    // the history still reads; the backend refuses every turn and confirmation
    return (
      <>
        <Notice s="act">
          <span data-testid="v3-greenlight-isolation-unavailable">
            {t("v2.greenlight.isolationUnavailable", { reason: isolation.reason ?? "?" })}
          </span>
        </Notice>
        <V3GreenlightGate status={{ ...status, isolation: undefined }} project={project} gatewayId={gatewayId} />
      </>
    );
  }
  const plugin = status.plugin;
  if (plugin && !plugin.usable) {
    return (
      <Notice s="act">
        <span data-testid="v3-greenlight-plugin-unverified">
          {t("v2.greenlight.pluginUnverified", { version: plugin.version ?? "?", expected: plugin.expected_version })}
        </span>
      </Notice>
    );
  }
  const unverified = plugin && !plugin.verified ? (
    <Notice s="wait">
      <span data-testid="v3-greenlight-plugin-allowed">
        {t("v2.greenlight.pluginAllowedUnverified", { version: plugin.version ?? "?", expected: plugin.expected_version })}
      </span>
    </Notice>
  ) : null;
  if (unverified) {
    return <>{unverified}<V3GreenlightGate status={{ ...status, plugin: null }} project={project} gatewayId={gatewayId} /></>;
  }
  if (!status.installed) {
    return (
      <Notice s="wait">
        <span data-testid="v3-greenlight-not-installed">{t("v2.greenlight.notInstalled")}</span>{" "}
        <Link to="/agents/new" style={{ textDecoration: "underline" }}>{t("v2.greenlight.openPresets")}</Link>
      </Notice>
    );
  }
  const note = status.members_read ? (
    <Notice><span data-testid="v3-greenlight-members-read">{t("v2.greenlight.membersRead")}</span></Notice>
  ) : null;
  if (gatewayId) return <>{note}<GatewayScope gatewayId={gatewayId} project={project} /></>;
  if (status.refund_lab) {
    return <>{note}<Scoped scope={status.refund_lab} request={{ kind: "refund_lab" }} project={project} /></>;
  }
  return (
    <div className="v3-greenlight-whole">
      {note}
      <Notice>
        <span data-testid="v3-greenlight-pick-gateway">{t("v2.greenlight.projectList.start")}</span>{" "}
        <Link className="v3-btn sm" to="/v3/governance">{t("v2.greenlight.openGovernance")}</Link>
      </Notice>
      <V3GreenlightProjectList project={project} />
    </div>
  );
}

/** The gateway as it is now. When Greenlight cannot act on it any more, a conversation the
 *  URL names is still read from the ledger, read-only; a failed read is offered again. */
function GatewayScope({ gatewayId, project }: { gatewayId: string; project: string | null }) {
  const { t } = useTranslation();
  const [params] = useSearchParams();
  const gateway = useLoad(() => readGreenlightGateway(gatewayId, project), `greenlight-gw:${project}:${gatewayId}`);
  const governance = (
    <Link to={`/v2/governance?view=gateway&gateway=${encodeURIComponent(gatewayId)}`} style={{ textDecoration: "underline" }}>
      {t("v2.greenlight.openGovernance")}
    </Link>
  );
  // in a grid of its own: it can follow the note that members read the page
  const say = (what: ReactNode) => (
    <div className="v3-greenlight-whole"><Notice s="wait">{what}{" "}{governance}</Notice></div>
  );
  if (gateway.loading && !gateway.data) return <Skeleton />;
  if (gateway.error || !gateway.data) {
    return say(<>
      <span data-testid="v3-greenlight-scope-error">{gateway.error}</span>{" "}
      <Btn size="sm" onClick={gateway.reload} data-testid="v3-greenlight-scope-retry">{t("v2.common.retry")}</Btn>
    </>);
  }
  const request = { kind: "gateway" as const, gateway_id: gatewayId };
  if (gateway.data.scope) return <Scoped scope={gateway.data.scope} request={request} project={project} />;
  if (!params.get("conversation")) {
    return say(<span data-testid="v3-greenlight-scope-error">{gateway.data.gone}</span>);
  }
  return (
    <>
      {say(<span data-testid="v3-greenlight-gateway-gone">{t("v2.greenlight.gatewayGone")} {gateway.data.gone}</span>)}
      <ReadWorkspace request={request} project={project} gatewayGone />
    </>
  );
}

export function V3PreviewNotice({ preview }: { preview: GreenlightPreview }) {
  const { t } = useTranslation();
  if (preview.usable) return null;
  const reason = !preview.region_supported
    ? t("v2.greenlight.preview.region", { region: preview.region, regions: preview.regions.join(", ") })
    : preview.account_allowlisted === false
      ? t("v2.greenlight.preview.notListed", { account: preview.account })
      : t("v2.greenlight.preview.denied", { account: preview.account });
  return <Notice s="wait"><span data-testid="v3-greenlight-preview-unavailable">{reason}</span></Notice>;
}

function Scoped({ scope, request, project }: {
  scope: GreenlightScopeInfo;
  request: GreenlightScopeRequest;
  project: string | null;
}) {
  const { t } = useTranslation();
  const s = useGreenlightSession(request, project);
  const [tab, setTab] = useState<"conversation" | "all">("conversation");
  const usable = scope.preview.usable;
  const readOnly = s.conversation?.read_only ?? false;
  const readOnlyText = readOnly && s.conversation
    ? t(readOnlyKey(s.conversation.read_only_reason) ?? "", { name: s.conversation.owner })
    : null;
  const showAll = (next: "conversation" | "all") => {
    setTab(next);
    if (next === "all") void s.loadAllChanges();
  };
  return (
    <>
      <V3PreviewNotice preview={scope.preview} />
      <div className="v3-greenlight-grid">
        <div className="v3-greenlight-main">
          <Panel
            title={t("v2.greenlight.history.title")}
            end={
              <Btn size="sm" disabled={!usable} disabledReason={t("v3.greenlight.reason.preview")} onClick={() => void s.start()}
                data-testid="v3-greenlight-new">
                <Plus size={13} /> {t("v2.greenlight.newConversation")}
              </Btn>
            }
          >
            <V3GreenlightHistory history={s.history} currentId={s.conversationId} onOpen={s.select}
              onDelete={s.remove} />
          </Panel>
          <Panel title={t("v2.greenlight.threadTitle")}>
            {s.error && <Notice s="act">{s.error}</Notice>}
            <V3GreenlightNotices conversation={s.conversation} history={s.history} />
            {!s.conversationId ? (
              <p className="v3-greenlight-hint" data-testid="v3-greenlight-start">{t("v2.greenlight.startHint")}</p>
            ) : !s.conversation ? (
              <Skeleton />
            ) : (
              <V3GreenlightThread
                rows={s.rows}
                busy={s.busy}
                input={s.input}
                blocked={!usable ? t("v3.greenlight.reason.preview")
                  : readOnlyText ? readOnlyText
                  : s.conversation.busy && !s.busy ? t("v3.greenlight.reason.turnRunning") : null}
                onInput={s.setInput}
                onSend={() => void s.send()}
              />
            )}
          </Panel>
        </div>
        <div className="v3-greenlight-side">
          <Panel
            title={t("v2.greenlight.changesTitle")}
            end={
              <Filters
                value={tab}
                options={[
                  { value: "conversation", label: t("v2.greenlight.history.tabConversation") },
                  { value: "all", label: t("v2.greenlight.history.tabAll") },
                ]}
                onChange={showAll}
              />
            }
          >
            {tab === "conversation" ? (
              <V3GreenlightChanges
                changes={s.changes}
                acting={s.acting}
                cardError={s.cardError}
                readOnly={readOnly}
                onConfirm={(c, code) => void s.decide(c, "confirm", code)}
                onReject={(c) => void s.decide(c, "reject")}
              />
            ) : (
              <V3GreenlightAllChanges
                changes={s.allChanges}
                onOpen={(id) => { s.select(id); setTab("conversation"); }}
              />
            )}
          </Panel>
          <V3GreenlightFacts scope={scope} />
        </div>
      </div>
    </>
  );
}

export function V3GreenlightThread({
  rows,
  busy,
  input,
  blocked,
  onInput,
  onSend,
}: {
  rows: GreenlightLiveRow[];
  busy: boolean;
  input: string;
  /** why the composer is off (the preview, a turn another tab runs), or null */
  blocked: string | null;
  onInput: (text: string) => void;
  onSend: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="v3-greenlight-thread">
      <V3GreenlightTranscript rows={rows} empty={t("v2.greenlight.emptyThread")} />
      <div className="v3-greenlight-composer">
        <label className="v3-greenlight-hint" htmlFor="v3-greenlight-composer">{t("v2.greenlight.composerLabel")}</label>
        <Reasoned disabledReason={blocked}>
          <textarea
            id="v3-greenlight-composer"
            className="v3-input"
            value={input}
            disabled={busy || !!blocked}
            placeholder={t("v2.greenlight.composerPlaceholder")}
            onChange={(e) => onInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && input.trim() && !busy && !blocked) {
                e.preventDefault();
                onSend();
              }
            }}
            data-testid="v3-greenlight-input"
          />
        </Reasoned>
        <div className="bar">
          <span className="v3-greenlight-hint">{t("v2.greenlight.composerNote")}</span>
          <Btn
            kind="primary"
            busy={busy}
            disabled={!!blocked || !input.trim()}
            disabledReason={blocked ?? t("v3.greenlight.reason.writeMessage")}
            onClick={onSend}
            data-testid="v3-greenlight-send"
          >
            <ArrowUp size={14} /> {t("v2.greenlight.send")}
          </Btn>
        </div>
      </div>
    </div>
  );
}

/** The conversation's rows alone, as a member who may only view reads them. */
export function V3GreenlightTranscript({ rows, empty, user, viewOnly = false }: {
  rows: GreenlightLiveRow[];
  /** what a conversation without rows says */
  empty: string;
  /** who asked, when it is not the reader */
  user?: string | null;
  /** a member who may only view: a requested change was not asked of them */
  viewOnly?: boolean;
}) {
  const { t } = useTranslation();
  const last = rows[rows.length - 1];
  const thread = useFollowBottom<HTMLDivElement>(`${rows.length}:${last?.text.length ?? 0}`);
  return (
    <div className="v3-greenlight-messages" data-testid="v3-greenlight-thread"
      ref={thread.ref} onScroll={thread.onScroll}>
      {rows.length === 0 && <p className="v3-greenlight-hint">{empty}</p>}
      {rows.map((row, i) =>
        row.role === "user" ? (
          <div key={i} className="v3-msg user">
            <div className="bubble">
              {user && <div className="v3-greenlight-hint">{user}</div>}
              {row.text}
            </div>
          </div>
        ) : row.role === "assistant" ? (
          <div key={i} className={`v3-msg agent${row.streaming ? " streaming" : ""}`}
            data-testid={row.streaming ? "v3-greenlight-streaming" : undefined}>
            <div className="bubble">
              <Markdown text={row.text} />
              {row.streaming && <span className="v3-caret" />}
            </div>
          </div>
        ) : row.role === "tool" ? (
          <div key={i} className="v3-msg tool" data-testid="v3-greenlight-tool" data-ok={row.ok === undefined ? undefined : String(row.ok)}>
            {t(readerKey(`v2.greenlight.tool.${row.text}`, viewOnly), t("v2.greenlight.toolCalled"))}
            {row.ok === false && <> · <span data-testid="v3-greenlight-tool-failed">{t("v2.greenlight.toolFailed")}</span></>}
          </div>
        ) : row.role === "launchpad" ? (
          <div key={i} className="v3-msg tool" data-testid="v3-greenlight-note">{row.text}</div>
        ) : (
          <div key={i} className="v3-msg" data-testid="v3-greenlight-error"><Notice s="act">{row.text}</Notice></div>
        ),
      )}
    </div>
  );
}

const SIGNAL: Record<GreenlightChangeStatus, Signal> = {
  pending: "wait", running: "info", executed: "ok", failed: "act", unknown: "act",
  rejected: "off", expired: "off", superseded: "off", stale: "off",
};

export function V3ChangeCard({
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
  const result = resultText(change.result);
  const run = runNote(change);
  const inputId = `v3-greenlight-code-${change.id}`;
  return (
    <article className="v3-greenlight-change" data-status={change.status} data-testid={`v3-greenlight-change-${change.id}`}>
      <header>
        <ShieldCheck size={14} aria-hidden="true" />
        <strong>{t(`v2.greenlight.kind.${change.kind}`, change.label)}</strong>
        <Chip s={SIGNAL[change.status]}>
          {change.status === "pending" && (viewOnly || !change.code)
            ? text("v2.greenlight.history.status.awaiting") // someone else's: not waiting for you
            : t(`v2.greenlight.status.${change.status}`)}
        </Chip>
        {change.decided_by && change.status !== "pending" && change.status !== "stale" && (
          <span className="v3-greenlight-hint">{t("v2.greenlight.decidedBy", { name: change.decided_by })}</span>
        )}
      </header>
      {change.summary && (
        <>
          <div className="label">{t("v2.greenlight.summaryLabel")}</div>
          <p data-testid="v3-greenlight-change-summary">{change.summary}</p>
        </>
      )}
      <div className="label">{text("v2.greenlight.commandLabel")}</div>
      <pre data-testid="v3-greenlight-change-command">{change.command}</pre>
      {change.stdin && (
        <>
          <div className="label">{t("v2.greenlight.stdinLabel")}</div>
          <pre data-testid="v3-greenlight-change-stdin">{change.stdin}</pre>
        </>
      )}
      {change.plan && (
        <>
          <div className="label">{t("v2.greenlight.planLabel")}</div>
          <div data-testid="v3-greenlight-change-plan-head"><strong>{planHead(change.plan)}</strong></div>
          <pre data-testid="v3-greenlight-change-plan">{planLines(change.plan).join("\n")}</pre>
        </>
      )}
      {pending && (
        <div className="confirm">
          <div>
            <span className="label">{t("v2.greenlight.codeLabel")}</span>{" "}
            <span className="code" data-testid="v3-greenlight-change-code">{change.code}</span>
          </div>
          <label className="label" htmlFor={inputId}>{t("v2.greenlight.typeCode")}</label>
          <div className="row">
            <input
              id={inputId}
              className="v3-input"
              value={typed}
              maxLength={16}
              autoComplete="off"
              onChange={(e) => setTyped(e.target.value)}
              data-testid="v3-greenlight-code-input"
            />
            <Btn
              kind="primary"
              busy={busy === "confirm"}
              disabled={busy !== null || !codeMatches(typed, change.code)}
              disabledReason={t("v3.greenlight.reason.typeCode")}
              onClick={() => onConfirm?.(typed.trim())}
              data-testid="v3-greenlight-confirm"
            >
              {t("v2.greenlight.confirm")}
            </Btn>
            <Btn kind="ghost" busy={busy === "reject"} disabled={busy !== null} onClick={onReject}
              data-testid="v3-greenlight-reject">
              {t("v2.greenlight.reject")}
            </Btn>
          </div>
          <span className="v3-greenlight-hint">{t("v2.greenlight.confirmHint")}</span>
        </div>
      )}
      {isRunning(change) && <p className="v3-greenlight-hint">{t("v2.greenlight.runningNote")}</p>}
      {error && <Notice s="act">{error}</Notice>}
      {change.status === "stale" && (
        <Notice><span data-testid="v3-greenlight-change-stale">{text("v2.greenlight.staleNote")}</span></Notice>
      )}
      {change.status === "unknown" && (
        <Notice s="act"><span data-testid="v3-greenlight-change-unknown">{text("v2.greenlight.unknownNote")}</span></Notice>
      )}
      {run && (
        <Notice s={run.key === "v2.greenlight.runClosed" ? undefined : "act"}>
          <span data-testid="v3-greenlight-change-run">{text(run.key, run.values)}</span>
        </Notice>
      )}
      {resetNotes(change).map((note) => (
        <Notice key={note.key} s={note.failed ? "act" : undefined}>
          <span data-testid={note.failed ? "v3-greenlight-change-reset-failed" : "v3-greenlight-change-reset"}>
            {text(note.key, note.values)}
          </span>
        </Notice>
      ))}
      {hasOutcome(change) && (
        <div data-testid="v3-greenlight-change-result">
          <div className="label">{t("v2.greenlight.resultLabel", { code: change.exit_code ?? "-" })}</div>
          {result && <pre>{result}</pre>}
        </div>
      )}
    </article>
  );
}

export function V3GreenlightChanges({
  changes,
  acting,
  cardError,
  readOnly = false,
  onConfirm,
  onReject,
}: {
  changes: GreenlightChange[];
  acting: GreenlightAction | null;
  cardError: { id: string; message: string } | null;
  readOnly?: boolean;
  onConfirm: (change: GreenlightChange, code: string) => void;
  onReject: (change: GreenlightChange) => void;
}) {
  const { t } = useTranslation();
  if (changes.length === 0) {
    return <p className="v3-greenlight-hint" data-testid="v3-greenlight-no-changes">{t("v2.greenlight.noChanges")}</p>;
  }
  return (
    <div className="v3-greenlight-changes">
      {changes.map((c) => (
        <V3ChangeCard
          key={c.id}
          change={c}
          busy={acting?.id === c.id ? acting.kind : null}
          error={cardError?.id === c.id ? cardError.message : null}
          readOnly={readOnly}
          onConfirm={(code) => onConfirm(c, code)}
          onReject={() => onReject(c)}
        />
      ))}
    </div>
  );
}

/** Every change on this gateway, newest first; each card links to the conversation that
 *  produced it (a deleted conversation leaves the card, not the link). */
export function V3GreenlightAllChanges({
  changes,
  viewOnly = false,
  onOpen,
}: {
  changes: GreenlightScopeChange[] | null;
  viewOnly?: boolean;
  onOpen: (conversationId: string) => void;
}) {
  const { t } = useTranslation();
  if (changes === null) return <p className="v3-greenlight-hint">{t("v2.common.loading")}</p>;
  if (changes.length === 0) {
    return <p className="v3-greenlight-hint" data-testid="v3-greenlight-all-empty">{t("v2.greenlight.history.allEmpty")}</p>;
  }
  return (
    <div className="v3-greenlight-changes" data-testid="v3-greenlight-all-changes">
      {changes.map((c) => (
        <div key={c.id} className="v3-greenlight-scoped">
          <V3ChangeCard change={c} busy={null} error={null} readOnly viewOnly={viewOnly} onConfirm={() => undefined} onReject={() => undefined} />
          <div className="v3-greenlight-origin">
            {c.conversation.exists ? (
              <>
                <span className="v3-greenlight-hint">
                  {t("v2.greenlight.history.startedBy", { name: c.conversation.owner ?? "" })}
                </span>
                <Btn size="sm" kind="ghost" onClick={() => onOpen(c.conversation.id)}
                  data-testid={`v3-greenlight-view-${c.id}`}>
                  {t("v2.greenlight.history.viewConversation")}
                </Btn>
              </>
            ) : (
              <span className="v3-greenlight-hint" data-testid={`v3-greenlight-gone-${c.id}`}>
                {t("v2.greenlight.history.conversationGone")}
              </span>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}

export function V3GreenlightFacts({ scope }: { scope: GreenlightScopeInfo }) {
  const { t } = useTranslation();
  const f = scope.facts;
  const rows: [string, string][] = [
    [t("v2.greenlight.facts.scope"), t(`v2.greenlight.scopeKind.${f.scope}`)],
    [t("v2.greenlight.facts.model"), scope.model_id],
    [t("v2.greenlight.facts.region"), f.region],
    [t("v2.greenlight.facts.gateway"), f.gateway_id],
    [t("v2.greenlight.facts.engine"), f.policy_engine_arn],
    [t("v2.greenlight.facts.dashboard"), f.dashboard],
    [t("v2.greenlight.facts.results"), `s3://${f.results_bucket}/${f.results_key_prefix}`],
  ];
  return (
    <Panel title={t("v2.greenlight.factsTitle")}>
      <dl className="v3-kv" data-testid="v3-greenlight-facts">
        {rows.map(([k, v]) => (
          <div key={k} style={{ display: "contents" }}>
            <dt>{k}</dt>
            <dd className="mono">{v}</dd>
          </div>
        ))}
      </dl>
    </Panel>
  );
}

/**
 * Greenlight (V3) for a member who may only view it (`members_read`), the twin of V2's
 * `GreenlightReader`: history, transcripts and changes to read, and nothing that starts,
 * continues, decides or deletes (the backend refuses each of those too).
 */
export function V3GreenlightReader({ gatewayId, refundLab, project }: {
  gatewayId?: string | null;
  refundLab: boolean;
  project: string | null;
}) {
  const { t } = useTranslation();
  return (
    <>
      <Notice><span data-testid="v3-greenlight-view-only">{t("v2.greenlight.viewer.banner")}</span></Notice>
      {gatewayId ? (
        <ReadWorkspace request={{ kind: "gateway", gateway_id: gatewayId }} project={project} />
      ) : refundLab ? (
        <ReadWorkspace request={{ kind: "refund_lab" }} project={project} />
      ) : (
        <div className="v3-greenlight-whole">
          <V3GreenlightProjectList project={project} />
          <p className="v3-greenlight-hint">
            <span data-testid="v3-greenlight-pick-gateway">{t("v2.greenlight.viewer.pickGateway")}</span>{" "}
            <Link className="v3-btn sm" to="/v3/governance">{t("v2.greenlight.openGovernance")}</Link>
          </p>
        </div>
      )}
    </>
  );
}

/** The V3 twin of V2's `GreenlightReadWorkspace`: the ledger's history, one conversation and
 *  its changes, for a member who may only view, or (`gatewayGone`) for whoever operates
 *  Greenlight when it can no longer act on the gateway; those may delete their own. */
function ReadWorkspace({ request, project, gatewayGone = false }: {
  request: GreenlightScopeRequest;
  project: string | null;
  gatewayGone?: boolean;
}) {
  const { t } = useTranslation();
  const s = useGreenlightSession(request, project);
  const view = readerView(s);
  // a missing conversation has its own text below; a refused delete is still said
  const error = view === "missing" ? s.removeError : s.error;
  const [tab, setTab] = useState<"conversation" | "all">("conversation");
  return (
    <div className="v3-greenlight-grid">
      <div className="v3-greenlight-main">
        <Panel title={t("v2.greenlight.history.title")}>
          <V3GreenlightHistory history={s.history} currentId={s.conversationId} onOpen={s.select}
            onDelete={gatewayGone ? s.remove : undefined} viewOnly={gatewayGone || undefined} />
        </Panel>
        <Panel title={t("v2.greenlight.threadTitle")}>
          {error && <Notice s="act">{error}</Notice>}
          {view === "none" ? (
            <p className="v3-greenlight-hint" data-testid="v3-greenlight-start">{t("v2.greenlight.viewer.startHint")}</p>
          ) : view === "missing" ? (
            <Notice><span data-testid="v3-greenlight-missing">{t("v2.greenlight.viewer.missing")}</span></Notice>
          ) : view === "open" && s.conversation ? (
            <V3GreenlightReadThread conversation={s.conversation} rows={s.rows} gatewayGone={gatewayGone} />
          ) : view === "loading" ? (
            <Skeleton />
          ) : null}
        </Panel>
      </div>
      <div className="v3-greenlight-side">
        <Panel
          title={t("v2.greenlight.changesTitle")}
          end={
            <Filters
              value={tab}
              options={[
                { value: "conversation", label: t("v2.greenlight.history.tabConversation") },
                { value: "all", label: t("v2.greenlight.history.tabAll") },
              ]}
              onChange={(next) => {
                setTab(next);
                if (next === "all") void s.loadAllChanges();
              }}
            />
          }
        >
          {tab === "all" ? (
            <V3GreenlightAllChanges changes={s.allChanges} viewOnly
              onOpen={(id) => { s.select(id); setTab("conversation"); }} />
          ) : view === "loading" ? (
            <Skeleton />
          ) : view !== "open" ? (
            <p className="v3-greenlight-hint" data-testid="v3-greenlight-changes-none">{t("v2.greenlight.viewer.changesHint")}</p>
          ) : s.changes.length === 0 ? (
            <p className="v3-greenlight-hint" data-testid="v3-greenlight-no-changes">{t("v2.greenlight.viewer.noChanges")}</p>
          ) : (
            <div className="v3-greenlight-changes">
              {s.changes.map((c) => <V3ChangeCard key={c.id} change={c} busy={null} error={null} viewOnly />)}
            </div>
          )}
        </Panel>
      </div>
    </div>
  );
}

/** One conversation to read: its rows, and where the composer would be, why there is none
 *  (`gatewayGone`: the page says it above). */
export function V3GreenlightReadThread({ conversation, rows, gatewayGone = false }: {
  conversation: GreenlightConversation;
  rows: GreenlightLiveRow[];
  gatewayGone?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <div className="v3-greenlight-thread">
      <V3GreenlightTranscript rows={rows} viewOnly empty={t("v2.greenlight.viewer.emptyThread")}
        user={conversation.owned ? null : conversation.owner} />
      {!gatewayGone && (
        <p className="v3-greenlight-hint" data-testid="v3-greenlight-readonly"
          data-reason={conversation.read_only_reason ?? undefined}>
          {t("v2.greenlight.history.readOnly.view_only")}
        </p>
      )}
    </div>
  );
}
