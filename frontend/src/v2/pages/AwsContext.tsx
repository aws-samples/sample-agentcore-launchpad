import { MessagesSquare, RotateCcw, Send, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Link, useSearchParams } from "react-router-dom";

import { Markdown } from "../../components/Markdown";
import { ApiError, errorMessage, localizedMessage } from "../../lib/api";
import {
  type AgentContextBoundAgent,
  type AgentContextConnection,
  type AgentContextDetail,
  type AgentContextSummary,
  agentContextPlayground,
  getAgentContext,
  listAgentContexts,
} from "../../lib/api/awsContext";
import { sseEvents } from "../../lib/chat";
import { methodLabel } from "../../components/methodChipMeta";
import { fmtDuration, fmtTime } from "../format";
import { useLoad, useV2Toast } from "../hooks";
import { SIGNAL_TONE } from "../signals";
import {
  Alert,
  Button,
  Card,
  Descriptions,
  FlowHeader,
  Lamp,
  PageHeader,
  Select,
  Spin,
  Table,
  Tag,
} from "../ui";
import "./chat/chat.css";
import "./contextLayer/contextLayer.css";
import { newAgentLink } from "./awsContext/attach";
import {
  answerOf,
  applyEvent,
  failTurn,
  finishTurn,
  historyOf,
  newSessionId,
  newTurn,
  type PlaygroundTurn,
  rankedSources,
  uncitedReferences,
} from "./awsContext/playgroundState";
import {
  type AwsContextView,
  awsContextView,
  connectionTypeKey,
  statusSignal,
  stepSignal,
  viewSearch,
} from "./awsContext/views";

const QUERY_MAX = 4000;

type Go = (view: AwsContextView, replace?: boolean) => void;

function Status({ status, testId }: { status: string | null | undefined; testId?: string }) {
  const signal = statusSignal(status);
  return (
    <Tag tone={SIGNAL_TONE[signal]} dot testId={testId}>
      {status ?? "—"}
    </Tag>
  );
}

function ConnectionType({ type }: { type: string | null | undefined }) {
  const { t } = useTranslation();
  const key = connectionTypeKey(type);
  return <span>{key ? t(key) : (type ?? "—")}</span>;
}

/** The list: every Agent Context in the workspace's account and region. */
function AgentContextList({ go }: { go: Go }) {
  const { t } = useTranslation();
  const list = useLoad(() => listAgentContexts(), "aws-context-list");
  const rows = list.data?.agent_contexts ?? [];
  return (
    <>
      <PageHeader
        title={t("v2.awsContext.title")}
        desc={t("v2.awsContext.desc")}
        end={
          <Button onClick={() => go({ view: "playground", id: rows[0]?.id ?? null })} disabled={rows.length === 0} testId="aws-context-open-playground">
            <MessagesSquare size={14} aria-hidden="true" />
            {t("v2.awsContext.playground.title")}
          </Button>
        }
      />
      {list.data && (
        <Alert>
          {t("v2.awsContext.scope", { account: list.data.account_id, region: list.data.region })}
        </Alert>
      )}
      <Card flush testId="aws-context-list">
        <Table<AgentContextSummary>
          rowKey={(row) => row.id}
          rows={rows}
          loading={list.loading && !list.data}
          error={list.error}
          onRetry={list.reload}
          empty={t("v2.awsContext.empty")}
          columns={[
            {
              key: "name",
              title: t("v2.awsContext.colName"),
              render: (row) => (
                <button type="button" className="v2-link" onClick={() => go({ view: "detail", id: row.id })} data-testid="aws-context-row">
                  {row.name}
                </button>
              ),
            },
            { key: "id", title: t("v2.awsContext.colId"), render: (row) => <span className="mono">{row.id}</span> },
            { key: "status", title: t("v2.awsContext.colStatus"), render: (row) => <Status status={row.status} /> },
            {
              key: "description",
              title: t("v2.awsContext.colDescription"),
              render: (row) => <span className="v2-muted">{row.description || "—"}</span>,
            },
            { key: "updated", title: t("v2.awsContext.colUpdated"), render: (row) => fmtTime(row.updated_at) },
            {
              key: "actions",
              title: "",
              className: "right",
              render: (row) => (
                <Button size="sm" onClick={() => go({ view: "playground", id: row.id })} disabled={row.status !== "ACTIVE"}>
                  {t("v2.awsContext.ask")}
                </Button>
              ),
            },
          ]}
        />
      </Card>
      <p className="v2-muted">{t("v2.awsContext.manageHint")}</p>
    </>
  );
}

