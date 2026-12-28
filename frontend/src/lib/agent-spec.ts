/**
 * The agent creation wizard's pure form model — shared by the classic wizard
 * (`pages/CreateAgent.tsx`) and the native V2 wizard (`v2/pages/agents/`), so both
 * consoles post the exact same `AgentSpecInput` for the same inputs and apply the
 * same per-method validation. Nothing here renders or talks to the network; the
 * model a form seeds reads the already-loaded platform defaults (`model-defaults.ts`).
 */
import type {
  AgentSdk,
  AgentSpecInput,
  ByocArtifactKind,
  ConnectionKind,
  ByocConfigInput,
  ByocPythonVersion,
  AgentContextRef,
  AgentContextTool,
  ContextLayerRef,
  DelegationSpec,
  HarnessNativeTool,
  InboundAuth,
  RuntimeConfigInput,
  Toolkit,
} from "./api";
import type { ModelSource, ReasoningEffort } from "./models";
import { MCP_STDIO_OFF, mcpStdioFromSpec, mcpStdioIssues, mcpStdioSpec, type McpStdioForm, type McpStdioWrapperInput } from "./mcp-stdio";
import {
  CLAUDE_SDK_MODEL_SOURCE,
  DEFAULT_MODEL_SOURCE,
  defaultModelFor,
  specDefaultModelId,
} from "./models";
import { DEFAULT_HARNESS_NATIVE_TOOLS, DEFAULT_TIMEOUT_SECONDS } from "./agent-defaults";
import { defaultRuntimeConfig, runtimeConfigSupported, runtimeConfigValid } from "./runtime-config";
import { type CatalogMountRow, catalogMountsSpec, catalogRowsFromSpec, maxMounts, rowNeedsVpc } from "./api/storage";
import { BYO_MOUNT_METHODS, endpointMountIssue, type MountRoute, mountRoute } from "./storage-mounts";
import { type DelegationForm, delegationFormFromSpec, delegationSpec, delegationValid } from "./delegation";
import { emptyStrandsForm, type StrandsForm, strandsFormFromSpec, strandsSpec, strandsValid } from "./strands-builder";
import {
  choiceFromSpec,
  EMPTY_JWT_FORM,
  inboundAuthFromChoice,
  inboundCapable,
  type InboundChoice,
  type JwtFormState,
  jwtFormProblem,
} from "./inbound-auth";
import {
  DEFAULT_MAX_ITERATIONS,
  EFFORT_NONE,
  effectiveEffort,
  intOrNull,
} from "../pages/create/presetSettings";
import type { EffortChoice } from "../pages/create/presetSettings";

export type AgentMethod = "harness" | "zip_runtime" | "container" | "byoc";

/** Same rule as the backend's `AgentSpec.name`. */
export const AGENT_NAME_RE = /^[a-z][a-z0-9-]{2,47}$/;

/** Longest display name the backend accepts (`AgentSpec.display_name`). */
export const DISPLAY_NAME_MAX = 64;

/** `agent-` + 6 random [a-z0-9] — the slug for a display name with no usable ASCII. */
export const randomAgentSlug = (): string => {
  const alphabet = "abcdefghijklmnopqrstuvwxyz0123456789";
  const bytes = new Uint8Array(6);
  crypto.getRandomValues(bytes);
  return `agent-${Array.from(bytes, (b) => alphabet[b % alphabet.length]).join("")}`;
};

/**
 * The resource-name slug derived from a display name: its ASCII letter/digit runs,
 * lowercased and joined with `-`, trimmed to 48 chars. `null` when that cannot form a
 * valid name (too short, no ASCII, leading digit) — the caller then falls back to
 * `randomAgentSlug()`, keeping a stable random slug while the member types.
 */
export const slugFromDisplayName = (displayName: string): string | null => {
  const runs = displayName.toLowerCase().match(/[a-z0-9]+/g) ?? [];
  const slug = runs.join("-").slice(0, 48).replace(/-+$/, "");
  return AGENT_NAME_RE.test(slug) ? slug : null;
};

export const BUILTIN_TOOLS = ["code-interpreter", "browser"] as const;

/** A multi-select toggle: add `value` if absent, remove it if present. */
export function toggle<T>(list: T[], value: T): T[] {
  return list.includes(value) ? list.filter((v) => v !== value) : [...list, value];
}

// Platform toolkits selectable for the Strands ZIP method. `tools` lists the tool
// names the backend will emit — kept here only so the chips can show the resulting
// tool surface without a round-trip; the backend registry
// (backend/app/templates/toolkits/) stays the source of truth for what is emitted.
// `prompt` is the wizard-offered default system prompt: deliberately generic, so an
// agent built from it has prompt-fixable defects a config-bundle A/B can repair.
export const TOOLKITS: {
  name: Toolkit;
  tools: string[];
  prompt: string;
}[] = [
  {
    name: "hr_assistant",
    tools: [
      "get_pto_balance",
      "submit_pto_request",
      "lookup_hr_policy",
      "get_benefits_summary",
      "get_pay_stub",
    ],
    prompt: `You are a helpful HR Assistant for Acme Corp.

You help employees with:
- Checking PTO (paid time off) balances
- Submitting PTO requests
- Looking up HR policies (PTO, remote work, parental leave, code of conduct)
- Understanding employee benefits (health, dental, vision, 401k, life insurance)
- Retrieving pay stub information

Always use the available tools to answer questions accurately. Do not make up
policy details, benefit amounts, or pay information — look them up.
Be concise, professional, and friendly.`,
  },
];

export const TOOLKIT_PROMPTS = TOOLKITS.map((kit) => kit.prompt);

/**
 * T12: the PII-protection opt-in, omitted when off so an older spec and a
 * deliberately-off one read back identically.
 */
export const guardrailSpec = (form: { guardrail: AgentForm["guardrail"] }) =>
  form.guardrail === "off"
    ? {}
    : { guardrail: { enabled: true, mode: form.guardrail } };

/** Tool names the selected toolkits contribute. Non-empty ⇒ they replace the
 *  template's own calculator/current_utc_time, matching what the backend emits. */
export const toolkitToolNames = (toolkits: Toolkit[]) =>
  TOOLKITS.filter((kit) => toolkits.includes(kit.name)).flatMap((kit) => kit.tools);

/** The prompt after turning a toolkit ON: its default prompt is offered, but the
 *  user's own text is never clobbered — only an empty box or another toolkit's
 *  untouched default is replaced. */
export const promptWithToolkit = (prev: string, kitPrompt: string) =>
  !prev.trim() || TOOLKIT_PROMPTS.includes(prev) ? kitPrompt : prev;

// AgentCore mount-path contract: exactly one level under /mnt
export const MOUNT_RE = /^\/mnt\/[a-zA-Z0-9._-]+$/;
export const DEFAULT_SESSION_MOUNT = "/mnt/workspace";
/** the per-session output folder the chat's Files tab serves (`filesystem.outputs`) */
export const DEFAULT_OUTPUTS_MOUNT = "/mnt/outputs";
/** how long the platform keeps files in the output folder (the Files tab reads the
 *  server's own `retention_days`; this is the figure the form copy quotes) */
export const OUTPUTS_RETENTION_DAYS = 30;

/** AgentCore allows at most two BYO mounts of each kind */
export const MAX_MOUNTS_PER_KIND = 2;
/** Methods whose spec carries `filesystem`: managed session storage on all three,
 *  BYO mounts (S3 Files / EFS — they need VPC networking) on the container only. */
export const FILESYSTEM_METHODS: readonly AgentMethod[] = ["harness", "zip_runtime", "container", "byoc"];
/** Every wizard method mounts BYO S3 Files / EFS (storage-mounts §3) — kept equal to
 *  the backend's `BYO_MOUNT_METHODS`. */
export const byoMountsAllowed = (method: AgentMethod) => BYO_MOUNT_METHODS.includes(method);

export const splitIds = (s: string) => s.split(/[\s,]+/).filter(Boolean);
export const skillNameFromPath = (path: string) =>
  path.replace(/\/+$/, "").split("/").pop() ?? path;

// Which source a method starts on. Every method now starts on native Bedrock
// (global inference profiles, Converse); harness and zip/Strands can still be
// switched to Mantle. The container method is pinned — the Claude Agent SDK
// cannot drive anything but Claude, so its model default is Claude-only too
// (`defaultModelForMethod`).
export const MODEL_SOURCE_BY_METHOD: Record<AgentMethod, ModelSource> = {
  harness: DEFAULT_MODEL_SOURCE,
  container: CLAUDE_SDK_MODEL_SOURCE,
  zip_runtime: DEFAULT_MODEL_SOURCE,
  // BYOC deploys the member's own code, but spec.model_id still scopes the
  // execution role's bedrock:InvokeModel and reaches the runtime as env MODEL_ID.
  byoc: DEFAULT_MODEL_SOURCE,
};

// A2A zip agents render from a different template that has no Mantle branch, so
// they stay on the Converse path regardless of the method default.
export const A2A_MODEL_SOURCE: ModelSource = "bedrock";

export const sourceForMethod = (m: AgentMethod): ModelSource => MODEL_SOURCE_BY_METHOD[m];

/** The model a form seeds for `method` on `source` — the configured default, Claude-only
 *  (`claude_sdk_model_id`) for the Claude Agent SDK. */
export const defaultModelForMethod = (method: AgentMethod, source: ModelSource = sourceForMethod(method)) =>
  defaultModelFor(source, method === "container");

/** The source a method switch lands on: protocol survives a method switch, so
 *  re-entering zip_runtime with A2A still selected lands back on the pinned source. */
export const sourceOnMethodSwitch = (next: AgentMethod, protocol: AgentForm["protocol"]) =>
  next === "zip_runtime" && protocol === "a2a" ? A2A_MODEL_SOURCE : sourceForMethod(next);

