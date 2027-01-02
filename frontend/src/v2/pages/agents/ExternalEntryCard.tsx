import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import { AllowConsequences, ExternalEntryFacts } from "../../../components/ExternalEntryFacts";
import { errorMessage } from "../../../lib/api";
import { useExternalEntry } from "../../../lib/external-entry";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Card, Confirm, Field, Spin, Tag } from "../../ui";

const TONE = { open: "green", allowed: "orange", paused: "red" } as const;

/** Whether share links, chat channels and `/v1` reach this agent, and an administrator's say. */
export function ExternalEntryCard({ agentId, agentName, refreshKey }: {
  agentId: string;
  agentName: string;
  /** changes whenever the agent is published */
  refreshKey: string;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const focus = useSearchParams()[0].get("focus") === "external-entry";
  const entry = useExternalEntry(agentId, refreshKey);
  const { state } = entry;
  const [asking, setAsking] = useState<"allow" | "revoke" | null>(null);
  const [note, setNote] = useState("");
  const ref = useRef<HTMLDivElement>(null);
  const ready = !!state;
  useEffect(() => {
    if (ready && focus) ref.current?.scrollIntoView({ block: "start" });
  }, [ready, focus]);

  const confirm = async () => {
    const done = asking === "allow" ? await entry.allow(note) : await entry.revoke();
    if (done) toast("success", t(asking === "allow" ? "externalEntry.allowDone" : "externalEntry.revokeDone"));
    setAsking(null);
    setNote("");
  };

  return (
    <div ref={ref} id="external-entry">
      <Card
        title={<>{t("externalEntry.title")} {state && <Tag tone={TONE[state.state]}>{t(`externalEntry.state.${state.state}`)}</Tag>}</>}
        sub={t("externalEntry.sub")}
        end={state?.can_allow && state.state === "paused" ? (
          <Button size="sm" disabled={state.reasons.includes("not_deployed")} onClick={() => setAsking("allow")} testId="v2-external-entry-allow">
            {t("externalEntry.allowAction")}
          </Button>
        ) : state?.can_allow && state.state === "allowed" ? (
          <Button size="sm" kind="danger" onClick={() => setAsking("revoke")} testId="v2-external-entry-revoke">
            {t("externalEntry.revokeAction")}
          </Button>
        ) : undefined}
        testId="v2-external-entry"
      >
        {entry.error ? <Alert tone="warn">{entry.error}</Alert> : !state ? <Spin /> : <ExternalEntryFacts state={state} />}
        {entry.actionError != null && <Alert tone="error">{errorMessage(entry.actionError)}</Alert>}
      </Card>
      <Confirm
        open={asking !== null}
        title={t(asking === "revoke" ? "externalEntry.revokeTitle" : "externalEntry.allowTitle", { name: agentName })}
        danger={asking === "allow"}
        busy={entry.busy}
        confirmLabel={t(asking === "revoke" ? "externalEntry.revokeConfirm" : "externalEntry.allowConfirm")}
        body={asking === "revoke" ? t("externalEntry.revokeBody") : (
          <div className="v2-stack">
            <AllowConsequences />
            <Field label={t("externalEntry.noteLabel")}>
              <input className="v2-input" value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} />
            </Field>
          </div>
        )}
        onConfirm={() => void confirm()}
        onClose={() => setAsking(null)}
      />
    </div>
  );
}