/** `?view=detail&id=` — one Agent Context: where agents reach it, and its sources. */
function AgentContextDetailView({ id, go }: { id: string; go: Go }) {
  const { t } = useTranslation();
  const detail = useLoad(() => getAgentContext(id), `aws-context-${id}`);
  const ac: AgentContextDetail | null = detail.data?.agent_context ?? null;
  return (
    <>
      <FlowHeader
        title={ac?.name ?? id}
        onBack={() => go({ view: "list" })}
        end={
          <>
            <Button onClick={() => go({ view: "playground", id })} disabled={!ac || ac.status !== "ACTIVE"} testId="aws-context-detail-ask">
              <MessagesSquare size={14} aria-hidden="true" />
              {t("v2.awsContext.ask")}
            </Button>
            {ac && ac.status === "ACTIVE" && (
              <Link className="v2-btn primary" to={newAgentLink({ id: ac.id, name: ac.name })} data-testid="aws-context-new-agent">
                {t("v2.awsContext.detail.newAgent")}
              </Link>
            )}
          </>
        }
      />
      {detail.loading && !ac && <Spin />}
      {detail.error && (
        <Alert tone="error" action={<Button size="sm" onClick={detail.reload}>{t("v2.common.retry")}</Button>}>
          {detail.error}
        </Alert>
      )}
      {ac && (
        <>
          <Card title={t("v2.awsContext.detail.overview")} testId="aws-context-detail">
            <Descriptions
              items={[
                { label: t("v2.awsContext.colStatus"), value: <Status status={ac.status} testId="aws-context-detail-status" /> },
                { label: t("v2.awsContext.colId"), value: <span className="mono">{ac.id}</span> },
                { label: "ARN", value: <span className="mono">{ac.arn ?? "—"}</span> },
                { label: t("v2.awsContext.detail.region"), value: <span className="mono">{ac.region}</span> },
                { label: t("v2.awsContext.colDescription"), value: ac.description || "—" },
                { label: t("v2.awsContext.detail.mcp"), value: <span className="mono">{ac.mcp_server_url}</span> },
                { label: t("v2.awsContext.detail.entityResolution"), value: ac.entity_resolution ?? "—" },
                { label: t("v2.awsContext.detail.traceAnalysis"), value: ac.trace_analysis ?? "—" },
                { label: t("v2.awsContext.detail.encryption"), value: ac.encryption ?? "—" },
                { label: t("v2.awsContext.colUpdated"), value: fmtTime(ac.updated_at) },
              ]}
            />
          </Card>
          <Card title={t("v2.awsContext.detail.connections")} sub={t("v2.awsContext.detail.connectionsSub")} flush testId="aws-context-connections">
            <Table<AgentContextConnection>
              rowKey={(row) => row.connection_id}
              rows={ac.connections}
              empty={t("v2.awsContext.detail.noConnections")}
              columns={[
                { key: "name", title: t("v2.awsContext.colName"), render: (row) => row.name ?? <span className="mono">{row.connection_id.split("/").pop()}</span> },
                { key: "type", title: t("v2.awsContext.detail.type"), render: (row) => <ConnectionType type={row.type} /> },
                {
                  key: "status",
                  title: t("v2.awsContext.colStatus"),
                  render: (row) => row.error
                    ? <Tag tone="orange" title={row.error}>{t("v2.awsContext.detail.unreadable")}</Tag>
                    : <Status status={row.status} />,
                },
                {
                  key: "scope",
                  title: t("v2.awsContext.detail.scope"),
                  render: (row) => <span className="mono">{row.path.join(" / ") || row.source_arn || "—"}</span>,
                },
                {
                  key: "ontologies",
                  title: t("v2.awsContext.detail.ontologies"),
                  render: (row) => row.ontology_ids.length
                    ? row.ontology_ids.map((o) => <Tag key={o} tone="outline">{o.split("/").pop()}</Tag>)
                    : "—",
                },
              ]}
            />
          </Card>
          <Card title={t("v2.awsContext.detail.agents")} sub={t("v2.awsContext.detail.agentsSub")} flush testId="aws-context-agents">
            <Table<AgentContextBoundAgent>
              rowKey={(row) => row.id ?? `hidden-${row.method}-${row.tools.join()}`}
              rows={ac.agents ?? []}
              empty={t("v2.awsContext.detail.noAgents")}
              columns={[
                {
                  key: "name",
                  title: t("v2.awsContext.colName"),
                  render: (row) => row.id
                    ? <Link to={`/v2/agents?view=detail&id=${encodeURIComponent(row.id)}`}>{row.name}</Link>
                    : <span className="v2-muted">{t("v2.awsContext.detail.hiddenAgent")}</span>,
                },
                { key: "method", title: t("v2.awsContext.detail.method"), render: (row) => methodLabel(row.method) },
                { key: "tools", title: t("v2.awsContext.wizard.tools"), render: (row) => <span className="mono">{row.tools.join(" · ")}</span> },
              ]}
            />
          </Card>
        </>
      )}
    </>
  );
}

