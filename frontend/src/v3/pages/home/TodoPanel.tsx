import { ArrowRight, CheckCircle2, ChevronDown, CircleHelp } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { TFunction } from "i18next";
import { Link } from "react-router-dom";

import { WorkspaceLink } from "../../../components/WorkspaceLink";
import { sampleLine } from "../../../v2/pages/home/common";
import { ago } from "../../format";
import { Lamp, Notice, Panel } from "../../ui";
import { entryReasonsShort } from "../../../lib/external-entry";
import { type HomeState, sourceNames, type TodoRow } from "./todo";

const SHOWN = 5;

/** What the row is about, as a sentence. */
function rowTitle(t: TFunction, row: TodoRow): string {
  if (row.item) return t(`v2.inbox.item.${row.of}`, { count: row.item.count, defaultValue: t("v3.home.todo.other", { count: row.item.count }) });
  if (row.kind === "job") return t(`v2.inbox.job.${row.of}`, { name: row.name, ...row.params, defaultValue: t("v2.inbox.job.other") });
  return t(`v3.home.todo.${row.kind}`, { name: row.name, ...row.params });
}

function rowDetail(t: TFunction, row: TodoRow): string {
  const own = row.kind === "error_rate" || row.kind === "quality_low" ? t(`v3.home.todo.${row.kind}Detail`, row.params)
    : row.reasons ? entryReasonsShort(t, row.reasons) : row.item ? sampleLine(t, row.item) : row.detail;
  return [row.workspace && t("v2.inbox.fromWorkspace", { name: row.workspace.name }), row.project, own].filter(Boolean).join(" · ");
}

function rowAction(t: TFunction, row: TodoRow): string {
  return row.kind === "inbox" || row.kind === "job" ? t("v2.inbox.open") : t(`v3.home.act.${row.kind}`);
}

/**
 * The one list of what someone has to handle, right under the headline, most urgent first
 * (`readHome`). Nothing to handle folds it to a line — which says so only when every source
 * answered; one that did not is named, with a retry.
 */
export function TodoPanel({ home, onRetry }: { home: HomeState; onRetry: () => void }) {
  const { t } = useTranslation();
  const [all, setAll] = useState(false);
  const { todo, count, missing, pending } = home;
  // in things, like the headline: a folded row may stand for several
  const rest = todo.slice(SHOWN).reduce((n, row) => n + row.count, 0);
  return (
    <div className="v3-home-todo-wrap" data-testid="v3-home-todo" data-count={count}>
      {missing.length > 0 && (
        <Notice s="wait">
          {t("v3.home.missing", { list: sourceNames(t, missing, home.unreadReleases) })}{" "}
          {missing.includes("releases") && <><Link to="/v3/gate" className="v3-inline-link">{t("v3.agent.openGate")}</Link>{" "}</>}
          <button type="button" className="v3-inline-link" onClick={onRetry}>{t("v3.ux.retry")}</button>
        </Notice>
      )}
      {todo.length === 0 ? (
        missing.length === 0 && (
          <div className="v3-home-clear" role="status">
            {pending.length > 0 ? <CircleHelp size={16} aria-hidden="true" /> : <CheckCircle2 size={16} className="ok" aria-hidden="true" />}
            {pending.length > 0 ? t("v3.home.stillChecking", { list: sourceNames(t, pending) }) : t("v3.home.clear", { list: sourceNames(t, home.checked) })}
          </div>
        )
      ) : (
        <Panel title={t("v3.home.queue")} end={<span className="mono">{count}</span>} flush signal={todo.some((r) => r.signal === "act") ? "act" : "wait"}>
          <ul className="v3-home-todo" id="v3-home-todo-rows">
            {(all ? todo : todo.slice(0, SHOWN)).map((row) => {
              const detail = rowDetail(t, row);
              return (
                <li key={row.key} data-testid="v3-todo-row" data-kind={row.of ?? row.kind}>
                  <Lamp s={row.signal} title={t(`v3.home.urgency.${row.signal === "act" ? "act" : "wait"}`)} />
                  <div className="what">
                    <b>{rowTitle(t, row)}</b>
                    {detail && <small>{detail}</small>}
                  </div>
                  {row.at && <time dateTime={row.at}>{ago(row.at)}</time>}
                  <WorkspaceLink to={row.to} workspace={row.workspace} className="v3-btn sm">{rowAction(t, row)} <ArrowRight size={13} aria-hidden="true" /></WorkspaceLink>
                </li>
              );
            })}
          </ul>
          {rest > 0 && (
            <button type="button" className="v3-home-more" aria-expanded={all} aria-controls="v3-home-todo-rows" onClick={() => setAll(!all)}>
              {all ? t("v3.home.less") : t("v3.home.more", { count: rest })} <ChevronDown size={14} aria-hidden="true" />
            </button>
          )}
        </Panel>
      )}
    </div>
  );
}
