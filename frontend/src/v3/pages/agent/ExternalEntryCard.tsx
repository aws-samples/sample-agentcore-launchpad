import { useState } from "react";
import { useTranslation } from "react-i18next";

import { AllowConsequences, ExternalEntryFacts } from "../../../components/ExternalEntryFacts";
import { errorMessage } from "../../../lib/api";
import { useExternalEntry } from "../../../lib/external-entry";
import { useToast } from "../../hooks";
import { Btn, Chip, Confirm, Notice, Panel, Skeleton } from "../../ui";

const SIGNAL = { open: "ok", allowed: "wait", paused: "act" } as const;

/** Whether share links, chat channels and `/v1` reach this agent, and an administrator's say. */
export function ExternalEntryCard({ agentId, agentName, refreshKey }: {
  agentId: string;
  agentName: string;
  /** changes whenever the agent is published */
  refreshKey: string;
}) {
  const { t } = useTranslation();
  const toast = useToast();
  const entry = useExternalEntry(agentId, refreshKey);
  const { state } = entry;
  const [asking, setAsking] = useState<"allow" | "revoke" | null>(null);
  const [note, setNote] = useState("");

  const confirm = async () => {
    const done = asking === "allow" ? await entry.allow(note) : await entry.revoke();
    if (done) toast("ok", t(asking === "allow" ? "externalEntry.allowDone" : "externalEntry.revokeDone"));
    setAsking(null);
    setNote("");
  };

  return (
    <div id="external-entry" data-testid="v3-external-entry">
      <Panel
        title={<>{t("externalEntry.title")} {state && <Chip s={SIGNAL[state.state]}>{t(`externalEntry.state.${state.state}`)}</Chip>}</>}
        end={state?.can_allow && state.state === "paused" ? (
          <Btn size="sm" disabled={state.reasons.includes("not_deployed")} disabledReason={t("externalEntry.reason.not_deployed")}
            onClick={() => setAsking("allow")} data-testid="v3-external-entry-allow">{t("externalEntry.allowAction")}</Btn>
        ) : state?.can_allow && state.state === "allowed" ? (
          <Btn size="sm" kind="danger" onClick={() => setAsking("revoke")} data-testid="v3-external-entry-revoke">
            {t("externalEntry.revokeAction")}
          </Btn>
        ) : undefined}
      >
        <p className="v3-hint" style={{ marginTop: 0 }}>{t("externalEntry.sub")}</p>
        {entry.error ? <Notice s="wait">{entry.error}</Notice> : !state ? <Skeleton rows={2} /> : <ExternalEntryFacts state={state} />}
        {entry.actionError != null && <Notice s="act">{errorMessage(entry.actionError)}</Notice>}
      </Panel>
      {asking && (
        <Confirm
          title={t(asking === "revoke" ? "externalEntry.revokeTitle" : "externalEntry.allowTitle", { name: agentName })}
          danger={asking === "allow"}
          busy={entry.busy}
          confirmLabel={t(asking === "revoke" ? "externalEntry.revokeConfirm" : "externalEntry.allowConfirm")}
          cancelLabel={t("v3.common.cancel")}
          onConfirm={() => void confirm()}
          onCancel={() => setAsking(null)}
        >
          {asking === "revoke" ? t("externalEntry.revokeBody") : (
            <>
              <AllowConsequences />
              <label className="v3-field" style={{ marginTop: 14 }}>
                <span>{t("externalEntry.noteLabel")}</span>
                <input className="v3-input" value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} />
              </label>
            </>
          )}
        </Confirm>
      )}
    </div>
  );
}