function Turn({ turn }: { turn: PlaygroundTurn }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const streaming = turn.phase === "streaming";
  const answer = answerOf(turn);
  const result = turn.result;
  const sources = result ? rankedSources(result) : [];
  const extra = result ? uncitedReferences(result) : [];
  return (
    <>
      <div className="v2-chat-msg user">
        <div className="v2-chat-who">{t("v2.awsContext.playground.you")}</div>
        <div className="v2-chat-bub">
          <div className="v2-chat-text">{turn.question}</div>
        </div>
      </div>
      <div className="v2-chat-msg agent v2-cl-answer" data-testid="aws-context-play-turn" data-phase={turn.phase}>
        <div className="v2-chat-who">
          AWS Context
          {streaming && <Tag tone="blue" dot>{t("v2.awsContext.playground.streaming")}</Tag>}
          {result?.total_ms != null && <span className="v2-muted">{fmtDuration(result.total_ms)}</span>}
          {turn.phase === "stopped" && <Tag tone="gray">{t("v2.awsContext.playground.stopped")}</Tag>}
        </div>
        {turn.error && (
          <div data-testid="aws-context-play-error" data-code={turn.error.code}>
            <Alert tone={turn.error.code === "aws_context.not_found" ? "warn" : "error"}>
              {localizedMessage(turn.error.code, turn.error.message || turn.error.code)}
              {turn.error.message && <div className="v2-muted">{turn.error.message}</div>}
            </Alert>
          </div>
        )}
        {(answer || streaming) && (
          <div className="v2-chat-bub" data-testid="aws-context-play-answer">
            {answer ? <Markdown text={answer} onSourceError={(m) => toast("error", m)} /> : <span className="v2-muted">{t("v2.awsContext.playground.thinking")}</span>}
            {streaming && <span className="v2-chat-caret" />}
          </div>
        )}
        {result && (sources.length > 0 || extra.length > 0) && (
          <details className="v2-cl-sql" data-testid="aws-context-play-sources">
            <summary>{t("v2.awsContext.playground.sources", { count: result.source_count, cited: result.citations.length })}</summary>
            <ul className="v2-cl-citations">
              {sources.map(({ source, cited }) => (
                <li key={source.id}>
                  <Tag tone={cited ? "green" : "outline"}>{t(`v2.awsContext.playground.kind.${source.kind}`, { defaultValue: source.kind })}</Tag>
                  <span className="mono" title={source.id}>{source.label}</span>
                  {source.snippet && <span className="v2-muted">{source.snippet}</span>}
                </li>
              ))}
              {extra.map((id) => (
                <li key={id}>
                  <Tag tone="green">{t("v2.awsContext.playground.cited")}</Tag>
                  <span className="mono">{id}</span>
                </li>
              ))}
            </ul>
          </details>
        )}
        {turn.steps.length > 0 && (
          <details className="v2-cl-steps" data-testid="aws-context-play-steps" open={streaming}>
            <summary>{t("v2.awsContext.playground.steps", { count: turn.steps.length })}</summary>
            <ol>
              {turn.steps.map((step, i) => (
                <li key={i} data-signal={stepSignal(step.status)}>
                  <Lamp signal={stepSignal(step.status)} title={step.status ?? undefined} />
                  <span className="mono">{step.step ?? "—"}</span>
                  <span className="v2-muted">{step.message}</span>
                  {step.actions.map((a, j) => (
                    <span key={j} className="d mono">{a.query}</span>
                  ))}
                  {step.failures.map((f, j) => (
                    <Tag key={`f${j}`} tone="red">{f}</Tag>
                  ))}
                </li>
              ))}
            </ol>
          </details>
        )}
      </div>
    </>
  );
}

/** `?view=playground[&id=]` — ask an Agent Context questions with AgenticRetrieveStream,
 *  as the workspace (ADR 0003). Earlier answered turns travel as conversation history. */
