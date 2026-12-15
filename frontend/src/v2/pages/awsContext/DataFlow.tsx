import {
  BookOpen, ChevronLeft, ChevronRight, Database, FileText, GitBranch, ListChecks,
  Maximize2, MessageCircle, Pause, Play, Quote, Route, Table2, Waypoints,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { errorMessage } from "../../../lib/api";
import {
  getContextTableStorage, type AgentContextDetail, type AgentContextSource, type ContextQueryResult, type TableStorage,
} from "../../../lib/api/awsContext";
import { fmtDuration } from "../../format";
import { Button } from "../../ui";
import { actionType, breakdown, describeFlow, isSql, previewTable } from "./flow";
import { GraphDialog } from "./GraphDialog";
import { answerOf, type PlaygroundTurn, shortId } from "./playgroundState";
import { connectionTypeKey } from "./views";
import "./flow.css";

const base = "v2.awsContext.flow";
const explore = "v2.awsContext.explore";
const stages = ["plan", "graph", "read", "generate", "return"] as const;
const colors = ["exchange", "index", "rows", "docs", "inside"] as const;

function Counts({ items }: { items: AgentContextSource[] }) {
  const { t } = useTranslation();
  return <div className="df-counts">{breakdown(items).map(([key, count]) =>
    <span key={key}>{t(`${base}.${key}`)} <b>{count}</b></span>)}</div>;
}

function PlannedQuery({ query, sources }: { query: string; sources: string[] }) {
  const { t } = useTranslation();
  const type = actionType(query);
  const label = type === "sql" ? sources.map(shortId).join(", ") : type === "lookup" ? shortId(query) : query;
  return <details>
    <summary><ChevronRight size={13} /><span><b>{t(`${base}.${type}`)}</b> · {label}</span></summary>
    <pre>{query}</pre>
    {sources.map((id, i) => <small key={i}>{shortId(id)}</small>)}
  </details>;
}

function ResultPreview({ result }: { result: ContextQueryResult }) {
  const { t } = useTranslation();
  const table = previewTable(result);
  const [more, setMore] = useState(false);
  const rows = table?.rows.slice(0, more ? undefined : 4);
  return <div className="df-result" data-testid="ac-flow-result">
    <details>
      <summary><ChevronRight size={14} />{isSql(result.query) ? "SQL" : t(`${base}.query`)} · {shortId(result.id)}</summary>
      <pre>{result.query}{result.query_truncated && "…"}</pre>
    </details>
    {table && rows ? <div className="df-table">
      <table aria-label={shortId(result.id)}>
        <thead><tr>{table.header.map((cell, i) => <th key={i}>{cell}</th>)}</tr></thead>
        <tbody>{rows.map((row, i) => <tr key={i}>{row.map((value, j) => <td key={j}>{value}</td>)}</tr>)}</tbody>
      </table>
    </div> : <pre>{result.summary || t(`${base}.noRows`)}</pre>}
    <div className="df-note">
      {result.row_count != null && (rows && rows.length < result.row_count
        ? t(`${base}.subset`, { shown: rows.length, count: result.row_count })
        : t(`${base}.rowsCount`, { count: result.row_count }))}
      {result.truncated && <> {t(`${base}.limited`)}</>}
      {table && table.rows.length > 4 && <button onClick={() => setMore(!more)}>
        {t(`${base}.${more ? "less" : "more"}`, { count: table.rows.length })}</button>}
    </div>
  </div>;
}

interface Props {
  turn: PlaygroundTurn;
  name: string;
  context?: AgentContextDetail;
  error: string | null;
  cite: (index: number) => void;
  evidence: (id?: string) => void;
}

export function DataFlow({ turn, name, context, error, cite, evidence }: Props) {
  const { t } = useTranslation();
  const [full, setFull] = useState(false);
  const [step, setStep] = useState<number | null>(null);
  const [playing, setPlaying] = useState(false);
  const [storage, setStorage] = useState<Map<string, { data?: TableStorage | null; error?: string }>>(new Map());
  const locate = async (id: string, connection: string, table: string) => {
    if (!context) return;
    setStorage((prev) => new Map(prev).set(id, {}));
    try {
      const { storage: data } = await getContextTableStorage(context.id, connection, table);
      setStorage((prev) => new Map(prev).set(id, { data }));
    } catch (e) {
      setStorage((prev) => new Map(prev).set(id, { error: errorMessage(e) }));
    }
  };
  const board = useRef<HTMLDivElement>(null);
  const flow = describeFlow(turn);
  const { result } = turn;
  const hint = t(`${explore}.${turn.phase === "error" ? "errorHint" : turn.phase === "stopped" ? "stopHint" : "pending"}`);
  const title = t(`${explore}.flow`);
  const go = (n: number | null) => { setPlaying(false); setStep(n); };
  useEffect(() => {
    if (!playing || step == null) return;
    const timer = window.setTimeout(() => {
      if (step === stages.length - 1) setPlaying(false);
      else setStep(step + 1);
    }, 3200);
    return () => window.clearTimeout(timer);
  }, [playing, step]);
  useEffect(() => {
    const root = board.current;
    const card = root?.querySelector<HTMLElement>(`[data-step="${step}"]`);
    const scroller = root?.closest(full ? ".df-scroll" : ".ac-scroll");
    if (step == null) {
      if (scroller) scroller.scrollTop = 0;
    } else if (card && scroller) {
      const delta = card.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
      const tools = scroller.querySelector(".df-tools")?.clientHeight ?? 0;
      scroller.scrollTo({ top: scroller.scrollTop + delta - tools - 25,
        behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
    }
  }, [step, full]);

  const heading = (n: number, Icon: typeof Route) => (
    <button className="df-heading" data-number={n + 1} onClick={() => go(step === n ? null : n)} aria-pressed={step === n}>
      <Icon size={17} />{t(`${base}.${stages[n]}`)}
    </button>
  );
  const wire = (color: typeof colors[number], label: string) => (
    <span className="df-wire vertical" data-color={color} aria-hidden="true"><b>{t(`${base}.${label}`)}</b></span>
  );
  const controls = (
    <div className="df-tools">
      <Button size="sm" disabled={!result} onClick={() => {
        if (!playing && (step == null || step === stages.length - 1)) setStep(0);
        setPlaying(!playing);
      }} testId="ac-flow-play">
        {playing ? <Pause size={14} /> : <Play size={14} />}{t(`${base}.${playing ? "pause" : "play"}`)}
      </Button>
      <button disabled={step == null || step === 0} onClick={() => go((step ?? 0) - 1)} aria-label={t(`${explore}.prev`)}><ChevronLeft size={16} /></button>
      <button aria-pressed={step == null} onClick={() => go(null)}>{t(`${base}.overview`)}</button>
      {stages.map((stage, n) => <button className="df-num" key={stage} title={t(`${base}.${stage}`)}
        aria-pressed={step === n} onClick={() => go(n)}>{n + 1}</button>)}
      <button disabled={step === stages.length - 1} onClick={() => go((step ?? -1) + 1)} aria-label={t(`${explore}.next`)}><ChevronRight size={16} /></button>
      {!full && <Button size="sm" onClick={() => setFull(true)} testId="ac-flow-full"><Maximize2 size={14} />{t("v2.awsContext.graph.full")}</Button>}
      {full && <div className="df-legend">{colors.map((color) => <span key={color} data-color={color}>{t(`${base}.${color}`)}</span>)}</div>}
      {step != null && <div className="df-narration" aria-live="polite">{t(`${base}.step${step + 1}`)}</div>}
    </div>
  );

  const diagram = (
    <div className="df-grid" ref={board} data-focus={step} data-testid="ac-flow-diagram">
      <section className="df-question" data-color="exchange">
        <strong><MessageCircle size={17} />Launchpad <small>{t(`${explore}.turn`, { n: turn.id })} · AgenticRetrieveStream</small></strong>
        <p>{turn.question}</p>
      </section>
      <section className="df-plan" data-step="0" data-color="inside">
        {wire("exchange", "request")}
        {heading(0, Route)}
        <p>{t(`${base}.rounds`, { plans: flow.plans, reads: flow.retrievals })}</p>
        {flow.prefetch && <small>{t(`${base}.prefetch`)} · {turn.question}</small>}
        {flow.actions.map((a, i) => <PlannedQuery key={i} {...a} />)}
        {!flow.actions.length && <small>{turn.steps.at(-1)?.message || (result ? t(`${base}.notReported`) : hint)}</small>}
        {turn.truncated && <small>{t(`${base}.limited`)}</small>}
      </section>
      <section className="df-graph" data-step="1" data-color="index">
        <span className="df-wire" data-color="inside" aria-hidden="true"><b>2</b></span>
        {heading(1, Waypoints)}
        <p>{t(`${base}.graphHint`)}</p>
        <Counts items={flow.metadata} />
        {result && !flow.metadata.length && <small>{t(`${base}.empty`)}</small>}
        <div className="df-pills">{flow.tables.map((s) =>
          <button key={s.id} onClick={() => evidence(s.id)}><Table2 size={12} />{s.label}</button>)}</div>
        {result ? <button className="df-link" onClick={() => evidence()}>{t(`${base}.inspect`)}<ChevronRight size={14} /></button> : <small>{hint}</small>}
      </section>
      <section className="df-reads" data-step="2" data-color="rows">
        <span className="df-wire" data-color="inside" aria-hidden="true"><b>3</b></span>
        {heading(2, Database)}
        {!result ? <small>{hint}</small> : <>
          <p>{t(`${base}.reads`, { sets: result.query_result_count ?? flow.queries.length, fragments: flow.fragments })}
            {flow.rowCount != null && <> · {t(`${base}.rowsCount`, { count: flow.rowCount })}</>}</p>
          {flow.queries.map((q, i) => <ResultPreview result={q} key={i} />)}
          {(result.query_result_count ?? 0) > flow.queries.length && <small>{t(`${base}.limited`)}</small>}
          {!!flow.docs.length && <div className="df-docs">{flow.docs.map((doc) =>
            <details key={doc.id}><summary><FileText size={14} />{doc.label} × {doc.fragmentCount ?? 1}</summary>
              <small>{t(`${base}.excerpt`)}</small><p>{doc.snippet}</p></details>)}</div>}
          {!flow.queries.length && !flow.docs.length && <small>{t(`${base}.noReads`)}</small>}
        </>}
      </section>
      <section className="df-generate" data-step="3" data-color="inside">
        <span className="df-wire" data-color="inside" aria-hidden="true"><b>4</b></span>
        {result && wire("exchange", "reply")}
        {heading(3, ListChecks)}
        {result ? <>
          <p>{t(`${base}.citations`, { count: result.citations.length, sources: flow.references.length })}</p>
          <Counts items={flow.cited} />
          {!!flow.missing && <small>{t(`${base}.unknown`, { count: flow.missing })}</small>}
          <div className="df-pills">{result.citations.map((_, i) =>
            <button key={i} onClick={() => cite(i)}><Quote size={12} />{t(`${explore}.citation`, { n: i + 1 })}</button>)}</div>
          {result.source_count > result.sources.length && <small>{t(`${explore}.partial`, { shown: result.sources.length, count: result.source_count })}</small>}
        </> : <small>{hint}</small>}
      </section>
      <section className="df-answer" data-step="4" data-color="exchange">
        {heading(4, MessageCircle)}
        <p>{answerOf(turn).trim().split("\n")[0].replace(/^#+\s*/, "").replaceAll("**", "").slice(0, 200) || (result ? t(`${explore}.noAnswer`) : hint)}</p>
        {answerOf(turn).trim().length > 200 || answerOf(turn).trim().includes("\n") ? (
          <details><summary><ChevronRight size={13} />{t(`${base}.fullAnswer`)}</summary><pre>{answerOf(turn)}</pre></details>
        ) : null}
        {!result && turn.phase !== "streaming" && <small>{hint}</small>}
        {result?.total_ms != null && <small>{name} · {fmtDuration(result.total_ms)}</small>}
      </section>
      <section className="df-connections" data-color="index">
        {context?.connections.some((c) => flow.metadata.some((s) => s.connectionIds?.includes(c.connection_id))) && wire("index", "matched")}
        <strong><GitBranch size={16} />{t(`${base}.connections`)}</strong>
        {error && <small>{error}</small>}
        <div className="df-banks">
          {context?.connections.map((c) => {
            const key = connectionTypeKey(c.type);
            const matches = flow.metadata.filter((s) => s.connectionIds?.includes(c.connection_id));
            const kb = c.type === "BEDROCK_KNOWLEDGE_BASE";
            const targeted = kb && c.source_arn && flow.targets.has(shortId(c.source_arn));
            return <div key={c.connection_id}>
              <strong>{kb ? <BookOpen size={15} /> : <Database size={15} />}{key ? t(key) : c.type}</strong>
              <p>{c.name ?? shortId(c.connection_id)}</p>
              <small>{c.error || c.path.join(" / ") || (c.source_arn && shortId(c.source_arn))}</small>
              <Counts items={matches} />
              {targeted && <small>{t(`${base}.targeted`)}</small>}
              {!targeted && !matches.length && <small>{t(`${base}.unmatched`)}</small>}
              {c.ontology_ids.length > 0 && <small>{t("v2.awsContext.detail.ontologies")} · {c.ontology_ids.map(shortId).join(", ")}</small>}
            </div>;
          })}
        </div>
      </section>
      <section className="df-sources" data-color="rows">
        {!!flow.queries.length && wire("rows", "readRows")}
        {!!flow.docs.length && wire("docs", "readDocs")}
        <strong><Database size={16} />{t(`${base}.sources`)}</strong>
        <div className="df-banks">
          <div>
            <strong><Table2 size={15} />{t(`${base}.queryTargets`)}</strong>
            {[...flow.dataTables].map(([id, table]) => {
              const connection = context?.connections.find((c) =>
                c.type === "GLUE_DATA_CATALOG" && table?.connectionIds?.includes(c.connection_id));
              const info = storage.get(id);
              return <div className="df-location" key={id}>
                <details><summary><ChevronRight size={13} />{shortId(id)}</summary><small>{id}</small></details>
                {table && connection && (!info || info.error) && <button className="df-link" data-testid="ac-flow-storage"
                  title={t(`${base}.storageHint`)} onClick={() => void locate(id, connection.connection_id, table.id)}>
                  {t(`${base}.storage`)}
                </button>}
                {info && <small role="status">{info.error ?? (info.data === undefined ? "…" : info.data
                  ? [info.data.location, info.data.format].filter(Boolean).join(" · ") : t(`${base}.notReported`))}</small>}
              </div>;
            })}
            {!flow.dataTables.size && <small>{t(`${base}.notReported`)}</small>}
            {[...flow.dataTables.values()].some((s) => s?.vendor === "GLUE") &&
              <small className="df-storage-note">{t(`${base}.storageHint`)}</small>}
          </div>
          <div className="df-docs">
            <strong><FileText size={15} />{t(`${base}.documents`)} · {flow.docs.length}</strong>
            {flow.docs.map((doc) => <details key={doc.id}><summary><ChevronRight size={13} />{doc.label}</summary><small>{doc.id}</small></details>)}
          </div>
        </div>
      </section>
    </div>
  );
  const content = <>
    {controls}
    <div className="df-scroll">
      <div className="df-caption"><strong>AWS Context</strong> · {t(`${base}.hint`)}</div>
      {diagram}
    </div>
  </>;
  return full ? <GraphDialog title={title + " · " + name} close={() => { setPlaying(false); setFull(false); }}>
    <div className="ac-flow df-full">{content}</div>
  </GraphDialog> : <div className="ac-flow">{content}</div>;
}