// byoc allowed-models cap — mirrors `BYOC_ALLOWED_MODELS_MAX` (backend
// `app/schemas/agent.py`); the bound is IAM policy size, not the catalog.
export const BYOC_MODELS_MAX = 20;

export const BYOC_KINDS: ByocArtifactKind[] = ["code_zip", "container_source", "container_image"];
export const BYOC_PYTHON_VERSIONS: ByocPythonVersion[] = [
  "PYTHON_3_13",
  "PYTHON_3_12",
  "PYTHON_3_11",
  "PYTHON_3_10",
];
export const pythonLabel = (v: ByocPythonVersion) =>
  v.replace("PYTHON_", "Python ").replace("_", ".");
export const BYOC_DEFAULT_ENTRYPOINT = "main.py";

/**
 * AgentCore builtins a byoc spec may declare — mirrors `BYOC_BUILTIN_IAM_TOOLS`
 * (backend `schemas/agent.py`). A pure IAM declaration: the execution role gets the
 * session actions, the member's own code opens the session.
 */
export const BYOC_BUILTINS = ["browser", "code-interpreter"] as const;
export type ByocBuiltin = (typeof BYOC_BUILTINS)[number];
/** i18n key of a byoc builtin's label (both wizards + the V2 review step). */
export const byocBuiltinLabelKey = (name: ByocBuiltin) =>
  name === "browser" ? "v2.agents.wizard.byocBuiltinBrowser" : "v2.agents.wizard.byocBuiltinCodeInterpreter";

/** After a zip is staged: keep the entrypoint if the scan found it, else take the
 *  first candidate (no candidates ⇒ keep what the member typed). */
export const entrypointAfterUpload = (candidates: string[], current: string) =>
  candidates.length && !candidates.includes(current) ? candidates[0] : current;

// The single member of the "Other Agent SDK" category (the container method).
// Selected by default and, for now, the only selectable value.
export const DEFAULT_AGENT_SDK: AgentSdk = "claude_agent_sdk";

export interface MountRow {
  arn: string;
  path: string;
}

// agent-card skill editor row; tags edit as a comma-separated string
export interface A2aSkillRow {
  name: string;
  description: string;
  tags: string;
}

export interface EnvRow {
  key: string;
  value: string;
}

// the two demo tools every zip template ships — seed the skills editor
export const A2A_SKILL_SEEDS: A2aSkillRow[] = [
  { name: "calculator", description: "Evaluate a basic arithmetic expression", tags: "math" },
  { name: "current time", description: "Report the current UTC date and time", tags: "time" },
];

// backend A2ASkill.id pattern is ^[a-z][a-z0-9_-]{0,63}$ — leading letter required
export const skillSlug = (name: string) =>
  name
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^[^a-z]+/, "")
    .replace(/-+$/, "")
    .slice(0, 64) || "skill";

// rows edit by name; ids must be unique in the spec → suffix repeats (faq, faq-2, …)
export const skillIds = (rows: A2aSkillRow[]): string[] => {
  const used = new Set<string>();
  return rows.map((row) => {
    const base = skillSlug(row.name);
    let id = base;
    for (let n = 2; used.has(id); n += 1) id = `${base.slice(0, 60)}-${n}`;
    used.add(id);
    return id;
  });
};

// APPROVED registry records the wizard offers for mounting.
export interface AttachableMcp {
  name: string;
  description: string;
  url: string;
  gateway: boolean;
  record_id: string;
  gateway_id: string | null;
  gateway_arn: string | null;
  attachable: boolean;
  attachability_reason: string | null;
  auth_type: "aws_iam" | "none" | "oauth" | null;
}
export interface AttachableSkill {
  name: string;
  description: string;
  path: string;
}
// A managed KB offered by the catalog (only ACTIVE + MANAGED are selectable).
export interface AttachableKb {
  kb_id: string;
  name: string;
  description?: string;
  status?: string;
  type?: string;
}
// The redundant KB reference stored in the agent spec (name/description carried
// so the wizard can still render a chip if the KB later leaves the catalog).
export interface KbRef {
  kb_id: string;
  name: string;
  description: string;
}

/** Only ACTIVE managed KBs are selectable; the catalog may already exclude
 *  non-managed KBs, so the type guard is defensive. */
export const selectableKbs = <T extends AttachableKb>(catalog: T[]) =>
  catalog.filter((k) => k.status === "ACTIVE" && (k.type == null || k.type === "MANAGED"));

/** `kb=1` (the new-agent chooser's "answer from documents"): the first ACTIVE
 *  managed KB, only when nothing is selected yet — a member's own pick wins. */
export const prefillKbPick = (selected: string[], catalog: AttachableKb[]): string[] => {
  if (selected.length) return selected;
  const first = selectableKbs(catalog)[0];
  return first ? [first.kb_id] : selected;
};

/** Resolve a KB id to its name/description, preferring the live catalog and
 *  falling back to the loaded spec so out-of-catalog KBs keep their label. */
export const resolveKb = (id: string, catalog: AttachableKb[], specKbs: KbRef[]): KbRef => {
  const cat = catalog.find((k) => k.kb_id === id);
  if (cat) return { kb_id: id, name: cat.name, description: cat.description ?? "" };
  const stored = specKbs.find((k) => k.kb_id === id);
  return { kb_id: id, name: stored?.name ?? id, description: stored?.description ?? "" };
};

/** Gateway configs of a loaded spec. ``tools`` is the attachment's exact callable
 *  list (a reviewed narrowing or the record's declared tools) — it must survive an
 *  edit, or a redeploy would widen the attachment to the record's whole target. */
export type StoredGatewayConfig = Record<
  string,
  { record_id: string; gateway_id: string; tools?: string[] }
>;

/* ── tool-level outbound auth (AgentCore Identity Connections) ──────────── */

/** Same rules as the backend's `CONNECTION_NAME_RE` / rest tool name. */
export const CONNECTION_NAME_RE = /^[a-zA-Z0-9\-_]{1,128}$/;
export const REST_TOOL_NAME_RE = /^[a-zA-Z][a-zA-Z0-9_-]{0,63}$/;
/** Acting modes a tool can use (`obo` runs on a Gateway target instead). `as_user` (3LO)
 *  takes an OAuth2 Connection only. */
export const SUPPORTED_ACTING_MODES = ["as_agent", "as_user"] as const;
export const DEFAULT_KEY_NAME = "Authorization";

/** A tool's `auth` block as stored (current shape, or the earlier fork's
 *  `provider` / `flow` vocabulary, which the backend maps the same way). */
export interface StoredToolAuth {
  connection?: string;
  provider?: string;
  kind?: ConnectionKind;
  flow?: string;
  mode?: string;
  scopes?: string[];
  audience?: string | null;
  api_key?: { in?: "header" | "query"; name?: string } | null;
}

/**
 * One row of the wizard's Identity section: a `rest` tool (open or behind a
 * Connection) or an `mcp` tool behind a Connection. The row owns the tool's
 * `auth` block outright, so a re-publish always states it — see `republishSpec`.
 */
export interface AuthToolRow {
  type: "rest" | "mcp";
  name: string;
  url: string;
  description: string;
  /** "" ⇒ no Connection (an open rest API) */
  connection: string;
  kind: ConnectionKind;
  /** carried as stored; only `as_agent` passes validation today */
  mode: string;
  /** comma/space separated (oauth2 only) */
  scopes: string;
  audience: string;
  keyIn: "header" | "query";
  keyName: string;
  /** config keys the row does not edit (method, body, headers, …), carried verbatim */
  extraConfig: Record<string, unknown>;
}

export const emptyAuthToolRow = (type: AuthToolRow["type"] = "rest"): AuthToolRow => ({
  type,
  name: "",
  url: "",
  description: "",
  connection: "",
  kind: "oauth2",
  mode: "as_agent",
  scopes: "",
  audience: "",
  keyIn: "header",
  keyName: DEFAULT_KEY_NAME,
  extraConfig: {},
});

export interface StoredTool {
  type: string;
  name: string;
  config?: {
    url?: string;
    record_id?: string;
    gateway_id?: string;
    tools?: string[];
    [key: string]: unknown;
  };
  auth?: StoredToolAuth | null;
}

/** Whether a stored tool belongs to the Identity section rather than a catalog pick. */
export const isAuthTool = (tool: StoredTool) =>
  tool.type === "rest" || (tool.auth != null && typeof tool.auth === "object");

export function authRowFromStored(tool: StoredTool): AuthToolRow {
  const auth = tool.auth ?? null;
  const { url, description, ...extraConfig } = tool.config ?? {};
  const kind: ConnectionKind = auth?.kind ?? (auth?.flow === "API_KEY" ? "api_key" : "oauth2");
  return {
    type: tool.type === "mcp" ? "mcp" : "rest",
    name: tool.name,
    url: typeof url === "string" ? url : "",
    description: typeof description === "string" ? description : "",
    connection: auth?.connection ?? auth?.provider ?? "",
    kind,
    mode: auth?.mode ?? (auth?.flow === "USER_FEDERATION" ? "as_user" : "as_agent"),
    scopes: (auth?.scopes ?? []).join(", "),
    audience: auth?.audience ?? "",
    keyIn: auth?.api_key?.in ?? "header",
    keyName: auth?.api_key?.name ?? DEFAULT_KEY_NAME,
    extraConfig,
  };
}

export const splitScopes = (s: string) => s.split(/[\s,]+/).filter(Boolean);

/** The ToolRefs the Identity rows post. A row without a Connection sends
 *  `auth: null` explicitly — "open on purpose", which `republishSpec` never
 *  back-fills — while a tool that arrives without the key at all is one some
 *  other path built, whose stored auth a re-publish carries. */