function Playground({ id, go }: { id: string | null; go: Go }) {
  const { t } = useTranslation();
  const list = useLoad(() => listAgentContexts(), "aws-context-play-list");
  const [turns, setTurns] = useState<PlaygroundTurn[]>([]);
  const [query, setQuery] = useState("");
  const [busy, setBusy] = useState(false);
  const session = useRef(newSessionId());
  const abort = useRef<AbortController | null>(null);
  const nextId = useRef(1);
  const thread = useRef<HTMLDivElement>(null);
  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => {
    thread.current?.scrollTo({ top: thread.current.scrollHeight });
  }, [turns]);

  const rows = list.data?.agent_contexts ?? [];
  const options = rows.map((row) => ({ value: row.id, label: `${row.name} · ${row.status}`, disabled: row.status !== "ACTIVE" }));
  if (id && !rows.some((row) => row.id === id)) options.push({ value: id, label: id, disabled: false });

  const ask = async (question: string) => {
    const text = question.trim();
    if (!id || !text || busy) return;
    const turnId = nextId.current++;
    const controller = new AbortController();
    abort.current = controller;
    const history = historyOf(turns);
    const update = (fn: (turn: PlaygroundTurn) => PlaygroundTurn) =>
      setTurns((prev) => prev.map((turn) => (turn.id === turnId ? fn(turn) : turn)));
    setTurns((prev) => [...prev, newTurn(turnId, text)]);
    setQuery("");
    setBusy(true);
    try {
      const res = await agentContextPlayground(id, { query: text, history, session_id: session.current }, controller.signal);
      for await (const frame of sseEvents<unknown>(res)) {
        update((turn) => applyEvent(turn, frame.event, frame.data));
      }
      update((turn) => finishTurn(turn, false));
    } catch (err) {
      if (controller.signal.aborted) update((turn) => finishTurn(turn, true));
      else if (err instanceof ApiError) update((turn) => failTurn(turn, err.code, err.message));
      else update((turn) => failTurn(turn, "network", errorMessage(err)));
    } finally {
      if (abort.current === controller) abort.current = null;
      setBusy(false);
    }
  };
  const reset = () => {
    abort.current?.abort();
    setTurns([]);
    session.current = newSessionId();
  };

  return (
    <>
      <FlowHeader
        title={t("v2.awsContext.playground.title")}
        onBack={() => go(id ? { view: "detail", id } : { view: "list" })}
        end={
          <Button onClick={reset} disabled={turns.length === 0} testId="aws-context-play-reset">
            <RotateCcw size={14} aria-hidden="true" />
            {t("v2.awsContext.playground.reset")}
          </Button>
        }
      />
      <Card testId="aws-context-playground">
        <div className="v2-form cols-2">
          {list.loading && !list.data ? (
            <Spin />
          ) : (
            <Select
              ariaLabel={t("v2.awsContext.playground.pick")}
              value={id ?? ""}
              placeholder={t("v2.awsContext.playground.pick")}
              options={options}
              onChange={(value) => {
                reset();
                go({ view: "playground", id: value || null }, true);
              }}
              testId="aws-context-play-pick"
            />
          )}
        </div>
        {list.error && <Alert tone="error">{list.error}</Alert>}
        {!id && !list.error && <Alert>{t("v2.awsContext.playground.needPick")}</Alert>}
        <div className="v2-cl-thread" ref={thread} data-testid="aws-context-play-thread">
          {turns.length === 0 ? (
            <div className="v2-chat-empty">
              <MessagesSquare size={32} aria-hidden="true" />
              <div>{t("v2.awsContext.playground.empty")}</div>
            </div>
          ) : (
            turns.map((turn) => <Turn key={turn.id} turn={turn} />)
          )}
        </div>
        <div className="v2-cl-composer">
          <textarea
            className="v2-textarea"
            value={query}
            maxLength={QUERY_MAX}
            disabled={!id}
            placeholder={t("v2.awsContext.playground.placeholder")}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                void ask(query);
              }
            }}
            data-testid="aws-context-play-input"
          />
          {busy ? (
            <Button onClick={() => abort.current?.abort()} testId="aws-context-play-stop">
              <Square size={14} aria-hidden="true" />
              {t("v2.awsContext.playground.stop")}
            </Button>
          ) : (
            <Button kind="primary" disabled={!id || !query.trim()} onClick={() => void ask(query)} testId="aws-context-play-send">
              <Send size={14} aria-hidden="true" />
              {t("v2.awsContext.playground.send")}
            </Button>
          )}
        </div>
        <p className="v2-muted v2-cl-hint">{t("v2.awsContext.playground.hint")}</p>
      </Card>
    </>
  );
}

/**
 * AWS Context — the workspace's Agent Contexts (GLOSSARY.md), read with the workspace's
 * own credentials in its account and region (ADR 0003). Sub-pages are `?view=` states
 * (`awsContext/views.ts`): the list, `detail&id=` (where agents reach it and its
 * connections) and `playground[&id=]` (streamed AgenticRetrieveStream questions).
 * Read-only: Agent Contexts are created and curated in the AWS console.
 */
export function V2AwsContext() {
  const [params, setParams] = useSearchParams();
  const view = awsContextView(params);
  const go: Go = (next, replace = false) => setParams(viewSearch(next), { replace });
  if (view.view === "detail") return <AgentContextDetailView key={view.id} id={view.id} go={go} />;
  if (view.view === "playground") return <Playground key={view.id ?? ""} id={view.id} go={go} />;
  return <AgentContextList go={go} />;
}
