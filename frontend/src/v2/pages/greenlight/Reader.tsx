import { useState } from "react";
import { useTranslation } from "react-i18next";

import type { GreenlightConversation, GreenlightScopeRequest } from "../../../lib/api/greenlight";
import type { GreenlightLiveRow } from "../../../lib/greenlight";
import { useGreenlightSession } from "../../../lib/useGreenlightSession";
import { Alert, Card, Spin, SubTabs } from "../../ui";
import { ChangeCard } from "./ChangeCard";
import { GreenlightAllChanges, GreenlightHistoryList } from "./History";
import { GreenlightTranscript } from "./Thread";

/**
 * Greenlight for a member who may only view it (`members_read`): the gateway's history,
 * each conversation's transcript and changes, and every change on the gateway. Nothing
 * here starts, continues, decides or deletes; the backend refuses each of those too.
 */
export function GreenlightReader({ gatewayId, refundLab, project }: {
  gatewayId?: string | null;
  refundLab: boolean;
  project: string | null;
}) {
  const { t } = useTranslation();
  return (
    <>
      <div className="v2-greenlight-notice">
        <Alert tone="info"><span data-testid="greenlight-view-only">{t("v2.greenlight.viewer.banner")}</span></Alert>
      </div>
      {gatewayId ? (
        <ReaderWorkspace request={{ kind: "gateway", gateway_id: gatewayId }} project={project} />
      ) : refundLab ? (
        <ReaderWorkspace request={{ kind: "refund_lab" }} project={project} />
      ) : (
        <Alert tone="info" action={<a className="v2-link" href="/v2/governance">{t("v2.greenlight.openGovernance")}</a>}>
          <span data-testid="greenlight-pick-gateway">{t("v2.greenlight.viewer.pickGateway")}</span>
        </Alert>
      )}
    </>
  );
}

function ReaderWorkspace({ request, project }: { request: GreenlightScopeRequest; project: string | null }) {
  const { t } = useTranslation();
  const s = useGreenlightSession(request, project);
  const [tab, setTab] = useState<"conversation" | "all">("conversation");
  return (
    <div className="v2-greenlight-grid">
      <div>
        <Card title={t("v2.greenlight.history.title")} testId="greenlight-history-card">
          <GreenlightHistoryList history={s.history} currentId={s.conversationId} onOpen={s.select} />
        </Card>
        <Card title={t("v2.greenlight.threadTitle")} testId="greenlight-thread-card">
          {s.error && <div style={{ marginBottom: 12 }}><Alert tone="error">{s.error}</Alert></div>}
          {!s.conversationId ? (
            <div className="v2-muted" data-testid="greenlight-start">{t("v2.greenlight.viewer.startHint")}</div>
          ) : s.conversation ? (
            <GreenlightReadThread conversation={s.conversation} rows={s.rows} />
          ) : s.error ? null : (
            <Spin />
          )}
        </Card>
      </div>
      <div>
        <Card title={t("v2.greenlight.changesTitle")} sub={t("v2.greenlight.viewer.changesSub")} testId="greenlight-changes">
          <SubTabs
            value={tab}
            tabs={[
              { value: "conversation", label: t("v2.greenlight.history.tabConversation") },
              { value: "all", label: t("v2.greenlight.history.tabAll") },
            ]}
            onChange={(next) => {
              setTab(next);
              if (next === "all") void s.loadAllChanges();
            }}
          />
          {tab === "all" ? (
            <GreenlightAllChanges changes={s.allChanges} viewOnly
              onOpen={(id) => { s.select(id); setTab("conversation"); }} />
          ) : s.changes.length === 0 ? (
            <div className="v2-muted" data-testid="greenlight-no-changes">{t("v2.greenlight.viewer.noChanges")}</div>
          ) : (
            <div className="v2-greenlight-changes">
              {s.changes.map((c) => <ChangeCard key={c.id} change={c} busy={null} error={null} viewOnly />)}
            </div>
          )}
        </Card>
      </div>
    </div>
  );
}

/** One conversation to read: its rows, and where the composer would be, why there is none. */
export function GreenlightReadThread({ conversation, rows }: {
  conversation: GreenlightConversation;
  rows: GreenlightLiveRow[];
}) {
  const { t } = useTranslation();
  return (
    <>
      <GreenlightTranscript rows={rows} empty={t("v2.greenlight.viewer.emptyThread")}
        user={conversation.owned ? t("v2.greenlight.you") : conversation.owner} />
      <div className="v2-muted" data-testid="greenlight-readonly" data-reason={conversation.read_only_reason ?? undefined}>
        {t("v2.greenlight.history.readOnly.view_only")}
      </div>
    </>
  );
}
