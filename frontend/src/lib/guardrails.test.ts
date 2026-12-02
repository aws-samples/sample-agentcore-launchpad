import { describe, expect, it } from "vitest";

import type { GuardrailAction, GuardrailCatalog, GuardrailCheck } from "./api";
import {
  actionsForEffect,
  checkInputs,
  checksForEffect,
  defaultDraft,
  guardrailIssueText,
  parsePaths,
} from "./guardrails";

const SENSITIVE: GuardrailCheck = {
  name: "BedrockGuardrails::SensitiveInformation",
  provider: "BedrockGuardrails",
  categories: ["ADDRESS", "EMAIL", "PHONE"],
  categorized: true,
  methods: ["categories", "count", "maxConfidenceScore", "minConfidenceScore"],
  result: "methods",
  redact: true,
  levels: [],
};
const CONTENT: GuardrailCheck = { ...SENSITIVE, name: "BedrockGuardrails::ContentFilter", categories: ["HATE", "INSULTS", "MISCONDUCT"], redact: false };
const ZSCALER_INJECTION: GuardrailCheck = {
  name: "Zscaler::PromptInjection",
  provider: "Zscaler",
  categories: [],
  categorized: false,
  methods: [],
  result: "score",
  redact: false,
  levels: [],
};
const CHECKPOINT_ATTACK: GuardrailCheck = { ...ZSCALER_INJECTION, name: "CheckPoint::PromptAttack", provider: "CheckPoint", result: "level", levels: ["l1_confident", "l2_very_likely"] };
const PROFILE: GuardrailCheck = { ...ZSCALER_INJECTION, name: "Zscaler::Custom", categorized: false, methods: ["allowed"], result: "profile" };

const MCP_ACTION: GuardrailAction = {
  name: "crm___lookup_customer",
  target_name: "crm",
  protocol: "mcp",
  inferred: false,
  effects: ["suppressOutput", "interruptOutput", "redactOutput", "redactInput"],
  paths: {
    suppressOutput: ["$.result.content[*].text"],
    interruptOutput: ["$.result.content[*].text"],
    redactOutput: ["$.result.content[*].text"],
    redactInput: ["$.note"],
  },
};
const HTTP_ACTION: GuardrailAction = { ...MCP_ACTION, name: "runtime___POST:/invocations", protocol: "http", effects: ["suppressOutput"] };

const CATALOG = {
  actions: [HTTP_ACTION, MCP_ACTION],
  checks: [CONTENT, SENSITIVE, ZSCALER_INJECTION],
} as unknown as GuardrailCatalog;

describe("effect filters", () => {
  it("offers only checks that report locations for the redaction effects", () => {
    expect(checksForEffect(CATALOG.checks, "redactOutput").map((c) => c.name)).toEqual([SENSITIVE.name]);
    expect(checksForEffect(CATALOG.checks, "interruptOutput")).toHaveLength(3);
  });
  it("keeps HTTP targets to suppressOutput", () => {
    expect(actionsForEffect(CATALOG.actions, "interruptOutput").map((a) => a.name)).toEqual([MCP_ACTION.name]);
    expect(actionsForEffect(CATALOG.actions, "suppressOutput")).toHaveLength(2);
  });
});

describe("defaultDraft", () => {
  it("starts a redaction on the first eligible action with its recommended paths", () => {
    expect(defaultDraft(CATALOG, "redactInput")).toMatchObject({
      effect: "redactInput",
      action: MCP_ACTION.name,
      check: SENSITIVE.name,
      categories: ["EMAIL", "PHONE"],
      paths: ["$.note"],
    });
  });
  it("prefers the content filter for an interrupt and keeps a chosen action", () => {
    const draft = defaultDraft(CATALOG, "interruptOutput", MCP_ACTION.name);
    expect(draft.check).toBe(CONTENT.name);
    expect(draft.categories).toEqual(["INSULTS", "MISCONDUCT"]);
    expect(draft.paths).toEqual(["$.result.content[*].text"]);
  });
});

describe("checkInputs", () => {
  it("asks for what each result type needs", () => {
    expect(checkInputs(CONTENT, "interruptOutput")).toEqual({ threshold: true, level: false, profile: false, categories: true });
    expect(checkInputs(SENSITIVE, "redactOutput")).toEqual({ threshold: false, level: false, profile: false, categories: true });
    expect(checkInputs(ZSCALER_INJECTION, "suppressOutput").threshold).toBe(true);
    expect(checkInputs(CHECKPOINT_ATTACK, "interruptOutput").level).toBe(true);
    expect(checkInputs(PROFILE, "interruptOutput").profile).toBe(true);
  });
});

describe("parsePaths", () => {
  it("drops blank lines and trims", () => {
    expect(parsePaths(" $.a \n\n$.b[*].text\n ")).toEqual(["$.a", "$.b[*].text"]);
  });
});

describe("guardrailIssueText", () => {
  it("resolves the issue key with joined list params, or falls back to the message", () => {
    const calls: [string, Record<string, unknown>][] = [];
    const t = ((key: string, options: Record<string, unknown>) => {
      calls.push([key, options]);
      return key.endsWith("unknown_category") ? `cat:${String(options.allowed)}` : String(options.defaultValue);
    }) as never;
    expect(
      guardrailIssueText(t, { code: "guardrail.unknown_category", message: "m", params: { allowed: ["A", "B"], category: "Z" } }),
    ).toBe("cat:A, B");
    expect(guardrailIssueText(t, { code: "guardrail.something_new", message: "backend text", params: {} })).toBe("backend text");
    expect(calls[0][0]).toBe("v2.governance.guardrails.issue.unknown_category");
  });
});
