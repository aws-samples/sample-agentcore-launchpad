import { ArrowRight } from "lucide-react";
import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { api, type InboxEntry, type InboxItem } from "../../../lib/api";
import { WorkspaceLink } from "../../../components/WorkspaceLink";
import { entryReasonsShort } from "../../../lib/external-entry";
import { useLoad } from "../../hooks";
import { Card, Spin, Tag, type TagTone } from "../../ui";
import { sampleLine } from "./common";

/**
 * T22 — the administrator's to-do list on the workbench.
 *
 * One place for everything waiting on a human: pending registrations, accounts about to
 * expire, workspaces that were never finished, failed jobs, promotions awaiting review,
 * agents nobody has evaluated. Every row is a link — an inbox whose items cannot be
 * acted on is just a wall of numbers — and failed work and releases to review are named one by one.
 * Notes (`info`) are listed but not in the count, and an `as_one` item counts once.
 *
 * Renders nothing for a non-administrator (the endpoint is ADMIN) and nothing when the
 * inbox is empty, so a quiet workspace does not carry an empty card.
 */

const TONE: Record<InboxItem["severity"], TagTone> = {
  action: "red",
  warn: "orange",
  info: "gray",
};

const SHOWN = 5;

/** The inbox is cross-project, its pages are not: `?project=` switches first. */
function entryHref(entry: InboxEntry): string {
  return entry.project ? `${entry.to}${entry.to.includes("?") ? "&" : "?"}project=${encodeURIComponent(entry.project.id)}` : entry.to;
}

/** An agent by its name; any other job by what it was doing. */
function entryName(t: TFunction, entry: InboxEntry): string {
  if (entry.name && ["deploy_agent", "agent_eni_release", "external_entry_paused"].includes(entry.type)) return entry.name;
  return t(`v2.inbox.job.${entry.type}`, { name: entry.name, target: entry.target?.name, defaultValue: t("v2.inbox.job.other") });
}

export function Inbox({ isAdmin, tick }: { isAdmin: boolean; tick: number }) {
  const { t } = useTranslation();
  const inbox = useLoad(
    () => (isAdmin ? api.inbox() : Promise.resolve(null)),
    `inbox:${isAdmin}:${tick}`,
  );
  if (!isAdmin) return null;
  if (inbox.loading) {
    return (
      <Card title={t("v2.inbox.title")}>
        <Spin />
      </Card>
    );
  }
  // A failed read is not worth an error card on the landing page: the modules it
  // points at surface their own problems.
  const items = inbox.data?.items ?? [];
  if (items.length === 0) return null;

  return (
    <Card
      title={t("v2.inbox.title")}
      sub={inbox.data?.total ? t("v2.inbox.sub", { count: inbox.data.total }) : t("v2.inbox.subNone")}
      testId="v2-inbox"
    >
      {items.map((item) => (
        <div key={item.key} className="v2-inbox-item" data-testid={`v2-inbox-${item.key}`}>
          <Tag tone={TONE[item.severity]}>{t(`v2.inbox.severity.${item.severity}`)}</Tag>
          <span>{t(`v2.inbox.item.${item.key}`, { count: item.count })}</span>
          {!item.entries?.length && item.sample.length > 0 && <span className="s">{sampleLine(t, item)}</span>}
          {/* each entry below carries its own link; this one is for those not shown */}
          {(!item.entries?.length || item.entries.length > SHOWN) && (
            <Link to={item.to} style={{ marginLeft: "auto", whiteSpace: "nowrap" }}>
              {t("v2.inbox.open")}
              <ArrowRight size={11} aria-hidden="true" />
            </Link>
          )}
          {!!item.entries?.length && (
            <ul>
              {item.entries.slice(0, SHOWN).map((entry) => (
                <li key={entry.id}>
                  <WorkspaceLink to={entryHref(entry)} workspace={entry.workspace} className="v2-link">{entryName(t, entry)}</WorkspaceLink>{" "}
                  {[entry.workspace && t("v2.inbox.fromWorkspace", { name: entry.workspace.name }), entry.reason ?? (entry.reasons && entryReasonsShort(t, entry.reasons))].filter(Boolean).join(" · ")}
                </li>
              ))}
              {item.entries.length > SHOWN && <li>{t("v2.inbox.more", { count: item.entries.length - SHOWN })}</li>}
            </ul>
          )}
        </div>
      ))}
    </Card>
  );
}
