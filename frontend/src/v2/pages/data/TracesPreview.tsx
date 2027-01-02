// 数据处理 · 智能体轨迹 source: the preview of the matching sessions, each row showing
// what was said (first user input, last agent reply) rather than only its id.
import { useCallback, useState } from "react";
import { useTranslation } from "react-i18next";

import type { ObsSessionRow } from "../../../lib/api";
import { fmtTime } from "../../format";
import { PreviewText, SessionDrawer, SessionStatus } from "../../SessionContent";
import { useSessionPreviews } from "../../sessionPreviews";
import { Card, LinkButton, Table } from "../../ui";

/** rows the preview lists; the run itself reads up to `take` */
const PREVIEW_ROWS = 8;

export function TracesPreviewCard({
  matching,
  take,
  agentIds,
  loading,
  error,
}: {
  /** the sessions the source's filters keep, newest first */
  matching: ObsSessionRow[];
  /** how many of them a run reads */
  take: number;
  /** platform agent name → id: a row's content is read from its agent's memory */
  agentIds: ReadonlyMap<string, string>;
  loading: boolean;
  error: string | null;
}) {
  const { t } = useTranslation();
  const rows = matching.slice(0, PREVIEW_ROWS);
  const agentOf = useCallback((s: ObsSessionRow) => agentIds.get(s.agent) ?? null, [agentIds]);
  const { previews } = useSessionPreviews(rows, agentOf);
  const [open, setOpen] = useState<ObsSessionRow | null>(null);
  return (
    <Card title={t("v2.pipelines.preview")} sub={loading ? undefined : t("v2.pipelines.previewSub", { count: matching.length, take })}>
      <Table
        columns={[
          {
            key: "sid",
            title: t("v2.traces.colSession"),
            render: (s: ObsSessionRow) => {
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
          { key: "agent", title: t("v2.tasks.colAgent"), render: (s: ObsSessionRow) => s.agent },
          { key: "input", title: t("v2.tasks.sessions.colInput"), render: (s: ObsSessionRow) => <PreviewText preview={previews[s.session_id]} side="input" /> },
          { key: "output", title: t("v2.tasks.sessions.colOutput"), render: (s: ObsSessionRow) => <PreviewText preview={previews[s.session_id]} side="output" /> },
          { key: "errors", title: t("v2.traces.colStatus"), render: (s: ObsSessionRow) => <SessionStatus session={s} /> },
          { key: "last", title: t("v2.pipelines.lastActive"), className: "nowrap", render: (s: ObsSessionRow) => fmtTime(s.last) },
          {
            key: "ops",
            title: t("v2.common.actions"),
            className: "right",
            render: (s: ObsSessionRow) => (
              <LinkButton onClick={() => setOpen(s)} testId={`v2-pipeline-traces-view-${s.session_id}`}>
                {t("v2.common.view")}
              </LinkButton>
            ),
          },
        ]}
        rows={rows}
        rowKey={(s) => s.session_id}
        loading={loading}
        error={error}
        empty={t("v2.pipelines.previewEmpty")}
        testId="v2-pipeline-traces-preview"
      />
      {open && <SessionDrawer session={open} agentId={agentOf(open)} onClose={() => setOpen(null)} testId="v2-pipeline-traces-session-drawer" />}
    </Card>
  );
}
