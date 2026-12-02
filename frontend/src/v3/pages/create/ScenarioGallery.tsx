import { useTranslation } from "react-i18next";

import type { AgentTemplateInfo } from "../../../lib/api";
import { Chip } from "../../ui";
import { BLANK } from "./chooser";

/** The launch page's "Start from" radio group: every template the backend serves (no
 *  allow-list), plus a blank start when the catalogue has none. */
export function ScenarioGallery({
  rows,
  pick,
  busy,
  onChoose,
}: {
  rows: AgentTemplateInfo[];
  pick: string;
  busy: boolean;
  onChoose: (key: string) => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="v3-scenarios" role="radiogroup" aria-label={t("v3.create.startFrom")}
      onKeyDown={(e) => {
        if (!["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp", "Home", "End"].includes(e.key)) return;
        const options = [...e.currentTarget.querySelectorAll<HTMLButtonElement>('[role="radio"]')];
        const index = options.indexOf(e.target as HTMLButtonElement);
        if (index < 0 || busy) return;
        e.preventDefault();
        const next = e.key === "Home" ? 0 : e.key === "End" ? options.length - 1 :
          (index + (e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : -1) + options.length) % options.length;
        options[next].focus();
        options[next].click();
      }}>
      {rows.map((r) => (
        <button key={r.key} type="button" role="radio" aria-checked={pick === r.key} tabIndex={pick === r.key ? 0 : -1} disabled={busy}
          className={pick === r.key ? "v3-scenario on" : "v3-scenario"} onClick={() => onChoose(r.key)}
          data-testid={`v3-scenario-${r.key}`}>
          <b>{t(r.label_key)}</b>
          <small>{t(r.description_key)}</small>
          <span className="tags">
            {r.method !== "harness" && <Chip>{t("v3.create.strands")}</Chip>}
            {r.knowledge === "required" && <Chip s="info">{t("templates.needsDocs")}</Chip>}
            {r.guardrail && <Chip s="ok">{t("templates.piiOn")}</Chip>}
          </span>
        </button>
      ))}
      {/* the catalogue carries its own blank start; older backends may not */}
      {!rows.some((r) => r.key === BLANK) && (
        <button type="button" role="radio" aria-checked={pick === BLANK} tabIndex={pick === BLANK ? 0 : -1} disabled={busy}
          className={pick === BLANK ? "v3-scenario on" : "v3-scenario"} onClick={() => onChoose(BLANK)}>
          <b>{t("v3.create.blank")}</b>
          <small>{t("v3.create.blankSub")}</small>
        </button>
      )}
    </div>
  );
}
