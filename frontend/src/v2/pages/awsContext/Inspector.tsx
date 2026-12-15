import { Check, ChevronLeft, ChevronRight, Database, FileText, GitBranch, Network, Route, StepForward, Search, Waypoints } from "lucide-react";
import { lazy, type RefObject, Suspense, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { Markdown } from "../../../components/Markdown";
import { getAgentContext, type AgentContextDoneEvent, type AgentContextSource, type AgentContextStepEvent } from "../../../lib/api/awsContext";
import { useLoad } from "../../hooks";
import { fmtDuration } from "../../format";
import { Connections } from "./Connections";
import { DataFlow } from "./DataFlow";
import "./graph.css";
import { MAX_STEPS, passage, rankedSources, shortId, sourceKey, type PlaygroundTurn } from "./playgroundState";
import { stepSignal } from "./views";

const ContextGraph = lazy(() => import("./ContextGraph"));
const base = "v2.awsContext.explore";
export type Panel = "trace" | "flow" | "evidence" | "citations" | "map";
export type Selection = { panel: Panel; turnId: number; citation?: number; target?: string };


function TraceStep({ step, index, name, targets, inspect, focused }: {
  step: AgentContextStepEvent; index: number; name: string;
  targets: Set<string>; inspect: (target: string) => void; focused: boolean;
}) {
  const { t } = useTranslation();
  const planning = step.step === "Planning";
  const status = step.status === "SUCCEEDED" ? "succeeded" : step.status === "FAILED" ? "failure"
    : step.status === "IN_PROGRESS" ? "started" : null;
  return (
    <li className="ac-step" data-signal={stepSignal(step.status)} data-plan={planning}>
      <details>
        <summary>
          <span className="ac-index">{index + 1}</span>
          <b>{planning ? t(`${base}.planning`) : step.step === "Retrieval" ? t(`${base}.retrieval`) : step.step}</b>
          <span className="ac-status">{status ? t(`${base}.${status}`) : step.status}</span>
          <time>{step.elapsed_ms != null && "+" + fmtDuration(step.elapsed_ms)}</time><ChevronRight size={14} />
        </summary>
        <div className="ac-meta">{step.occurred_at} · {step.id}</div>
        <div className="ac-message">{step.message}</div>
        {step.actions.flatMap((a) => a.sources).map((id, i) => <code className="ac-id" key={i}>{id}</code>)}
      </details>
      {(focused || (step.status === "IN_PROGRESS" && !planning)) && <div className="ac-message">{step.message}</div>}
      {step.actions.map((a, i) => (
        <div className="ac-query" key={i}>
          <div>{/^\s*(select|with)\b/i.test(a.query) ? "SQL" : t(`${base}.planned`)}
            {a.sources.map((id, j) => targets.has(id)
              ? <button key={j} onClick={() => inspect(id)} title={t(`${base}.inspectTarget`)}>→ {shortId(id)} <ChevronRight size={12} /></button>
              : <span key={j} title={id}> → {id.includes(":agent-context/") ? name : shortId(id)}</span>)}
          </div>
          <pre>{a.query}</pre>
        </div>
      ))}
      {step.warnings.map((w, i) => <div className="ac-warn" key={i}>{w}</div>)}
      {step.failures.map((f, i) => <div className="ac-fail" key={i}>{f}</div>)}
    </li>
  );
}

function Trace({ turn, name, show }: {
  turn: PlaygroundTurn; name: string; show: (panel: Panel, target?: string) => void;
}) {
  const { t } = useTranslation();
  const [cursor, setCursor] = useState<number | null>(null);
  const controls = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (cursor != null && controls.current?.parentElement) controls.current.parentElement.scrollTop = 0;
  }, [cursor]);
  const { steps } = turn;
  const actions = steps.flatMap((s) => s.actions);
  // Retriever identifiers do not generally identify an individual result.
  // Link only exact node IDs, never infer provenance from a query string.
  const targets = new Set(turn.result?.sources.filter((s) => s.kind === "node").map((s) => s.id));
  return (
    <>
      {steps.length > 0 && turn.phase !== "streaming" && (
        <div className="ac-replay" ref={controls}>
          {cursor == null ? (
            <button data-testid="ac-replay" title={t(`${base}.replayHint`)} onClick={() => setCursor(0)}>
              <StepForward size={15} />{t(`${base}.replay`)}
            </button>
          ) : (
            <>
              <button disabled={cursor === 0} aria-label={t(`${base}.prev`)} onClick={() => setCursor(cursor - 1)}><ChevronLeft size={16} /></button>
              <code>{cursor + 1} / {steps.length}</code>
              <button disabled={cursor === steps.length - 1} aria-label={t(`${base}.next`)} onClick={() => setCursor(cursor + 1)}><ChevronRight size={16} /></button>
            </>
          )}
          <div className="ac-track">
            {steps.map((step, i) => (
              <button key={i} data-plan={step.step === "Planning"} data-failed={step.status === "FAILED"}
                aria-pressed={cursor === i} aria-label={t(`${base}.event`, { n: i + 1 })}
                title={step.message} onClick={() => setCursor(i)} />
            ))}
          </div>
          {cursor != null && <button onClick={() => setCursor(null)}>{t(`${base}.allEvents`)}</button>}
        </div>
      )}
      <ol className="ac-timeline" data-testid="aws-context-play-steps">
        <li className="ac-start">
          <div><Route size={16} /><b>AgenticRetrieveStream</b></div>
          <div className="ac-meta">{t(`${base}.history`, { count: turn.priorTurns })} · {t(`${base}.queries`, { count: actions.length })}</div>
          <div className="ac-meta">{t(`${base}.elapsed`)}</div>
        </li>
        {steps.map((step, i) => (cursor == null || cursor === i) && (
          <TraceStep key={i} step={step} index={i} name={name} focused={cursor === i}
              targets={targets} inspect={(target) => show("evidence", target)} />
        ))}
        {turn.truncated && <li className="ac-warn">{t(`${base}.limit`, { count: MAX_STEPS })}</li>}
        {cursor == null && <li className="ac-final" role="status">
          {turn.result ? <button onClick={() => show("evidence")}>
            <Check size={16} />{t(`${base}.finished`)} · {t(`${base}.result`, { count: turn.result.source_count })}
            <time>{fmtDuration(turn.result.total_ms)}</time><ChevronRight size={14} />
          </button> : turn.phase === "streaming" ? <><span className="v2-chat-caret" /> {t(`${base}.live`)}</>
            : turn.phase === "error" ? t(`${base}.failed`) : t("v2.awsContext.playground.stopped")}
        </li>}
      </ol>
    </>
  );
}

