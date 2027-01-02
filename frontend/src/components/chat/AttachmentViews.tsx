import { ChevronDown, TriangleAlert } from "lucide-react";
import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import type { AttachmentCapability, ChatAttachmentMetadata, UnreadPages } from "../../lib/api";
import type { PendingAttachment } from "./attachments";
import { formatAttachmentSize, unreadPagesText } from "./attachments";

function ImagePreview({ file }: { file: File }) {
  const [url, setUrl] = useState<string>();
  useEffect(() => {
    const next = URL.createObjectURL(file);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [file]);
  return url ? <img className="chat-attachment-preview" src={url} alt="" /> : null;
}

export function PendingAttachments({
  files,
  disabled,
  onRemove,
}: {
  files: PendingAttachment[];
  disabled: boolean;
  onRemove: (id: string) => void;
}) {
  const { t } = useTranslation();
  if (!files.length) return null;
  return (
    <ul className="chat-attachments" aria-label={t("chatPage.attachments.pending")} data-testid="pending-attachments">
      {files.map(({ id, file, mediaType }) => (
        <li className="chat-attachment" key={id}>
          {mediaType.startsWith("image/") ? <ImagePreview file={file} /> : <span aria-hidden="true">▤</span>}
          <span className="chat-attachment-info">
            <span className="chat-attachment-name" title={file.name}>{file.name}</span>
            <span className="dim">{formatAttachmentSize(file.size)}</span>
          </span>
          <button
            type="button"
            className="chat-attachment-remove"
            aria-label={t("chatPage.attachments.remove", { name: file.name })}
            title={t("chatPage.attachments.remove", { name: file.name })}
            disabled={disabled}
            onClick={() => onRemove(id)}
          >×</button>
        </li>
      ))}
    </ul>
  );
}

function UnreadPagesNote({ unread, noneRead }: { unread: UnreadPages; noneRead: boolean }) {
  const { t } = useTranslation();
  const [all, setAll] = useState(false);
  const { short, full } = unreadPagesText(t, unread);
  return (
    <span className="chat-attachment-unread" data-all={noneRead || undefined} data-testid="attachment-unread">
      <TriangleAlert size={13} aria-hidden="true" />
      <span>
        {noneRead && <b>{t("chatPage.attachments.unread.none")}</b>}
        {full ? (
          <button type="button" aria-expanded={all} onClick={() => setAll(!all)}>
            {all ? full : short}
            <ChevronDown size={12} aria-hidden="true" />
          </button>
        ) : (
          <span>{short}</span>
        )}
      </span>
    </span>
  );
}

export function MessageAttachments({ files }: { files?: ChatAttachmentMetadata[] }) {
  const { t } = useTranslation();
  if (!files?.length) return null;
  return (
    <ul className="chat-attachments" aria-label={t("chatPage.attachments.sent")} data-testid="message-attachments">
      {files.map((file, index) => (
        <li className="chat-attachment" key={index}>
          <span aria-hidden="true">▤</span>
          <span className="chat-attachment-info">
            <span className="chat-attachment-name" title={file.name}>{file.name}</span>
            <span className="dim">
              {formatAttachmentSize(file.size)} · {t(`chatPage.attachments.delivery.${file.delivery}`)}
            </span>
            {file.unread_pages && Object.values(file.unread_pages).some((pages) => pages.length > 0) && (
              <UnreadPagesNote unread={file.unread_pages} noneRead={!!file.mostly_unread} />
            )}
          </span>
        </li>
      ))}
    </ul>
  );
}

export function AttachmentHint({ capability }: { capability?: AttachmentCapability }) {
  const { t } = useTranslation();
  const supported = capability && (capability.images || capability.text || capability.pdf !== "unsupported");
  const reasonKey = `chatPage.attachments.reasons.${capability?.reason_code}`;
  const reason = capability?.reason_code && [
    "harness", "republish", "custom", "model", "not_active",
  ].includes(capability.reason_code) ? t(reasonKey) : null;
  const formats = capability ? [
    capability.images && t("chatPage.attachments.images"),
    capability.text && t("chatPage.attachments.text"),
    capability.pdf === "native" && t("chatPage.attachments.pdfNative"),
    capability.pdf === "text" && t("chatPage.attachments.pdfText"),
  ].filter(Boolean).join(" · ") : "";
  return (
    <div className="chat-attachment-hint" id="chat-attachment-hint" data-testid="attachment-capability">
      {supported ? (
        <>
          <span>{formats}</span>
          {capability.pdf === "text" && !reason && <span>{t("chatPage.attachments.extractionHint")}</span>}
          <span>{t("chatPage.attachments.limits", {
            count: capability.max_files,
            fileSize: formatAttachmentSize(capability.max_file_bytes),
            totalSize: formatAttachmentSize(capability.max_total_bytes),
          })}</span>
        </>
      ) : !reason ? t("chatPage.attachments.unavailable") : null}
      {reason && <span data-testid="attachment-capability-reason">{reason}</span>}
    </div>
  );
}
