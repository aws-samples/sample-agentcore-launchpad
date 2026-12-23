import { Trash2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import {
  greenlightApi,
  type GreenlightConversation,
  type GreenlightHistory,
  type GreenlightHistoryItem,
} from "../../lib/api/greenlight";
import {
  canDelete, conversationPath, formatStarted, readerKey, readOnlyKey, startedOver, statusKey,
} from "../../lib/greenlight";
import { useLoad } from "../hooks";
import { Btn, Chip, Confirm, Notice, Panel, type Signal, Skeleton } from "../ui";

const STATUS_SIGNAL: Record<GreenlightHistoryItem["status"], Signal> = {
  awaiting: "wait", in_progress: "info", completed: "ok",
};

/** What a list says about one conversation; `gateway` where it spans several of them,
 *  `viewOnly` where nothing can be confirmed, whoever reads. */
function HistoryEntry({ item, gateway = false, viewOnly = item.read_only_reason === "view_only" }: {
  item: GreenlightHistoryItem;
  gateway?: boolean;
  viewOnly?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <>
      <span className="title">{item.title || t("v2.greenlight.history.untitled")}</span>
      <span className="meta">
        {gateway && <span className="mono" data-testid="v3-greenlight-history-gateway">{item.scope.gateway_id}</span>}
        <span data-testid="v3-greenlight-history-owner">
          {item.owned ? t("v2.greenlight.history.you") : t("v2.greenlight.history.startedBy", { name: item.owner })}
        </span>
        <span>{formatStarted(item.created_at)}</span>
        <Chip s={STATUS_SIGNAL[item.status]}>
          {t(readerKey(statusKey(item.status), viewOnly))}
        </Chip>
        {startedOver(item) && (
          <span data-testid="v3-greenlight-history-reset"><Chip s="off">{t("v2.greenlight.history.startedOver")}</Chip></span>
        )}
      </span>
    </>
  );
}

/**
 * The page without a gateway (the V3 twin of V2's `GreenlightProjectList`): the current
 * project's conversations on every gateway, most recently active first. An entry opens its
 * gateway's page at that conversation.
 */
export function V3GreenlightProjectList({ project }: { project: string | null }) {
  const { t } = useTranslation();
  const list = useLoad(() => greenlightApi.projectHistory(project), `greenlight-project:${project}`);
  const items = list.data?.items ?? [];
  return (
    <Panel title={t("v2.greenlight.projectList.title")}>
      {list.error ? (
        <Notice s="act">
          <span data-testid="v3-greenlight-project-error">{list.error}</span>{" "}
          <Btn size="sm" onClick={list.reload}>{t("v2.common.retry")}</Btn>
        </Notice>
      ) : !list.data ? (
        <Skeleton />
      ) : items.length === 0 ? (
        <p className="v3-greenlight-hint" data-testid="v3-greenlight-project-empty">
          {t("v2.greenlight.projectList.empty")}
        </p>
      ) : (
        <div className="v3-greenlight-listed">
          <p className="v3-greenlight-hint">{t("v2.greenlight.projectList.sub")}</p>
          <ul className="v3-greenlight-history whole" data-testid="v3-greenlight-project-list">
            {items.map((item) => (
              <li key={item.id}>
                <Link className="entry" to={conversationPath("/v3/greenlight", item)}
                  data-testid={`v3-greenlight-project-${item.id}`}>
                  <HistoryEntry item={item} gateway />
                </Link>
              </li>
            ))}
          </ul>
          {list.data.capped && (
            <p className="v3-greenlight-hint" data-testid="v3-greenlight-project-capped">
              {t("v2.greenlight.projectList.capped", { n: items.length })}
            </p>
          )}
        </div>
      )}
    </Panel>
  );
}

/** Every conversation on this gateway, newest activity first: who started it, when, and
 *  its derived status. Your own can be deleted (with its Memory events), except by a member
 *  who may only view. */
export function V3GreenlightHistory({
  history,
  currentId,
  onOpen,
  onDelete,
  viewOnly,
}: {
  history: GreenlightHistory | null;
  currentId: string | null;
  onOpen: (id: string) => void;
  /** absent for a member who may only view */
  onDelete?: (id: string) => Promise<void>;
  /** nothing here can be confirmed (a gateway that is not available any more) */
  viewOnly?: boolean;
}) {
  const { t } = useTranslation();
  const [deleting, setDeleting] = useState<GreenlightHistoryItem | null>(null);
  const [busy, setBusy] = useState(false);
  if (!history) return null;
  return (
    <>
      {history.items.length === 0 ? (
        <p className="v3-greenlight-hint" data-testid="v3-greenlight-history-empty">
          {t("v2.greenlight.history.empty")}
        </p>
      ) : (
        <ul className="v3-greenlight-history" data-testid="v3-greenlight-history">
          {history.items.map((item) => (
            <li key={item.id} data-current={item.id === currentId ? "true" : undefined}
              data-testid={`v3-greenlight-history-${item.id}`}>
              <button type="button" className="entry" aria-current={item.id === currentId}
                onClick={() => onOpen(item.id)}>
                <HistoryEntry item={item} viewOnly={viewOnly} />
              </button>
              {onDelete && canDelete(item) && (
                <button type="button" className="v3-greenlight-delete" aria-label={t("v2.greenlight.history.delete")}
                  title={t("v2.greenlight.history.delete")} onClick={() => setDeleting(item)}
                  data-testid={`v3-greenlight-history-delete-${item.id}`}>
                  <Trash2 size={13} aria-hidden="true" />
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {deleting && onDelete && (
        <Confirm
          title={t("v2.greenlight.history.deleteTitle")}
          confirmLabel={t("v2.greenlight.history.delete")}
          cancelLabel={t("v2.common.cancel")}
          danger
          busy={busy}
          onCancel={() => setDeleting(null)}
          onConfirm={() => {
            setBusy(true);
            void onDelete(deleting.id).finally(() => { setBusy(false); setDeleting(null); });
          }}
        >
          <p>{t("v2.greenlight.history.deleteBody", { title: deleting.title })}</p>
        </Confirm>
      )}
    </>
  );
}

/** What a reader needs to know before the thread: why it is read-only, what the assistant
 *  no longer remembers, and that the Memory is down (never blocking). */
export function V3GreenlightNotices({
  conversation,
  history,
}: {
  conversation: GreenlightConversation | null;
  history: GreenlightHistory | null;
}) {
  const { t } = useTranslation();
  const reason = readOnlyKey(conversation?.read_only_reason ?? null);
  const memoryDown = !!history?.memory && !history.memory.ready;
  return (
    <>
      {conversation && reason && (
        <Notice s="wait">
          <span data-testid="v3-greenlight-readonly" data-reason={conversation.read_only_reason ?? undefined}>
            {t(reason, { name: conversation.owner })}
          </span>
        </Notice>
      )}
      {conversation?.context_lost && (
        <Notice s="wait">
          <span data-testid="v3-greenlight-context-lost">{t("v2.greenlight.history.contextLost")}</span>
        </Notice>
      )}
      {memoryDown && (
        <Notice>
          <span data-testid="v3-greenlight-memory-down">{t("v2.greenlight.history.memoryUnavailable")}</span>
        </Notice>
      )}
    </>
  );
}
