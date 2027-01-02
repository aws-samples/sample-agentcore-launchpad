import { useTranslation } from "react-i18next";

import { useAuth } from "../auth/auth-context";
import type { ExternalEntryState } from "../lib/api";
import { entryReasons, useExternalEntry } from "../lib/external-entry";
import { parseTimestamp } from "../lib/timestamps";

const when = (iso: string | null, language: string) => parseTimestamp(iso)?.toLocaleString(language) ?? "—";

/** Why an agent does or does not answer outside callers, in words both consoles show. */
export function ExternalEntryFacts({ state }: { state: ExternalEntryState }) {
  const { t, i18n } = useTranslation();
  const { entries, live } = state;
  if (state.state === "open") {
    return <p style={{ margin: 0 }}>{t(state.specialists_allowed ? "externalEntry.openHandsOn" : "externalEntry.openText")}</p>;
  }
  const removed = state.specialists.filter((s) => s.removed).map((s) => s.display_name || s.name);
  return (
    <div data-testid="external-entry-facts" style={{ display: "grid", gap: 8 }}>
      <p style={{ margin: 0 }}>{t(state.state === "allowed" ? "externalEntry.allowedText" : "externalEntry.pausedText")}</p>
      <ul style={{ margin: 0, paddingInlineStart: 20 }}>
        {entryReasons(t, state).map((reason) => <li key={reason}>{reason}</li>)}
      </ul>
      {removed.length > 0 && (
        <p style={{ margin: 0 }} data-testid="external-entry-removed">
          {t("externalEntry.removedNote", { names: removed.join(t("externalEntry.nameSep")) })}
        </p>
      )}
      {!!state.specialists_missing && state.specialists.length + state.specialists_hidden > 0 && (
        <p style={{ margin: 0 }}>{t("externalEntry.missingNote")}</p>
      )}
      {live && (!live.confirmed || live.serves !== live.latest) && (
        <p style={{ margin: 0 }} data-testid="external-entry-live">
          {live.confirmed ? t("externalEntry.liveBehind", { serves: live.serves, latest: live.latest }) : t("externalEntry.liveUnconfirmed")}
        </p>
      )}
      {state.state === "paused" && state.ended && (
        <p style={{ margin: 0 }}>
          {state.ended.reason === "changed"
            ? t("externalEntry.endedChanged", { at: when(state.ended.at, i18n.language) })
            : t("externalEntry.endedRevoked", { at: when(state.ended.at, i18n.language), by: state.ended.by })}
        </p>
      )}
      {state.allowed && (
        <p style={{ margin: 0 }}>
          {t("externalEntry.allowedBy", { by: state.allowed.by, at: when(state.allowed.at, i18n.language) })}
          {state.allowed.note && ` ${t("externalEntry.note", { note: state.allowed.note })}`}
        </p>
      )}
      <p style={{ margin: 0 }}>
        {t(state.state === "paused" ? "externalEntry.entriesPaused" : "externalEntry.entries", {
          links: entries.share_links, channels: entries.channels, keys: entries.api_keys,
        })}
      </p>
      {state.secrets.length > 0 && (
        <p style={{ margin: 0 }} data-testid="external-entry-secrets">
          {t("externalEntry.secrets", { names: state.secrets.join(t("externalEntry.nameSep")) })}
        </p>
      )}
      {state.state === "paused" && (
        <p style={{ margin: 0 }}>
          {t(state.reasons.includes("old_template") ? "externalEntry.howRepublish"
            : live?.confirmed && live.serves !== live.latest ? "externalEntry.howLive"
            : removed.length > 0 || state.specialists_missing ? "externalEntry.howRemoved"
            : state.reasons.every((r) => r === "specialist") ? "externalEntry.howSpecialist" : "externalEntry.how")}
          {!state.can_allow && ` ${t("externalEntry.askAdmin")}`}
        </p>
      )}
    </div>
  );
}

/** What an administrator takes on by allowing it. */
export function AllowConsequences() {
  const { t } = useTranslation();
  return (
    <ul style={{ margin: 0, paddingInlineStart: 20, display: "grid", gap: 6 }}>
      {(["who", "what", "ends"] as const).map((k) => <li key={k}>{t(`externalEntry.allow.${k}`)}</li>)}
    </ul>
  );
}

/**
 * "Keep it allowed", next to a publish, for an administrator and an agent that is allowed
 * now. Anybody else sees nothing, and nothing is kept unless it is ticked.
 */
export function KeepExternalEntry({
  agentId, checked, onChange,
}: {
  agentId: string;
  checked: boolean;
  onChange: (next: boolean) => void;
}) {
  const { t } = useTranslation();
  const { isAdmin } = useAuth();
  const { state } = useExternalEntry(agentId);
  if (!isAdmin || state?.state !== "allowed" || !state.can_allow) return null;
  return (
    <label style={{ display: "flex", gap: 8, alignItems: "flex-start", margin: "12px 0" }} data-testid="keep-external-entry">
      <input type="checkbox" style={{ marginTop: 4 }} checked={checked} onChange={(e) => onChange(e.target.checked)} />
      <span>
        {t("externalEntry.keep")}
        <br />
        <small>{t("externalEntry.keepHint")}</small>
      </span>
    </label>
  );
}