function Source({ source, links, jump }: { source: AgentContextSource; links?: number[]; jump?: (index: number) => void }) {
  const { t } = useTranslation();
  const Icon = source.kind === "document" ? FileText : source.kind === "edge" ? GitBranch : Database;
  const label = source.label === source.id ? shortId(source.id) : source.label;
  const type = source.nodeType?.split("::").pop();
  const prefix = source.tableNodeId ? shortId(source.tableNodeId) : source.databaseName;
  return (
    <div className="ac-source">
      <details>
        <summary>
          <Icon size={16} />
          <span>
            <b>{prefix && prefix !== label ? prefix + "." : ""}{label}</b>
            <span className="ac-meta">{[t(`v2.awsContext.playground.kind.${source.kind}`, { defaultValue: source.kind }), source.vendor, type, source.dataType].filter(Boolean).join(" · ")}</span>
          </span>
          <ChevronRight size={15} />
        </summary>
        <code className="ac-id">{source.id}</code>
        {source.snippet && <div className="ac-snippet">{source.snippet}</div>}
      </details>
      {!!links?.length && <div className="ac-links">{links.map((i) => <button key={i} onClick={() => jump?.(i)}>{t(`${base}.citation`, { n: i + 1 })}</button>)}</div>}
    </div>
  );
}

function Evidence({ result, target, jump, name, question }: {
  name: string; question: string; result: AgentContextDoneEvent; target?: string; jump: (index: number) => void;
}) {
  const { t } = useTranslation();
  const [search, setSearch] = useState("");
  const [graph, setGraph] = useState(false);
  const [kind, setKind] = useState("");
  const [focus, setFocus] = useState(target);
  const [citedOnly, setCitedOnly] = useState(false);
  const ranked = rankedSources(result);
  const citedCount = ranked.filter((s) => s.cited).length;
  const counts = new Map<string, number>();
  for (const { source } of ranked) counts.set(source.kind, (counts.get(source.kind) ?? 0) + 1);
  const kinds = [...counts.entries()];
  const entries = ranked.filter(({ source, cited }) => {
    if (focus && (source.id !== focus || source.kind !== "node")) return false;
    if ((citedOnly && !cited) || (kind && source.kind !== kind)) return false;
    return [source.id, source.label, source.databaseName, source.vendor, source.nodeType, source.snippet, source.tableNodeId]
      .join(" ").toLowerCase().includes(search.trim().toLowerCase());
  });
  return (
    <div data-testid="aws-context-play-sources">
      {(ranked.length > 0 || result.citations.length > 0) && (
        <div className="ac-breakdown">
          <div className="ac-graph-tools"><strong>{t(`${base}.breakdown`, { total: ranked.length, cited: citedCount })}</strong>
            <button className="v2-btn sm" data-testid="ac-open-graph" onClick={() => setGraph(true)}><Waypoints size={15} />{t("v2.awsContext.graph.graph")}</button>
          </div>
          {graph && <Suspense fallback={<span>…</span>}><ContextGraph name={name} question={question} result={result} close={() => setGraph(false)} jump={jump} /></Suspense>}
          <div className="ac-distribution" aria-hidden="true">
            {kinds.map(([key, count]) => <span key={key} data-kind={key} style={{ flex: count }} />)}
          </div>
          <div className="ac-types">
            <button aria-pressed={!kind && !focus} onClick={() => { setKind(""); setFocus(undefined); }}>{t(`${base}.all`)}</button>
            {kinds.map(([key, count]) => (
              <button key={key} data-kind={key} aria-pressed={kind === key} onClick={() => { setKind(key); setFocus(undefined); }}>
                {t(`v2.awsContext.playground.kind.${key}`, { defaultValue: key })} {count}
              </button>
            ))}
            {focus && <button aria-pressed onClick={() => setFocus(undefined)}>{shortId(focus)} ×</button>}
          </div>
        </div>
      )}
      <div className="ac-filters">
        <label><Search size={15} /><input aria-label={t(`${base}.search`)} placeholder={t(`${base}.search`)} value={search} onChange={(e) => setSearch(e.target.value)} /></label>
        <button aria-pressed={citedOnly} onClick={() => setCitedOnly(!citedOnly)}><Check size={14} />{t(`${base}.cited`)}</button>
      </div>
      {result.source_count > result.sources.length && <p className="ac-meta">{t(`${base}.partial`, { shown: result.sources.length, count: result.source_count })}</p>}
      {!entries.length && <p>{t(`${base}.noContext`)}</p>}
      {entries.map(({ source }) => (
        <Source key={sourceKey(source)} source={source} jump={jump}
          links={result.citations.flatMap((c, i) => c.references.some((r) => sourceKey(r) === sourceKey(source)) ? [i] : [])} />
      ))}
    </div>
  );
}

