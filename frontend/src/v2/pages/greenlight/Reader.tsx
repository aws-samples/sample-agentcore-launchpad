import { useState } from "react";
import { useTranslation } from "react-i18next";

import type { GreenlightConversation, GreenlightScopeRequest } from "../../../lib/api/greenlight";
import { readerView, type GreenlightLiveRow } from "../../../lib/greenlight";
import { useGreenlightSession } from "../../../lib/useGreenlightSession";
import { Alert, Card, Spin, SubTabs } from "../../ui";
import { ChangeCard } from "./ChangeCard";
import { GreenlightAllChanges, GreenlightHistoryList } from "./History";
import { GreenlightProjectList } from "./ProjectList";
import { GreenlightTranscript } from "./Thread";

/**
 * Greenlight for a member who may only view it (`members_read`): the gateway's history,
 * each conversation's transcript and changes, and every change on the gateway; without a
 * gateway, the project's conversations on all of them. Nothing here starts, continues,
 * decides or deletes; the backend refuses each of those too.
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
        <GreenlightReadWorkspace request={{ kind: "gateway", gateway_id: gatewayId }} project={project} />
      ) : refundLab ? (
        <GreenlightReadWorkspace request={{ kind: "refund_lab" }} project={project} />
      ) : (
        <>
          <GreenlightProjectList project={project} />
          <p className="v2-muted">
            <span data-testid="greenlight-pick-gateway">{t("v2.greenlight.viewer.pickGateway")}</span>{" "}
            <a className="v2-link" href="/v2/governance">{t("v2.greenlight.openGovernance")}</a>
          </p>
        </>
      )}
    </>
  );
}

/**
 * The history, one conversation and its changes, from the ledger alone: nothing starts,
 * continues, confirms or rejects. For a member who may only view, and (`gatewayGone`) for
 * whoever operates Greenlight when it can no longer act on the gateway: they may still
 * delete a conversation they started, as on the gateway's own page.
 */
export function GreenlightReadWorkspace({ request, project, gatewayGone = false }: {
  request: GreenlightScopeRequest;
  project: string | null;
  gatewayGone?: boolean;
}) {
  const { t } = useTranslation();
  const s = useGreenlightSession(request, project);
  const view = readerView(s);
  // a missing conversation has its own text below; a refused delete is still said
  const error = view === "missing" ? s.removeError : s.error;
  const [tab, setTab] = useState<"conversation" | "all">("conversation");
  return (
    <div className="v2-greenlight-grid">
      <div>
        <Card title={t("v2.greenlight.history.title")} testId="greenlight-history-card">
          <GreenlightHistoryList history={s.history} currentId={s.conversationId} onOpen={s.select}
            onDelete={gatewayGone ? s.remove : undefined} viewOnly={gatewayGone || undefined} />
        </Card>
        <Card title={t("v2.greenlight.threadTitle")} testId="greenlight-thread-card">
          {error && <div style={{ marginBottom: 12 }}><Alert tone="error">{error}</Alert></div>}
          {view === "none" ? (
            <div className="v2-muted" data-testid="greenlight-start">{t("v2.greenlight.viewer.startHint")}</div>
          ) : view === "missing" ? (
            <Alert tone="info"><span data-testid="greenlight-missing">{t("v2.greenlight.viewer.missing")}</span></Alert>
          ) : view === "open" && s.conversation ? (
            <GreenlightReadThread conversation={s.conversation} rows={s.rows} gatewayGone={gatewayGone} />
          ) : view === "loading" ? (
            <Spin />
          ) : null}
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
          ) : view === "loading" ? (
            <Spin />
          ) : view !== "open" ? (
            <div className="v2-muted" data-testid="greenlight-changes-none">{t("v2.greenlight.viewer.changesHint")}</div>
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

/** One conversation to read: its rows, and where the composer would be, why there is none
 *  (`gatewayGone`: the page says it above). */
export function GreenlightReadThread({ conversation, rows, gatewayGone = false }: {
  conversation: GreenlightConversation;
  rows: GreenlightLiveRow[];
  gatewayGone?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <>
      <GreenlightTranscript rows={rows} viewOnly empty={t("v2.greenlight.viewer.emptyThread")}
        user={conversation.owned ? t("v2.greenlight.you") : conversation.owner} />
      {!gatewayGone && (
        <div className="v2-muted" data-testid="greenlight-readonly" data-reason={conversation.read_only_reason ?? undefined}>
          {t("v2.greenlight.history.readOnly.view_only")}
        </div>
      )}
    </>
  );
}
