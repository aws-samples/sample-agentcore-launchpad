import type { TFunction } from "i18next";
import { useState } from "react";

import { useAdminLoad } from "./agent-admin/load";
import { api, type ExternalEntryState } from "./api";

/** One sentence per reason an agent does not answer outside callers, most telling first. */
export function entryReasons(t: TFunction, state: Pick<ExternalEntryState, "reasons" | "specialists" | "specialists_hidden">): string[] {
  return state.reasons.map((code) => {
    if (code !== "specialist") return t(`externalEntry.reason.${code}`, { defaultValue: t("externalEntry.reason.other") });
    const names = state.specialists.map((s) => s.display_name || s.name).join(t("externalEntry.nameSep"));
    if (!names) {
      return state.specialists_hidden > 0
        ? t("externalEntry.reason.specialistHidden", { count: state.specialists_hidden }) : t("externalEntry.missingNote");
    }
    const shown = t("externalEntry.reason.specialist", { names });
    return state.specialists_hidden > 0
      ? `${shown} ${t("externalEntry.reason.specialistMore", { count: state.specialists_hidden })}` : shown;
  });
}

/** The reasons in an administrator's list, without the names of other agents. */
export function entryReasonsShort(t: TFunction, reasons: string[]): string {
  return reasons.map((code) => t(code === "specialist" ? "externalEntry.reason.specialistShort" : `externalEntry.reason.${code}`, {
    defaultValue: t("externalEntry.reason.other"),
  })).reduce((text, next) => `${text}${text.endsWith("。") || !text ? "" : " "}${next}`, "");
}

/** The state, and an administrator's two decisions about it. */
export function useExternalEntry(agentId: string, refreshKey = "") {
  const load = useAdminLoad(() => api.externalEntry(agentId), `external-entry:${agentId}:${refreshKey}`);
  const [changed, setChanged] = useState<{ of: string; state: ExternalEntryState } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const of = `${agentId}:${refreshKey}`;
  const state = changed?.of === of ? changed.state : load.data;

  const decide = async (call: () => Promise<ExternalEntryState>) => {
    setBusy(true);
    setError(null);
    try {
      setChanged({ of, state: await call() });
      return true;
    } catch (err) {
      setError(err);
      // the page may show what the agent was before: read it again
      setChanged(null);
      load.reload();
      return false;
    } finally {
      setBusy(false);
    }
  };

  return {
    ...load,
    state,
    busy,
    actionError: error,
    clearError: () => setError(null),
    allow: (note: string) => decide(() => api.allowExternalEntry(agentId, state?.seen ?? "", note)),
    revoke: () => decide(() => api.revokeExternalEntry(agentId)),
  };
}