export const authToolRefs = (rows: AuthToolRow[]) =>
  rows.map((row) => {
    const config: Record<string, unknown> = { ...row.extraConfig };
    if (row.url.trim()) config.url = row.url.trim();
    if (row.description.trim()) config.description = row.description.trim();
    const oauth = row.kind === "oauth2";
    const placement =
      !oauth && (row.keyIn !== "header" || row.keyName.trim() !== DEFAULT_KEY_NAME)
        ? { api_key: { in: row.keyIn, name: row.keyName.trim() || DEFAULT_KEY_NAME } }
        : {};
    return {
      type: row.type,
      name: row.name.trim(),
      config,
      auth: row.connection
        ? {
            connection: row.connection,
            kind: row.kind,
            mode: row.mode,
            scopes: oauth ? splitScopes(row.scopes) : [],
            ...(oauth && row.audience.trim() ? { audience: row.audience.trim() } : {}),
            ...placement,
          }
        : null,
    };
  });

/** Everything the member can set in the configure step, for every method. Fields a
 *  method does not use are carried (a method switch keeps them) but never sent. */
export interface AgentForm {
  method: AgentMethod;
  /** Human label (any language, 1–64 chars); blank ⇒ not sent, the slug is shown. */
  displayName: string;
  /** The immutable slug — names every AWS resource the agent owns. */
  name: string;
  /** UI-only: the member edited the slug by hand, so it no longer follows
   *  `displayName` (never sent to the backend). */
  nameEdited?: boolean;
  modelId: string;
  modelSource: ModelSource;
  agentSdk: AgentSdk;
  /** Optional for forms without controls; null preserves a legacy agent's current
   *  settings. New forms start with explicit V2/consumption, never legacy edits. */
  runtimeConfig?: RuntimeConfigInput | null;
  systemPrompt: string;
  // harness-only inference knobs; free text so a half-typed number is validated
  maxTokens: string;
  reasoningEffort: EffortChoice;
  maxIterations: string;
  timeoutSeconds: string;
  /** harness builtin tools */
  tools: string[];
  /** zip_runtime (HTTP) platform toolkits */
  toolkits: Toolkit[];
  strandsHarness?: boolean;
  refundWorkshop?: boolean;
  refundProject?: string;
  refundAgentIdentity?: boolean;
  selectedGateway: string[];
  selectedMcp: string[];
  selectedKbs: string[];
  skills: string[];
  /** harness expert override; null ⇒ derived from attachments / Skills / native tools */
  allowedTools: string[] | null;
  nativeTools: HarnessNativeTool[];
  longTerm: boolean;
  /** a converted agent: its code is an exported Harness's, whose memory works like one's */
  exportedCode?: boolean;
  /** T12 PII protection: off ⇒ the field is omitted from the spec entirely */
  guardrail: "off" | "anonymize" | "block";
  /** "" ⇒ the workspace's shared default memory */
  memoryId: string;
  /** container: LAUNCHPAD_MCP_SERVERS JSON */
  mcpServers: string;
  // container filesystem configuration
  sessionFs: boolean;
  sessionMount: string;
  /** the per-session output folder (Runtime methods on platform V2) */
  outputsFs: boolean;
  outputsMount: string;
  s3Mounts: MountRow[];
  efsMounts: MountRow[];
  /** mounts picked from the workspace's storage catalog (storage-mounts §4, SM-2) */
  catalogMounts: CatalogMountRow[];
  vpcSubnets: string;
  vpcSgs: string;
  /** `network: {profile_id}` — the workspace network profile the agent runs in
   *  (projects §12.6, every method); "" ⇒ PUBLIC (or, on a container with BYO
   *  mounts, the legacy inline ids above) */
  networkProfileId: string;
  /** the V2 network step chose "VPC profile" but no profile yet (blocks launch);
   *  absent on forms without a network step */
  networkVpc?: boolean;
  // zip_runtime service protocol; byoc can also host an MCP server ("mcp")
  protocol: "http" | "a2a" | "mcp";
  /** byoc + protocol "mcp": the Gateway target its tools appear under */
  mcpTargetName: string;
  /** byoc + protocol "mcp" + code_zip: a stdio-only server behind the platform bridge
   *  (`spec.mcp.stdio_wrapper`, projects §15.5); absent / off ⇒ streamable HTTP */
  mcpStdio?: McpStdioForm;
  a2aSkills: A2aSkillRow[];
  // byoc
  byocKind: ByocArtifactKind;
  /** the staged upload (code_zip / container_source); null until one is staged */
  byocUploadId: string | null;
  byocImageUri: string;
  byocEntrypoint: string;
  byocPython: ByocPythonVersion;
  byocInstallReqs: boolean;
  byocRawContract: boolean;
  /** every model the execution role will permit; [0] is the PRIMARY (= model_id) */
  byocModels: string[];
  byocEnvRows: EnvRow[];
  byocDescription: string;
  /** byoc-only builtin IAM declarations (never read by another method's builder) */
  byocBuiltins: ByocBuiltin[];
  /** zip_runtime (HTTP) / byoc: rest + mcp tools with their Connection auth */
  authTools: AuthToolRow[];
  /**
   * Inbound auth of an HTTP Runtime agent. Optional so a form that does not own
   * it (the classic wizard) omits `inbound_auth` and a re-publish carries the
   * stored pin; the V2 wizard always states it (`inherit` ⇒ `null`).
   */
  inbound?: InboundChoice;
  inboundJwt?: JwtFormState;
  /** zip_runtime: Strands builder options (strands-builder SB-1). Optional so a form
   *  built elsewhere (templates, the classic wizard) still type-checks; absent ⇒
   *  none set. A loaded agent always carries its stored values, so a re-publish
   *  from either console keeps them. */
  strands?: StrandsForm;
  /**
   * The COA context-layer namespace (harness + HTTP zip_runtime). Optional for the
   * same reason as `inbound`: a form that does not own it (the classic wizard) omits
   * `context_layer`, so a re-publish carries the stored ref; the V2 wizard always
   * states it (`null` ⇒ none).
   */
  contextLayer?: ContextLayerChoice | null;
  /**
   * The AWS Context Agent Context (harness, HTTP zip_runtime, container). Optional for
   * the same reason as `contextLayer`: the classic wizard omits `agent_context`, so a
   * re-publish carries the stored ref; the V2 wizard always states it (`null` ⇒ none).
   */
  agentContext?: AgentContextChoice | null;
  /**
   * Delegation (HTTP zip_runtime + container). Optional for the same reason as
   * `contextLayer`: a form that does not own it (the classic wizard) omits
   * `delegation`, so a re-publish carries the stored value; the V2 wizard always
   * states it (`null` ⇒ off).
   */
  delegation?: DelegationForm | null;
}

/** The Agent Context a form binds; `name` is display-only. */
export interface AgentContextChoice {
  id: string;
  name: string;
  tools: AgentContextTool[];
  via?: "direct" | "gateway";
}

/** The AWS Context read tools, in the backend's order (`agent_context_support.READ_TOOLS`);
 *  the first is the default, the rest are the low-level tools behind "advanced". */
export const AGENT_CONTEXT_TOOLS: readonly AgentContextTool[] = [
  "AgenticRetrieveStream", "SearchAgentContext", "TraverseAgentContext", "ExecuteSql",
];
export const DEFAULT_AGENT_CONTEXT_TOOLS: AgentContextTool[] = ["AgenticRetrieveStream"];
export const CONTEXT_GATEWAY_TOOLS: readonly AgentContextTool[] = [...AGENT_CONTEXT_TOOLS, "AgenticRetrieve"];

/** Where an Agent Context can be wired: a Harness, an HTTP Strands runtime, or a
 *  Claude Agent SDK container — mirrors `agent_context_support.SUPPORTED_METHODS`. */
export const agentContextSupported = (form: Pick<AgentForm, "method" | "protocol">) =>
  form.method === "harness" || form.method === "container" ||
  (form.method === "zip_runtime" && form.protocol === "http");

/** `tools` in the backend's order, deduplicated; never empty (the default stands in). */
export function agentContextTools(tools: readonly string[] | null | undefined): AgentContextTool[] {
  const picked = CONTEXT_GATEWAY_TOOLS.filter((t) => tools?.includes(t));
  return picked.length ? picked : [...DEFAULT_AGENT_CONTEXT_TOOLS];
}

/** The wizard's advanced switch (design Q5): on ⇒ every read tool, off ⇒
 *  AgenticRetrieveStream alone. */
export const agentContextAdvanced = (choice: AgentContextChoice | null | undefined): boolean =>
  !!choice && choice.tools.some((tool) => tool !== "AgenticRetrieveStream");

export const agentContextToolsFor = (advanced: boolean): AgentContextTool[] =>
  advanced ? [...AGENT_CONTEXT_TOOLS] : [...DEFAULT_AGENT_CONTEXT_TOOLS];

/** The spec's `agent_context`: omitted when the form does not own it, `null` when
 *  nothing is bound (or the method cannot carry one), else the ref. */
export function agentContextSpec(form: AgentForm): Pick<AgentSpecInput, "agent_context"> {
  if (form.agentContext === undefined) return {};
  const choice = form.agentContext;
  if (!choice || !agentContextSupported(form) || !choice.id.trim()) return { agent_context: null };
  return {
    agent_context: {
      agent_context_id: choice.id.trim(),
      ...(choice.via ? { via: choice.via } : {}),
      ...(choice.name.trim() ? { name: choice.name.trim() } : {}),
      tools: agentContextTools(choice.tools),
    },
  };
}

/** How an agent reaches COA: direct (the default) or the workspace's managed COA gateway. */
export type ContextLayerVia = "direct" | "gateway";

