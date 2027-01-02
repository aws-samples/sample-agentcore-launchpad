import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { Lamp } from "../../ui";
import type { HomeState, Note } from "./todo";

const NAMED = 3;

/** What is under way or worth knowing. Quiet, under the list, and in no count: a deploy
 *  in progress, an agent nobody evaluated, interfaces a deleted agent left behind. */
export function HomeNotes({ home }: { home: Pick<HomeState, "notes"> }) {
  const { t } = useTranslation();
  if (home.notes.length === 0) return null;
  const moving = (note: Note) => note.kind === "deploying" || note.of === "workspaces_bootstrapping";
  return (
    <ul className="v3-home-notes" aria-label={t("v3.home.notes")} data-testid="v3-home-notes">
      {home.notes.map((note) => {
        const names = note.names ?? [];
        return (
          <li key={note.key} data-kind={note.of ?? note.kind}>
            <Lamp s={moving(note) ? "wait" : "off"} live={moving(note)} />
            {note.kind === "deploying" ? (
              <span>
                {t("v3.home.note.deploying", { count: note.count })}{t("v3.home.colon")}
                {names.slice(0, NAMED).map((n, i) => (
                  <span key={n.to}>{i > 0 && t("v3.home.listSep")}<Link to={n.to} className="v3-inline-link">{n.name}</Link></span>
                ))}
                {names.length > NAMED && <>{t("v3.home.listSep")}<Link to={note.to} className="v3-inline-link">{t("v3.home.more", { count: names.length - NAMED })}</Link></>}
              </span>
            ) : note.kind === "leftover" ? (
              <span>
                {t("v3.home.note.leftover", { name: names[0]?.name, count: note.resources?.length ?? 0, ids: (note.resources ?? []).join(t("v3.home.listSep")) })}{" "}
                <Link to={note.to} className="v3-inline-link">{t("v3.home.note.leftoverAct")}</Link>
              </span>
            ) : (
              <span>
                {t(`v2.inbox.item.${note.of}`, { count: note.count, defaultValue: t("v3.home.note.other", { count: note.count }) })}{" "}
                <Link to={note.to} className="v3-inline-link">{t(note.of === "agents_unevaluated" ? "v3.home.note.evaluate" : "v2.inbox.open")}</Link>
              </span>
            )}
          </li>
        );
      })}
    </ul>
  );
}
