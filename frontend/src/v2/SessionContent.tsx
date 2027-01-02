// What an observed session said, for tables that list sessions by id: the first user
// input / last agent reply cells (loaded by `useSessionPreviews`) and a drawer with
// the whole conversation. Shared by the task wizard's trajectory picker and
// the 数据处理 AgentCore-generation preview.
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { api, type ObsSessionPreview, type ObsSessionRow } from "../lib/api";
import { fmtTime } from "./format";
import { useLoad } from "./hooks";
import { Alert, Descriptions, Drawer, Spin, Tag } from "./ui";

export function SessionStatus({ session }: { session: Pick<ObsSessionRow, "errors"> }) {
  const { t } = useTranslation();
  return session.errors ? <Tag tone="red">{t("v2.traces.error", { count: session.errors })}</Tag> : <Tag tone="green">{t("v2.traces.ok")}</Tag>;
}

/** One side of a session's preview: its first user input or last agent reply. */
export function PreviewText({ preview, side }: { preview: ObsSessionPreview | undefined; side: "input" | "output" }) {
  const { t } = useTranslation();
  if (!preview) return <span className="v2-muted">…</span>;
  if (!preview.available) {
    // the reason is said once, in the input cell
    if (side === "output") return <span className="v2-muted">—</span>;
    const failed = preview.reason === "read_failed" || preview.reason === "memory_unavailable";
    return <span className="v2-muted">{t(failed ? "v2.tasks.sessions.readFailed" : "v2.tasks.sessions.noContent")}</span>;
  }
  const text = preview[side];
  if (!text) return <span className="v2-muted">{side === "output" ? t("v2.tasks.sessions.noReply") : "—"}</span>;
  return (
    <span className="clip" style={{ maxWidth: 340 }} title={text}>
      {text}
    </span>
  );
}

/** The whole conversation of one session, with its facts; `footer` carries the
 *  caller's action (the picker's pick / unpick). */
export function SessionDrawer({
  session,
  agentId,
  footer,
  onClose,
  testId = "v2-session-drawer",
}: {
  session: ObsSessionRow;
  /** attributes a session no ledger row claims (see `useSessionPreviews`) */
  agentId?: string | null;
  footer?: ReactNode;
  onClose: () => void;
  testId?: string;
}) {
  const { t } = useTranslation();
  const transcript = useLoad(
    () => api.obsSessionTranscript(session.session_id, agentId, session.first),
    `session-transcript:${session.session_id}:${agentId ?? ""}`,
  );
  const turns = transcript.data?.transcript.turns ?? [];
  return (
    <Drawer open title={t("v2.tasks.sessions.detailTitle")} onClose={onClose} testId={testId} footer={footer}>
      <div className="v2-stack" style={{ gap: 16 }}>
        <Descriptions
          one
          items={[
            { label: t("v2.traces.colSession"), value: <span className="mono">{session.session_id}</span> },
            { label: t("v2.pipelines.traceCount"), value: session.traces },
            { label: t("v2.traces.colStatus"), value: <SessionStatus session={session} /> },
            { label: t("v2.traces.colStart"), value: fmtTime(session.first) },
            { label: t("v2.pipelines.lastActive"), value: fmtTime(session.last) },
          ]}
        />
        <div>
          <h3 className="v2-sec-title" style={{ fontSize: 14 }}>
            {t("v2.traces.conversation")}
          </h3>
          {transcript.loading ? (
            <Spin />
          ) : transcript.error ? (
            <Alert tone="error">{transcript.error}</Alert>
          ) : turns.length === 0 ? (
            <p className="v2-muted">
              {transcript.data?.transcript.available === false ? t("v2.traces.noTranscript") : t("v2.traces.noTurns")}
            </p>
          ) : (
            turns.map((turn, i) => (
              <div key={i} className={turn.role.toLowerCase() === "user" ? "v2-turn user" : "v2-turn"}>
                <span className="who">{turn.role.toLowerCase() === "user" ? t("v2.traces.user") : t("v2.tasks.colAgent")}</span>
                <div className="msg">{turn.text}</div>
              </div>
            ))
          )}
        </div>
      </div>
    </Drawer>
  );
}