/** The namespace a form attaches; `namespaceName` is display-only. `via` absent is
 *  direct, so a choice made before access modes existed (or a prefill) stays direct. */
export interface ContextLayerChoice {
  namespaceId: string;
  namespaceName: string;
  via?: ContextLayerVia;
}

/** A choice's access mode (absent ⇒ direct). */
export const contextLayerVia = (choice: ContextLayerChoice | null | undefined): ContextLayerVia =>
  choice?.via === "gateway" ? "gateway" : "direct";

/** `choice` reaching COA `via` (direct drops the key); `null` stays `null`. */
export function withContextVia(choice: ContextLayerChoice | null, via: ContextLayerVia): ContextLayerChoice | null {
  if (!choice) return null;
  const { namespaceId, namespaceName } = choice;
  return via === "gateway" ? { namespaceId, namespaceName, via } : { namespaceId, namespaceName };
}

/** COA namespace ids are UUIDs (the backend refuses anything else). */
export const NAMESPACE_ID_RE = /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/;

/** Where a context layer can be wired: a Harness, or an HTTP Strands runtime. */
export const contextLayerSupported = (form: Pick<AgentForm, "method" | "protocol">) =>
  form.method === "harness" || (form.method === "zip_runtime" && form.protocol === "http");

/** The spec's `context_layer`: omitted when the form does not own it, `null` when
 *  nothing is attached (or the method cannot carry one), else the ref. `via` is sent
 *  only for gateway mode, the shape the backend stores (a direct ref has no `via`). */
export function contextLayerSpec(form: AgentForm): Pick<AgentSpecInput, "context_layer"> {
  if (form.contextLayer === undefined) return {};
  const choice = form.contextLayer;
  if (!choice || !contextLayerSupported(form) || !choice.namespaceId.trim()) return { context_layer: null };
  return {
    context_layer: {
      namespace_id: choice.namespaceId.trim(),
      ...(choice.namespaceName.trim() ? { namespace_name: choice.namespaceName.trim() } : {}),
      ...(contextLayerVia(choice) === "gateway" ? { via: "gateway" as const } : {}),
    },
  };
}

/** A typed-in namespace id must be a UUID before the form can submit. */
export const contextLayerValid = (form: AgentForm) =>
  !form.contextLayer ||
  !contextLayerSupported(form) ||
  !form.contextLayer.namespaceId.trim() ||
  NAMESPACE_ID_RE.test(form.contextLayer.namespaceId.trim());

/** Whether the form reaches COA through the workspace's managed COA gateway — the
 *  deploy then attaches that gateway itself, so the Gateway picker and the review list
 *  show it as a locked entry rather than a Registry choice. */
export const managedGatewayAttached = (
  form: Pick<AgentForm, "method" | "protocol" | "contextLayer">,
): boolean =>
  contextLayerSupported(form) &&
  !!form.contextLayer?.namespaceId.trim() &&
  contextLayerVia(form.contextLayer) === "gateway";

/** The fresh form a new agent starts on (the classic wizard's `resetForm`). */
export const emptyAgentForm = (method: AgentMethod = "harness"): AgentForm => ({
  method,
  displayName: "",
  name: "",
  modelId: defaultModelForMethod(method),
  modelSource: sourceForMethod(method),
  agentSdk: DEFAULT_AGENT_SDK,
  runtimeConfig: defaultRuntimeConfig(),
  systemPrompt: "",
  maxTokens: "",
  reasoningEffort: EFFORT_NONE,
  maxIterations: String(DEFAULT_MAX_ITERATIONS),
  timeoutSeconds: String(DEFAULT_TIMEOUT_SECONDS),
  tools: [],
  toolkits: [],
  selectedGateway: [],
  selectedMcp: [],
  selectedKbs: [],
  skills: [],
  allowedTools: null,
  nativeTools: method === "harness" ? [...DEFAULT_HARNESS_NATIVE_TOOLS] : [],
  guardrail: "off",
  longTerm: false,
  memoryId: "",
  mcpServers: "",
  sessionFs: true,
  sessionMount: DEFAULT_SESSION_MOUNT,
  outputsFs: false,
  outputsMount: DEFAULT_OUTPUTS_MOUNT,
  s3Mounts: [],
  efsMounts: [],
  catalogMounts: [],
  vpcSubnets: "",
  vpcSgs: "",
  networkProfileId: "",
  protocol: "http",
  mcpTargetName: "",
  mcpStdio: { ...MCP_STDIO_OFF },
  a2aSkills: [],
  byocKind: "code_zip",
  byocUploadId: null,
  byocImageUri: "",
  byocEntrypoint: BYOC_DEFAULT_ENTRYPOINT,
  byocPython: "PYTHON_3_13",
  byocInstallReqs: true,
  byocRawContract: false,
  byocModels: [defaultModelForMethod("byoc", sourceForMethod(method))],
  byocEnvRows: [],
  byocDescription: "",
  byocBuiltins: [],
  authTools: [],
  inbound: "inherit",
  inboundJwt: { ...EMPTY_JWT_FORM },
  strands: emptyStrandsForm(),
  contextLayer: null,
  agentContext: null,
  delegation: null,
});

/** Spec fields read back when an existing agent is loaded into the form. */
export interface StoredAgentSpec {
  display_name?: string | null;
  /** T12 PII protection; absent on every spec written before it existed */
  guardrail?: { enabled?: boolean; mode?: "anonymize" | "block" } | null;
  model_id?: string;
  model_source?: ModelSource;
  agent_sdk?: AgentSdk;
  runtime_config?: RuntimeConfigInput | null;
  // harness-only inference knobs (absent on every spec written before they existed)
  max_tokens?: number | null;
  reasoning_effort?: ReasoningEffort | null;
  // agent-loop bounds (backend defaults 10 / 180 when absent)
  max_iterations?: number;
  timeout_seconds?: number;
  system_prompt?: string;
  tools?: StoredTool[];
  toolkits?: Toolkit[];
  strands_harness?: boolean;
  refund_workshop?: boolean;
  skills?: string[];
  allowed_tools?: string[] | null;
  native_tools?: HarnessNativeTool[];
  knowledge_bases?: KbRef[];
  memory?: { long_term?: boolean; memory_id?: string | null };
  protocol?: "http" | "a2a" | "mcp";
  mcp?: { target_name?: string; stdio_wrapper?: McpStdioWrapperInput | null } | null;
  a2a_skills?: { id?: string; name?: string; description?: string; tags?: string[] }[];
  env?: Record<string, string>;
  filesystem?: {
    session_storage?: { mount_path?: string } | null;
    s3_files?: { access_point_arn?: string; mount_path?: string }[];
    efs?: { access_point_arn?: string; mount_path?: string }[];
    /** catalog picks by id (the server stamps kind and ARN) */
    mounts?: { storage_id?: string; mount_path?: string; mode?: string }[];
    /** the per-session output folder (the server stamps its bucket and project) */
    outputs?: { mount_path?: string } | null;
  };
  /** inline VPC ids (legacy) or a workspace network profile */
  network?: { subnets?: string[]; security_groups?: string[]; profile_id?: string } | null;
  byoc?: ByocConfigInput;
  inbound_auth?: InboundAuth | null;
  context_layer?: ContextLayerRef | null;
  agent_context?: AgentContextRef | null;
  /** Delegation; absent on every spec written before it existed ⇒ off */
  delegation?: DelegationSpec | null;
}

/** What a loaded agent contributes besides the form itself: the gateway configs and
 *  knowledge-base descriptors a re-publish must carry even if the live catalogs no
 *  longer list them, the custom (non-registry) Skill chips, and the stored upload. */
export interface StoredAgentExtras {
  storedGatewayConfig: StoredGatewayConfig;
  specKbs: KbRef[];
  customSkills: { name: string; path: string }[];
  byocUploadId: string | null;
}

/**
 * An existing agent's stored spec as the form a re-publish starts from — the classic
 * wizard's `startEdit` mapping, so both consoles re-publish the same spec. Knobs come
 * back exactly as stored; a spec written before `model_source` existed is a Converse
 * agent (never Mantle), and one without `model_id` means the backend default.
 */
