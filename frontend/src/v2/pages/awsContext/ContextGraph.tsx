import { Background, MarkerType, Position, ReactFlow, type Edge, type Node, type ReactFlowInstance } from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { BookOpen, Check, Columns3, Database, FileText, GitBranch, Minus, Plus, Quote, Scan, Search, Table2, Waypoints } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import type { AgentContextDoneEvent } from "../../../lib/api/awsContext";
import { Button } from "../../ui";
import { GraphDialog } from "./GraphDialog";
import { citationEntries, contextGroups, type GraphEntry, type GraphGroup } from "./graph";
import { passage, shortId, sourceKey } from "./playgroundState";

const base = "v2.awsContext.graph";
function preview(text: string) {
  return text.replace(/\*\*|`|^#+\s+|[-|]{3,}/gm, "").replace(/\s+/g, " ").trim();
}

const icons = { table: Table2, docs: BookOpen, ontology: Waypoints, relationships: GitBranch, entities: Database };

function EntryDetail({ entry, result, jump }: { entry: GraphEntry; result: AgentContextDoneEvent; jump: (i: number) => void }) {
  const { t } = useTranslation();
  const s = entry.source;
  return (
    <div className="ac-node-detail">
      <h3>{s.label === s.id ? shortId(s.id) : s.label}</h3>
      <div className="ac-meta">{[s.vendor, s.nodeType?.split("::").pop(), s.dataType].filter(Boolean).join(" · ")}</div>
      {s.fromId && s.toId && <div className="ac-edge-detail">
        <code title={s.fromId}>{shortId(s.fromId)}</code> → <code title={s.toId}>{shortId(s.toId)}</code>
      </div>}
      {entry.missing && <p className="ac-meta">{t("v2.awsContext.explore.missing")}</p>}
      {s.snippet && <p>{s.snippet}</p>}
      <details><summary>{t("v2.awsContext.colId")}</summary><code className="ac-id">{s.id}</code></details>
      <h4>{t("v2.awsContext.explore.citations")} · {entry.citations.length}</h4>
      {!entry.citations.length && <div className="ac-meta">{t(`${base}.uncited`)}</div>}
      {entry.citations.map((i) => {
        const c = result.citations[i];
        return <button className="ac-quote" key={i} onClick={() => jump(i)}>
          <b>{t("v2.awsContext.explore.citation", { n: i + 1 })} ↗</b>
          <span>{preview(passage(result.answer, c.start, c.end)) || t("v2.awsContext.explore.noSpan")}</span>
        </button>;
      })}
    </div>
  );
}

export default function ContextGraph({ name, question, result, close, jump }: {
  name: string; question: string; result: AgentContextDoneEvent; close: () => void; jump: (i: number) => void;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const [paths, setPaths] = useState(result.sources.length === 0);
  const [citation, setCitation] = useState<number | null>(0);
  const [refKey, setRefKey] = useState("");
  const [onlyCited, setOnlyCited] = useState(true);
  const [groupKey, selectGroup] = useState("");
  const [entryKey, selectEntry] = useState("");
  const flow = useRef<ReactFlowInstance | null>(null);
  const canvas = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // The dialog enters the browser top layer after the graph first renders.
    // Fit only after layout, and refit on viewport resize (including rotation).
    let frame = 0;
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => void flow.current?.fitView({ padding: 0.1, maxZoom: 1.25 }));
    });
    observer.observe(canvas.current!);
    return () => { observer.disconnect(); cancelAnimationFrame(frame); };
  }, []);
  const groups = useMemo(() => contextGroups(result, query, onlyCited), [result, query, onlyCited]);
  const active = groups.find((g) => g.key === groupKey) ?? groups.find((g) => g.category === "table" && g.children.length) ?? groups[0];
  const entry = active?.children.find((item) => sourceKey(item.source) === entryKey) ?? active?.table ?? active?.children[0];
  const references = useMemo(() => citationEntries(result), [result]);
  const current = paths ? references.find((ref) => sourceKey(ref.source) === refKey)
    ?? references.find((ref) => ref.citations.includes(citation ?? 0)) : entry;
  const count = groups.reduce((n, g) => n + Number(!!g.table) + g.children.length, 0);
  const groupName = (g: GraphGroup) => g.table?.source.label ?? (g.category === "table"
    ? shortId(g.children[0].source.tableNodeId!) : t(`${base}.${g.category}`));

  const dense = (paths ? Math.max(result.citations.length, references.length)
    : Math.max(groups.length, active?.children.length ?? 0)) > 10;
  const nodes: Node[] = [];
  const edges: Edge[] = [];
  // Put the interaction on a native button so nodes are keyboard accessible too.
  function node(id: string, x: number, y: number, title: string, subtitle: string, Icon: typeof Table2,
    onClick?: () => void, selected = false, cited = false) {
    nodes.push({
      id, position: { x, y }, sourcePosition: Position.Right, targetPosition: Position.Left,
      className: "ac-vertex", focusable: false, selectable: false,
      data: { label: <button className="ac-node" type="button" disabled={!onClick} onClick={onClick}
        title={title + " · " + subtitle} aria-pressed={selected} data-active={selected} data-root={id === "root"}>
        <Icon size={18} /><span><b>{title}</b><small>{subtitle}</small></span>
        {cited && <Check size={15} aria-label={t("v2.awsContext.explore.cited")} />}
      </button> },
    });
  }
  function connect(source: string, target: string, structural: boolean, highlighted: boolean) {
    const color = highlighted ? "var(--ac-accent)" : "var(--v2-ink-3)";
    edges.push({ id: source + "-" + target, source, target, selectable: false, focusable: false,
      style: { stroke: color, strokeWidth: highlighted ? 2 : 1.4, opacity: paths && !highlighted ? 0.3 : 1, strokeDasharray: structural ? undefined : "5 4" },
      markerEnd: structural ? { type: MarkerType.ArrowClosed, color } : undefined,
    });
  }
  const row = (i: number, length: number) => (i - (length - 1) / 2) * (dense ? 54 : 74);
  if (paths) {
    node("root", 0, 0, name, t(`${base}.paths`), Quote);
    result.citations.forEach((c, i) => {
      const selected = citation === i || (citation == null && !!current?.citations.includes(i));
      node("cite" + i, 276, row(i, result.citations.length), t("v2.awsContext.explore.citation", { n: i + 1 }),
        preview(passage(result.answer, c.start, c.end)) || t("v2.awsContext.explore.noSpan"), Quote,
        () => { setCitation(i); setRefKey(""); }, selected);
      connect("root", "cite" + i, false, selected);
    });
    references.forEach((ref, i) => {
      const s = ref.source;
      const selected = citation == null ? ref === current : ref.citations.includes(citation);
      node("ref" + i, 572, row(i, references.length), s.label === s.id ? shortId(s.id) : s.label,
        s.tableNodeId ? shortId(s.tableNodeId) : s.nodeType?.split("::").pop() ?? t(`v2.awsContext.playground.kind.${s.kind}`),
        s.kind === "document" ? FileText : s.tableNodeId ? Columns3 : Database,
        () => { setCitation(null); setRefKey(sourceKey(s)); }, selected);
      for (const index of ref.citations) {
        connect("cite" + index, "ref" + i, true, citation == null ? selected : citation === index);
      }
    });
  } else {
    node("root", 0, 0, name, t("v2.awsContext.explore.result", { count }), Waypoints);
    groups.forEach((group, i) => {
      const id = "group" + i;
      const parent = group.table?.source;
      const selected = group === active;
      const label = group.category === "table"
        ? [parent?.vendor ?? group.children[0]?.source.vendor, t(`${base}.${parent ? "table" : "parent"}`)].filter(Boolean).join(" · ")
        : t(`${base}.category`);
      node(id, 276, row(i, groups.length), groupName(group), label + (group.children.length ? " · " + group.children.length : ""),
        icons[group.category], () => { selectGroup(group.key); selectEntry(""); }, selected, !!group.table?.citations.length);
      connect("root", id, false, selected);
      if (!selected) return;
      group.children.forEach((child, j) => {
        const s = child.source;
        const childId = "item" + j;
        const Icon = group.category === "table" ? Columns3 : group.category === "docs" ? FileText : icons[group.category];
        node(childId, 552, row(j, group.children.length), s.label === s.id ? shortId(s.id) : s.label,
          [s.dataType, s.nodeType?.split("::").pop() ?? t(`v2.awsContext.playground.kind.${s.kind}`, { defaultValue: s.kind })].filter(Boolean).join(" · "),
          Icon, () => selectEntry(sourceKey(s)), child === entry, !!child.citations.length);
        connect(id, childId, group.category === "table", child === entry);
      });
    });
  }

  return (
    <GraphDialog title={t(`${base}.graph`) + " · " + name} close={close}>
      <div className="ac-graph">
        <div className="ac-graph-top">
          {!!result.citations.length && <div className="ac-mode">
            <button className="v2-btn sm" disabled={!result.sources.length} aria-pressed={!paths} onClick={() => setPaths(false)}>{t(`${base}.sources`)}</button>
            <button className="v2-btn sm" aria-pressed={paths} onClick={() => setPaths(true)} data-testid="ac-paths">{t(`${base}.paths`)}</button>
          </div>}
          {!paths && <><label className="ac-find"><Search size={15} />
            <input value={query} aria-label={t(`${base}.filter`)} placeholder={t(`${base}.filter`)}
              onChange={(e) => setQuery(e.target.value)} />
          </label>
          <div className="ac-mode">
            <button className="v2-btn sm" aria-pressed={onlyCited} data-testid="ac-graph-cited"
              onClick={() => setOnlyCited(true)}>
              <Check size={14} />{t(`${base}.onlyCited`)}
            </button>
            <button className="v2-btn sm" aria-pressed={!onlyCited} data-testid="ac-graph-all"
              onClick={() => setOnlyCited(false)}>{t(`${base}.allSources`)}</button>
          </div></>}
          <span className="ac-legend"><i />{t(`${base}.${paths ? "citationLink" : "columnLink"}`)}<i />{t(`${base}.groupLink`)}</span>
          <div className="ac-zoom">
            <Button size="sm" title={t(`${base}.out`)} onClick={() => void flow.current?.zoomOut()}><Minus size={15} /></Button>
            <Button size="sm" title={t(`${base}.in`)} onClick={() => void flow.current?.zoomIn()}><Plus size={15} /></Button>
            <Button size="sm" title={t(`${base}.fit`)} onClick={() => void flow.current?.fitView({ padding: 0.1, maxZoom: 1.25 })}><Scan size={15} /></Button>
          </div>
        </div>
        <div className="ac-canvas" data-dense={dense} ref={canvas}>
          {paths || groups.length ? <ReactFlow key={paths ? "citations" : JSON.stringify([active.key, groups.length, active.children.length])}
            nodes={nodes} edges={edges} nodesDraggable={false} nodesConnectable={false}
            minZoom={0.08} maxZoom={2.5} fitView fitViewOptions={{ padding: 0.12, maxZoom: 1.35, minZoom: 0.08 }}
            onInit={(instance) => { flow.current = instance; void instance.fitView({ padding: 0.1, maxZoom: 1.25 }); }}>
            <Background gap={21} color="var(--v2-ink-4)" />
          </ReactFlow> : <div className="ac-schema-empty">
            {onlyCited && !query.trim() ? <>
              {t(`${base}.noCited`)}
              <Button onClick={() => setOnlyCited(false)}>{t(`${base}.allSources`)}</Button>
            </> : t("v2.awsContext.explore.noContext")}
          </div>}
        </div>
        <aside>
          <div className="ac-graph-question">{question}</div>
          {result.source_count > result.sources.length && <p className="ac-meta">{t("v2.awsContext.explore.partial", { shown: result.sources.length, count: result.source_count })}</p>}
          {paths && citation != null && <div className="ac-path-note">
            <strong>{t("v2.awsContext.explore.citation", { n: citation + 1 })}</strong>
            <p>{preview(passage(result.answer, result.citations[citation].start, result.citations[citation].end)) || t("v2.awsContext.explore.noSpan")}</p>
            <small>{t("v2.awsContext.explore.matched", { count: result.citations[citation].references.length })}</small>
          </div>}
          {current && <EntryDetail key={sourceKey(current.source)} entry={current} result={result} jump={jump} />}
        </aside>
      </div>
    </GraphDialog>
  );
}
