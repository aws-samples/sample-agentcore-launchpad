import { BookOpen, ChevronRight, Columns3, Database, FileText, Maximize2, Search, Table2, Waypoints } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { errorMessage } from "../../../lib/api";
import {
  browseContextSchema, getAgentContext, type AgentContextConnection, type AgentContextSource, type ContextSchema,
} from "../../../lib/api/awsContext";
import { useLoad } from "../../hooks";
import { Alert, Button, Lamp, Spin } from "../../ui";
import { GraphDialog } from "./GraphDialog";
import { shortId } from "./playgroundState";
import { connectionTypeKey, statusSignal } from "./views";

const base = "v2.awsContext.graph";
type Load = { page?: ContextSchema; error?: string };

function SchemaList({ title, load, active, choose, retry, icon }: {
  title: string; load?: Load; active?: string; choose?: (item: AgentContextSource) => void;
  retry: () => void; icon: typeof Table2;
}) {
  const { t } = useTranslation();
  const [query, setQuery] = useState("");
  const list = useRef<HTMLElement>(null);
  useEffect(() => {
    const el = list.current;
    if (!el || !load?.page || (el.closest("dialog") && window.innerWidth > 850)) return;
    (el.closest(".ac-table-detail") ?? el).scrollIntoView({ block: "nearest" });
  }, [load]);
  const Icon = icon;
  const items = load?.page?.items.filter((item) =>
    [item.label, item.schemaName, item.dataType].join(" ").toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <section className="ac-schema-list" ref={list}>
      <h3><Icon size={16} />{title} {load?.page?.items.length}</h3>
      {load?.error ? <Alert tone="error" action={<Button onClick={retry}>{t("v2.common.retry")}</Button>}>{load.error}</Alert>
        : !items ? <Spin /> : <>
          {!!load?.page?.items.length && <label className="ac-find">
            <Search size={14} /><input placeholder={t(`${base}.filter`)} aria-label={title}
              value={query} onChange={(e) => setQuery(e.target.value)} />
          </label>}
          {load?.page?.limited && <p className="ac-warn">{t(`${base}.limited`)}</p>}
          {!items.length && <p className="ac-meta">{t(`${base}.empty`)}</p>}
          <div className="ac-schema-rows">
            {items.map((item) => {
              const meta = [item.vendor, item.databaseName ?? item.schemaName].filter(Boolean).join(" · ");
              if (choose) return (
                <button key={item.id} aria-pressed={item.id === active} onClick={() => choose(item)}>
                  <span><b>{item.label}</b>{meta && <small>{meta}</small>}</span><ChevronRight size={15} />
                </button>
              );
              return (
                <details key={item.id}>
                  <summary><span>{item.label}</span><code>{item.dataType}</code><ChevronRight size={14} /></summary>
                  {item.snippet && <p>{item.snippet}</p>}
                  <code className="ac-id">{item.id}</code>
                </details>
              );
            })}
          </div>
        </>}
    </section>
  );
}

export function Connections({ id }: { id: string }) {
  const { t } = useTranslation();
  const { data, error } = useLoad(() => getAgentContext(id), id);
  const [full, setFull] = useState(false);
  const [connection, setConnection] = useState<AgentContextConnection>();
  const [table, setTable] = useState<AgentContextSource>();
  const [pages, setPages] = useState<Record<string, Load>>({});
  const requested = useRef(new Set<string>());
  const docs = connection?.type === "BEDROCK_KNOWLEDGE_BASE";
  const key = (c: AgentContextConnection, node?: AgentContextSource) => JSON.stringify([c.connection_id, node?.id]);
  const load = async (c: AgentContextConnection, node?: AgentContextSource) => {
    const k = key(c, node);
    if (requested.current.has(k)) return;
    requested.current.add(k);
    setPages((prev) => ({ ...prev, [k]: {} }));
    try {
      const page = await browseContextSchema(id, c.connection_id, node?.id);
      setPages((prev) => ({ ...prev, [k]: { page } }));
    } catch (err) {
      requested.current.delete(k);
      setPages((prev) => ({ ...prev, [k]: { error: errorMessage(err) } }));
    }
  };
  if (error) return <Alert tone="error">{error}</Alert>;
  if (!data) return <Spin />;
  const context = data.agent_context;
  const tree = (
    <div className="ac-schema">
      <section className="ac-map">
        <div className="ac-root"><Waypoints size={22} /><strong>{context.name}</strong><code>{context.region}</code></div>
        {context.connections.map((c) => {
          const Icon = c.type === "BEDROCK_KNOWLEDGE_BASE" ? BookOpen : Database;
          const typeKey = connectionTypeKey(c.type);
          const selected = connection?.connection_id === c.connection_id;
          return <div className="ac-branch" key={c.connection_id}>
            <button disabled={!!c.error} aria-expanded={selected} onClick={() => {
              setTable(undefined);
              setConnection(selected ? undefined : c);
              if (!selected) void load(c);
            }}>
              <Icon size={18} />
              <span><strong>{c.name ?? shortId(c.connection_id)}</strong>
                <small>{c.error ?? (typeKey ? t(typeKey) : c.type)} {c.path.join(" / ")}</small>
              </span>
              <Lamp signal={statusSignal(c.status)} title={c.error ?? c.status ?? ""} />
              <ChevronRight size={15} />
            </button>
          </div>;
        })}
        {!context.connections.length && t("v2.awsContext.detail.noConnections")}
        <p className="ac-meta">{t(`${base}.schemaHint`)}</p>
      </section>
      {connection && <SchemaList key={key(connection)} title={t(`${base}.${docs ? "docs" : "tables"}`)}
        icon={docs ? FileText : Table2} load={pages[key(connection)]} retry={() => void load(connection)}
        active={table?.id} choose={docs ? undefined : (item) => {
          setTable(item);
          void load(connection, item);
        }} />}
      {connection && table && <div key={key(connection, table)} className="ac-table-detail">
        <h3><Table2 size={16} />{table.label}</h3>
        {table.snippet && <p className="ac-meta">{table.snippet}</p>}
        <SchemaList icon={Columns3} title={t(`${base}.columns`)}
          load={pages[key(connection, table)]} retry={() => void load(connection, table)} />
      </div>}
      {full && (!connection || (!table && !docs)) && <div className="ac-schema-empty">
        <Waypoints size={30} />{t(`${base}.${connection ? "pickTable" : "pickConnection"}`)}
      </div>}
    </div>
  );
  const title = t("v2.awsContext.explore.map");
  return (
    <>
      <div className="ac-graph-tools ac-browse-bar">
        <strong>{t(`${base}.browse`)}</strong>
        <Button size="sm" onClick={() => setFull(true)} testId="ac-schema-full"><Maximize2 size={14} />{t(`${base}.full`)}</Button>
      </div>
      {full ? <GraphDialog title={title + " · " + context.name} close={() => setFull(false)}>{tree}</GraphDialog> : tree}
    </>
  );
}