export function formFromStoredSpec(
  method: AgentMethod,
  name: string,
  raw: unknown,
): { form: AgentForm; extras: StoredAgentExtras } {
  const spec = (raw ?? {}) as StoredAgentSpec;
  const base = emptyAgentForm(method);
  const storedModel = spec.model_id ?? specDefaultModelId();
  const tools = spec.tools ?? [];
  const gatewayTools = tools.filter((x) => x.type === "gateway");
  const fs = spec.filesystem;
  const form: AgentForm = {
    ...base,
    displayName: spec.display_name ?? "",
    name,
    modelId: storedModel,
    modelSource: spec.model_source ?? "bedrock",
    agentSdk: spec.agent_sdk ?? base.agentSdk,
    runtimeConfig: spec.runtime_config ?? null,
    systemPrompt: spec.system_prompt ?? "",
    maxTokens: spec.max_tokens == null ? "" : String(spec.max_tokens),
    reasoningEffort: spec.reasoning_effort ?? EFFORT_NONE,
    maxIterations: String(spec.max_iterations ?? DEFAULT_MAX_ITERATIONS),
    timeoutSeconds: String(spec.timeout_seconds ?? DEFAULT_TIMEOUT_SECONDS),
    tools: tools.filter((x) => x.type === "builtin").map((x) => x.name),
    toolkits: (spec.toolkits ?? []).filter((k) => TOOLKITS.some((x) => x.name === k)),
    strandsHarness: spec.strands_harness ?? false,
    refundWorkshop: spec.refund_workshop ?? false,
    refundAgentIdentity: spec.refund_workshop ?? false,
    selectedGateway: gatewayTools.map((x) => x.name),
    // an mcp tool carrying auth is an Identity row, not a catalog pick
    selectedMcp: tools.filter((x) => x.type === "mcp" && !isAuthTool(x)).map((x) => x.name),
    selectedKbs: (spec.knowledge_bases ?? []).map((k) => k.kb_id),
    skills: spec.skills ?? [],
    allowedTools: spec.allowed_tools ?? null,
    nativeTools: method === "harness" ? spec.native_tools ?? [] : [],
    longTerm: spec.memory?.long_term ?? true,
    exportedCode: !!(spec as { code_bundle?: unknown }).code_bundle,
    guardrail: spec.guardrail?.enabled ? (spec.guardrail.mode ?? "anonymize") : "off",
    memoryId: spec.memory?.memory_id ?? "",
    mcpServers: spec.env?.LAUNCHPAD_MCP_SERVERS ?? "",
    sessionFs: fs ? fs.session_storage != null : true,
    sessionMount: fs?.session_storage?.mount_path ?? DEFAULT_SESSION_MOUNT,
    outputsFs: Boolean(fs?.outputs),
    outputsMount: fs?.outputs?.mount_path ?? DEFAULT_OUTPUTS_MOUNT,
    s3Mounts: (fs?.s3_files ?? []).map((m) => ({ arn: m.access_point_arn ?? "", path: m.mount_path ?? "" })),
    efsMounts: (fs?.efs ?? []).map((m) => ({ arn: m.access_point_arn ?? "", path: m.mount_path ?? "" })),
    catalogMounts: catalogRowsFromSpec(fs),
    vpcSubnets: (spec.network?.subnets ?? []).join(", "),
    vpcSgs: (spec.network?.security_groups ?? []).join(", "),
    networkProfileId: spec.network?.profile_id ?? "",
    protocol: spec.protocol ?? "http",
    mcpTargetName: spec.mcp?.target_name ?? "",
    mcpStdio: mcpStdioFromSpec(spec.mcp?.stdio_wrapper),
    a2aSkills: (spec.a2a_skills ?? []).map((s) => ({
      name: s.name ?? "",
      description: s.description ?? "",
      tags: (s.tags ?? []).join(", "),
    })),
  };
  if (method === "byoc" && spec.byoc) {
    Object.assign(form, {
      byocKind: spec.byoc.artifact_kind,
      byocUploadId: spec.byoc.upload_id ?? null,
      byocImageUri: spec.byoc.image_uri ?? "",
      byocEntrypoint: spec.byoc.entrypoint ?? "main.py",
      byocPython: spec.byoc.python_version ?? "PYTHON_3_13",
      byocInstallReqs: spec.byoc.install_requirements ?? true,
      byocRawContract: spec.byoc.invoke_contract === "raw",
      // a spec stored before allowed_models existed reads back as its one model
      byocModels: spec.byoc.allowed_models?.length ? spec.byoc.allowed_models : [storedModel],
      byocDescription: spec.system_prompt ?? "",
      byocEnvRows: Object.entries(spec.env ?? {}).map(([key, value]) => ({ key, value })),
      byocBuiltins: byocBuiltinsFromStored(tools),
    });
  }
  form.authTools = tools.filter(isAuthTool).map(authRowFromStored);
  if (method === "zip_runtime") form.strands = strandsFormFromSpec(raw);
  form.contextLayer = spec.context_layer?.namespace_id
    ? {
        namespaceId: spec.context_layer.namespace_id,
        namespaceName: spec.context_layer.namespace_name ?? "",
        ...(spec.context_layer.via === "gateway" ? { via: "gateway" as const } : {}),
      }
    : null;
  form.agentContext = spec.agent_context?.agent_context_id
    ? {
        id: spec.agent_context.agent_context_id,
        name: spec.agent_context.name ?? "",
        tools: agentContextTools(spec.agent_context.tools),
        ...(spec.agent_context.via === "gateway" ? { via: "gateway" as const } : {}),
      }
    : null;
  // labels are the ids until the wizard's Delegation field has the agent list
  form.delegation = delegationFormFromSpec(spec.delegation);
  const inbound = choiceFromSpec(spec.inbound_auth);
  form.inbound = inbound.choice;
  form.inboundJwt = inbound.form;
  const storedGatewayConfig: StoredGatewayConfig = Object.fromEntries(
    gatewayTools.flatMap((tool) =>
      tool.config?.record_id && tool.config.gateway_id
        ? [[tool.name, {
            record_id: tool.config.record_id,
            gateway_id: tool.config.gateway_id,
            ...(Array.isArray(tool.config.tools) && tool.config.tools.length
              ? { tools: tool.config.tools.map(String) }
              : {}),
          }]]
        : [],
    ),
  );
  return {
    form,
    extras: {
      storedGatewayConfig,
      specKbs: spec.knowledge_bases ?? [],
      // custom (non-registry) skill paths get their chip name from the path tail
      customSkills: (spec.skills ?? [])
        .filter((p) => p.includes("/agent-skills/"))
        .map((p) => ({ name: skillNameFromPath(p), path: p })),
      byocUploadId: method === "byoc" ? spec.byoc?.upload_id ?? null : null,
    },
  };
}

/** What the builders need from the live catalogs. */
export interface AgentFormCatalogs {
  gatewayTargets: AttachableMcp[];
  remoteMcp: AttachableMcp[];
  /** gateway configs carried by a loaded spec (re-publish of a gone record) */
  storedGatewayConfig: StoredGatewayConfig;
  kbInfo: (id: string) => KbRef;
}

// Gateway attachments as ToolRefs. Shared by the harness and zip_runtime
// branches below: the harness service performs the token exchange declaratively,
// a generated runtime does it in code, but the spec shape is the same one.
export const gatewayToolRefs = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedGateway.map((n) => {
    const server = cat.gatewayTargets.find((item) => item.name === n);
    const stored = cat.storedGatewayConfig[n];
    // the stored callable list stays with the SAME record; a different record starts
    // from its own target scope (the deployer's ``<name>___*``)
    const kept = stored?.tools && stored.record_id === server?.record_id ? { tools: stored.tools } : {};
    const config =
      server?.record_id && server.gateway_id
        ? { record_id: server.record_id, gateway_id: server.gateway_id, ...kept }
        : stored;
    return { type: "gateway", name: n, ...(config ? { config } : {}) };
  });

const mcpToolRefs = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedMcp.flatMap((n) => {
    const server = cat.remoteMcp.find((m) => m.name === n);
    if (!server) return [];
    // the catalog hides a user name and password in the URL; the backend takes them from the record
    const hidden = server.url.includes("***@") ? { record_id: server.record_id } : {};
    return [{ type: "mcp", name: n, config: { url: server.url, ...hidden } }];
  });

export const byocEnv = (rows: EnvRow[]) =>
  Object.fromEntries(
    rows.map((row) => [row.key.trim(), row.value] as const).filter(([k]) => k.length > 0),
  );

/** The byoc builtin declarations a stored tool list states (catalog order, no dupes). */
export const byocBuiltinsFromStored = (tools: { type: string; name: string }[]): ByocBuiltin[] =>
  BYOC_BUILTINS.filter((name) => tools.some((x) => x.type === "builtin" && x.name === name));

/** The checked byoc builtins as bare ToolRefs (no config, no auth). */
export const byocBuiltinRefs = (builtins: readonly string[]) =>
  BYOC_BUILTINS.filter((name) => builtins.includes(name)).map((name) => ({ type: "builtin", name }));

export const byocModelList = (models: string[]) => models.map((m) => m.trim()).filter(Boolean);

/** Any S3 Files / EFS / S3 bucket mount: inline by ARN, or picked from the catalog. */
export const hasByoMounts = (form: Pick<AgentForm, "s3Mounts" | "efsMounts"> & { catalogMounts?: readonly CatalogMountRow[] }) =>
  form.s3Mounts.length > 0 || form.efsMounts.length > 0 || (form.catalogMounts?.length ?? 0) > 0;

/** An S3 Files / EFS mount (NFS): a VPC mount in a VPC, an endpoint mount on PUBLIC
 *  (Runtime platform V2). An S3 bucket mount is neither — it works on PUBLIC and VPC alike. */
export const hasNfsMounts = (form: Pick<AgentForm, "s3Mounts" | "efsMounts"> & { catalogMounts?: readonly CatalogMountRow[] }) =>
  form.s3Mounts.length > 0 || form.efsMounts.length > 0 || (form.catalogMounts ?? []).some(rowNeedsVpc);

/** Each S3 Files / EFS mount of the form (inline or catalog, where the method takes
 *  them) with the route it takes: `vpc` through the mount targets of the agent's network
 *  (a profile, or a container's inline ids), `endpoint` through the regional endpoint. */
export function nfsMountRoutes(form: AgentForm): { path: string; label: string; route: MountRoute }[] {
  if (!byoMountsAllowed(form.method)) return [];
  const route = mountRoute({ networkProfileId: form.networkProfileId, inlineVpc: inlineVpcSet(form) });
  return [
    ...form.s3Mounts.map((m) => ({ path: m.path, label: "S3 Files", route })),
    ...form.efsMounts.map((m) => ({ path: m.path, label: "EFS", route })),
    ...(form.catalogMounts ?? []).filter(rowNeedsVpc).map((r) => ({
      path: r.path || `/mnt/${r.storageId}`, label: r.storageId, route,
    })),
  ];
}

/** The agent mounts an S3 bucket entry from the catalog. */
export const hasBucketMounts = (form: Pick<AgentForm, "catalogMounts">) =>
  (form.catalogMounts ?? []).some((r) => r.kind === "s3bucket");

/**
 * `inbound_auth` as the form states it: nothing for a method that cannot carry a
 * JWT authorizer or a form that does not own the choice, `null` for inherit
 * (drops a stored pin), else the pin.
 */
