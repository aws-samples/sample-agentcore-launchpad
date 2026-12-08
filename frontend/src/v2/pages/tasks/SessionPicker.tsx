import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";

import type { ObsSessionRow } from "../../../lib/api";
import { fmtTime } from "../../format";
import { usePaged } from "../../hooks";
import { PreviewText, SessionDrawer, SessionStatus } from "../../SessionContent";
import { useSessionPreviews } from "../../sessionPreviews";
import { Button, type Column, FilterSelect, LinkButton, Pager, SearchInput, Table } from "../../ui";

const PAGE_SIZE = 10;

/**
 * Agent 轨迹 data source of the task wizard: the agent's observed sessions,
 * each row showing what was said — the first user input and the last agent
 * reply — so a session is picked by its content rather than its id. Previews
 * load one page per call (`/api/observability/session-previews`) and are kept
 * across page flips; 查看 opens the whole conversation. 全选 picks every row the
 * filters leave, the header checkbox the current page.
 */
export function SessionPicker({
  agentId,
  sessions,
  loading,
  error,
  onRefresh,
  selected,
  onChange,
}: {
  agentId: string;
  sessions: ObsSessionRow[];
  loading: boolean;
  error: string | null;
  onRefresh: () => void;
  selected: string[];
  onChange: (sessionIds: string[]) => void;
}) {
  const { t } = useTranslation();
  const [q, setQ] = useState("");
  const [status, setStatus] = useState("");
  const [onlyPicked, setOnlyPicked] = useState(false);
  const [open, setOpen] = useState<ObsSessionRow | null>(null);

  const picked = useMemo(() => new Set(selected), [selected]);
  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase();
    return sessions.filter((s) => {
      if (status === "ok" && s.errors) return false;
      if (status === "error" && !s.errors) return false;
      if (onlyPicked && !picked.has(s.session_id)) return false;
      return !needle || s.session_id.toLowerCase().includes(needle);
    });
  }, [sessions, q, status, onlyPicked, picked]);
  const paged = usePaged(rows, PAGE_SIZE);

  // previews load for the current page's rows only, and are kept across page flips
  const { previews, reset } = useSessionPreviews(paged.slice, agentId);

  const refresh = () => {
    reset();
    onRefresh();
  };
  const toggle = (sid: string) => onChange(picked.has(sid) ? selected.filter((s) => s !== sid) : [...selected, sid]);
  const pageIds = paged.slice.map((s) => s.session_id);
  const allOnPage = pageIds.length > 0 && pageIds.every((sid) => picked.has(sid));
  const togglePage = () =>
    onChange(allOnPage ? selected.filter((sid) => !pageIds.includes(sid)) : [...new Set([...selected, ...pageIds])]);
  const allRowsPicked = rows.length > 0 && rows.every((s) => picked.has(s.session_id));

  const columns: Column<ObsSessionRow>[] = [
    {
      key: "sel",
      title: (
        <input
          type="checkbox"
          aria-label={t("v2.traces.selectPage")}
          title={t("v2.traces.selectPage")}
          checked={allOnPage}
          disabled={pageIds.length === 0}
          onChange={togglePage}
          data-testid="v2-task-sessions-page"
        />
      ),
      width: 36,
      render: (s) => (
        <input
          type="checkbox"
          aria-label={s.session_id}
          checked={picked.has(s.session_id)}
          onChange={() => toggle(s.session_id)}
          data-testid={`v2-task-session-${s.session_id}`}
        />
      ),
    },
    {
      key: "sid",
      title: t("v2.traces.colSession"),
      render: (s) => {
        const turns = previews[s.session_id]?.user_turns;
        return (
          <>
            <span className="mono ellipsis" style={{ maxWidth: 150 }} title={s.session_id}>
              {s.session_id}
            </span>
            <span className="sub">
              {t("v2.tasks.sessions.traces", { count: s.traces })}
              {turns ? ` · ${t("v2.tasks.sessions.turns", { count: turns })}` : ""}
            </span>
          </>
        );
      },
    },
    { key: "input", title: t("v2.tasks.sessions.colInput"), render: (s) => <PreviewText preview={previews[s.session_id]} side="input" /> },
    { key: "output", title: t("v2.tasks.sessions.colOutput"), render: (s) => <PreviewText preview={previews[s.session_id]} side="output" /> },
    { key: "status", title: t("v2.traces.colStatus"), render: (s) => <SessionStatus session={s} /> },
    { key: "last", title: t("v2.pipelines.lastActive"), className: "nowrap", render: (s) => fmtTime(s.last) },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (s) => (
        <LinkButton onClick={() => setOpen(s)} testId={`v2-task-session-view-${s.session_id}`}>
          {t("v2.common.view")}
        </LinkButton>
      ),
    },
  ];

  return (
    <>
      <div className="v2-toolbar">
        <FilterSelect
          label={t("v2.traces.colStatus")}
          value={status}
          allLabel={t("v2.common.all")}
          onChange={setStatus}
          options={[
            { value: "ok", label: t("v2.traces.ok") },
            { value: "error", label: t("v2.traces.errorShort") },
          ]}
        />
        <Button onClick={refresh}>{t("v2.common.refresh")}</Button>
        <Button
          disabled={rows.length === 0 || allRowsPicked}
          onClick={() => onChange([...new Set([...selected, ...rows.map((s) => s.session_id)])])}
          testId="v2-task-sessions-all"
        >
          {t("v2.tasks.sessions.selectAll", { count: rows.length })}
        </Button>
        <Button disabled={selected.length === 0} onClick={() => onChange([])} testId="v2-task-sessions-none">
          {t("v2.tasks.sessions.selectNone")}
        </Button>
        <label className="v2-check">
          <input type="checkbox" checked={onlyPicked} onChange={() => setOnlyPicked(!onlyPicked)} data-testid="v2-task-sessions-only" />
          {t("v2.tasks.sessions.onlyPicked")}
        </label>
        <div className="end">
          <SearchInput value={q} onChange={setQ} placeholder={t("v2.tasks.sessions.search")} testId="v2-task-sessions-q" />
          <span className="v2-count">{t("v2.tasks.sessions.picked", { count: selected.length })}</span>
        </div>
      </div>
      <p className="v2-muted" style={{ fontSize: 13, margin: "0 0 12px" }}>
        {t("v2.tasks.sessions.hint", { count: sessions.length })}
      </p>
      <Table
        columns={columns}
        rows={paged.slice}
        rowKey={(s) => s.session_id}
        loading={loading}
        error={error}
        onRetry={refresh}
        empty={sessions.length === 0 ? t("v2.tasks.previewNoSessions") : t("v2.tasks.sessions.emptyFiltered")}
        testId="v2-task-sessions-table"
      />
      <Pager page={paged.page} pages={paged.pages} total={paged.total} onPage={paged.setPage} />
      {open && (
        <SessionDrawer
          session={open}
          agentId={agentId}
          onClose={() => setOpen(null)}
          testId="v2-task-session-drawer"
          footer={
            <Button kind={picked.has(open.session_id) ? undefined : "primary"} onClick={() => toggle(open.session_id)} testId="v2-task-session-toggle">
              {picked.has(open.session_id) ? t("v2.tasks.sessions.unpick") : t("v2.tasks.sessions.pick")}
            </Button>
          }
        />
      )}
    </>
  );
}
