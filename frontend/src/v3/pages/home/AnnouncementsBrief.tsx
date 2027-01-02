import "../announcements.css";

import { ArrowRight, ChevronDown, ExternalLink, Megaphone } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import type { AnnouncementPage, PublicAnnouncement } from "../../../lib/api";
import { announcementLink } from "../../../lib/announcements";
import { parseTimestamp } from "../../../lib/timestamps";
import { readSeenAt, writeSeenAt } from "../../../v2/pages/home/common";
import { Chip } from "../../ui";

/** How readers see a notice: text only, no HTML or Markdown; only the validated link is clickable. */
function Body({ row }: { row: PublicAnnouncement }) {
  const { t } = useTranslation();
  const link = row.link_url ? announcementLink(row.link_url.trim()) : null;
  const label = row.link_label?.trim();
  return (
    <>
      {row.body.trim() && <p>{row.body.trim()}</p>}
      {link && row.link_url && label && (
        <a
          href={row.link_url.trim()}
          target={link === "external" ? "_blank" : undefined}
          rel={link === "external" ? "noopener noreferrer" : undefined}
        >
          {label}
          {link === "external" ? (
            <>
              <ExternalLink size={13} aria-hidden="true" />
              <span className="sr">{t("announcements.newTab")}</span>
            </>
          ) : (
            <ArrowRight size={13} aria-hidden="true" />
          )}
        </a>
      )}
    </>
  );
}

/**
 * Installation-wide notices on the Command center, one line until opened: the newest one's
 * title, then its text and a few earlier ones that open in place. Notices published since
 * this browser last opened the line carry "New" (the same marker V2 keeps). Renders nothing
 * until loaded, on a failed read, or when nothing is published. Administrators get the way
 * to manage them.
 */
export function AnnouncementsBrief({ page, isAdmin }: { page: AnnouncementPage<PublicAnnouncement> | null; isAdmin: boolean }) {
  const { t, i18n } = useTranslation();
  // captured once per mount, so marking the line seen keeps the markers on screen now
  const [seenAt] = useState(readSeenAt);
  const rows = page?.announcements ?? [];
  if (rows.length === 0) return null;
  const fmt = (iso: string) =>
    parseTimestamp(iso)?.toLocaleDateString(i18n.language, { year: "numeric", month: "short", day: "numeric" }) ?? "—";
  const isNew = (row: PublicAnnouncement) => seenAt !== null && row.published_at > seenAt;
  const [featured, ...earlier] = rows;
  return (
    <details className="v3-home-news" data-testid="v3-home-announcements"
      onToggle={(e) => e.target === e.currentTarget && e.currentTarget.open && writeSeenAt(featured.published_at)}>
      <summary>
        <Megaphone size={15} aria-hidden="true" />
        <span className="label">{t("v2.home.board.title")}</span>
        <span className="title">{featured.title}</span>
        {rows.some(isNew) && <Chip s="info">{t("v2.home.board.new")}</Chip>}
        <time dateTime={featured.published_at}>{fmt(featured.published_at)}</time>
        <ChevronDown size={14} className="chev" aria-hidden="true" />
      </summary>
      <div className="v3-home-news-body">
        <div className="v3-ann-preview" data-testid={`v3-announcement-${featured.id}`}>
          <h3>{featured.title}</h3>
          <Body row={featured} />
        </div>
        {earlier.map((row) => (
          <details key={row.id} className="v3-home-ann" data-testid={`v3-announcement-${row.id}`}>
            <summary>
              <time dateTime={row.published_at}>{fmt(row.published_at)}</time>
              <span className="title">{row.title}</span>
              {isNew(row) && <Chip s="info">{t("v2.home.board.new")}</Chip>}
            </summary>
            <div className="v3-ann-preview"><Body row={row} /></div>
          </details>
        ))}
        {isAdmin && (
          <Link to="/v3/announcements" className="v3-btn ghost sm">{t("v2.home.board.manage")} <ArrowRight size={13} aria-hidden="true" /></Link>
        )}
      </div>
    </details>
  );
}
