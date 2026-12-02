// AgentCore Policy guardrails in Governance: pure helpers for the Guardrails section
// and the guardrail-policy composer (backend: app/services/policy_guardrails.py).
import type { TFunction } from "i18next";

import type {
  GuardrailAction,
  GuardrailCatalog,
  GuardrailCheck,
  GuardrailDraftRequest,
  GuardrailEffect,
  GuardrailIssue,
  GuardrailOutcome,
} from "./api";

export const GUARDRAIL_EFFECTS: GuardrailEffect[] = ["suppressOutput", "interruptOutput", "redactOutput", "redactInput"];

/** redactOutput / redactInput need a check that reports where each finding is. */
export function isRedactEffect(effect: GuardrailEffect): boolean {
  return effect === "redactOutput" || effect === "redactInput";
}

export function checksForEffect(checks: GuardrailCheck[], effect: GuardrailEffect): GuardrailCheck[] {
  return isRedactEffect(effect) ? checks.filter((check) => check.redact) : checks;
}

export function actionsForEffect(actions: GuardrailAction[], effect: GuardrailEffect): GuardrailAction[] {
  return actions.filter((action) => action.effects.includes(effect));
}

/** One data path per line; blank lines dropped. */
export function parsePaths(text: string): string[] {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

/** Sensible first values for the composer: the first eligible action and check, and the
 *  recommended data paths of that action for that effect. */
export function defaultDraft(catalog: GuardrailCatalog, effect: GuardrailEffect, actionName?: string): GuardrailDraftRequest {
  const actions = actionsForEffect(catalog.actions, effect);
  const action = actions.find((item) => item.name === actionName) ?? actions[0];
  const checks = checksForEffect(catalog.checks, effect);
  const preferred = isRedactEffect(effect) ? "BedrockGuardrails::SensitiveInformation" : "BedrockGuardrails::ContentFilter";
  const check = checks.find((item) => item.name === preferred) ?? checks[0];
  return {
    effect,
    action: action?.name ?? actionName ?? "",
    check: check?.name ?? "",
    categories: check ? defaultCategories(check) : [],
    paths: action?.paths[effect] ?? [],
    threshold: "0.5",
    level: check?.levels[0] ?? null,
    profile: null,
  };
}

const DEFAULT_CATEGORIES: Record<string, string[]> = {
  "BedrockGuardrails::SensitiveInformation": ["EMAIL", "PHONE"],
  "BedrockGuardrails::ContentFilter": ["INSULTS", "MISCONDUCT"],
  "BedrockGuardrails::PromptAttack": ["PROMPT_INJECTION", "JAILBREAK"],
};

export function defaultCategories(check: GuardrailCheck): string[] {
  if (!check.categorized) return [];
  const preset = (DEFAULT_CATEGORIES[check.name] ?? []).filter((category) => check.categories.includes(category));
  return preset.length ? preset : check.categories.slice(0, 1);
}

/** Does the check need a threshold / a level / a profile in the template? */
export function checkInputs(check: GuardrailCheck | undefined, effect: GuardrailEffect): {
  threshold: boolean;
  level: boolean;
  profile: boolean;
  categories: boolean;
} {
  if (!check) return { threshold: false, level: false, profile: false, categories: false };
  const scored =
    !isRedactEffect(effect) &&
    ((check.categorized && check.methods.includes("maxConfidenceScore")) || (!check.categorized && check.result === "score"));
  return {
    threshold: scored,
    level: check.result === "level" && !check.categorized,
    profile: check.result === "profile",
    categories: check.categorized,
  };
}

/** Localized text of a validation issue; the backend's English when no copy exists. */
export function guardrailIssueText(t: TFunction, issue: GuardrailIssue): string {
  const key = `v2.governance.guardrails.issue.${issue.code.replace(/^guardrail\./, "")}`;
  const params = Object.fromEntries(
    Object.entries(issue.params ?? {}).map(([name, value]) => [name, Array.isArray(value) ? value.join(", ") : String(value ?? "")]),
  );
  return t(key, { ...params, defaultValue: issue.message });
}

export const GUARDRAIL_OUTCOME_TONE: Record<GuardrailOutcome, "red" | "orange" | "blue"> = {
  interrupted: "red",
  suppressed: "red",
  output_blocked: "red",
  redacted_output: "blue",
  redacted_input: "blue",
};

/** Does a provider have a vendor URL the operator must give (no default)? */
export function providerNeedsUrl(provider: { url_required: boolean; registered: boolean }, editing: boolean): boolean {
  return provider.url_required && !editing;
}
