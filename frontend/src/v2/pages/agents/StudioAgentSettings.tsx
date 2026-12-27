import Editor from "@monaco-editor/react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useNavigate, useSearchParams } from "react-router-dom";

import { useAgentPermissions } from "../../../lib/agent-admin";
import { studioKeyNames, studioRedeploySpec, type StudioSpec } from "../../../lib/agent-admin/studio";
import { type AgentForm, emptyAgentForm } from "../../../lib/agent-spec";
import { type AgentInfo, api, errorMessage } from "../../../lib/api";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Card, Field, FlowHeader, Spin } from "../../ui";
import { copyText } from "../observability/common";
import { NetworkSection } from "./NetworkSection";
import { withView } from "./agentsListParams";

/* the read-only viewer of AgentSource.tsx (`occurrencesHighlight` for its reason) */
const VIEWER_OPTIONS = {
  readOnly: true,
  domReadOnly: true,
  minimap: { enabled: false },
  automaticLayout: true,
  fontSize: 13,
  scrollBeyondLastLine: false,
  occurrencesHighlight: "off" as const,
  renderValidationDecorations: "off" as const,
};

/**
 * `?view=edit` of an agent built on the retired Strands Studio canvas: says that the flow
 * is fixed and where to continue, shows the stored code, and re-publishes that code
 * unchanged — with the settings the canvas never drew (network, provider keys).
 */
export function StudioAgentSettings({ agent }: { agent: AgentInfo }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const toast = useV2Toast();
  const [, setParams] = useSearchParams();
  const perms = useAgentPermissions();
  const spec = (agent.spec ?? {}) as StudioSpec;
  const storedProfile = spec.network && "profile_id" in spec.network ? spec.network.profile_id : "";
  const [form, setForm] = useState<AgentForm>(() => ({
    ...emptyAgentForm("zip_runtime"),
    networkProfileId: storedProfile,
    networkVpc: !!storedProfile,
  }));
  const [networkTouched, setNetworkTouched] = useState(false);
  const [keys, setKeys] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const unpicked = networkTouched && !!form.networkVpc && !form.networkProfileId;
  const code = spec.code ?? "";
  const back = () => setParams((prev) => withView(prev, "detail", agent.id));

  const redeploy = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.redeployAgent(
        agent.id,
        studioRedeploySpec(spec, { networkId: networkTouched ? form.networkProfileId : undefined, keys }),
      );
      toast("success", t("studioRetired.started", { name: agent.display_name || agent.name }));
      back();
    } catch (err) {
      setError(errorMessage(err));
      setBusy(false);
    }
  };

  const download = () => {
    const url = URL.createObjectURL(new Blob([code], { type: "text/x-python" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = `${agent.name}.py`;
    link.click();
    URL.revokeObjectURL(url);
  };

  return (
    <div data-testid="v2-studio-agent">
      <FlowHeader title={t("studioRetired.title", { name: agent.display_name || agent.name })} onBack={back} />
      <Alert tone="warn">
        <p style={{ margin: "0 0 6px" }}>{t("studioRetired.note")}</p>
        <p style={{ margin: "0 0 10px" }}>{t("studioRetired.forward")}</p>
        <span className="v2-row">
          <Button size="sm" onClick={() => setParams((prev) => withView(prev, "source", agent.id))} testId="v2-studio-source">
            {t("studioRetired.openCode")}
          </Button>
          <Button size="sm" onClick={() => navigate("/v2/agents?view=new&method=byoc")} testId="v2-studio-byoc">
            {t("studioRetired.openByoc")}
          </Button>
        </span>
      </Alert>

      {agent.status === "deploying" && <Alert>{t("studioRetired.deploying")}</Alert>}
      {perms.canEdit(agent) && (
        <>
          <NetworkSection
            form={form}
            set={(patch) => {
              setNetworkTouched(true);
              setForm((prev) => ({ ...prev, ...patch }));
            }}
          />
          <Card title={t("studioRetired.redeployTitle")} sub={t("studioRetired.redeploySub")} testId="v2-studio-redeploy">
            <div className="v2-form">
              {studioKeyNames(spec).map((name) => (
                <Field key={name} label={t("studioRetired.keyLabel", { name })} hint={t("studioRetired.keyHint")}>
                  <input
                    className="v2-input mono"
                    type="password"
                    autoComplete="off"
                    value={keys[name] ?? ""}
                    aria-label={t("studioRetired.keyLabel", { name })}
                    onChange={(e) => setKeys((prev) => ({ ...prev, [name]: e.target.value }))}
                    data-testid={`v2-studio-key-${name}`}
                  />
                </Field>
              ))}
              {error && <Alert tone="error">{error}</Alert>}
              <div className="v2-row">
                <Button
                  kind="primary"
                  disabled={busy || perms.locked || unpicked}
                  title={perms.lockTitle}
                  onClick={() => void redeploy()}
                  testId="v2-studio-redeploy-submit"
                >
                  {t("studioRetired.redeploy")}
                </Button>
              </div>
            </div>
          </Card>
        </>
      )}

      <Card
        title={t("studioRetired.codeTitle")}
        sub={t("studioRetired.codeSub")}
        testId="v2-studio-code"
        end={
          code ? (
            <span className="v2-row">
              <Button
                size="sm"
                onClick={() =>
                  copyText(code).then(
                    () => toast("success", t("v2.agents.source.copied")),
                    () => toast("error", t("v2.agents.source.copyFailed")),
                  )
                }
              >
                {t("studioRetired.copy")}
              </Button>
              <Button size="sm" onClick={download} testId="v2-studio-download">
                {t("studioRetired.download")}
              </Button>
            </span>
          ) : undefined
        }
      >
        {code ? (
          <div className="v2-source-editor">
            <Editor height="100%" theme="vs" language="python" value={code} loading={<Spin />} options={VIEWER_OPTIONS} />
          </div>
        ) : (
          <span className="v2-muted">{t("studioRetired.noCode")}</span>
        )}
      </Card>
    </div>
  );
}
