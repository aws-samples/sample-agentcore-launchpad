import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  api,
  type GovernanceGatewayAction,
  type GovernancePolicyTestIdentity,
  type GovernancePolicyTestOutcome,
  type GovernancePolicyTestResult,
} from "../../../lib/api";
import {
  governanceError,
  parseArgumentsObject,
  POLICY_TEST_IDENTITIES,
  preferredTestAction,
  requiredSchemaFields,
  sortTestActions,
} from "../../../lib/governance";
import { GUARDRAIL_OUTCOME_TONE } from "../../../lib/guardrails";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Card, Descriptions, Field, Select, Tag, type TagTone } from "../../ui";

// ERROR is a non-decision (never recorded), so it must not share DENY's tone.
const OUTCOME_TONE: Record<GovernancePolicyTestOutcome, TagTone> = { ALLOW: "green", DENY: "red", ERROR: "orange" };

/** A real tools/call through the configured Launchpad Gateway as a demo identity. */
export function PolicyTestCard({ actions, onAttachEngine }: { actions: GovernanceGatewayAction[]; onAttachEngine?: () => void }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const ordered = useMemo(() => sortTestActions(actions), [actions]);
  const [identity, setIdentity] = useState<GovernancePolicyTestIdentity>("demo");
  const [selectedTool, setSelectedTool] = useState(() => preferredTestAction(actions));
  const [argumentsText, setArgumentsText] = useState("{}");
  const [result, setResult] = useState<GovernancePolicyTestResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const tool = ordered.some((action) => action.name === selectedTool) ? selectedTool : preferredTestAction(ordered);
  const required = requiredSchemaFields(ordered.find((action) => action.name === tool));

  const run = async () => {
    if (!tool || running) return;
    const args = parseArgumentsObject(argumentsText);
    if (args === null) {
      const message = t("governance.policyTest.argumentsInvalid");
      setError(message);
      toast("error", message);
      return;
    }
    setRunning(true);
    setError(null);
    setResult(null);
    try {
      setResult(await api.runGovernancePolicyTest({ username: identity, tool, arguments: args }));
    } catch (requestError) {
      const message = governanceError(requestError);
      setError(message);
      toast("error", message);
    } finally {
      setRunning(false);
    }
  };

  return (
    <Card
      title={t("v2.governance.policyTest")}
      sub={t("governance.policyTest.source")}
      end={
        <Button kind="primary" size="sm" disabled={running || !tool} onClick={() => void run()} testId="v2-governance-policy-test-run">
          {running ? t("v2.governance.testRunning") : t("v2.governance.runTest")}
        </Button>
      }
      testId="v2-governance-policy-test"
    >
      <div className="v2-form cols-2">
        <Field label={t("v2.governance.testIdentity")}>
          <Select
            value={identity}
            disabled={running}
            options={POLICY_TEST_IDENTITIES.map((option) => ({ value: option.value, label: option.label }))}
            onChange={(v) => setIdentity(v as GovernancePolicyTestIdentity)}
          />
        </Field>
        <Field label={t("v2.governance.exactAction")}>
          <Select
            mono
            value={tool}
            disabled={running || ordered.length === 0}
            placeholder={ordered.length === 0 ? t("v2.governance.noActions") : undefined}
            options={ordered.map((action) => ({
              value: action.name,
              label: `${action.name} · ${action.verified ? t("v2.governance.verified") : t("v2.governance.unverified")}`,
            }))}
            onChange={(v) => setSelectedTool(v)}
          />
        </Field>
        <Field
          label={t("v2.governance.arguments")}
          full
          hint={required.length > 0 ? t("governance.policyTest.requiredFields", { fields: required.join(", ") }) : undefined}
        >
          <textarea
            className="v2-textarea code"
            rows={3}
            value={argumentsText}
            disabled={running}
            spellCheck={false}
            onChange={(e) => setArgumentsText(e.target.value)}
          />
        </Field>
      </div>
      {error && (
        <div style={{ marginTop: 12 }}>
          <Alert tone="error">{error}</Alert>
        </div>
      )}
      {result && <PolicyTestResultView result={result} onAttachEngine={onAttachEngine} />}
    </Card>
  );
}

/** One policy-test answer. `enforced: false` — the Gateway has no Policy Engine, so no
 *  Cedar policy decided and nothing was journaled — says so and offers the way to attach one. */
export function PolicyTestResultView({ result, onAttachEngine }: { result: GovernancePolicyTestResult; onAttachEngine?: () => void }) {
  const { t } = useTranslation();
  return (
    <div className="v2-governance-test-result" aria-live="polite">
      <div className="v2-row" style={{ marginBottom: 12 }}>
        <Tag tone={OUTCOME_TONE[result.outcome]}>{result.outcome}</Tag>
        <span className="mono">{result.principal}</span>
        <Tag tone={result.recorded ? "green" : "orange"}>
          {result.recorded ? t("v2.governance.recorded") : t("v2.governance.notRecorded")}
        </Tag>
        {result.enforced === false && <Tag tone="orange">{t("governance.policyTest.notEnforced")}</Tag>}
        {result.guardrail && (
          <Tag tone={GUARDRAIL_OUTCOME_TONE[result.guardrail.outcome]} testId="v2-governance-policy-test-guardrail">
            {t(`v2.governance.guardrails.outcome.${result.guardrail.outcome}`)}
          </Tag>
        )}
      </div>
      {result.guardrail && (
        <div style={{ marginBottom: 12 }}>
          <Alert>
            {t(`v2.governance.guardrails.testOutcome.${result.guardrail.outcome}`, {
              policies: result.guardrail.policy_ids.join(", ") || "—",
              labels: result.guardrail.labels.map((label) => `{${label}}`).join(", "),
            })}
          </Alert>
        </div>
      )}
      {result.enforced === false && (
        <div style={{ marginBottom: 12 }} data-testid="v2-governance-policy-test-not-enforced">
          <Alert
            tone="warn"
            action={onAttachEngine && (
              <Button size="sm" onClick={onAttachEngine} testId="v2-governance-policy-test-attach-engine">
                {t("governance.policyTest.attachEngine")}
              </Button>
            )}
          >
            <strong>{t("governance.policyTest.notEnforced")}</strong> {t("governance.policyTest.notEnforcedBody")}
          </Alert>
        </div>
      )}
      <Descriptions
        items={[
          { label: t("v2.governance.exactAction"), value: <span className="mono">{result.tool}</span> },
          { label: t("v2.governance.determiningPolicy"), value: <span className="mono">{result.policy_id ?? "—"}</span> },
          { label: t("v2.governance.decisionId"), value: <span className="mono">{result.decision_id ?? "—"}</span> },
          { label: t("governance.policyTest.engine"), value: <span className="mono">{result.policy_engine_id ?? "—"}</span> },
        ]}
      />
      <div className="v2-sub-title">{t("v2.governance.rawDetail")}</div>
      <pre className="v2-pre">{result.detail}</pre>
    </div>
  );
}