export function inboundAuthSpec(form: AgentForm): Pick<AgentSpecInput, "inbound_auth"> {
  if (form.inbound === undefined || !inboundCapable(form.method, form.protocol)) return {};
  return { inbound_auth: inboundAuthFromChoice(form.inbound, form.inboundJwt ?? EMPTY_JWT_FORM) ?? null };
}

/** The inbound choice's gate: a JWT pin needs a valid authorizer config. */
export const inboundValid = (form: AgentForm) =>
  form.inbound !== "jwt" ||
  !inboundCapable(form.method, form.protocol) ||
  jwtFormProblem(form.inboundJwt ?? EMPTY_JWT_FORM) === null;

/** The byoc artifact block both byoc flavours (agent, MCP server) send. */
const byocArtifact = (form: AgentForm) => {
  const kind = form.byocKind;
  return {
    artifact_kind: kind,
    ...(kind === "container_image"
      ? { image_uri: form.byocImageUri.trim() }
      : { upload_id: form.byocUploadId ?? "" }),
    ...(kind === "code_zip"
      ? {
          entrypoint: form.byocEntrypoint.trim() || BYOC_DEFAULT_ENTRYPOINT,
          python_version: form.byocPython,
          install_requirements: form.byocInstallReqs,
        }
      : {}),
  };
};

/**
 * A byoc artifact hosted as an MCP server: no model, memory, tools or inbound
 * choice — the platform grants it none and wires its JWT inbound and Gateway
 * target itself (`backend/app/services/mcp_servers.py`).
 */
/** `filesystem` — the session storage plus the BYO S3 Files / EFS mounts (every
 *  method, storage-mounts §3) and the catalog picks (`mounts`, §4); shared by the
 *  ordinary, BYOC and MCP server specs. */
export function filesystemSpec(form: AgentForm): Pick<AgentSpecInput, "filesystem"> {
  return {
    filesystem: {
      // an explicit null is "off" (an absent key means the default, on)
      session_storage: form.sessionFs ? { mount_path: form.sessionMount } : null,
      s3_files: form.s3Mounts.map((m) => ({ access_point_arn: m.arn, mount_path: m.path })),
      efs: form.efsMounts.map((m) => ({ access_point_arn: m.arn, mount_path: m.path })),
      mounts: catalogMountsSpec(form.catalogMounts ?? []),
      // the Harness drops an S3 bucket mount, so it never carries the folder; omitted
      // when off (a re-publish replaces the stored spec, so absent = off)
      ...(form.outputsFs && form.method !== "harness" ? { outputs: { mount_path: form.outputsMount } } : {}),
    },
  };
}

/** A container agent's legacy inline network (BYO mounts, no profile): any id typed. */
export const inlineVpcSet = (form: Pick<AgentForm, "method" | "vpcSubnets" | "vpcSgs">) =>
  form.method === "container" && (splitIds(form.vpcSubnets).length > 0 || splitIds(form.vpcSgs).length > 0);

/**
 * `network` for every method (projects §12.6): the chosen profile reference (the
 * backend resolves it to subnets + security groups at deploy time); for a container
 * with BYO mounts, no profile and inline ids, the legacy inline ids; otherwise omitted
 * ⇒ PUBLIC (its S3 Files / EFS mounts are endpoint mounts then).
 * A re-publish replaces the stored spec, so leaving a profile is just omitting it.
 */
export function networkSpec(form: AgentForm): Pick<AgentSpecInput, "network"> {
  if (form.networkProfileId) {
    const ref: NetworkProfileRefInput = { profile_id: form.networkProfileId };
    return { network: ref };
  }
  if (form.method === "container" && hasNfsMounts(form) && inlineVpcSet(form)) {
    return { network: { subnets: splitIds(form.vpcSubnets), security_groups: splitIds(form.vpcSgs) } };
  }
  return {};
}

/** `network: {profile_id}` — a workspace network profile reference. */
export interface NetworkProfileRefInput {
  profile_id: string;
}

/** The network step is complete: "VPC profile" needs a profile picked. */
export const networkValid = (form: AgentForm) => !(form.networkVpc && !form.networkProfileId);

/** Only a Runtime form's explicit selection is posted. Legacy/unowned fields
 *  stay omitted so neither opening an edit nor a classic save installs defaults. */
export function runtimeConfigSpec(form: AgentForm): Pick<AgentSpecInput, "runtime_config"> {
  return runtimeConfigSupported(form.method) && form.runtimeConfig != null
    ? { runtime_config: { ...form.runtimeConfig } }
    : {};
}

export function buildMcpServerSpec(form: AgentForm): AgentSpecInput {
  const env = byocEnv(form.byocEnvRows);
  // code_zip + stdio on only (mcpStdioSpec returns null otherwise)
  const stdio = mcpStdioSpec(form.mcpStdio, form.byocKind);
  return {
    name: form.name,
    ...displayNameField(form),
    method: "byoc",
    protocol: "mcp",
    // optional for byoc; doubles as the server's description
    system_prompt: form.byocDescription,
    ...(Object.keys(env).length ? { env } : {}),
    mcp: { target_name: form.mcpTargetName.trim(), ...(stdio ? { stdio_wrapper: stdio } : {}) },
    byoc: byocArtifact(form) as ByocConfigInput,
    ...filesystemSpec(form),
    ...networkSpec(form),
    ...runtimeConfigSpec(form),
  };
}

export function buildByocSpec(form: AgentForm): AgentSpecInput {
  if (form.protocol === "mcp") return buildMcpServerSpec(form);
  const env = byocEnv(form.byocEnvRows);
  const models = byocModelList(form.byocModels);
  const kind = form.byocKind;
  const tools = [...byocBuiltinRefs(form.byocBuiltins), ...authToolRefs(form.authTools)];
  return {
    name: form.name,
    ...displayNameField(form),
    method: "byoc",
    // the execution role scopes bedrock:InvokeModel to exactly the allowed-models
    // list; entry [0] is the primary the backend injects as env MODEL_ID (the whole
    // list goes in as ALLOWED_MODEL_IDS; user env rows win for both)
    model_id: models[0],
    model_source: form.modelSource,
    // spec.system_prompt is optional for byoc; the field doubles as a description
    system_prompt: form.byocDescription,
    ...guardrailSpec(form),
    memory: { short_term: true, long_term: false },
    ...(Object.keys(env).length ? { env } : {}),
    // byoc tools are declarations for the member's own code: builtin IAM grants
    // (browser / code-interpreter) and outbound-auth rows
    ...(tools.length ? { tools } : {}),
    ...inboundAuthSpec(form),
    byoc: {
      artifact_kind: kind,
      ...(kind === "container_image"
        ? { image_uri: form.byocImageUri.trim() }
        : { upload_id: form.byocUploadId ?? "" }),
      ...(kind === "code_zip"
        ? {
            entrypoint: form.byocEntrypoint.trim() || BYOC_DEFAULT_ENTRYPOINT,
            python_version: form.byocPython,
            install_requirements: form.byocInstallReqs,
          }
        : {}),
      invoke_contract: form.byocRawContract ? "raw" : "launchpad_prompt",
      allowed_models: models,
    },
    ...filesystemSpec(form),
    ...networkSpec(form),
    ...runtimeConfigSpec(form),
  };
}

/** A managed Harness, or an agent converted from one, with long-term memory off and no
 *  memory of its own is deployed without AgentCore Memory (the backend stores the same): it knows a conversation only
 *  while its Runtime session lives. */
export const harnessForgets = (form: Pick<AgentForm, "method" | "longTerm" | "memoryId" | "exportedCode">) =>
  (form.method === "harness" || !!form.exportedCode) && !form.longTerm && !form.memoryId;

export const usesStrandsHarness = (form: AgentForm) =>
  form.method === "zip_runtime" && form.protocol === "http" && !!form.strandsHarness;

