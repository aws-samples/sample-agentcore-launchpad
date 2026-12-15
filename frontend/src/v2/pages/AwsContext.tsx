import { ArrowUpRight, MessagesSquare, RotateCcw, Route, Send, Square, Upload } from "lucide-react";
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
  canAsk,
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
  PageHeader,
  Select,
  Spin,
  Table,
  Tag,
} from "../ui";
import "./chat/chat.css";
import { ModuleDemoButton } from "./videos/ModuleDemo";
import { Inspector, type Selection } from "./awsContext/Inspector";
import "./awsContext/playground.css";
import { editAgentLink, newAgentLink } from "./awsContext/attach";
import { GatewayPanel } from "./awsContext/ContextGateway";
import {
  answerOf,
  applyEvent,
  failTurn,
  finishTurn,
  historyOf,
  newSessionId,
  newTurn,
  type PlaygroundTurn,
  scenarioQuestions,
} from "./awsContext/playgroundState";
import {
  type AwsContextView,
  awsContextView,
  connectionTypeKey,
  statusSignal,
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
  const active = rows.find(canAsk);
  return (
    <>
      <PageHeader
        title={t("v2.awsContext.title")}
        desc={t("v2.awsContext.desc")}
        end={
          <Button kind="primary" onClick={() => go({ view: "playground", id: active?.id ?? null })} disabled={!active} testId="aws-context-open-playground">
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
                <Button size="sm" onClick={() => go({ view: "playground", id: row.id })} disabled={!canAsk(row)}>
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
  const gateway = ac?.gateway;
  const blocked = gateway?.disabled || gateway?.require_user;
  const available = gateway?.verified && !blocked && gateway.visibility !== "admins";
  return (
    <>
      <FlowHeader
        title={ac?.name ?? id}
        onBack={() => go({ view: "list" })}
        end={
          <>
            <ModuleDemoButton v3Only />
            <Button onClick={() => go({ view: "playground", id })} disabled={!ac || !canAsk(ac)} testId="aws-context-detail-ask">
              <MessagesSquare size={14} aria-hidden="true" />
              {t("v2.awsContext.ask")}
            </Button>
            {ac && ac.status === "ACTIVE" && (!gateway || available) && (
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
          <GatewayPanel ac={ac} key={ac.id} reload={detail.reload} />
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
                { key: "via", title: t("v2.awsContext.gateway.route"), render: (row) =>
                  row.via === "gateway" ? <Tag>Gateway</Tag> : <span>
                    {t("v2.awsContext.gateway.direct")}{" "}
                    {available && row.id && <Link className="v2-link"
                      to={editAgentLink(row.id, ac) + "&context_via=gateway"}>
                      {t("v2.awsContext.gateway.migrate")}
                    </Link>}
                  </span> },
                { key: "tools", title: t("v2.awsContext.wizard.tools"), render: (row) => <span className="mono">{row.tools.join(" · ")}</span> },
              ]}
            />
          </Card>
        </>
      )}
    </>
  );
}

const base = "v2.awsContext.explore";

function Turn({ turn, selected, select }: { turn: PlaygroundTurn; selected: boolean; select: (next: Selection) => void }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const streaming = turn.phase === "streaming";
  const answer = answerOf(turn);
  const result = turn.result;
  return (
    <>
      <div className="v2-chat-msg user">
        <div className="v2-chat-who">{t("v2.awsContext.playground.you")}</div>
        <div className="v2-chat-bub">
          <div className="v2-chat-text">{turn.question}</div>
        </div>
      </div>
      <div className="v2-chat-msg agent" data-testid="aws-context-play-turn" data-phase={turn.phase}>
        <div className="v2-chat-who">
          <strong>AWS Context</strong> · {t(`${base}.turn`, { n: turn.id })}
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
            {answer ? <Markdown text={answer} onSourceError={(m) => toast("error", m)} /> : <span className="v2-muted">{t(`${base}.working`)}</span>}
            {streaming && <span className="v2-chat-caret" />}
          </div>
        )}
        {result && !answer && <p>{t(`${base}.noAnswer`)}</p>}
        <div className="ac-links">
          <button aria-pressed={selected} onClick={() => select({ turnId: turn.id, panel: "trace" })}>
            <Route size={14} />{t(`${base}.inspect`)} · {turn.steps.length}
          </button>
          {result && <>
            <button onClick={() => select({ turnId: turn.id, panel: "evidence" })}>
              {t(`${base}.result`, { count: result.source_count })}
            </button>
            {result.citations.map((_, i) => (
              <button key={i} aria-label={t(`${base}.citation`, { n: i + 1 })}
                onClick={() => select({ turnId: turn.id, panel: "citations", citation: i })}>[{i + 1}]</button>
            ))}
          </>}
        </div>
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
  const [session, setSession] = useState(() => newSessionId());
  const abort = useRef<AbortController | null>(null);
  const [selection, select] = useState<Selection>({ turnId: 0, panel: "map" });
  const [imported, setImported] = useState<string[]>([]);
  const [showExamples, setShowExamples] = useState(false);
  const [invalidFile, setInvalidFile] = useState(false);
  const file = useRef<HTMLInputElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const follow = useRef(true);
  const inspector = useRef<HTMLDivElement>(null);
  const thread = useRef<HTMLDivElement>(null);
  useEffect(() => () => abort.current?.abort(), []);
  useEffect(() => {
    const el = thread.current;
    if (!el || !follow.current) return;
    // Keep the question and beginning of a long answer in view on the final frame.
    const last = el.querySelector<HTMLElement>(".user:nth-last-child(2)");
    if (last) el.scrollTop += last.getBoundingClientRect().top - el.getBoundingClientRect().top - 12;
  }, [turns, showExamples]);

  const inspect = (next: Selection) => {
    select(next);
    inspector.current?.scrollIntoView({ block: "nearest" });
  };

  const rows = list.data?.agent_contexts ?? [];
  const options = rows.map((row) => ({ value: row.id, label: `${row.name} · ${row.status}`, disabled: !canAsk(row) }));
  const context = rows.find((row) => row.id === id);
  const ready = context && canAsk(context);
  const group = context?.name === "anycompany-hr" ? "hr" : context?.name === "anyretail-demo" ? "retail"
    : context?.name === "agent-context-sample" ? "sample" : "general";
  const questions = imported.length ? imported : t(`${base}.${group}`, { returnObjects: true }) as string[];
  const load = async (file: File) => {
    try {
      if (file.size > 1024 * 1024) throw new Error();
      const items = scenarioQuestions(JSON.parse(await file.text()));
      if (!items.length) throw new Error();
      setImported(items);
      setInvalidFile(false);
      setShowExamples(true);
    } catch {
      setInvalidFile(true);
    }
  };

  const ask = async (question: string) => {
    const text = question.trim();
    if (!id || !ready || !text || busy || abort.current) return;
    const turnId = turns.length + 1;
    follow.current = true;
    setShowExamples(false);
    select({ turnId, panel: "trace" });
    const controller = new AbortController();
    abort.current = controller;
    const history = historyOf(turns);
    const update = (fn: (turn: PlaygroundTurn) => PlaygroundTurn) =>
      setTurns((prev) => prev.map((turn) => (turn.id === turnId ? fn(turn) : turn)));
    setTurns((prev) => [...prev, newTurn(turnId, text, history.length / 2)]);
    setQuery("");
    setBusy(true);
    try {
      const res = await agentContextPlayground(id, { query: text, history, session_id: session }, controller.signal);
      for await (const frame of sseEvents<unknown>(res)) {
        update((turn) => applyEvent(turn, frame.event, frame.data));
      }
      update((turn) => finishTurn(turn, false));
    } catch (err) {
      if (controller.signal.aborted) update((turn) => finishTurn(turn, true));
      else if (err instanceof ApiError) update((turn) => failTurn(turn, err.code, err.message));
      else update((turn) => failTurn(turn, "network", errorMessage(err)));
    } finally {
      if (abort.current === controller) {
        abort.current = null;
        setBusy(false);
      }
    }
  };
  const reset = () => {
    abort.current?.abort();
    setTurns([]);
    follow.current = true;
    setQuery("");
    setInvalidFile(false);
    setShowExamples(false);
    select({ turnId: 0, panel: "map" });
    setSession(newSessionId());
  };

  return (
    <div className="ac-play" data-testid="aws-context-playground">
      <FlowHeader
        title={t("v2.awsContext.playground.title")}
        onBack={() => go(context ? { view: "detail", id: context.id } : { view: "list" })}
        steps={list.loading && !list.data ? <Spin /> : <Select
          ariaLabel={t("v2.awsContext.playground.pick")}
          value={id ?? ""}
          placeholder={t("v2.awsContext.playground.pick")}
          options={options}
          onChange={(value) => go({ view: "playground", id: value || null }, true)}
          testId="aws-context-play-pick"
        />}
        end={<>
          <ModuleDemoButton v3Only />
          <Button onClick={reset} disabled={turns.length === 0} testId="aws-context-play-reset">
            <RotateCcw size={14} />{t("v2.awsContext.playground.reset")}
          </Button>
        </>}
      />
      {list.error && <Alert tone="error" action={<Button onClick={list.reload}>{t("v2.common.retry")}</Button>}>{list.error}</Alert>}
      {!ready && !list.loading && !list.error && <Alert>{t("v2.awsContext.playground.needPick")}</Alert>}
      {id && ready && <div className="ac-layout">
        <section className="ac-chat">
          <div className="ac-bar">
            <strong><MessagesSquare size={17} />{t(`${base}.chat`)}</strong>
            {!!turns.length && <button aria-pressed={showExamples} onClick={() => setShowExamples(!showExamples)}>{t(`${base}.examples`)}</button>}
            <button onClick={() => file.current?.click()}><Upload size={14} />{t(`${base}.import`)}</button>
            <input type="file" hidden ref={file} accept=".json,application/json" onChange={(e) => {
              const item = e.target.files?.[0];
              e.target.value = "";
              if (item) void load(item);
            }} />
          </div>
          {invalidFile && <Alert tone="error">{t(`${base}.invalid`)}</Alert>}
          {(!turns.length || showExamples) ? (
            <div className="ac-scroll ac-examples" data-testid="aws-context-play-thread">
              <h2>{t(`${base}.examples`)}</h2>
              <p className="ac-meta">{imported.length ? t(`${base}.local`, { count: imported.length }) : t(`${base}.prompt`)}</p>
              {imported.length > 0 && <button onClick={() => setImported([])}>{t(`${base}.builtIn`)}</button>}
              {imported.length === 200 && <p className="ac-meta">{t(`${base}.cap`)}</p>}
              {questions.map((q, i) => (
                <button key={i} onClick={() => { setQuery(q); setShowExamples(false); input.current?.focus(); }}>
                  <span>{String(i + 1).padStart(2, "0")}</span>{q}<ArrowUpRight size={16} />
                </button>
              ))}
            </div>
          ) : (
            <div className="ac-scroll ac-thread" ref={thread} data-testid="aws-context-play-thread"
              onScroll={(e) => {
                const el = e.currentTarget;
                follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
              }}>
              {turns.map((turn) => <Turn key={turn.id} turn={turn} selected={turn.id === selection.turnId} select={inspect} />)}
            </div>
          )}
          <div className="ac-compose">
            <textarea ref={input} className="v2-textarea" value={query} maxLength={QUERY_MAX}
              aria-label={t("v2.awsContext.playground.placeholder")}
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
                <Square size={14} />{t("v2.awsContext.playground.stop")}
              </Button>
            ) : (
              <Button kind="primary" disabled={!query.trim()} onClick={() => void ask(query)} testId="aws-context-play-send">
                <Send size={14} />{t("v2.awsContext.playground.send")}
              </Button>
            )}
          </div>
        </section>
        <Inspector containerRef={inspector} id={id} name={context.name} selection={selection} select={select}
          turn={turns[selection.turnId - 1]} />
      </div>}
      <p className="ac-meta">{t("v2.awsContext.playground.hint")}</p>
    </div>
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
