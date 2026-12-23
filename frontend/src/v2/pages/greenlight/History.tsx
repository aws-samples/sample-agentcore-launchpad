import { useState } from "react";
import { useTranslation } from "react-i18next";

import type {
  GreenlightConversation,
  GreenlightHistory,
  GreenlightHistoryItem,
  GreenlightScopeChange,
} from "../../../lib/api/greenlight";
import {
  canDelete, formatStarted, readerKey, readOnlyKey, startedOver, statusKey, statusTone,
} from "../../../lib/greenlight";
import { Alert, Button, Confirm, Tag } from "../../ui";
import { ChangeCard } from "./ChangeCard";

/** What a list says about one conversation; `gateway` where it spans several of them,
 *  `viewOnly` where nothing can be confirmed, whoever reads. */
export function HistoryEntry({ item, gateway = false, viewOnly = item.read_only_reason === "view_only" }: {
  item: GreenlightHistoryItem;
  gateway?: boolean;
  viewOnly?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <>
      <span className="title">{item.title || t("v2.greenlight.history.untitled")}</span>
      <span className="meta v2-muted">
        {gateway && <span className="mono" data-testid="greenlight-history-gateway">{item.scope.gateway_id}</span>}
        <span data-testid="greenlight-history-owner">
          {item.owned ? t("v2.greenlight.history.you") : t("v2.greenlight.history.startedBy", { name: item.owner })}
        </span>
        <span>{formatStarted(item.created_at)}</span>
        <Tag tone={statusTone(item.status)}>
          {t(readerKey(statusKey(item.status), viewOnly))}
        </Tag>
        {startedOver(item) && (
          <Tag tone="gray" testId="greenlight-history-reset">{t("v2.greenlight.history.startedOver")}</Tag>
        )}
      </span>
    </>
  );
}

/** Every conversation on this gateway, newest activity first: who started it, when, and
 *  its derived status. Your own can be deleted (with its Memory events), except by a member
 *  who may only view. */
export function GreenlightHistoryList({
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
        <div className="v2-muted" data-testid="greenlight-history-empty">{t("v2.greenlight.history.empty")}</div>
      ) : (
        <ul className="v2-greenlight-history" data-testid="greenlight-history">
          {history.items.map((item) => (
            <li key={item.id} className={item.id === currentId ? "current" : ""}
              data-testid={`greenlight-history-${item.id}`}>
              <button type="button" className="entry" aria-current={item.id === currentId}
                onClick={() => onOpen(item.id)}>
                <HistoryEntry item={item} viewOnly={viewOnly} />
              </button>
              {onDelete && canDelete(item) && (
                <button type="button" className="delete" aria-label={t("v2.greenlight.history.delete")}
                  title={t("v2.greenlight.history.delete")} onClick={() => setDeleting(item)}
                  data-testid={`greenlight-history-delete-${item.id}`}>
                  ×
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      <Confirm
        open={deleting !== null}
        title={t("v2.greenlight.history.deleteTitle")}
        body={<p>{t("v2.greenlight.history.deleteBody", { title: deleting?.title ?? "" })}</p>}
        confirmLabel={t("v2.greenlight.history.delete")}
        danger
        busy={busy}
        onClose={() => setDeleting(null)}
        onConfirm={() => {
          if (!deleting || !onDelete) return;
          setBusy(true);
          void onDelete(deleting.id).finally(() => { setBusy(false); setDeleting(null); });
        }}
      />
    </>
  );
}

/** Why a conversation is read-only, what the assistant no longer remembers, and that the
 *  Memory is down — none of it blocking. */
export function GreenlightNotices({
  conversation,
  history,
}: {
  conversation: GreenlightConversation | null;
  history: GreenlightHistory | null;
}) {
  const { t } = useTranslation();
  const reason = readOnlyKey(conversation?.read_only_reason ?? null);
  return (
    <>
      {conversation && reason && (
        <div className="v2-greenlight-notice">
          <Alert tone="warn">
            <span data-testid="greenlight-readonly" data-reason={conversation.read_only_reason ?? undefined}>
              {t(reason, { name: conversation.owner })}
            </span>
          </Alert>
        </div>
      )}
      {conversation?.context_lost && (
        <div className="v2-greenlight-notice">
          <Alert tone="warn">
            <span data-testid="greenlight-context-lost">{t("v2.greenlight.history.contextLost")}</span>
          </Alert>
        </div>
      )}
      {history?.memory && !history.memory.ready && (
        <div className="v2-greenlight-notice">
          <Alert tone="info">
            <span data-testid="greenlight-memory-down">{t("v2.greenlight.history.memoryUnavailable")}</span>
          </Alert>
        </div>
      )}
    </>
  );
}

/** Every change on this gateway, newest first; each card links to the conversation that
 *  produced it (a deleted conversation leaves the card, not the link). */
export function GreenlightAllChanges({
  changes,
  viewOnly = false,
  onOpen,
}: {
  changes: GreenlightScopeChange[] | null;
  viewOnly?: boolean;
  onOpen: (conversationId: string) => void;
}) {
  const { t } = useTranslation();
  if (changes === null) return <div className="v2-muted">{t("v2.common.loading")}</div>;
  if (changes.length === 0) {
    return <div className="v2-muted" data-testid="greenlight-all-empty">{t("v2.greenlight.history.allEmpty")}</div>;
  }
  return (
    <div className="v2-greenlight-changes" data-testid="greenlight-all-changes">
      {changes.map((c) => (
        <div key={c.id} className="v2-greenlight-scoped">
          <ChangeCard change={c} busy={null} error={null} readOnly viewOnly={viewOnly} onConfirm={() => undefined} onReject={() => undefined} />
          <div className="origin">
            {c.conversation.exists ? (
              <>
                <span className="v2-muted">{t("v2.greenlight.history.startedBy", { name: c.conversation.owner ?? "" })}</span>
                <Button size="sm" onClick={() => onOpen(c.conversation.id)} testId={`greenlight-view-${c.id}`}>
                  {t("v2.greenlight.history.viewConversation")}
                </Button>
              </>
            ) : (
              <span className="v2-muted" data-testid={`greenlight-gone-${c.id}`}>{t("v2.greenlight.history.conversationGone")}</span>
            )}
          </div>
        </div>
      ))}
    </div>
  );
}