export function buildOrdinarySpec(form: AgentForm, cat: AgentFormCatalogs): AgentSpecInput {
  const { method, maxTokens, maxIterations, timeoutSeconds, protocol, skills } = form;
  if (form.refundWorkshop && method === "zip_runtime") {
    return {
      method, name: form.name, model_id: form.modelId, model_source: "bedrock",
      protocol: "http", system_prompt: form.systemPrompt, tools: [], strands_harness: true,
      refund_workshop: true, memory: { short_term: false, long_term: false },
      filesystem: { session_storage: null, s3_files: [], efs: [] }, inbound_auth: { mode: "iam" },
      ...agentContextSpec(form), ...networkSpec(form), ...runtimeConfigSpec(form),
    };
  }
  // the reasoning effort the ordinary harness form would send (null ⇒ omitted)
  const ordinaryEffort = effectiveEffort({
    model_id: form.modelId,
    model_source: form.modelSource,
    reasoning_effort: form.reasoningEffort,
  });
  return {
    name: form.name,
    ...displayNameField(form),
    method,
    model_id: form.modelId.trim(), // a pasted custom id may carry stray whitespace
    model_source: form.modelSource,
    // container only — the other methods have no SDK choice to express
    ...(method === "container" ? { agent_sdk: form.agentSdk } : {}),
    // harness-only inference knobs: sent only when set (and, for the effort, only
    // for a model/source pairing the backend accepts) — never for the other methods,
    // whose schema refuses them
    ...(method === "harness" && intOrNull(maxTokens)
      ? { max_tokens: intOrNull(maxTokens) as number }
      : {}),
    ...(method === "harness" && ordinaryEffort ? { reasoning_effort: ordinaryEffort } : {}),
    // loop bounds round-trip as stored (the form starts on the backend defaults)
    ...(intOrNull(maxIterations) ? { max_iterations: intOrNull(maxIterations) as number } : {}),
    ...(intOrNull(timeoutSeconds) ? { timeout_seconds: intOrNull(timeoutSeconds) as number } : {}),
    system_prompt: form.systemPrompt,
    tools:
      method === "harness"
        ? [
            ...form.tools.map((n) => ({ type: "builtin", name: n })),
            ...gatewayToolRefs(form, cat),
            ...mcpToolRefs(form, cat),
          ]
        : method === "container"
          ? mcpToolRefs(form, cat)
          : // An HTTP zip runtime calls the shared Gateway from generated client
            // code; the A2A template carries no MCP client.
            method === "zip_runtime" && protocol === "http"
            ? [...gatewayToolRefs(form, cat), ...authToolRefs(form.authTools)]
            : [],
    ...guardrailSpec(form),
    memory: {
      short_term: !harnessForgets(form),
      long_term: form.longTerm,
      ...(form.memoryId ? { memory_id: form.memoryId } : {}),
    },
    ...(method === "zip_runtime"
      ? {
          protocol,
          ...(protocol === "a2a"
            ? {
                a2a_skills: (() => {
                  const rows = form.a2aSkills.filter((s) => s.name.trim());
                  const ids = skillIds(rows);
                  return rows.map((s, i) => ({
                    id: ids[i],
                    name: s.name.trim(),
                    description: s.description.trim(),
                    tags: s.tags.split(",").map((x) => x.trim()).filter(Boolean),
                  }));
                })(),
              }
            : {}),
        }
      : {}),
    // zip_runtime only, and never together with A2A — the backend rejects both.
    ...(usesStrandsHarness(form)
      ? { strands_harness: true }
      : {}),
    ...(method === "zip_runtime" && protocol === "http" && form.toolkits.length
      ? { toolkits: form.toolkits }
      : {}),
    // Strands builder options (SB-1): only what is set, so an agent using none
    // posts the spec it always did
    ...(method === "zip_runtime"
      ? strandsSpec(form.strands, { protocol, modelId: form.modelId.trim(), modelSource: form.modelSource })
      : {}),
    ...(form.selectedKbs.length ? { knowledge_bases: form.selectedKbs.map(cat.kbInfo) } : {}),
    ...((method === "harness" || method === "container" || method === "zip_runtime") &&
    skills.length
      ? { skills }
      : {}),
    ...(method === "harness"
      ? { allowed_tools: form.allowedTools, native_tools: form.nativeTools }
      : {}),
    ...inboundAuthSpec(form),
    ...contextLayerSpec(form),
    ...agentContextSpec(form),
    ...delegationSpec({ method, protocol, delegation: form.delegation }),
    ...(method === "container" && form.mcpServers.trim()
      ? { env: { LAUNCHPAD_MCP_SERVERS: form.mcpServers.trim() } }
      : {}),
    ...(method === "harness" || method === "zip_runtime" || method === "container"
      ? filesystemSpec(form)
      : {}),
    ...networkSpec(form),
    ...runtimeConfigSpec(form),
  } as AgentSpecInput;
}

/** `display_name` only when the member typed one (trimmed, like the backend). */
const displayNameField = (form: AgentForm): { display_name?: string } =>
  form.displayName.trim() ? { display_name: form.displayName.trim() } : {};

/** The one env key the (non-BYO) form sets: the container agent's MCP server config. */
const FORM_OWNED_ENV_KEY = "LAUNCHPAD_MCP_SERVERS";

/** The spec a create / re-publish posts for the form. */
export const buildAgentSpec = (form: AgentForm, cat: AgentFormCatalogs): AgentSpecInput =>
  form.method === "byoc" ? buildByocSpec(form) : buildOrdinarySpec(form, cat);

/**
 * Spec fields no form input owns: a converted agent's exported code and its
 * provenance, extra requirements (and, on a converted agent, the source Harness's
 * ranges they were resolved from), tool-description overrides, a canvas artifact.
 * A re-publish replaces the stored spec wholesale (`POST /api/agents/{id}/redeploy`),
 * so without these a converted agent silently lost its exported code bundle and was
 * rebuilt from the template.
 */
export const REPUBLISH_CARRIED_FIELDS = [
  "code",
  "code_bundle",
  "agent_context", // the classic wizard has no Agent Context input; the V2 form states it
  "context_layer", // the classic wizard has no context-layer input; the V2 form states it
  "conversion_notes",
  // the classic wizard has no delegation input; the V2 form states it (null ⇒ off)
  "delegation",
  // the classic wizard has no inbound input; the V2 form states it (null ⇒ inherit)
  "inbound_auth",
  "runtime_config", // classic has no controls; V2 posts an explicit choice only when owned
  // a converted agent's re-resolve input when the platform's pins move past its own
  "requirement_ranges",
  "requirements",
  "source_harness",
  "studio_flow",
  "tool_description_overrides",
] as const;

/**
 * Per-tool fields a re-publish carries from the stored tool of the same type and
 * name when the built tool does not state them. The Identity rows always state
 * `auth` (an object, or `null` for "open on purpose"), so this only fills in a
 * tool some other path built — an auth block is never dropped by omission.
 */
export const REPUBLISH_CARRIED_TOOL_FIELDS = ["auth"] as const;

function carryToolFields(
  built: AgentSpecInput["tools"],
  stored: unknown,
): AgentSpecInput["tools"] {
  if (!built || !Array.isArray(stored)) return built;
  const byKey = new Map(
    (stored as StoredTool[]).map((tool) => [`${tool.type}:${tool.name}`, tool as unknown as Record<string, unknown>]),
  );
  return built.map((tool) => {
    const prior = byKey.get(`${tool.type}:${tool.name}`);
    if (!prior) return tool;
    const carried = Object.fromEntries(
      REPUBLISH_CARRIED_TOOL_FIELDS.flatMap((key) =>
        !(key in tool) && prior[key] != null ? [[key, prior[key]]] : [],
      ),
    );
    return { ...tool, ...carried };
  });
}

/** A re-publish of `stored`: the form's spec plus the stored fields it does not own. */
export function republishSpec(built: AgentSpecInput, stored: unknown): AgentSpecInput {
  const source = (stored ?? {}) as Record<string, unknown>;
  const carried = Object.fromEntries(
    REPUBLISH_CARRIED_FIELDS.flatMap((key) => (source[key] != null ? [[key, source[key]]] : [])),
  );
  // short-term memory has no form input; an agent deployed without it must not have
  // memory switched on by an unrelated edit. A Harness's follows its two memory inputs
  // (`harnessForgets`), so there it is carried only while the stored agent has it off
  // and neither input changed.
  const storedMemory = source.memory as { short_term?: unknown; long_term?: boolean; memory_id?: string | null } | undefined;
  const carryShort = typeof storedMemory?.short_term === "boolean" && (
    !(built.method === "harness" || source.code_bundle) || (storedMemory.short_term === false
      && !!storedMemory.long_term === !!built.memory?.long_term
      && (storedMemory.memory_id || "") === (built.memory?.memory_id || "")));
  const memory =
    built.memory && carryShort ? { ...built.memory, short_term: storedMemory!.short_term as boolean } : built.memory;
  const tools = carryToolFields(built.tools, source.tools);
  const env = republishEnv(built, source.env);
  return {
    ...carried,
    ...built,
    ...(memory ? { memory } : {}),
    ...(tools ? { tools } : {}),
    ...(env ? { env } : {}),
  } as AgentSpecInput;
}

/**
 * The env a re-publish posts. The form owns `LAUNCHPAD_MCP_SERVERS` (container) and,
 * for a BYO agent, the whole env table; every other stored key belongs to the platform
 * (a converted agent's `GATEWAY_*_URL` / `MEMORY_*_ID` wiring) or to a method with no
 * env input, and the redeploy replaces the stored spec wholesale — so they are carried
 * instead of dropped. `undefined` ⇒ nothing stored and nothing built (omit the field);
 * an explicit `{}` ⇒ the stored env is being cleared on purpose (the server keeps a
 * converted agent's env when the field is omitted).
 */
function republishEnv(built: AgentSpecInput, stored: unknown): Record<string, string> | undefined {
  const prior =
    stored && typeof stored === "object" && !Array.isArray(stored)
      ? (stored as Record<string, string>)
      : {};
  const owned = new Set(built.method === "byoc" ? Object.keys(prior) : [FORM_OWNED_ENV_KEY]);
  const kept = Object.fromEntries(Object.entries(prior).filter(([key]) => !owned.has(key)));
  const env = { ...kept, ...(built.env ?? {}) };
  return Object.keys(env).length || Object.keys(prior).length ? env : undefined;
}

/* ── validation ─────────────────────────────────────────────────────────── */

/** Filesystem problems, per input (all false/empty ⇒ valid). BYO rows only count
 *  where the method mounts them — rows a method switch left behind are not sent. */
export interface FilesystemIssues {
  sessionMount: boolean;
  outputsMount: boolean;
  /** the S3 folder needs platform V2 (a V1 Runtime would be refused after publishing) */
  outputsNeedsV2: boolean;
  /** `s3:<i>` / `efs:<i>` → which half of the row is invalid */
  rows: Record<string, { arn: boolean; path: boolean }>;
  duplicatePaths: boolean;
  /** inline + catalog mounts over `maxMounts` (AgentCore's five entries, session storage and the output folder included) */
  tooMany: boolean;
  vpc: boolean;
}

/** Entries the agent's own session stores take of AgentCore's five: managed session
 *  storage and the S3 output folder (not on the Harness) each count one. */
export const storeCount = (form: Pick<AgentForm, "sessionFs" | "outputsFs" | "method">) =>
  (form.sessionFs ? 1 : 0) + (form.outputsFs && form.method !== "harness" ? 1 : 0);

