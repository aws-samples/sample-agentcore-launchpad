import { Trash2 } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import type {
  GreenlightConversation,
  GreenlightHistory,
  GreenlightHistoryItem,
} from "../../lib/api/greenlight";
import { canDelete, formatStarted, readerKey, readOnlyKey, startedOver, statusKey } from "../../lib/greenlight";
import { Chip, Confirm, Notice, type Signal } from "../ui";

const STATUS_SIGNAL: Record<GreenlightHistoryItem["status"], Signal> = {
  awaiting: "wait", in_progress: "info", completed: "ok",
};

/** Every conversation on this gateway, newest activity first: who started it, when, and
 *  its derived status. Your own can be deleted (with its Memory events), except by a member
 *  who may only view. */
export function V3GreenlightHistory({
  history,
  currentId,
  onOpen,
  onDelete,
}: {
  history: GreenlightHistory | null;
  currentId: string | null;
  onOpen: (id: string) => void;
  /** absent for a member who may only view */
  onDelete?: (id: string) => Promise<void>;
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
                <span className="title">{item.title || t("v2.greenlight.history.untitled")}</span>
                <span className="meta">
                  <span data-testid="v3-greenlight-history-owner">
                    {item.owned ? t("v2.greenlight.history.you") : t("v2.greenlight.history.startedBy", { name: item.owner })}
                  </span>
                  <span>{formatStarted(item.created_at)}</span>
                  <Chip s={STATUS_SIGNAL[item.status]}>
                    {t(readerKey(statusKey(item.status), item.read_only_reason === "view_only"))}
                  </Chip>
                  {startedOver(item) && (
                    <span data-testid="v3-greenlight-history-reset"><Chip s="off">{t("v2.greenlight.history.startedOver")}</Chip></span>
                  )}
                </span>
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
