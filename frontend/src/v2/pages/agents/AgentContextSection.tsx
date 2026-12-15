import { useState } from "react";
import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { agentContextAdvanced, agentContextToolsFor } from "../../../lib/agent-spec";
import { errorMessage } from "../../../lib/api";
import { listAgentContexts, testContextGateway } from "../../../lib/api/awsContext";
import { useLoad } from "../../hooks";
import { Alert, Button, Card, Field, Select, Spin } from "../../ui";
import type { SectionProps } from "./wizardKit";
import { ContextTools } from "../awsContext/ContextGateway";

function CheckGateway({ id, projectId }: { id: string; projectId: string | null }) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  async function check() {
    setBusy(true);
    setResult(null);
    try {
      const info = await testContextGateway(id, projectId);
      setResult({ ok: true, text: t("v2.awsContext.gateway.checked", { count: info.tools.length }) });
    } catch (e) {
      setResult({ ok: false, text: errorMessage(e) });
    } finally {
      setBusy(false);
    }
  }
  return <div>
    <Button size="sm" onClick={() => void check()} disabled={busy} testId="context-wizard-test">
      {t(busy ? "v2.awsContext.gateway.working" : "v2.awsContext.gateway.validate")}
    </Button>
    {result && <Alert tone={result.ok ? "success" : "error"}>{result.text}</Alert>}
  </div>;
}

export function AgentContextSection({ form, set, projectId }: Pick<SectionProps, "form" | "set"> & { projectId: string | null }) {
  const { t } = useTranslation();
  const list = useLoad(() => listAgentContexts(projectId), "wizard-agent-contexts");
  const choice = form.agentContext ?? null;
  const legacy = form.contextLayer?.namespaceId ? form.contextLayer : null;
  const rows = list.data?.agent_contexts ?? [];
  const gw = rows.find((row) => row.id === choice?.id)?.gateway;
  const routed = choice?.via === "gateway" || (!!gw && choice?.via !== "direct");
  const ready = !!gw?.verified && !gw.disabled && !gw.require_user && gw.visibility !== "admins";
  const base = "v2.awsContext.gateway";
  const options = [
    { value: "", label: t("v2.awsContext.wizard.none") },
    ...rows.map((row) => ({
      value: row.id,
      label: `${row.name} · ${row.id}`,
      disabled: row.id !== choice?.id && (row.status !== "ACTIVE" || !!(row.gateway &&
        (!row.gateway.verified || row.gateway.require_user || row.gateway.disabled || row.gateway.visibility === "admins"))),
    })),
  ];
  if (choice && !rows.some((row) => row.id === choice.id)) {
    options.push({ value: choice.id, label: `${choice.name || choice.id} · ${choice.id}`, disabled: false });
  }
  const advanced = agentContextAdvanced(choice);
  const pick = (id: string) => {
    if (!id) return set({ agentContext: null });
    const row = rows.find((r) => r.id === id);
    set({ agentContext: { id, name: row?.name ?? choice?.name ?? "",
      via: row?.gateway ? "gateway" : undefined,
      tools: row?.gateway ? [row.gateway.tools[0]] : agentContextToolsFor(false) } });
  };

  return (
    <Card title={t("v2.awsContext.wizard.title")} sub={t("v2.awsContext.wizard.sub")} testId="v2-agent-aws-context">
      {legacy ? (
        <div className="v2-form">
          <Alert tone="warn">
            {t("v2.awsContext.wizard.legacy", { name: legacy.namespaceName || legacy.namespaceId })}
          </Alert>
          <div className="v2-row">
            <Button size="sm" onClick={() => set({ contextLayer: null })} testId="v2-agent-aws-context-switch">
              {t("v2.awsContext.wizard.switch")}
            </Button>
          </div>
        </div>
      ) : (
        <div className="v2-form">
          <Field label={t("v2.awsContext.wizard.pick")} hint={t("v2.awsContext.wizard.pickHint", { region: list.data?.region ?? "" })}>
            {list.loading && !list.data ? (
              <Spin />
            ) : (
              <Select
                ariaLabel={t("v2.awsContext.wizard.pick")}
                value={choice?.id ?? ""}
                options={options}
                onChange={pick}
                testId="v2-agent-aws-context-pick"
              />
            )}
          </Field>
          {list.error && <Alert tone="error">{list.error}</Alert>}
          {list.data && rows.length === 0 && (
            <Alert>
              {t("v2.awsContext.wizard.empty")} <Link to="/v2/aws-context">{t("v2.awsContext.title")}</Link>
            </Alert>
          )}
          {choice && <Field label={t(base + ".identity")} hint={t(base + ".userPending")}>
            <Select value="agent" disabled onChange={() => undefined}
              options={[{ value: "agent", label: t(base + ".agent") },
                { value: "user", label: t(base + ".user"), disabled: true }]} />
          </Field>}
          {choice && list.data && routed && <>
            {ready && gw ? <>
              <Alert tone="success">{t(base + ".verified")} · {gw.gateway_id}</Alert>
              <CheckGateway key={choice.id} id={choice.id} projectId={projectId} />
              <ContextTools approved={gw.tools} selected={choice.tools.filter((tool) => gw.tools.includes(tool))}
                onChange={(tools) => set({ agentContext: { ...choice, via: "gateway", tools } })} />
              {choice.tools.some((tool) => !gw.tools.includes(tool)) && <Alert tone="warn" action={
                <Button size="sm" onClick={() => pick(choice.id)}>{t(base + ".resetTools")}</Button>
              }>{t(base + ".reselect")}</Alert>}
            </> : <Alert tone="warn">{t(base + ".unavailable")}</Alert>}
          </>}
          {choice && list.data && !routed && (
            <>
              {ready && gw && <Alert action={<Button size="sm" onClick={() =>
                set({ agentContext: { ...choice, via: "gateway", tools: [gw.tools[0]] } })}>
                {t(base + ".migrate")}</Button>}>{t(base + ".existing")}</Alert>}
              <Field label={t("v2.awsContext.wizard.tools")} hint={t("v2.awsContext.wizard.toolsHint")}>
                <label className="v2-check">
                  <input
                    type="checkbox"
                    checked={advanced}
                    onChange={(e) => set({ agentContext: { ...choice, tools: agentContextToolsFor(e.target.checked) } })}
                    data-testid="v2-agent-aws-context-advanced"
                  />
                  {t("v2.awsContext.wizard.advanced")}
                </label>
                <div className="v2-muted mono" data-testid="v2-agent-aws-context-tools">
                  {choice.tools.join(" · ")}
                </div>
              </Field>
              <Alert>{t(`v2.awsContext.wizard.note.${form.method}`, { defaultValue: t("v2.awsContext.wizard.note.harness") })}</Alert>
            </>
          )}
        </div>
      )}
    </Card>
  );
}
