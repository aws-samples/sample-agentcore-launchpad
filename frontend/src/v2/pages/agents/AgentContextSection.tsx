import { useTranslation } from "react-i18next";
import { Link } from "react-router-dom";

import { agentContextAdvanced, agentContextToolsFor } from "../../../lib/agent-spec";
import { listAgentContexts } from "../../../lib/api/awsContext";
import { useLoad } from "../../hooks";
import { Alert, Button, Card, Field, Select, Spin } from "../../ui";
import type { SectionProps } from "./wizardKit";

/**
 * AWS Context in the agent wizard: bind one Agent Context of the workspace's account
 * and region. The agent reads it with its own execution role (ADR 0003), so there is
 * no per-member authorization. An agent still on the legacy COA context layer sees
 * that binding with a one-way switch to an Agent Context (design Q22).
 */
export function AgentContextSection({ form, set }: Pick<SectionProps, "form" | "set">) {
  const { t } = useTranslation();
  const list = useLoad(() => listAgentContexts(), "wizard-agent-contexts");
  const choice = form.agentContext ?? null;
  const legacy = form.contextLayer?.namespaceId ? form.contextLayer : null;
  const rows = list.data?.agent_contexts ?? [];
  const options = [
    { value: "", label: t("v2.awsContext.wizard.none") },
    ...rows.map((row) => ({
      value: row.id,
      label: `${row.name} · ${row.id}`,
      disabled: row.status !== "ACTIVE" && row.id !== choice?.id,
    })),
  ];
  if (choice && !rows.some((row) => row.id === choice.id)) {
    options.push({ value: choice.id, label: `${choice.name || choice.id} · ${choice.id}`, disabled: false });
  }
  const advanced = agentContextAdvanced(choice);
  const pick = (id: string) => {
    if (!id) return set({ agentContext: null });
    const row = rows.find((r) => r.id === id);
    set({ agentContext: { id, name: row?.name ?? choice?.name ?? "", tools: choice?.tools ?? agentContextToolsFor(false) } });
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
          {choice && (
            <>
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