function Citations({ result, active, setActive }: {
  result: AgentContextDoneEvent; active: number; setActive: (index: number) => void;
}) {
  const { t } = useTranslation();
  const citation = result.citations[active];
  if (!citation) return <p>{t(`${base}.noCites`)}</p>;
  const sources = new Map(result.sources.map((s) => [sourceKey(s), s]));
  return (
    <div className="ac-citations">
      <div className="ac-numbers">
        {result.citations.map((_, i) => <button key={i} aria-pressed={i === active} onClick={() => setActive(i)}>{i + 1}</button>)}
      </div>
      <strong>{t(`${base}.quote`)} · {t(`${base}.citation`, { n: active + 1 })}</strong>
      <blockquote><Markdown text={passage(result.answer, citation.start, citation.end) || t(`${base}.noSpan`)} /></blockquote>
      <div className="ac-meta">{t(`${base}.matched`, { count: citation.references.length })}</div>
      {citation.references.map((ref, i) => (
        <Source key={active + "-" + i} source={sources.get(sourceKey(ref)) ?? { ...ref, label: ref.id, snippet: t(`${base}.missing`) }} />
      ))}
    </div>
  );
}

export function Inspector({ turn, selection, select, id, name, containerRef }: {
  turn?: PlaygroundTurn; selection: Selection; select: (next: Selection) => void;
  id: string; name: string; containerRef: RefObject<HTMLDivElement>;
}) {
  const { t } = useTranslation();
  const panel = selection.panel;
  const { data, error } = useLoad(() => getAgentContext(id), id);
  const context = data?.agent_context;
  const scroll = useRef<HTMLDivElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    const el = scroll.current;
    if (!el) return;
    if (panel === "trace" && follow.current) {
      el.scrollTop = turn?.phase === "streaming" ? el.scrollHeight : 0;
    }
  }, [turn, panel]);
  useEffect(() => {
    follow.current = true;
    if (scroll.current) scroll.current.scrollTop = 0;
  }, [selection]);
  const show = (panel: Panel, citation?: number) => select({ turnId: selection.turnId, panel, citation });
  const result = turn?.result;
  const tabs = { trace: turn?.steps.length, flow: undefined, evidence: result?.source_count, citations: result?.citations.length, map: undefined };
  return (
    <div className="ac-inspector" ref={containerRef}>
      <div className="ac-bar">
        {(Object.keys(tabs) as Panel[]).map((key) => (
          <button key={key} data-testid={`ac-${key}`} aria-pressed={panel === key} disabled={!turn && key !== "map"}
            onClick={() => show(key)}>
            {key === "map" && <Network size={15} />}{t(`${base}.${key}`)}
            {tabs[key] != null && <span>{tabs[key]}</span>}
          </button>
        ))}
      </div>
      <div className="ac-scroll" ref={scroll} key={selection.turnId + panel + (selection.target ?? "")}
        onScroll={(e) => {
          const el = e.currentTarget;
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
        }}>
        {panel === "map" ? <Connections id={id} context={context} error={error} />
          : panel === "flow" && turn ? <DataFlow turn={turn} name={name} context={context} error={error}
            cite={(i) => show("citations", i)} evidence={(target) => select({ panel: "evidence", turnId: turn.id, target })} />
          : turn && <>
          <div className="ac-question"><b>{t(`${base}.turn`, { n: turn.id })}</b>{turn.question}</div>
          {panel === "trace" ? <Trace turn={turn} name={name} show={(panel, target) => select({ turnId: turn.id, panel, target })} />
            : !result ? <p>{t(`${base}.${turn.phase === "stopped" ? "stopHint" : turn.phase === "error" ? "errorHint" : "pending"}`)}</p>
            : panel === "evidence" ? <Evidence name={name} question={turn.question} result={result} target={selection.target} jump={(i) => show("citations", i)} />
            : <Citations result={result} active={selection.citation ?? 0} setActive={(i) => show("citations", i)} />}
        </>}
      </div>
    </div>
  );
}
