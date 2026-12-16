import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { type AgentForm, emptyAgentForm } from "../../../lib/agent-spec";
import { api } from "../../../lib/api";
import { listAgentContexts } from "../../../lib/api/awsContext";
import { matchesRecipe, recipeText, refundForm } from "../../../lib/refund-workshop";
import { useLoad } from "../../hooks";
import { Alert, Button, Card, Field } from "../../ui";

type Props = {
  form: AgentForm;
  setForm: (form: AgentForm) => void;
  projectId: string;
  editing: boolean;
};

export function RefundWorkshopCard({ form, setForm, projectId, editing }: Props) {
  const { t } = useTranslation();
  const { data, error, reload } = useLoad(() => api.refundWorkshop(projectId), "refund-lab-" + projectId);
  const file = useRef<HTMLInputElement>(null);
  const [status, setStatus] = useState<"invalid" | "loaded" | null>(null);
  const key = "v2.agents.wizard.refund";
  if (!data?.enabled) {
    return form.refundWorkshop || error ? <Alert>
      {t(key + ".unavailable")}
      {error && <Button onClick={reload}>{t("common.retry")}</Button>}
      {form.refundWorkshop && !editing && <Button onClick={() => setForm(emptyAgentForm("zip_runtime"))}>{t(key + ".leave")}</Button>}
    </Alert> : null;
  }
  const selected = form.refundWorkshop && (editing || form.refundProject === projectId);
  const apply = () => {
    setStatus(null);
    setForm(refundForm(data, projectId));
  };
  const load = async (input: File) => {
    if (!(await matchesRecipe(input, data).catch(() => false))) {
      setStatus("invalid");
      return;
    }
    apply();
    setStatus("loaded");
  };
  const save = () => {
    const link = document.createElement("a");
    link.href = URL.createObjectURL(new Blob([recipeText(data)], { type: "application/json" }));
    link.download = "refund-recipe.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  };
  return (
    <Card title={t(key + ".title")} sub={t(key + ".hint")} testId="refund-card">
      <div className="v2-form">
        <div className="v2-row">
          {!editing && (selected
            ? <Button testId="refund-leave" onClick={() => { setStatus(null); setForm(emptyAgentForm("zip_runtime")); }}>{t(key + ".leave")}</Button>
            : <Button kind="primary" testId="refund-apply" onClick={apply}>{t(key + ".use")}</Button>)}
          {!editing && <>
            <input type="file" accept=".json" ref={file} hidden data-testid="refund-input"
              onChange={(e) => {
                const f = e.target.files?.[0];
                e.target.value = "";
                if (f) void load(f);
              }} />
            <Button testId="refund-import" onClick={() => file.current?.click()}>{t(key + ".import")}</Button>
          </>}
          {selected && <Button testId="refund-export" onClick={save}>{t(key + ".export")}</Button>}
        </div>
        {status && <Alert tone={status === "loaded" ? "success" : "error"}>{t(key + "." + status)}</Alert>}
        {selected && <>
          <div><b>{form.name}</b> · Strands Harness · {form.modelId}</div>
          <div className="v2-muted">AgenticRetrieveStream · check_private_sample · refund</div>
          <label className="v2-check">
            <input type="checkbox" data-testid="refund-agent-identity"
              checked={!!form.refundAgentIdentity}
              onChange={(event) => setForm({
                ...form, refundAgentIdentity: event.target.checked, agentContext: null,
              })} />
            {t(key + ".identity")}
          </label>
          <ContextField projectId={projectId} form={form} setForm={setForm} />
          <Field label={t(key + ".prompt")}>
            <p>{form.systemPrompt}</p>
          </Field>
        </>}
      </div>
    </Card>
  );
}

function ContextField({ projectId, form, setForm }: Omit<Props, "editing">) {
  const { t } = useTranslation();
  const { data, error, reload } = useLoad(() => listAgentContexts(projectId), "refund-context-" + projectId);
  const options = (data?.agent_contexts ?? []).filter((c) => c.status === "ACTIVE" && !c.gateway);
  return (
    <Field label={t("v2.agents.wizard.refund.context")}>
      <select className="v2-input" aria-label={t("v2.agents.wizard.refund.context")}
        data-testid="refund-context" disabled={!form.refundAgentIdentity} value={form.agentContext?.id ?? ""}
        onChange={(event) => {
          const c = options.find((x) => x.id === event.target.value);
          setForm({ ...form, agentContext: c ? {
            id: c.id, name: c.name, via: "direct", tools: ["AgenticRetrieveStream"],
          } : null });
        }}>
        <option value="">{t("v2.agents.wizard.refund.choose")}</option>
        {options.map((o) => <option key={o.id} value={o.id}>{o.name}</option>)}
      </select>
      {error && <Alert>{t("v2.agents.wizard.refund.unavailable")}
        <Button onClick={reload}>{t("common.retry")}</Button>
      </Alert>}
    </Field>
  );
}