export function filesystemIssues(form: AgentForm): FilesystemIssues {
  const byo = byoMountsAllowed(form.method);
  const s3Mounts = byo ? form.s3Mounts : [];
  const efsMounts = byo ? form.efsMounts : [];
  const catalogMounts = byo ? (form.catalogMounts ?? []) : [];
  const outputs = form.outputsFs && form.method !== "harness";
  const paths = [
    ...(form.sessionFs ? [form.sessionMount] : []),
    ...(outputs ? [form.outputsMount] : []),
    ...s3Mounts.map((m) => m.path),
    ...efsMounts.map((m) => m.path),
    ...catalogMountsSpec(catalogMounts).map((m) => m.mount_path),
  ];
  const rows: FilesystemIssues["rows"] = {};
  for (const [kind, list] of [["s3", s3Mounts], ["efs", efsMounts]] as const) {
    list.forEach((m, i) => {
      const arn = m.arn.trim().length === 0;
      const path = !MOUNT_RE.test(m.path);
      if (arn || path) rows[`${kind}:${i}`] = { arn, path };
    });
  }
  return {
    sessionMount: form.sessionFs && !MOUNT_RE.test(form.sessionMount),
    outputsMount: outputs && !MOUNT_RE.test(form.outputsMount),
    outputsNeedsV2: outputs && form.runtimeConfig?.platform_version === "V1",
    rows,
    duplicatePaths: new Set(paths).size !== paths.length,
    tooMany: s3Mounts.length + efsMounts.length + catalogMounts.length > maxMounts(storeCount(form)),
    // NFS mounts with no profile: endpoint mounts (platform V2), or a container's legacy
    // inline network — which then needs both its subnets and its security groups
    vpc:
      hasNfsMounts({ s3Mounts, efsMounts, catalogMounts }) &&
      !form.networkProfileId &&
      (inlineVpcSet(form)
        ? splitIds(form.vpcSubnets).length === 0 || splitIds(form.vpcSgs).length === 0
        : endpointMountIssue(form.method, form.runtimeConfig) !== null),
  };
}

export const filesystemValid = (form: AgentForm) => {
  if (!FILESYSTEM_METHODS.includes(form.method)) return true;
  const issues = filesystemIssues(form);
  return (
    !issues.sessionMount &&
    !issues.outputsMount &&
    !issues.outputsNeedsV2 &&
    Object.keys(issues.rows).length === 0 &&
    !issues.duplicatePaths &&
    !issues.tooMany &&
    !issues.vpc
  );
};

/** A picked gateway must still be attachable; one that left the catalog is only
 *  kept when the loaded spec carried no config for it. */
export const gatewaySelectionsValid = (form: AgentForm, cat: AgentFormCatalogs) =>
  form.selectedGateway.every((name) => {
    const live = cat.gatewayTargets.find((gateway) => gateway.name === name);
    if (live) return live.attachable;
    return cat.storedGatewayConfig[name] == null;
  });

export const ECR_IMAGE_RE = /\.dkr\.ecr\./;

/** BYOC artifact problems (all false ⇒ valid). */
export interface ByocIssues {
  models: boolean;
  imageUri: boolean;
  upload: boolean;
  entrypoint: boolean;
  /** protocol "mcp": the Gateway target name (`MCP_TARGET_NAME_RE`) */
  mcpTarget: boolean;
  /** protocol "mcp" with the stdio bridge: its command / arguments (`mcpStdioIssues`) */
  mcpStdio: boolean;
}

/** A Gateway target name, as the backend's `MCP_TARGET_NAME_RE` (no trailing hyphen). */
export const MCP_TARGET_NAME_RE = /^[a-zA-Z0-9](?:-?[a-zA-Z0-9]){0,99}$/;

export function byocIssues(form: AgentForm): ByocIssues {
  const image = form.byocKind === "container_image";
  const mcp = form.protocol === "mcp";
  return {
    // an MCP server is granted no model
    models: !mcp && !form.byocModels.some((m) => m.trim().length > 0),
    mcpTarget: mcp && !MCP_TARGET_NAME_RE.test(form.mcpTargetName.trim()),
    mcpStdio: mcp && Object.values(mcpStdioIssues(form.mcpStdio, form.byocKind)).some(Boolean),
    imageUri: image && !ECR_IMAGE_RE.test(form.byocImageUri.trim()),
    upload: !image && form.byocUploadId == null,
    // a stdio MCP server's entrypoint is the platform bridge (the field is hidden)
    entrypoint:
      form.byocKind === "code_zip" && !(mcp && form.mcpStdio?.on) && !form.byocEntrypoint.trim().endsWith(".py"),
  };
}

export const byocValid = (form: AgentForm) =>
  form.method !== "byoc" || !Object.values(byocIssues(form)).some(Boolean);

/** A workspace Connection as the validation needs it (`GET /api/identity/connections`). */
export interface ConnectionRef {
  name: string;
  kind: ConnectionKind;
  /** "missing" ⇒ an audit row whose provider left the vault — not usable */
  status?: "ready" | "missing";
}

export interface AuthRowIssues {
  name?: "invalid" | "duplicate";
  url?: boolean;
  /** required: byoc / mcp rows need one; missing: not in the workspace catalog;
   *  kind: the name exists as the other kind */
  connection?: "required" | "missing" | "kind";
  mode?: boolean;
  scopes?: boolean;
}

/** Identity-section problems (all empty/false ⇒ valid). */
export interface AuthToolIssues {
  rows: Record<number, AuthRowIssues>;
  /** rows exist on a method/protocol that would not send them */
  unsupported: boolean;
  /** a row names a Connection but the catalog has not loaded (or failed) —
   *  nothing can be verified, so nothing is submitted */
  catalogPending: boolean;
}

export const authToolsCarried = (form: Pick<AgentForm, "method" | "protocol">) =>
  form.method === "byoc" || (form.method === "zip_runtime" && form.protocol === "http");

/**
 * The P0-1 guard: an edited agent whose stored auth names a Connection the
 * workspace no longer has must NOT be re-published with that auth silently
 * dropped — the row stays, flagged, and the form refuses to submit until the
 * member picks a live Connection or removes the tool.
 */
export function authToolIssues(form: AgentForm, connections: ConnectionRef[] | null | undefined): AuthToolIssues {
  const rows: AuthToolIssues["rows"] = {};
  const rowsOf = form.authTools;
  const names = rowsOf.map((row) => row.name.trim());
  const live = (connections ?? []).filter((c) => c.status !== "missing");
  let catalogPending = false;
  rowsOf.forEach((row, i) => {
    const issues: AuthRowIssues = {};
    const name = names[i];
    if (row.type === "rest" ? !REST_TOOL_NAME_RE.test(name) : !name) issues.name = "invalid";
    else if (names.indexOf(name) !== i) issues.name = "duplicate";
    const url = row.url.trim();
    if (form.method !== "byoc" && !/^https?:\/\//.test(url)) issues.url = true;
    if (!row.connection) {
      if (form.method === "byoc" || row.type === "mcp") issues.connection = "required";
    } else if (connections == null) {
      catalogPending = true;
    } else if (!live.some((c) => c.name === row.connection && c.kind === row.kind)) {
      issues.connection = live.some((c) => c.name === row.connection) ? "kind" : "missing";
    }
    if (
      row.connection &&
      (!(SUPPORTED_ACTING_MODES as readonly string[]).includes(row.mode) ||
        (row.mode === "as_user" && row.kind !== "oauth2"))
    )
      issues.mode = true;
    if (row.kind === "oauth2" && splitScopes(row.scopes).some((scope) => scope.length > 256)) issues.scopes = true;
    if (Object.keys(issues).length) rows[i] = issues;
  });
  return { rows, unsupported: rowsOf.length > 0 && !authToolsCarried(form), catalogPending };
}

export const authToolsValid = (form: AgentForm, connections: ConnectionRef[] | null | undefined) => {
  if (form.authTools.length === 0) return true;
  const issues = authToolIssues(form, connections);
  return !issues.unsupported && !issues.catalogPending && Object.keys(issues.rows).length === 0;
};

/** The configure step's gate for launch (the classic `configValid`). `knobIssues`
 *  are the harness knob problems (`knobProblems`), empty for the other methods.
 *  `connections` is the workspace Connection catalog (null while loading). */
export function agentFormValid(
  form: AgentForm,
  cat: AgentFormCatalogs,
  opts: { knobIssues: string[]; byocUploading: boolean; connections?: ConnectionRef[] | null },
): boolean {
  if (!authToolsValid(form, opts.connections)) return false;
  if (!inboundValid(form)) return false;
  if (!networkValid(form)) return false;
  if (!contextLayerValid(form)) return false;
  if (!delegationValid(form)) return false;
  if (runtimeConfigSupported(form.method) && !runtimeConfigValid(form.runtimeConfig)) return false;
  if (form.method === "byoc") {
    return AGENT_NAME_RE.test(form.name) && byocValid(form) && filesystemValid(form) && !opts.byocUploading;
  }
  return (
    AGENT_NAME_RE.test(form.name) &&
    form.systemPrompt.trim().length > 0 &&
    // catalog picks are always non-empty; guards a cleared "Custom model ID…" input
    form.modelId.trim().length > 0 &&
    opts.knobIssues.length === 0 &&
    filesystemValid(form) &&
    gatewaySelectionsValid(form, cat) &&
    (form.method !== "zip_runtime" || strandsValid(form.strands, strandsContext(form)))
  );
}

/** What the Strands builder checks need from the rest of the form. */
export const strandsContext = (form: AgentForm) => ({
  protocol: form.protocol,
  modelId: form.modelId.trim(),
  modelSource: form.modelSource,
  hasKbs: form.selectedKbs.length > 0,
  guardrail: form.guardrail !== "off",
});
