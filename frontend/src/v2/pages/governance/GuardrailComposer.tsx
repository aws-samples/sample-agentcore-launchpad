import { Check } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { useTranslation } from "react-i18next";

import {
  api,
  type GovernanceGatewayDetail,
  type GuardrailCatalog,
  type GuardrailDraftRequest,
  type GuardrailEffect,
  type GuardrailValidation,
} from "../../../lib/api";
import { governanceError } from "../../../lib/governance";
import {
  actionsForEffect,
  checkInputs,
  checksForEffect,
  defaultCategories,
  defaultDraft,
  GUARDRAIL_EFFECTS,
  guardrailIssueText,
  parsePaths,
} from "../../../lib/guardrails";
import { useV2Toast } from "../../hooks";
import { Alert, Button, Field, OptionCard, Select, Tag } from "../../ui";

/**
 * Guardrail-policy template: effect → action → check → categories / threshold →
 * data paths. "Build draft" renders the statement server-side and validates it
 * against the engine's real checks and the gateway's targets, so what lands in the
 * editor is what CreatePolicy will receive.
 */
export function GuardrailComposer({
  gateway,
  catalog,
  onStatement,
  onValidation,
}: {
  gateway: GovernanceGatewayDetail;
  catalog: GuardrailCatalog;
  onStatement: (statement: string) => void;
  onValidation: (validation: GuardrailValidation) => void;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const [draft, setDraft] = useState<GuardrailDraftRequest>(() => defaultDraft(catalog, "redactOutput"));
  const [pathsText, setPathsText] = useState(() => draft.paths.join("\n"));
  const [manualAction, setManualAction] = useState("");
  const [busy, setBusy] = useState(false);

  const actions = useMemo(() => actionsForEffect(catalog.actions, draft.effect), [catalog.actions, draft.effect]);
  const checks = useMemo(() => checksForEffect(catalog.checks, draft.effect), [catalog.checks, draft.effect]);
  const check = checks.find((item) => item.name === draft.check);
  const inputs = checkInputs(check, draft.effect);
  const action = manualAction.trim() || draft.action;

  // a check that this effect cannot use (or that went away) falls back to the first one
  useEffect(() => {
    if (!checks.some((item) => item.name === draft.check) && checks[0]) {
      setDraft((current) => ({ ...current, check: checks[0].name, categories: defaultCategories(checks[0]) }));
    }
  }, [checks, draft.check]);

  const setEffect = (effect: GuardrailEffect) => {
    const next = defaultDraft(catalog, effect, draft.action);
    setDraft(next);
    setPathsText(next.paths.join("\n"));
  };
  const setAction = (name: string) => {
    const row = catalog.actions.find((item) => item.name === name);
    const paths = row?.paths[draft.effect] ?? [];
    setDraft((current) => ({ ...current, action: name }));
    if (paths.length) setPathsText(paths.join("\n"));
  };
  const toggleCategory = (category: string) =>
    setDraft((current) => ({
      ...current,
      categories: current.categories.includes(category)
        ? current.categories.filter((item) => item !== category)
        : [...current.categories, category],
    }));

  const paths = parsePaths(pathsText);
  const blockers: string[] = [];
  if (!action) blockers.push(t("v2.governance.guardrails.composer.needAction"));
  if (!check) blockers.push(t("v2.governance.guardrails.composer.needCheck"));
  if (inputs.categories && draft.categories.length === 0) blockers.push(t("v2.governance.guardrails.composer.needCategory"));
  if (inputs.profile && !draft.profile?.trim()) blockers.push(t("v2.governance.guardrails.composer.needProfile"));
  if (paths.length === 0) blockers.push(t("v2.governance.guardrails.composer.needPath"));

  const build = async () => {
    setBusy(true);
    try {
      const result = await api.draftGovernanceGuardrail(gateway.id, {
        ...draft,
        action,
        paths,
        categories: inputs.categories ? draft.categories : [],
        profile: inputs.profile ? draft.profile?.trim() || null : null,
        level: inputs.level ? draft.level : null,
      });
      onStatement(result.statement);
      onValidation(result.validation);
    } catch (draftError) {
      toast("error", governanceError(draftError));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="v2-stack" data-testid="v2-guardrail-composer">
      <Field label={t("v2.governance.guardrails.colEffect")} full hint={t(`v2.governance.guardrails.effectDesc.${draft.effect}`)}>
        <div className="v2-options">
          {GUARDRAIL_EFFECTS.map((effect) => (
            <OptionCard
              key={effect}
              title={effect}
              desc={t(`v2.governance.guardrails.effectShort.${effect}`)}
              on={draft.effect === effect}
              onClick={() => setEffect(effect)}
              testId={`v2-guardrail-effect-${effect}`}
            />
          ))}
        </div>
      </Field>
      <div className="v2-form cols-2">
        <Field
          label={t("v2.governance.exactAction")}
          hint={
            actions.find((item) => item.name === draft.action)?.inferred
              ? t("v2.governance.guardrails.composer.inferredAction")
              : t("v2.governance.guardrails.composer.actionHint")
          }
        >
          <Select
            mono
            value={draft.action}
            placeholder={actions.length === 0 ? t("v2.governance.guardrails.composer.noActions") : undefined}
            options={actions.map((item) => ({ value: item.name, label: `${item.name} · ${item.protocol}` }))}
            onChange={setAction}
          />
        </Field>
        <Field label={t("v2.governance.guardrails.composer.manualAction")} hint={t("v2.governance.guardrails.composer.manualActionHint")}>
          <input
            className="v2-input mono"
            value={manualAction}
            placeholder="<target>___POST:/v1/chat/completions"
            onChange={(e) => setManualAction(e.target.value)}
          />
        </Field>
        <Field label={t("v2.governance.guardrails.composer.check")} hint={check ? t(`v2.governance.guardrails.composer.result.${check.result}`) : undefined}>
          <Select
            mono
            value={draft.check}
            options={checks.map((item) => ({ value: item.name, label: item.redact ? `${item.name} · ${t("v2.governance.guardrails.composer.masks")}` : item.name }))}
            onChange={(name) => {
              const next = checks.find((item) => item.name === name);
              setDraft((current) => ({ ...current, check: name, categories: next ? defaultCategories(next) : [], level: next?.levels[0] ?? null }));
            }}
          />
        </Field>
        {inputs.threshold && (
          <Field label={t("v2.governance.guardrails.composer.threshold")} hint={t("v2.governance.guardrails.composer.thresholdHint")}>
            <input
              className="v2-input mono"
              value={draft.threshold ?? "0.5"}
              onChange={(e) => setDraft((current) => ({ ...current, threshold: e.target.value }))}
            />
          </Field>
        )}
        {inputs.level && check && (
          <Field label={t("v2.governance.guardrails.composer.level")}>
            <Select
              value={draft.level ?? check.levels[0] ?? ""}
              options={check.levels.map((level) => ({ value: level, label: level }))}
              onChange={(level) => setDraft((current) => ({ ...current, level }))}
            />
          </Field>
        )}
        {inputs.profile && (
          <Field label={t("v2.governance.guardrails.composer.profile")} hint={t("v2.governance.guardrails.composer.profileHint")}>
            <input
              className="v2-input mono"
              value={draft.profile ?? ""}
              onChange={(e) => setDraft((current) => ({ ...current, profile: e.target.value }))}
            />
          </Field>
        )}
        {inputs.categories && check && (
          <Field label={t("v2.governance.guardrails.composer.categories")} full>
            <div className="v2-tags">
              {check.categories.map((category) => {
                const on = draft.categories.includes(category);
                return (
                  <button
                    key={category}
                    type="button"
                    className={on ? "v2-governance-chip on" : "v2-governance-chip"}
                    aria-pressed={on}
                    onClick={() => toggleCategory(category)}
                  >
                    {on && <Check size={12} aria-hidden="true" />}
                    <span className="mono">{category}</span>
                  </button>
                );
              })}
            </div>
          </Field>
        )}
        <Field label={t("v2.governance.guardrails.composer.paths")} full hint={t(`v2.governance.guardrails.composer.pathsHint.${draft.effect}`)}>
          <textarea
            className="v2-textarea code"
            rows={3}
            value={pathsText}
            spellCheck={false}
            onChange={(e) => setPathsText(e.target.value)}
            data-testid="v2-guardrail-paths"
          />
        </Field>
      </div>
      <div className="v2-row v2-governance-actions">
        <Button kind="soft" disabled={busy || blockers.length > 0} title={blockers.join(" · ") || undefined} onClick={() => void build()} testId="v2-guardrail-build">
          {t("v2.governance.guardrails.composer.build")}
        </Button>
        {blockers.length > 0 && <span className="v2-governance-blockers">{blockers.join(" · ")}</span>}
      </div>
    </div>
  );
}

/** Server-side guardrail checks for the statement in the editor. */
export function GuardrailValidationView({
  gatewayId,
  statement,
  policyId,
  validation,
  onValidation,
}: {
  gatewayId: string;
  statement: string;
  policyId: string | null;
  validation: GuardrailValidation | null;
  onValidation: (validation: GuardrailValidation) => void;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const [busy, setBusy] = useState(false);
  const run = async () => {
    setBusy(true);
    try {
      onValidation(await api.validateGovernanceGuardrail(gatewayId, statement, policyId));
    } catch (validateError) {
      toast("error", governanceError(validateError));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="v2-stack" style={{ marginTop: 12 }} data-testid="v2-guardrail-validation">
      <div className="v2-row">
        <Button size="sm" disabled={busy || !statement.trim()} onClick={() => void run()} testId="v2-guardrail-validate">
          {t("v2.governance.guardrails.validate")}
        </Button>
        {validation && (
          <>
            <Tag tone={!validation.guardrail ? "gray" : validation.valid ? "green" : "red"}>
              {!validation.guardrail
                ? t("v2.governance.guardrails.notGuardrail")
                : validation.valid
                  ? t("v2.governance.guardrails.valid")
                  : t("v2.governance.guardrails.invalid", { count: validation.errors.length })}
            </Tag>
            {validation.guardrail && <span className="mono v2-muted">{validation.validation_mode}</span>}
          </>
        )}
      </div>
      {validation?.errors.map((issue, index) => (
        <Alert key={`e-${index}`} tone="error">
          {guardrailIssueText(t, issue)}
        </Alert>
      ))}
      {validation?.warnings.map((issue, index) => (
        <Alert key={`w-${index}`} tone="warn">
          {guardrailIssueText(t, issue)}
        </Alert>
      ))}
    </div>
  );
}
