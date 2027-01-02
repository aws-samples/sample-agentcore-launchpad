/** Typed client for the Launchpad backend. */

import i18n from "../i18n";
import type { AgentFinding, AgentFindingsPage, BatchFindings, InsightStore } from "./agent-findings";
import type { KBSourceBody, KnowledgeBaseDetail } from "../pages/KnowledgeBases";
import type {
  EvaluationRunInfo,
  EvaluationRunResultRow,
  EvaluationRunResults,
  EvaluationRunResultsReason,
  EvaluationRunStatus,
  EvaluationScore,
  ExperimentReadiness,
  InsightTrees,
  LogSource,
  RunRecommendation,
  RunRecommendationInputs,
  RunRecommendationKind,
  RunRecommendationSource,
} from "./evaluation";
import { sseEvents } from "./chat";
import { DETAIL_CODES } from "./errors";
import type { ExperimentInfo } from "./experiments";
import type { McpServerOps } from "./api/mcpReviews";
import type { ModelSource, ReasoningEffort } from "./models";
import type { StrandsSpecFields } from "./strands-builder";
import type { UserProject } from "./api/users";
import type { ManagedVideo, ManagedVideoCatalog, VideoCatalog, VideoContent } from "./videos";
import { PROJECT_HEADER, WORKSPACE_HEADER } from "./workspace-header";

export interface AnnouncementContent {
  title: string;
  body: string;
  link_url: string | null;
  link_label: string | null;
}

export interface PublicAnnouncement extends AnnouncementContent {
  id: string;
  published_at: string;
}

export interface Announcement {
  id: string;
  content: AnnouncementContent;
  published_content: AnnouncementContent | null;
  status: "draft" | "published";
  has_unpublished_changes: boolean;
  revision: number;
  created_at: string;
  updated_at: string;
  published_at: string | null;
  created_by: string;
  updated_by: string;
}

export interface AnnouncementPage<T> {
  announcements: T[];
  total: number;
}

export interface StageInfo {
  name: string;
  status: "pending" | "running" | "succeeded" | "skipped" | "failed";
  detail: string;
  started_at?: string;
  ended_at?: string;
}

export interface DeploymentInfo {
  id: string;
  agent_id: string;
  job_id: string | null;
  status: "running" | "succeeded" | "failed";
  stages: StageInfo[];
  started_at: string | null;
  ended_at: string | null;
}

/** What a redeploy of a Studio agent's stored code would do (`GET /api/agents/{id}`). */
export interface StudioPublishView {
  has_code: boolean;
  /** the Bedrock models its code calls: exactly what the execution role will grant */
  models: string[];
  mantle: boolean;
  /** places whose model could not be read from the code; the redeploy needs them named */
  unresolved: string[];
  /** the ids stored for them so far; may be corrected, or cleared once nothing is unresolved */
  allowed_models: string[];
}

/** `POST /api/agents/{id}/studio-redeploy`: what changes; the rest stays as stored. */
export interface StudioRedeployInput {
  network?: { profile_id: string } | null;
  provider_keys?: Record<string, string>;
  /** replaces the stored list; null clears it */
  allowed_models?: string[] | null;
}

/** Whether share links, IM channels and `/v1` reach an agent (`services/external_entry`). */
export interface ExternalEntryState {
  agent_id: string;
  state: "open" | "paused" | "allowed";
  /** `services/command_access` codes, `not_deployed`, `version_unknown` or `specialist` */
  reasons: string[];
  /** agents that can run commands and get this one's questions; only those the reader may see */
  specialists: {
    id: string; name: string; display_name?: string | null;
    /** removed from the console, while AWS may still run it */
    removed?: boolean;
  }[];
  specialists_hidden: number;
  /** ids it calls that no agent of the platform has */
  specialists_missing?: number;
  /** agents it hands on to that can run commands and were allowed themselves */
  specialists_allowed?: number;
  /** an agent behind a `live` endpoint: whether AWS confirmed the version it serves */
  live?: { confirmed: boolean; serves: string | null; latest: string | null } | null;
  entries: { share_links: number; channels: number; api_keys: number };
  /** names of what looks like a secret in its settings, never a value */
  secrets: string[];
  /** what the page shows, sent back with an allow */
  seen: string;
  can_allow: boolean;
  allowed: { by: string; at: string | null; note: string } | null;
  ended: { reason: "revoked" | "changed"; at: string | null; by: string | null } | null;
}

export interface AgentInfo {
  /** a Claude Agent SDK agent whose serving version still has a command line */
  old_template?: boolean;
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  id: string;
  name: string;
  /** Human label from `spec.display_name` (any language); null ⇒ show `name`. */
  display_name?: string | null;
  method: "harness" | "zip_runtime" | "container" | "studio" | "byoc" | "discovered_runtime";
  /** single-agent read of a Studio agent only */
  studio?: StudioPublishView;
  status: "draft" | "deploying" | "active" | "failed" | "deleted";
  arn: string | null;
  resource_id: string | null;
  version: string | null;
  owner: string;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system presets, discovered runtimes and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows, system presets and discovered runtimes. */
  created_by_name?: string | null;
  error: string | null;
  /** `error` in one sentence, without addresses or credentials */
  error_summary?: string | null;
  spec: Record<string, unknown>;
  /** memory flags of the version `live` serves, for a gated agent; null ⇒ `spec` serves */
  serving_memory?: { short_term: boolean; long_term: boolean } | null;
  /** The A2A registry record the last deploy created/refreshed, when Registry was available. */
  registry_record_id?: string | null;
  /**
   * Server-owned system identity; null for every ordinary agent. Set only by the
   * backend for a platform-managed preset — the console never derives it from
   * `spec` or `owner`, and the protected actions are refused server-side too.
   */
  system?: SystemAgentIdentity | null;
  experiment_capability: {
    eligible: boolean;
    system_prompt: boolean;
    tool_descriptions: boolean;
    reason: string | null;
    reason_code: string | null;
  };
  canary_capability: {
    eligible: boolean;
    reason: string | null;
    reason_code: string | null;
    /** "harness" ⇒ the canary A/Bs two existing Harness versions */
    kind?: "harness";
  };
  invoke_capability: {
    eligible: boolean;
    reason: string | null;
    reason_code: string | null;
  };
  /** Absent on older servers; native support is always a server-owned verdict. */
  attachment_capability?: AttachmentCapability;
  /** Inbound auth of the LIVE runtime (deploy-time snapshot; "iam" for rows
   * predating the feature). Discovered imports project their scanned
   * authorizer type here too. */
  inbound_auth_mode?: InboundAuthMode;
  /** The resolved JWT config the runtime was deployed with; null in IAM mode. */
  inbound_auth_config?: { mode: InboundAuthMode; jwt?: JwtInboundConfig | null } | null;
  created_at: string | null;
  updated_at: string | null;
  deployment?: DeploymentInfo;
  deployments?: DeploymentInfo[];
  revision?: number;
}

export interface AttachmentCapability {
  images: boolean;
  text: boolean;
  pdf: "native" | "text" | "unsupported";
  reason_code: string | null;
  accept: string[];
  max_files: number;
  max_file_bytes: number;
  max_total_bytes: number;
}

export interface ChatAttachment {
  name: string;
  media_type: string;
  data: string;
}

export interface ChatAttachmentMetadata {
  name: string;
  media_type: string;
  size: number;
  delivery: "native" | "text" | "pdf_text";
  /** an extracted PDF with pages the agent did not get: how many it has, and which
   *  those are (numbered from 1); blank pages are not among them */
  pages?: number;
  unread_pages?: UnreadPages;
  /** no page of it was read in full */
  mostly_unread?: boolean;
}

export interface UnreadPages {
  /** scans or images */
  image?: number[];
  /** the same with a little text on it, such as a header, which was read */
  mostly_image?: number[];
  /** something is drawn there, but no text could be read */
  no_text?: number[];
}

export interface ChatRequest {
  prompt: string;
  session_id: string | null;
  attachments?: ChatAttachment[];
  /** JWT-inbound agents: `true` sends the member's own Cognito JWT, `false` the
   * workspace M2M token; omitted ⇒ the user JWT when one can be minted. Ignored
   * for IAM agents. */
  as_user?: boolean;
  /** retry the latest failed (or empty) turn: the ledger id of its user message
   *  (`meta.user_message_id`); anything else answers 409 `chat.retry_not_allowed` */
  retry_of?: number;
  /** SB-2 tool-call approval: the tools the user approved on an approval card —
   *  each name lets one paused call of that tool run on this turn */
  approved_tools?: string[];
}

export interface ChatStreamPayload {
  /** heartbeat events: time since the turn started */
  elapsed_ms?: number;
  session_id?: string;
  text?: string;
  name?: string;
  code?: string;
  message?: string;
  /** `error` event: the envelope's detail (e.g. `runtime.unrecognized_reply` → `{sample}`) */
  detail?: Record<string, unknown> | null;
  attachments?: ChatAttachmentMetadata[];
  /** `saved` event: the ledger id of the agent answer just persisted (thumbs target) */
  message_id?: number;
  /** `rule` event (T35): a curated answer replied instead of the model */
  rule_id?: string;
  /** meta of a JWT-inbound agent's turn: who the Runtime authenticated */
  inbound?: { mode: "jwt"; caller: "user_jwt" | "m2m" };
  /** `auth_required` (as_user consent ask) — see AuthRequiredEvent */
  provider?: string;
  tool?: string;
  url?: string;
  scopes?: string[];
  agent_id?: string;
  /** `policy_denied` (Harness): a Gateway tool call a Cedar policy denied; also
   *  carries `tool` — see lib/policy-deny.ts */
  tool_use_id?: string;
  reason?: string;
  policy_id?: string | null;
  /** `policy_denied`: `input` = the call was refused, `output` = a guardrail blocked its
   *  result. Not `phase`: stream frames already use that key for the turn's status. */
  stage?: "input" | "output";
  gateway_id?: string | null;
  /** `approval_required` (SB-2): the paused call's input, masked by the runtime;
   *  also carries `tool` and `tool_use_id` — see lib/tool-approval.ts */
  input?: Record<string, unknown>;
  /** `meta`: the ledger id of this turn's user message — what `retry_of` names */
  user_message_id?: number;
  /** `error`: how the console may retry the turn (`ChatRetryHint` in lib/chat.ts) */
  retry?: unknown;
  /** `error`: the failure is transient (throttling, a dropped stream) */
  transient?: boolean;
}

export interface ChatHistoryMessage {
  /** ledger id (feedback target); present for every replayed item */
  id?: number;
  /** the caller's current thumbs verdict on this answer */
  verdict?: FeedbackVerdict | null;
  role: string;
  text: string;
  name: string | null;
  /** ISO time the row was saved */
  at?: string | null;
  /** a restored `policy` row: the one Gateway the agent attaches (its card's link) */
  gateway_id?: string | null;
  attachments?: ChatAttachmentMetadata[];
  /** T35: `rule:<id>` when a curated answer, not the model, produced this reply */
  answered_by?: string | null;
  /** SB-1: an agent answer's parsed value under its output schema (absent / null: none) */
  structured?: unknown;
}

export interface SystemAgentIdentity {
  managed: true;
  key: string;
  label: string;
  skill_version: string | null;
  protected_actions: string[];
}

/** `GET /api/agents/{id}/conversions` — the runtime twins a harness was converted into. */
export interface AgentConversionsResult {
  source: { id: string; name: string; method: AgentInfo["method"]; status: AgentInfo["status"] };
  /** newest first; each carries its latest `deployment` */
  conversions: AgentInfo[];
}

/** The fields of an experiment row the assistant's NEXT STEPS reads (`GET /api/experiments`). */
export interface ExperimentSummary {
  id: string;
  name: string;
  agent_id: string;
  agent_name: string;
  status: string;
  stage: string;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

export type SystemPresetStatus =
  | "configuration_required"
  | "not_installed"
  | "deploying"
  | "uninstalling"
  | "active"
  | "failed";

/** The maintenance operation that currently owns a preset row (uninstall job). */
export interface SystemPresetOperation {
  kind: "uninstall";
  job_id: string;
  job_status: "queued" | "running" | "succeeded" | "failed";
  attempt: number;
  error: string | null;
  /** the teardown failed (or its worker died) and another uninstall may retry it */
  retryable: boolean;
}

/** One row of `GET /api/system-agents` — ledger-only, never an AWS read. */
export interface SystemPresetInfo {
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  key: string;
  name: string;
  label: string;
  description: string;
  method: "harness";
  skill_version: string;
  installed_skill_version: string | null;
  update_available: boolean;
  status: SystemPresetStatus;
  /** what the workspace still lacks; `code` is localized, `message` is the fallback */
  requirements: { code: string; message: string }[];
  /** a live ordinary agent holding the reserved name (the preset never adopts it) */
  name_collision: { agent_id: string; agent_name: string; method: string } | null;
  agent_id: string | null;
  agent_status: string | null;
  error: string | null;
  job_id: string | null;
  deployment_id: string | null;
  deployment_status: string | null;
  model_id: string | null;
  model_source: string | null;
  knowledge_bases: { kb_id: string; name: string; description: string }[];
  allowed_tools: string[];
  /** persistent memory contract of the preset (`disabled`, or `dedicated`: a Memory of its own, short-term events only) */
  memory: string;
  /** the administrator-editable members as stored (`{}` when not installed) */
  settings: SystemPresetSettings | Record<string, never>;
  /** this build's catalogue defaults for the same members */
  defaults: SystemPresetSettings;
  editable_fields: SystemPresetEditableField[];
  /** set while an uninstall job owns the row (status `uninstalling`) */
  operation: SystemPresetOperation | null;
  /** SE-043: the preset's Skill as its own Registry record — the ledger mapping
   *  (identifiers + registered release; approval is read in the Registry), `null`
   *  until an administrator registers it (or a deploy's register stage does). */
  skill_registration: SystemSkillRegistration | null;
  /** administrator + active preset + prerequisites: may register/verify the Skill */
  can_register_skill: boolean;
  /** server verdicts per operation: administrator + operation-specific readiness */
  can_install: boolean;
  can_repair: boolean;
  /** editing the stored settings = a repair with an explicit body (admin + settled) */
  can_configure: boolean;
  can_uninstall: boolean;
  updated_at: string | null;
}

/** Ledger-side association of a system preset's published Skill release with its
 *  Registry record (`GET /api/system-agents[].skill_registration`). */
export interface SystemSkillRegistration {
  record_id: string | null;
  /** `creating` = durable intent, no record id yet; `registered` = record id known */
  status: "creating" | "registered";
  release_version: string | null;
  release_digest: string | null;
  /** the immutable `system-skills/<name>/<version>-<digest12>/` S3 URI */
  path: string | null;
  updated_at: string | null;
}

/** `POST /api/system-agents/{key}/skill-registration` — one Registry write at most,
 *  no S3 write, no Harness re-publish. `created` = a new record (submitted for review,
 *  never approved here); `changed` without `created` = the descriptor rolled forward to
 *  a newer release (DRAFT, needs review); neither = identical release, no-op. */
export interface SystemSkillRegistrationResult {
  preset_key: string;
  record: RegistryRecordOut;
  created: boolean;
  changed: boolean;
  submitted: boolean;
  note: string | null;
  skill: { name: string; version: string | null; digest: string; path: string | null; files: string[] };
  preset: SystemPresetInfo;
}

/** The server-owned `system` member of a Registry record (SE-043): present exactly
 *  when the workspace ledger maps the record to a system preset's Skill. Derived from
 *  the ledger, never from descriptors or tags — a client cannot claim it. */
export interface RegistryRecordSystem {
  managed: true;
  preset_key: string;
  label: string;
  skill_version: string | null;
  release_digest: string | null;
  path: string | null;
  /** content mutations refused for everyone (`edit`, `replace`, `reimport`, `delete`) */
  protected_actions: string[];
  /** lifecycle actions an administrator may still run */
  admin_actions: string[];
}

/** SearchDiscoverableRegistryRecords ranking. */
export type RegistrySearchType = "HYBRID" | "SEMANTIC" | "KEYWORD";

export interface RegistrySearchResult {
  records: RegistryRecordOut[];
  /** the ranking the service used — KEYWORD where a requested HYBRID / SEMANTIC is unsupported */
  search_type: RegistrySearchType;
  requested_search_type: RegistrySearchType;
  /** more results existed past the console's cap */
  truncated: boolean;
}

/** Agents use the files of a Skill that the caller may not deploy, so they may not change them. */
export interface SkillContentLock {
  /** the agents the caller sees */
  agents: string[];
  /** there are some they do not see */
  others: boolean;
  ask: "deployer" | "admin";
}

/** A Registry record as `GET /api/registry/records[/{id}]` projects it. */
export interface RegistryRecordOut {
  system: RegistryRecordSystem | null;
  /** null when the caller may change the files of this Skill, as far as the agents that use it go */
  content_lock?: SkillContentLock | null;
  record_id: string;
  name: string;
  description: string;
  type: "A2A" | "MCP" | "AGENT_SKILLS";
  status: string;
  status_reason?: string | null;
  version: string | null;
  descriptors?: Record<string, unknown>;
  created_at: string | null;
  updated_at: string | null;
}

/** One managed KB as `GET /api/knowledge-bases` lists it (the members the preset
 *  editor needs; only ACTIVE + MANAGED rows are mountable). */
export interface AttachableKnowledgeBase {
  kb_id: string;
  name: string;
  description?: string;
  status?: string;
  type?: string;
}

/** `GET /api/registry/attachables` — APPROVED registry records an agent can mount. */
export interface AttachableMcpServer {
  name: string;
  description: string;
  url: string;
  /** a Gateway target (token exchange by the platform) vs a remote MCP URL */
  gateway: boolean;
  record_id: string;
  gateway_id: string | null;
  gateway_arn: string | null;
  attachable: boolean;
  attachability_reason: string | null;
  auth_type: "aws_iam" | "none" | "oauth" | null;
}

export interface AttachableSkillRow {
  name: string;
  description: string;
  path: string;
}

export interface RegistryAttachables {
  mcp_servers: AttachableMcpServer[];
  skills: AttachableSkillRow[];
}

export type SystemPresetEditableField =
  | "model_id"
  | "model_source"
  | "max_tokens"
  | "reasoning_effort"
  | "system_prompt"
  | "max_iterations"
  | "timeout_seconds"
  | "knowledge_bases";

/** The members an administrator may change on a system preset. `max_tokens` is the
 *  per-model-call output ceiling (harness `bedrockModelConfig.maxTokens`), not a
 *  spend cap and not the loop limits `max_iterations` / `timeout_seconds`. */
export interface SystemPresetSettings {
  model_id: string;
  model_source: ModelSource;
  max_tokens: number | null;
  reasoning_effort: ReasoningEffort | null;
  system_prompt: string;
  max_iterations: number;
  timeout_seconds: number;
  knowledge_bases: { kb_id: string; name: string; description: string }[];
}

/**
 * `POST /api/system-agents/{key}/install` body — a PARTIAL edit. Every member given
 * replaces the stored value; omitted members keep it (`{}` = install with the preset
 * defaults / repair with the stored choices). `reset` returns members to the build
 * defaults; `clear` sends nothing for the two optional knobs. Unknown members are
 * refused (422).
 */
export interface SystemPresetInstallInput {
  model_id?: string;
  model_source?: ModelSource;
  max_tokens?: number;
  reasoning_effort?: ReasoningEffort;
  system_prompt?: string;
  max_iterations?: number;
  timeout_seconds?: number;
  knowledge_bases?: { kb_id: string; name?: string; description?: string }[];
  reset?: SystemPresetEditableField[];
  clear?: ("max_tokens" | "reasoning_effort")[];
  force?: boolean;
}

export interface SystemPresetInstallResult {
  agent: AgentInfo;
  job_id: string | null;
  deployment_id: string | null;
  created: boolean;
  changed: boolean;
  preset: SystemPresetInfo;
}

/** One row of `GET /api/chat/{agent_id}/sessions`. */
export interface ChatSessionInfo {
  session_id: string;
  actor_id: string;
  turns: number;
  last_at: string | null;
  /** Set once the console explicitly ended the runtime session; `null` while live/idle. */
  ended_at: string | null;
  preview: string;
}

/** `POST /api/chat/{agent_id}/sessions/{session_id}/stop` */
export interface ChatSessionStopResult {
  session_id: string;
  ended: boolean;
  /** AWS no longer knew the session (already ended or idle-expired) — still a success. */
  already_ended: boolean;
  ended_at: string | null;
}

/** GET /api/agents/{id}/versions — the AWS-side version + endpoint set of one
 *  Runtime- or Harness-backed agent (read-only, allow-list projected). */
export interface AgentVersionRow {
  version: string | null;
  status: string | null;
  description: string | null;
  last_updated_at: string | null;
}

export interface AgentEndpointRow {
  name: string | null;
  live_version: string | null;
  target_version: string | null;
  status: string | null;
  description: string | null;
  created_at: string | null;
  last_updated_at: string | null;
  failure_reason: string | null;
}

export interface AgentVersionsInfo {
  kind: "runtime" | "harness";
  resource_id: string;
  versions: AgentVersionRow[];
  endpoints: AgentEndpointRow[];
  /** highest version AWS reports */
  latest_version: string | null;
  /** the version the last Launchpad deploy recorded (Agent.version) */
  ledger_version: string | null;
  /** names among `stable`/`treatment` still present — canary leftovers */
  canary_endpoints: string[];
}

/** `GET /api/agents/{id}/prompt-drift`: the ledger prompt beside the one the Harness's
 *  latest AWS version carries (an edit in the AWS console). Runtime prompts are
 *  compiled into code and imported Harnesses have no spec: `unsupported`. */
export interface AgentPromptDrift {
  agent_id: string;
  kind: "runtime" | "harness";
  status: "in_sync" | "drifted" | "unsupported";
  reason?: "runtime" | "imported";
  ledger_version: string | null;
  ledger_prompt: string;
  aws_prompt?: string;
  aws_version?: string | null;
  aws_updated_at?: string | null;
  endpoint_mode?: string;
  /** other members the console changed; adopting re-publishes the ledger's values */
  other_differences?: { member: string; ledger: unknown; aws: unknown }[];
}

/** One file of `GET /api/agents/{id}/source`. `content` is null when the file was left
 *  out: `binary`, or `budget` (the response cap; read it alone with `?path=`). */
export interface AgentSourceFile {
  path: string;
  size: number;
  content: string | null;
  truncated: boolean;
  omitted: "binary" | "budget" | null;
}

/** The read-only CODE view: what AWS runs for the agent (`kind: "code"`), a Harness's
 *  allow-listed configuration (`harness_config`), or the image a BYOC agent was
 *  deployed from (`image`, no files). */
export interface AgentSourceInfo {
  agent_id: string;
  name: string;
  method: string;
  kind: "code" | "harness_config" | "image";
  /** deployed_package = the zip the Runtime runs · build_context = 方式A's CodeBuild
   *  input · upload = the member's BYOC upload · harness / image */
  origin: "deployed_package" | "build_context" | "upload" | "harness" | "image";
  files: AgentSourceFile[];
  /** files in the source; the listing stops at a cap */
  files_total: number;
  ledger_version: string | null;
  /** the latest deployment's status — anything but succeeded may mean older code runs */
  deployment_status: string | null;
  entrypoint?: string | null;
  runtime_version?: string | null;
  package_updated_at?: string | null;
  artifact_kind?: string | null;
  original_filename?: string | null;
  uploaded_by?: string | null;
  uploaded_at?: string | null;
  sha256?: string | null;
  harness_version?: string | null;
  config?: Record<string, unknown>;
  image_uri?: string | null;
  image_digest?: string | null;
}

/** GET /api/agents/{id}/runtime-logs — one page of the Runtime's stdout/stderr. */
export type RuntimeLogsRange = "1h" | "6h" | "24h" | "7d";

export interface RuntimeLogsParams {
  range?: RuntimeLogsRange;
  session_id?: string;
  keyword?: string;
  include_otel?: boolean;
  next_token?: string;
  limit?: number;
}

export interface RuntimeLogEvent {
  timestamp: string | null;
  stream: string;
  session_id: string | null;
  message: string;
}

export interface RuntimeLogsPage {
  agent_id: string;
  range: RuntimeLogsRange;
  session_id: string | null;
  keyword: string | null;
  include_otel: boolean;
  log_group: string | null;
  cloudwatch_url: string | null;
  /** oldest first */
  events: RuntimeLogEvent[];
  next_token: string | null;
  /** stream = the session's own streams; content = events naming it (Harness) */
  session_match: "stream" | "content" | null;
  /** sessions owning a stream in the window (first unfiltered page only) */
  sessions: string[];
  /** lines of a stream named after no session that name no visible session themselves
   *  (only on an agent that can host private sessions; null = withheld under a keyword) */
  hidden_unattributed: number | null;
  unavailable_reason: "no_runtime" | "log_group_not_found" | "access_denied" | null;
}

/** One row of `GET /api/agents/{id}/snapshots` (T18); `spec` only on the single-fetch. */
export interface SpecSnapshotInfo {
  seq: number;
  agent_id: string;
  aws_version: string | null;
  deployment_id: string | null;
  created_by: string | null;
  note: string | null;
  created_at: string | null;
  spec?: Record<string, unknown>;
}

export type SpecChangeGroup =
  | "prompt"
  | "model"
  | "tools"
  | "skills"
  | "knowledge_bases"
  | "memory"
  | "guardrail"
  | "other";

export interface SpecChange {
  /** dotted path, e.g. `memory.long_term` */
  field: string;
  group: SpecChangeGroup;
  kind: "added" | "removed" | "changed";
  before: unknown;
  after: unknown;
  /** list fields only: members gained / lost */
  added?: unknown[];
  removed?: unknown[];
}

export interface SnapshotDiff {
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  from: SpecSnapshotInfo;
  to: SpecSnapshotInfo;
  changes: SpecChange[];
}

export interface RuntimeDiscoveryCandidate {
  runtime_id: string;
  runtime_arn: string;
  name: string;
  description: string;
  version: string;
  aws_status: string;
  protocol: string;
  artifact_type: "code" | "container" | "harness" | "unknown";
  authorizer_type: "none" | "custom_jwt" | "unknown";
  last_updated_at: string | null;
  managed_agent_id: string | null;
  managed_agent_name: string | null;
  managed_agent_method: AgentInfo["method"] | null;
  /** Set when the owning agent is hidden by workspace isolation: the resource is
   *  managed (not importable, `reason_code: "already-managed"`) but no owner is named. */
  managed?: boolean;
  importable: boolean;
  reason_code: string | null;
  reason: string | null;
  invoke_capability: {
    eligible: boolean;
    reason: string | null;
    reason_code: string | null;
  };
}

// Managed Harnesses expose no artifact/authorizer detail in ListHarnesses, so the
// scan projects identity + status only; invoke eligibility is decided after import.
export interface HarnessDiscoveryCandidate {
  harness_id: string;
  harness_arn: string;
  name: string;
  description: string;
  version: string;
  aws_status: string;
  last_updated_at: string | null;
  managed_agent_id: string | null;
  managed_agent_name: string | null;
  managed_agent_method: AgentInfo["method"] | null;
  /** Set when the owning agent is hidden by workspace isolation: the resource is
   *  managed (not importable, `reason_code: "already-managed"`) but no owner is named. */
  managed?: boolean;
  importable: boolean;
  reason_code: string | null;
  reason: string | null;
}

export interface RuntimeDiscoveryResponse {
  region: string;
  runtimes: RuntimeDiscoveryCandidate[];
  harnesses: HarnessDiscoveryCandidate[];
  harness_scan_error: string | null;
}

// One import call carries both kinds; a result row names the kind it came from.
export interface RuntimeImportItem {
  runtime_id?: string;
  harness_id?: string;
  agent_id?: string;
  agent_name?: string;
  reason_code?: string;
  reason?: string;
}

export interface RuntimeImportResult {
  imported: RuntimeImportItem[];
  updated: RuntimeImportItem[];
  already_managed: RuntimeImportItem[];
  failed: RuntimeImportItem[];
}

export interface RuntimeCanaryMetric {
  /** evaluator id, or its ARN (AWS A/B results) — the tail after `/` is the id */
  evaluatorId?: string;
  label: string;
  polarity?: number;  // +1 = higher mean wins, -1 = lower mean wins
  control: { mean: number | null; sampleSize: number | null };
  variants: {
    name: string;
    mean: number | null;
    sampleSize: number | null;
    pValue?: number | null;
    percentChange?: number | null;
    isSignificant?: boolean;
    /** paired replay (either canary kind): questions scored on both sides and the
     *  per-question outcome from the candidate's side (polarity-aware) */
    pairs?: number;
    meanDiff?: number;
    wins?: number;
    losses?: number;
    ties?: number;
  }[];
  /** true when the comparison is paired question by question */
  paired?: boolean;
}

/** One replayed question of a paired canary verdict (Harness or Runtime). */
export interface CanaryPairRow {
  scenario_id: string | null;
  prompt: string | null;
  control: Record<string, number>;
  treatment: Record<string, number>;
  error?: string | null;
  /** the side(s) that ended on the agent's own budget ("treatment: harness.execution_limit");
   *  the pair still counts, scored as it stands */
  budget_stop?: string | null;
}

export interface RuntimeCanaryInfo {
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  id: string;
  name: string;
  champion_agent_id: string;
  champion_agent_name: string;
  challenger_agent_id: string;
  challenger_agent_name: string;
  source_experiment_id: string | null;
  status: "running" | "completed" | "rolled_back" | "cleaned";
  stage: string;
  stages: string[];
  running_action: string | null;
  progress: string | null;
  error: string | null;
  created_at: string | null;
  /** server-owned rule (`canary_service.early_complete_allowed`): the canary may
   *  `complete` straight from 50/50 on its current verdict — a treatment-wins or tie
   *  from paired replay (either kind), or any Harness verdict. Absent on older servers. */
  early_complete_allowed?: boolean;
  artifacts: {
    /** absent ⇒ a Runtime canary (candidate minted from an edited spec) */
    kind?: "harness";
    agent_meta?: {
      id: string;
      name: string;
      arn: string;
      resource_id: string;
      runtime_name: string;
      harness_name?: string;
    };
    /** Harness canaries A/B two existing versions */
    harness?: { control_version: string; treatment_version: string; start_stage?: number };
    /** a Runtime canary created to open at 50/50 (only stored when > 0; a Harness
     *  canary keeps it under `harness.start_stage`) */
    start_stage?: number;
    edited_spec?: Record<string, unknown>;
    /** the evaluators BOTH arms are scored by (chosen at create); absent on rows
     *  created before the choice existed — those use the default pair */
    online_evaluators?: string[];
    /** the one evaluator that decides the verdict; absent ⇒ the aggregate decides */
    primary_evaluator?: string;
    // ``setup`` is persisted as a PARTIAL artifact (the block below) as soon as the
    // gateway + stable endpoint are up, so invoke keeps serving v_current during
    // provisioning. Everything after it only exists once the A/B test is live —
    // treat an absent ab_test_id as "still provisioning", never as a complete setup.
    setup?: {
      gateway_id: string;
      gateway_arn: string;
      gateway_url: string;
      // absent on pre-version-framing canary rows
      v_current?: string;
      stable_endpoint?: string;
      runtime_id?: string;
      test_name?: string;
      ab_test_id?: string;
      ramp_stage?: number;
      // the stage setup opened at (1 ⇒ the canary skipped 90/10, either kind); absent = 0
      start_stage?: number;
      weights?: Record<string, number>;
      v_candidate?: string;
      // zip behind v_candidate; cleanup deletes it unless it is still live
      candidate_s3_key?: string;
      treatment_endpoint?: string;
      // copied from the top-level choice by setup (default pair on old rows)
      online_evaluators?: string[];
      primary_evaluator?: string;
      champion?: {
        target_name: string;
        target_id: string;
        online_eval_id: string;
      };
      challenger?: {
        target_name: string;
        target_id: string;
        online_eval_id: string;
      };
    };
    rounds?: {
      ramp_stage: number;
      weights: Record<string, number>;
      traffic_attempts: {
        sent: number;
        failed: number;
        baseline_n: number;
        /** the primary evaluator's own sample count before this stage's traffic
         *  (legacy weighted Runtime attempts with a primary); the verdict waits for it
         *  to grow */
        primary_baseline_n?: number;
        dataset_id?: string;
        dataset_name?: string;
        completed_at?: string;
        // diagnostic breakdown of the send (e.g. {"200": 47, "429": 3});
        // absent on attempts recorded before the concurrent send landed
        status_counts?: Record<string, number>;
        /** "paired": every question went to BOTH versions (either kind); absent ⇒ a
         *  legacy weighted Runtime attempt split by the gateway */
        mode?: string;
        pairs?: { scenario_id: string; control_session_id: string | null;
                  treatment_session_id: string | null; error?: string }[];
      }[];
      verdict?: {
        verdict: string;
        avg_delta?: number;
        /** both arms' samples combined */
        n?: number;
        /** per-arm samples; a winner or tie needs at least `min_n` (3) on EACH arm,
         *  otherwise the verdict is `insufficient-n`. Absent on older verdicts */
        n_control?: number;
        n_treatment?: number;
        significant?: boolean;
        baseline_n?: number;
        reason?: string;
        metrics: RuntimeCanaryMetric[];
        mode?: string;
        pairs_sent?: number;
        pairs_complete?: number;
        pairs?: CanaryPairRow[];
        /** the evaluator that decided this verdict (absent ⇒ the aggregate decided) */
        primary?: string;
        /** the primary's polarity-oriented delta (positive favours the candidate) */
        primary_delta?: number;
        /** the configured evaluators, and those with no score on both arms */
        evaluators?: string[];
        unscored?: string[];
      };
    }[];
    complete?: {
      winner: string;
      ab_test_status: string;
      completed_at: string;
      promoted_version?: string;
      // ramp stage `complete` ran at; < 2 ⇒ the canary completed early from 50/50
      completed_at_stage?: number;
    };
    rollback?: {
      winner: string;
      restored_version?: string;
      // Harness canaries re-publish this (control) version as the restored one
      restored_from_version?: string;
      restored_s3_key?: string;
      ab_test_status?: string;
      rolled_back_at?: string;
    };
    cleanup?: { category: string; status: string; detail?: string }[];
  };
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

export interface JobEvent {
  ts: string;
  stage: string;
  level: string;
  msg: string;
}

export interface JobInfo {
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  id: string;
  type: string;
  status: "queued" | "running" | "succeeded" | "failed";
  error: string | null;
  events: JobEvent[];
  /** job-type specific state (e.g. a conversation clear's step, blocker and result) */
  payload?: Record<string, unknown> | null;
}

export interface ByoMountInput {
  access_point_arn: string;
  mount_path: string;
}

export interface FilesystemInput {
  session_storage: { mount_path: string } | null;
  s3_files: ByoMountInput[];
  efs: ByoMountInput[];
  /** catalog picks by id (storage-mounts §4) */
  mounts?: { storage_id: string; mount_path?: string; mode?: "ro" | "rw" }[];
  /** the per-session output folder the chat's Files tab serves (null = off); the
   *  server stamps the bucket and project */
  outputs?: { mount_path: string } | null;
}

export interface VpcNetworkInput {
  subnets: string[];
  security_groups: string[];
}

/**
 * Which agent SDK the "container" method packages — the second-level choice
 * under the console's "Other Agent SDK" entrance. One member today; the field is
 * persisted so a future addition needs no stored-spec migration.
 */
export type AgentSdk = "claude_agent_sdk";

/**
 * A named, platform-owned bundle of local `@tool` functions the Strands zip
 * template inlines into the generated agent. Mirrors the backend `Toolkit`
 * literal (`backend/app/schemas/agent.py`).
 */
export type Toolkit = "hr_assistant";

export const HARNESS_NATIVE_TOOLS = ["shell", "file_operations"] as const;
export type HarnessNativeTool = (typeof HARNESS_NATIVE_TOOLS)[number];

/** BYOC (bring your own code) artifact reference — mirrors `ByocConfig`. */
export type ByocArtifactKind = "code_zip" | "container_source" | "container_image";
export type ByocPythonVersion = "PYTHON_3_10" | "PYTHON_3_11" | "PYTHON_3_12" | "PYTHON_3_13";

export interface ByocConfigInput {
  artifact_kind: ByocArtifactKind;
  upload_id?: string;
  image_uri?: string;
  entrypoint?: string;
  python_version?: ByocPythonVersion;
  install_requirements?: boolean;
  invoke_contract?: "launchpad_prompt" | "raw";
  /**
   * Every Bedrock model the execution role lets the code invoke (1–20, unique).
   * Entry [0] is the primary (= spec.model_id, injected as env MODEL_ID); the
   * whole list reaches the runtime as env ALLOWED_MODEL_IDS (comma-separated).
   * Omitted ⇒ the backend treats it as [spec.model_id].
   */
  allowed_models?: string[];
  /** server-stamped after upload/deploy; rendered on the detail view only */
  provenance?: {
    sha256?: string;
    size_bytes?: number;
    original_filename?: string;
    uploaded_by?: string;
    uploaded_at?: string;
  };
}

/** POST /api/agents/uploads response — staged BYOC zip + detection summary. */
export interface ByocUploadInfo {
  upload_id: string;
  sha256: string;
  size_bytes: number;
  original_filename: string;
  uploaded_by: string;
  uploaded_at: string;
  entries_count: number;
  uncompressed_bytes: number;
  detected: {
    entrypoint_candidates: string[];
    has_requirements: boolean;
    has_dockerfile: boolean;
    agentcore_sdk_detected: boolean;
    /** ADOT distro found at upload (projects §17.3-1); absent on older manifests */
    adot_detected?: boolean;
    adot_source?: "requirements" | "vendored" | null;
    /**
     * Upload-time dry resolve of the zip's requirements.txt against the deploy
     * target (linux/aarch64 + the selected Python). `failed` means the deploy's
     * package stage would fail the same way; `skipped` = the check could not
     * run (no requirements.txt, resolver timeout) and says nothing either way.
     * Absent on manifests staged before the check existed.
     */
    requirements?: {
      status: "ok" | "failed" | "skipped";
      package_count: number | null;
      error: string | null;
    };
  };
}

/** Agent-owned Runtime platform/billing intent; absent on legacy and Harness specs. */
export interface RuntimeConfigInput {
  platform_version: "V1" | "V2";
  billing_model: "consumption" | "committed_baseline";
  minimum_memory_mib?: number | null;
  /** Fixed at create; absent = ARM64 (the server never echoes the default). */
  cpu_architecture?: CpuArchitecture;
}

/** The CPU architecture an agent's Runtime executes; X86_64 is V2 + BYOC only. */
export type CpuArchitecture = "ARM64" | "X86_64";

/** GET /api/agents/byoc/image-platforms — what a brought ECR image runs on. */
export interface ByocImagePlatforms {
  readable: boolean;
  platforms: string[];
  cpu_architectures: CpuArchitecture[];
  error: string | null;
}

/** One Delegation allow-list entry. The client sends `agent_id` only; `kind` / `arn`
 *  are server-owned (filled on save, `services/delegation.resolve_allow`). */
export interface DelegationAllowRef {
  agent_id: string;
  kind?: "runtime" | "harness" | null;
  arn?: string | null;
}

/** `AgentSpec.delegation`; an empty `allow` lets the agent call any APPROVED Specialist. */
export interface DelegationSpec {
  allow: DelegationAllowRef[];
}

/** SB-1: the Strands builder's optional fields (tools, model parameters, conversation,
 *  output schema, prompt template) — `lib/strands-builder.ts` owns their shape and
 *  sends only the ones set (zip_runtime only). */
export interface AgentSpecInput extends StrandsSpecFields {
  name: string;
  /** Optional human label, 1–64 chars, trimmed; editable on redeploy (unlike `name`). */
  display_name?: string;
  /** The business project a NEW agent is filed under (`services/agent_project`);
   *  omitted ⇒ the request's `X-Project`. Never stored in the spec; ignored on redeploy. */
  project_id?: string;
  method: string;
  model_id?: string;
  /** Hosting surface of model_id. Omitted ⇒ backend defaults to "bedrock". */
  model_source?: ModelSource;
  /** container method only. Omitted ⇒ backend defaults to "claude_agent_sdk". */
  agent_sdk?: AgentSdk;
  /** Runtime only. New resources default to V2/consumption; omitted on redeploy
   *  preserves existing intent. Explicit consumption deliberately removes a baseline. */
  runtime_config?: RuntimeConfigInput | null;
  /**
   * Harness-only inference knobs (`AgentSpec.max_tokens` / `reasoning_effort`): the
   * per-model-call output ceiling and the OpenAI reasoning effort (native Bedrock
   * OpenAI models only — the backend refuses every other pairing). Omitted ⇒ nothing
   * is sent to the model, exactly as before the knobs existed.
   */
  max_tokens?: number;
  reasoning_effort?: ReasoningEffort;
  system_prompt: string;
  /** agent-loop bounds per invocation (harness `maxIterations` / `timeoutSeconds`);
   * omitted ⇒ the backend defaults (10 / 180) */
  max_iterations?: number;
  timeout_seconds?: number;
  tool_description_overrides?: Record<string, string>;
  tools?: {
    type: string;
    name: string;
    config?: Record<string, unknown>;
    /** tool-level outbound auth; `null` = explicitly open (see `republishSpec`) */
    auth?: ToolAuthInput | null;
  }[];
  /**
   * Platform-owned local tool sets inlined into the generated agent (zip_runtime
   * only). Not a `tools` entry: a toolkit is source, not an external resource.
   */
  toolkits?: Toolkit[];
  strands_harness?: boolean;
  refund_workshop?: boolean;
  skills?: string[];
  /**
   * Harness `allowedTools` expert override. Omitted/null derives the allowlist
   * from attachments, Skills and native_tools. Explicit patterns take precedence,
   * including "*" (all tools) and [] (no tools).
   */
  allowed_tools?: string[] | null;
  /** Harness only. Native execution/file access is opt-in; omitted defaults to []. */
  native_tools?: HarnessNativeTool[];
  // Managed KB references mounted onto the agent (harness method only).
  knowledge_bases?: { kb_id: string; name: string; description: string }[];
  /** `memory_id` pins one AgentCore Memory; omitted ⇒ the workspace's shared default */
  memory?: { short_term: boolean; long_term: boolean; memory_id?: string };
  /** T12 PII protection; absent ⇒ off */
  guardrail?: { enabled: boolean; mode?: "anonymize" | "block" };
  code?: string;
  requirements?: string[];
  env?: Record<string, string>;
  studio_flow?: { nodes: unknown[]; edges: unknown[]; graphMode: boolean };
  filesystem?: FilesystemInput;
  /** a workspace network profile (`{profile_id}`, every method) or the legacy inline
   *  ids (a container with BYO mounts); omitted / null ⇒ PUBLIC */
  network?: VpcNetworkInput | { profile_id: string } | null;
  /** required iff method="byoc" */
  byoc?: ByocConfigInput;
  /** Inbound auth of this agent's Runtime. Omitted ⇒ inherit the workspace
   * default at deploy time; an explicit value pins the agent. */
  inbound_auth?: InboundAuth | null;
  /** The COA namespace the agent reads governed context from (harness + HTTP
   * zip_runtime); `null` detaches it. Omitted ⇒ a re-publish carries the stored ref. */
  context_layer?: ContextLayerRef | null;
  agent_context?: AgentContextRef | null;
  /** Delegation (GLOSSARY.md): `discover_agents` + `call_agent` on a zip_runtime /
   *  container agent with protocol "http". `{allow: []}` = on, any APPROVED Specialist;
   *  omitted / null ⇒ off. */
  delegation?: DelegationSpec | null;
  /** Runtime protocol; "mcp" hosts a byoc artifact as an MCP server. Omitted ⇒ "http". */
  protocol?: "http" | "a2a" | "mcp";
  /** required iff protocol="mcp": the Gateway target the server's tools appear under */
  mcp?: { target_name: string; stdio_wrapper?: import("./mcp-stdio").McpStdioWrapperInput | null };
}

/** `GET /api/agents/{id}/mcp` — an MCP server's Gateway wiring, read back live. */
/** `GET /api/agents/{id}/mcp`: the Gateway wiring plus the server's operations
 *  (endpoint qualifier, health, last rollback / scaffold, rollback targets). */
export interface McpServerStatus extends McpServerOps {
  target_name: string;
  target_id: string | null;
  client_id: string | null;
  gateway_id: string | null;
  endpoint: string | null;
  /** READY / CREATING / SYNCHRONIZING / FAILED…, MISSING (deleted on AWS), UNKNOWN */
  target_status: string | null;
  status_reasons: string[];
  /** as agents see them through the Gateway: `<target>___<tool>` */
  tools: { name: string; description: string }[];
  tools_error: string | null;
  /** the tool-review gate (projects §15.6): the Gateway target stays withheld until a
   *  member holding `mcp.approve` — never the deployer — approves the live tool list */
  review?: {
    state: string;
    open_review_id: string | null;
    approved_review_id: string | null;
    approved_hash: string | null;
    live_hash: string | null;
    /** the live tool list no longer matches the approved one */
    drift: boolean;
  } | null;
}

/** One skill discovered by /api/registry/skills/inspect (zip or git source). */
export interface InspectedSkill {
  index: number;
  name: string;
  description: string;
  version: string;
  files: string[];
  valid: boolean;
  errors: string[];
}

/** Result row from /api/agent-skills/import (attach-without-registering). */
export interface AttachedSkill {
  name: string;
  ok: boolean;
  path?: string;
  description?: string;
  error?: string;
  error_code?: string;
}

/** One way out of an error (storyline-ux §4): a console action key and its params.
 *  The console's action table (`v3/story/actions.ts`) owns where it leads. */
export interface ApiNextStep {
  action: string;
  params: Record<string, string>;
}

/** The envelope's `next`, kept to well-formed entries (a malformed one is dropped). */
export function parseNextSteps(value: unknown): ApiNextStep[] {
  if (!Array.isArray(value)) return [];
  return value.flatMap((entry) => {
    if (!entry || typeof entry !== "object") return [];
    const { action, params } = entry as { action?: unknown; params?: unknown };
    if (typeof action !== "string" || !action) return [];
    const clean: Record<string, string> = {};
    if (params && typeof params === "object" && !Array.isArray(params)) {
      for (const [k, v] of Object.entries(params as Record<string, unknown>)) {
        if (typeof v === "string" || typeof v === "number") clean[k] = String(v);
      }
    }
    return [{ action, params: clean }];
  });
}

export class ApiError extends Error {
  code: string;
  detail: unknown;
  /** Console envelopes only: where to go to fix it, first = primary (never on /v1 or /share). */
  next: ApiNextStep[];
  /** Console envelopes only: `perm:<key>` when only that permission can fix it. */
  needs: string | null;
  /** The backend's `message` as sent, before console copy replaced it (projects §19). */
  rawMessage: string;
  /** The localized headline alone — `message` may have the AWS text appended. */
  title: string;
  /** The console envelope's `request_id` (or `X-Request-Id`): greps to the backend log line. */
  requestId: string | null;
  /** When the console received the error — shown and copied with the details. */
  at: Date;
  constructor(
    code: string,
    message: string,
    detail: unknown,
    extra: {
      rawMessage?: string; title?: string; requestId?: string | null;
      next?: ApiNextStep[]; needs?: string | null;
    } = {},
  ) {
    super(message);
    this.code = code;
    this.detail = detail;
    this.next = extra.next ?? [];
    this.needs = extra.needs ?? null;
    this.rawMessage = extra.rawMessage ?? message;
    this.title = extra.title ?? message;
    this.requestId = extra.requestId ?? null;
    this.at = new Date();
  }
}

/** The AWS facts of a console error envelope (`detail` of an `aws.*` code), when present. */
export interface ApiErrorFacts {
  operation: string | null;
  awsErrorCode: string | null;
  awsRequestId: string | null;
  /** The backend masked account ids for a non-admin caller. */
  masked: boolean;
}

/** What the collapsible error detail can show; null ⇒ nothing beyond the headline. */
export function apiErrorFacts(err: ApiError): ApiErrorFacts | null {
  const d = (err.detail && typeof err.detail === "object" && !Array.isArray(err.detail) ? err.detail : {}) as Record<string, unknown>;
  const str = (v: unknown) => (typeof v === "string" && v ? v : null);
  const facts: ApiErrorFacts = {
    operation: str(d.operation),
    awsErrorCode: str(d.aws_error_code),
    awsRequestId: str(d.aws_request_id),
    masked: d.masked === true,
  };
  if (!facts.awsErrorCode && !err.requestId) return null;
  return facts;
}

/** Plain-text block for "copy details" — one `key: value` per line, empties left out. */
export function apiErrorDetailText(err: ApiError): string {
  const facts = apiErrorFacts(err);
  const rows: [string, string | null][] = [
    ["code", err.code],
    ["operation", facts?.operation ?? null],
    ["aws_error_code", facts?.awsErrorCode ?? null],
    ["request_id", err.requestId],
    ["aws_request_id", facts?.awsRequestId ?? null],
    ["time", err.at.toISOString()],
    ["message", err.rawMessage || null],
  ];
  return rows.filter(([, v]) => v).map(([k, v]) => `${k}: ${v}`).join("\n");
}

export const AUTH_UNAUTHORIZED_EVENT = "launchpad-unauthorized";

/**
 * Console copy for a backend error code, when `apiErrors.<code>` exists.
 *
 * The backend message is operator-facing English written for a log; a code the
 * console has copy for gets that copy instead, so the ~90 catch branches that
 * toast `err.message` show a translated string without each one mapping codes.
 * Pages that map codes themselves (`t(`apiErrors.${code}`, err.message)`) keep
 * working — they resolve the same key. Copy may name a field of the error's `detail`
 * (`{{skill}}`).
 */
export function localizedMessage(code: string, fallback: string, detail?: unknown): string {
  const key = `apiErrors.${code}`;
  if (!i18n.exists(key)) return fallback;
  return detail && typeof detail === "object" && !Array.isArray(detail)
    ? i18n.t(key, { replace: detail as Record<string, unknown> })
    : i18n.t(key);
}

/**
 * `localizedMessage` plus, for the `aws.*` family, the AWS text after it: the
 * console copy says what kind of failure it was, only AWS's own words say which
 * parameter (projects §19). `DETAIL_CODES` likewise keep the backend's message
 * after the copy — it names the line, item or list that failed (SG-5b). Other
 * translated codes keep the copy alone — their backend message is log text — and
 * untranslated ones already are the raw text.
 */
export function messageWithRaw(code: string, raw: string, detail?: unknown): string {
  const title = localizedMessage(code, raw, detail);
  if (!raw || title === raw) return title;
  if (code.startsWith("aws.")) return i18n.t("apiErrors.detail.withRaw", { title, raw });
  if (DETAIL_CODES.has(code)) return i18n.t("apiErrors.detail.withSpecifics", { title, raw });
  return title;
}

/**
 * The `ApiError` for a console error envelope (`{code, message, detail, request_id,
 * next, needs}`) — an HTTP error body, or the data of a stream's `error` frame.
 * `fallbackCode` / `fallbackMessage` stand in for a missing `code` / `message`.
 */
function envelopeError(
  body: unknown, fallbackCode: string, fallbackMessage: string, requestId: string | null = null,
): ApiError {
  const env = (body && typeof body === "object" ? body : {}) as {
    code?: string; message?: string; detail?: unknown; request_id?: string; next?: unknown; needs?: unknown;
  };
  const code = env.code ?? fallbackCode;
  const raw = env.message ?? fallbackMessage;
  return new ApiError(code, messageWithRaw(code, raw, env.detail), env.detail, {
    rawMessage: raw,
    title: localizedMessage(code, raw, env.detail),
    requestId: env.request_id ?? requestId ?? null,
    next: parseNextSteps(env.next),
    needs: typeof env.needs === "string" && env.needs ? env.needs : null,
  });
}

async function parseResponse<T>(path: string, res: Response): Promise<T> {
  // Cloned before the body is consumed, so a parse failure can still show what
  // the wire actually carried — the error is undiagnosable without it.
  const clone = res.clone();
  // `undefined` marks a parse failure — JSON.parse itself can never yield it.
  const body: unknown = await res.json().catch(() => undefined);
  if (!res.ok) {
    if (res.status === 401 && !path.startsWith("/api/auth/")) {
      window.dispatchEvent(new Event(AUTH_UNAUTHORIZED_EVENT));
    }
    throw envelopeError(body, `http.${res.status}`, res.statusText, res.headers.get("X-Request-Id"));
  }
  if (body === undefined) {
    // A 200 whose body isn't JSON (backend mid-restart behind the dev proxy,
    // truncated response). Every console endpoint returns a JSON body, so
    // resolving `null` here poisons callers that stored the result as data
    // (e.g. a table's rows) and crashed far from the cause.
    const text = await clone.text().catch(() => "");
    const snippet = text ? JSON.stringify(text.slice(0, 120)) : "<empty body>";
    throw new ApiError(
      "http.invalid_json",
      `invalid JSON response from ${path}: ${snippet}`,
      null,
    );
  }
  return body as T;
}

/** Explicit `X-Workspace` for a request that must target the workspace a surface is
 *  displaying, whatever the shared selection says by the time it is sent (the fetch
 *  wrapper keeps a header the caller set). `undefined` ⇒ no pin. */
function pinnedWorkspace(workspaceId?: string | null): Record<string, string> | undefined {
  return workspaceId ? { [WORKSPACE_HEADER]: workspaceId } : undefined;
}

/** Explicit `X-Project` for a create call that names its project in the body: the
 *  backend refuses a body `project_id` that differs from the header (422
 *  `agent.project_mismatch`), and the fetch wrapper keeps a header the caller set. */
function pinnedProject(projectId?: string | null): Record<string, string> | undefined {
  return projectId ? { [PROJECT_HEADER]: projectId } : undefined;
}

/** A project the create flow may file a new agent under (`GET /api/agents/eligible-projects`). */
export interface EligibleAgentProject {
  id: string;
  name: string;
  /** null only for a workspace `default` project (listed while the switch is on) */
  department_id: string | null;
  department_name: string | null;
  is_workspace_default: boolean;
  /** a workspace `default` project: no department, listed only while
   *  `agent_allow_default_project` is on; never preselected */
  is_default?: boolean;
}

/** `GET /api/agents/eligible-projects`: the list plus which empty-list copy applies. */
export interface EligibleAgentProjects {
  projects: EligibleAgentProject[];
  /** the agent-project switch: new agents may also land in a `default` project */
  default_project_allowed?: boolean;
}

/** `GET|PUT /api/settings/agent-projects` (admin, hub-global): the agent-project switch. */
export interface AgentProjectSettings {
  /** effective value: console > env > launchpad.yaml > default */
  allow_default_project: boolean;
  source: "console" | "env" | "config" | "default";
  /** the console override, null when none is set */
  console_value: boolean | null;
  env: string;
  env_value: string | null;
  default: boolean;
  updated_by: string | null;
  updated_at: string | null;
}

/** The route keys that create an agent; the picker lists projects holding one. */
export type AgentCreatePermission = "agents.deploy" | "agents.import" | "agents.convert";

/** `headers` is narrowed to a plain record so the merge below is exhaustive. */
type RequestInitJson = Omit<RequestInit, "headers"> & { headers?: Record<string, string> };

async function request<T>(path: string, init?: RequestInitJson): Promise<T> {
  const res = await fetch(path, {
    ...init,
    // Merged, not spread over: an init that carries headers (the workspace-
    // targeted job poll) would otherwise drop the JSON content type.
    headers: { "Content-Type": "application/json", ...init?.headers },
  });
  return parseResponse<T>(path, res);
}

/** multipart POST — the browser sets the boundary Content-Type itself. */
async function requestForm<T>(
  path: string, form: FormData, workspaceId?: string | null, projectId?: string | null,
): Promise<T> {
  const res = await fetch(path, {
    method: "POST", body: form, headers: { ...pinnedWorkspace(workspaceId), ...pinnedProject(projectId) },
  });
  return parseResponse<T>(path, res);
}

/**
 * GET a console endpoint with the same envelope handling as the typed client,
 * for pages that still fetch by path. A non-2xx or non-JSON answer throws an
 * `ApiError` instead of being folded into an empty result.
 */
export function getJson<T>(path: string, projectId?: string | null): Promise<T> {
  return request<T>(path, projectId ? { headers: pinnedProject(projectId) } : undefined);
}

/**
 * A JSON write with the shared envelope handling (`ApiError`, localized copy, the
 * 401 event) — for feature modules under `lib/api/` that keep their own clients.
 * `body` omitted ⇒ no request body; a 204 (no content) resolves `undefined`.
 */
export async function sendJson<T>(
  path: string,
  method: "POST" | "PUT" | "PATCH" | "DELETE",
  body?: unknown,
  projectId?: string | null,
): Promise<T> {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", ...pinnedProject(projectId) },
    ...(body === undefined ? {} : { body: JSON.stringify(body) }),
  });
  if (res.status === 204) return undefined as T;
  return parseResponse<T>(path, res);
}

/**
 * A streaming POST (an SSE answer) for feature modules under `lib/api/`: a non-2xx
 * answer throws the same `ApiError` as `sendJson`; a 2xx returns the open `Response`
 * for `sseEvents` to read.
 */
export async function postStream(path: string, body: unknown, signal?: AbortSignal): Promise<Response> {
  const res = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    signal,
  });
  if (!res.ok) await parseResponse<never>(path, res);
  return res;
}

/** Console copy for a non-2xx `Response` a page fetched itself (same envelope rules). */
export async function responseMessage(res: Response): Promise<string> {
  return (await responseFailure(res)).message;
}

/** The same, with the envelope's code. */
export async function responseFailure(res: Response): Promise<{ message: string; code: string | null }> {
  try {
    await parseResponse<unknown>(res.url, res);
    return { message: res.statusText, code: null };
  } catch (err) {
    return { message: errorMessage(err), code: err instanceof ApiError ? err.code : null };
  }
}

/**
 * Console copy for a failed load. `ApiError` messages are already localized;
 * a fetch-level `TypeError` means the request never got an HTTP answer
 * (backend down, network) and gets its own copy instead of "Failed to fetch".
 */
export function errorMessage(err: unknown): string {
  if (err instanceof ApiError) return err.message;
  if (err instanceof TypeError) return i18n.t("apiErrors.network");
  return err instanceof Error ? err.message : String(err);
}

/* ── architect assistant (SE-039) ─────────────────────────────────────── */

/** `GET /api/assistant/architect` — ledger-only availability of the assistant. */
export interface AssistantStatus {
  workspace_id: string;
  account_id: string;
  region: string;
  available: boolean;
  reasons: ("preset_not_active")[];
  preset: {
    key: string;
    label: string;
    status: SystemPresetStatus;
    agent_id: string | null;
    requirements: { code: string; message: string }[];
    can_install: boolean;
  };
  /** the caller holds `agents.deploy` (approval rides that permission) */
  can_deploy: boolean;
  deploy_requirements: { code: string; message: string }[];
  /** workspace prerequisites a proposal may bind to (never created by the assistant) */
  capabilities: { shared_memory: boolean; kb_gateway: boolean };
  is_admin: boolean;
  /** SE-047: only administrators may create evaluation assets from a plan */
  can_materialize_evaluation_assets: boolean;
  owner: string;
  /** the immutable principal conversations are bound to */
  principal: string;
  /** assistant-context C3: what one turn may replay; absent from an older backend */
  replay_budget?: import("./api/assistant-budget").ReplayBudget;
}

export interface AssistantCatalogTool {
  key: string;
  kind: "gateway" | "mcp";
  name: string;
  description: string;
  attachable: boolean;
  reason?: string | null;
  /** Exact Harness callable names; null means discovery is unavailable. */
  runtime_tools?: string[] | null;
}

export interface AssistantCatalog {
  fetched_at: string;
  runtime_builtin_tools?: string[];
  tools: AssistantCatalogTool[];
  skills: { key: string; name: string; description: string; content_digest?: string | null }[];
  knowledge_bases: { kb_id: string; name: string; description: string }[];
  /** Ready-made evaluators a proposal may adopt as `kind: existing` (absent on
   *  snapshots taken before the list existed). */
  evaluators?: {
    evaluator_id: string;
    level: string;
    source: "builtin" | "third_party";
    provider?: string;
    requires?: string;
  }[];
  warnings: string[];
  resources?: {
    memory_arn: string | null;
    kb_gateway_id: string | null;
    kb_gateway_arn: string | null;
    oauth_provider_arn: string | null;
    execution_role_arn: string | null;
    kb_gateway?: { status?: string; url?: string } | null;
  };
  target?: { workspace_id: string; account_id: string; region: string };
}

/** The only memory choices the Harness API can enforce. */
export type AssistantMemoryMode = "disabled" | "workspace";

export interface AssistantGoldenTest {
  id: string;
  input: string;
  expected_response?: string;
  expected_tools?: string[];
  forbidden_behavior?: string;
  pass_criteria?: string;
  evaluator?: string;
  source?: "customer_pain_point" | "industry_assumption";
}

/** The bounded proposal content (server allowlist; anything else is refused). */
export interface AssistantProposalContent {
  version?: 1;
  name: string;
  model_id: string;
  model_source: ModelSource;
  system_prompt: string;
  tools: string[];
  /** Gateway tool key → the only runtime callable names it may use (absent = all of
   *  the record's declared callables). */
  tool_functions?: Record<string, string[]>;
  native_tools?: HarnessNativeTool[];
  skills: string[];
  knowledge_bases: string[];
  memory: AssistantMemoryMode;
  max_iterations: number;
  timeout_seconds: number;
  summary?: string;
  requirements_baseline?: string[];
  assumptions?: string[];
  manual_tasks?: string[];
  golden_tests?: AssistantGoldenTest[];
  evaluator_recommendations?: string[];
  /** Agent-DLC launch-barrier fishbone the customer confirmed during intake (rendered
   *  in the proposal panel; inert). Absent when the discovery did not happen. */
  fishbone?: AssistantFishbone;
  /** catalog storage the agent mounts (storage-mounts §8.3; ids, never ARNs or paths) */
  storage?: { storage_id: string; mode: "ro" | "rw" }[];
}

export type FishboneDimension =
  | "cognition"
  | "quality"
  | "responsibility"
  | "cost"
  | "performance"
  | "other";
export const FISHBONE_DIMENSIONS: readonly FishboneDimension[] = [
  "cognition",
  "quality",
  "responsibility",
  "cost",
  "performance",
  "other",
];
export type FishboneCoverage = "confirmed" | "explored_empty" | "unresolved";

export interface FishboneBarrier {
  sticky_text: string;
  evidence?: string;
  customer_quote?: string;
  confirmed: boolean;
  selected: boolean;
}

export interface AssistantFishbone {
  version: 1;
  customer: string;
  date: string;
  use_case: string;
  service_target: "internal" | "b2b" | "b2c";
  coverage: Partial<Record<FishboneDimension, FishboneCoverage>>;
  barriers: Partial<Record<FishboneDimension, FishboneBarrier[]>>;
  parking_lot?: { original: string; converted_to?: string }[];
}

export interface AssistantBindings {
  name: string;
  method: "harness";
  model_id: string;
  model_source: ModelSource;
  tools: { type: "gateway" | "mcp"; name: string; config: Record<string, string> }[];
  /** Absent/null on historical bindings written before explicit native selection. */
  native_tools?: HarnessNativeTool[] | null;
  allowed_tools?: string[] | null;
  skills: string[];
  knowledge_bases: { kb_id: string; name: string; description: string }[];
  memory: { short_term: boolean; long_term: boolean; memory_id: string | null };
  max_iterations: number;
  timeout_seconds: number;
  /** deployment-relevant identity of every referenced resource (no secret values) */
  resources: {
    /** selected-v1 derives access from attachments, Skills and native_tools. */
    tool_access_policy?: string;
    gateways: Record<
      string,
      {
        gateway_arn: string | null;
        gateway_name: string | null;
        record_id: string;
        auth_type: string | null;
        outbound_auth: Record<string, unknown> | null;
      }
    >;
    remote_mcp: Record<string, { url: string; record_id: string | null }>;
    skills: Record<
      string,
      { record_id: string | null; path: string; content_digest: string | null; object_count: number | null }
    >;
    kb_gateway: { gateway_id: string | null; gateway_arn: string | null; oauth_provider_arn: string | null } | null;
    memory: { mode: AssistantMemoryMode; arn: string | null };
    execution_role_arn: string | null;
  };
}

export type AssistantProposalStatus = "draft" | "invalid" | "approved" | "rejected" | "superseded";

export interface AssistantApproval {
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  approved_by: string | null;
  approved_at: string | null;
  agent_id: string | null;
  agent_name: string | null;
  agent_status: string | null;
  agent_error: string | null;
  deployment_id: string | null;
  job_id: string | null;
  job_status: "queued" | "running" | "succeeded" | "failed" | null;
}

export interface AssistantProposal {
  id: string;
  conversation_id: string;
  revision: number;
  source: "model" | "member";
  status: AssistantProposalStatus;
  /** validated content, or the raw (bounded) object of an invalid revision */
  content: Partial<AssistantProposalContent> & Record<string, unknown>;
  content_hash: string;
  /** the concrete resources the content resolved to at revision time (what an
   * approval must still resolve to); null for an invalid revision */
  bindings: AssistantBindings | null;
  validation_errors: string[];
  created_by: string;
  created_at: string | null;
  approval: AssistantApproval | null;
  rejected_by: string | null;
  rejected_at: string | null;
}

export interface AssistantMessage {
  id: number;
  turn: number;
  role: "user" | "assistant" | "tool" | "error";
  text: string;
  name: string | null;
  /** who sent a user row (a shared conversation has several); null otherwise */
  author: string | null;
  at: string | null;
}

export interface AssistantConversationSummary {
  /** earlier turns no longer fit the replay window (assistant-context C1) */
  context_trimmed?: boolean;
  id: string;
  title: string;
  /** display username of the member who opened it */
  owner: string;
  /** the caller owns it; false = another member's conversation an admin shared —
   *  every action but CLEAR is open */
  mine: boolean;
  /** an administrator reading another member's UNSHARED conversation: every write
   *  answers 404 until it is shared */
  read_only: boolean;
  /** an admin opened it to every member of the workspace */
  shared: boolean;
  shared_by: string | null;
  shared_at: string | null;
  turns: number;
  /** the turn number currently streaming, when one is */
  turn_in_progress: number | null;
  status: "open" | "archived";
  proposal_status: AssistantProposalStatus | null;
  proposal_revision: number | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AssistantConversationDetail extends AssistantConversationSummary {
  context?: {
    replayed_turns: number;
    omitted_turns: number;
    first_replayed_turn: number | null;
    budget_used_ratio: number;
  };
  catalog: AssistantCatalog;
  messages: AssistantMessage[];
  proposals: AssistantProposal[];
  preparation?: AssistantPreparation;
  /** the confirmed-items digest of the turns outside the replay window
   *  (absent on an older backend) — see `conversationDigest` in lib/assistant.ts */
  context_digest?: {
    text: string | null;
    through_turn: number | null;
    updated_at: string | null;
    generating: boolean;
  };
}

export interface AssistantPreparationRequirement {
  id: string;
  kind: "knowledge_base" | "skill" | "tool" | "clarification";
  title: string;
  reason: string;
  materials: string[];
  required: boolean;
}

export interface AssistantPreparation {
  revision: number;
  knowledge_bases: string[];
  skills: string[];
  /** Absent in historical preparation; inherit the latest valid proposal's tools. */
  tools?: string[];
  requirements: AssistantPreparationRequirement[];
}

/** The server resolves the saved invalid plan and its authoritative repair context. */
export interface AssistantEvalPlanRepair {
  plan_revision: number;
  plan_hash: string;
}

export interface AssistantTurnRequest {
  prompt: string;
  evaluation_plan_repair?: AssistantEvalPlanRepair;
  /** retry the latest FAILED turn: kept in the thread, no longer replayed to the model */
  retry_of_turn?: number;
}

/** `GET …/conversations/{id}/footprint` — what CLEAR would remove and what blocks it. */
export interface AssistantConversationFootprint {
  conversation_id: string;
  title: string;
  turns: number;
  proposals: number;
  agents: { id: string; name: string; status: string; method: string }[];
  operations: {
    id: string;
    status: string;
    plan_revision: number;
    dataset_id: string | null;
    /** cloud resources the clear deletes (built-in evaluator references excluded) */
    cloud_resources: number;
    /** the same, per resource kind (`evaluator`, `lambda_function`, `role_grant`, …) */
    cloud_kinds?: Record<string, number>;
  }[];
  datasets: { id: string; name: string; item_count: number; cloud: boolean }[];
  /** canaries on the conversation's Agents — stopped and removed before the Agent */
  canaries: {
    id: string;
    name: string;
    kind: "harness" | "runtime";
    status: string;
    agent_id: string;
    running_action: string | null;
    /** cleanup has not run, or ran and left resources behind */
    pending: boolean;
    resources: {
      ab_test: boolean;
      gateway: string | null;
      endpoints: string[];
      online_evaluations: number;
    };
  }[];
  experiments: { id: string; name: string; agent_id: string; status: string; pending: boolean }[];
  blockers: {
    kind: "turn" | "preparation" | "operation" | "job" | "canary" | "experiment";
    id: string;
    reason: string;
  }[];
  /** permissions clearing needs: agents.deploy for cloud assets, agents.delete for an Agent */
  required_permissions: string[];
  /** the caller holds every required permission */
  can_clear: boolean;
  /** the newest clear attempt (a durable job), if any */
  purge: AssistantPurgeJobState | null;
}

export interface AssistantPurgeBlocker {
  code: string;
  message: string;
  detail: Record<string, unknown>;
  status_code: number;
}

export interface AssistantPurgeJobState {
  job_id: string;
  status: JobInfo["status"];
  error: string | null;
  blocker: AssistantPurgeBlocker | null;
  step: { key: string; state: string; detail: string } | null;
  updated_at: string | null;
}

/**
 * `DELETE …/conversations/{id}`: a transcript-only conversation is deleted inline
 * (`deleted: true`); anything with cloud resources answers 202 with a durable clear
 * job (`job_id`, `deleted: false`) — poll `GET /api/jobs/{job_id}` until it is terminal.
 */
export interface AssistantConversationPurgeResult {
  deleted: boolean;
  conversation_id: string;
  job_id?: string;
  status?: JobInfo["status"];
  error?: string | null;
  blocker?: AssistantPurgeBlocker | null;
  operations_cleaned: string[];
  datasets: { id: string; name: string }[];
  agents: { id: string; name: string; aws_resource_deleted: boolean }[];
  canaries?: { id: string; name: string }[];
  experiments?: { id: string; name: string }[];
}

export interface AssistantApproveResult {
  proposal: AssistantProposal;
  agent: AgentInfo;
  job_id: string | null;
  deployment_id: string | null;
  /** true ⇔ this call created the deploy job (202); false = the recorded outcome (200) */
  started: boolean;
}

/* ── SE-047 evaluation-assets plan ─────────────────────────────────────── */

export type AssistantEvalPlanStatus = "draft" | "invalid" | "approved" | "superseded";
/** Every plan evaluator is an AgentCore evaluator: an existing id, or a judge /
 *  derived / code record the operation creates. Tests nothing in AgentCore can
 *  compute are `blocked_golden_tests`, never evaluator entries. */
export type AssistantEvalEvaluatorKind = "existing" | "judge" | "derived" | "code";

export interface AssistantEvalPlanEvaluator {
  kind: AssistantEvalEvaluatorKind;
  key: string;
  title: string;
  golden_test_ids: string[];
  blocking: boolean;
  threshold: number | null;
  note?: string;
  evaluator_id?: string;
  name?: string;
  level?: string;
  instructions?: string;
  model_id?: string;
  base_evaluator_id?: string;
  rules?: { version: number; checks: Record<string, unknown>[] };
  rating_scale?: { value: number; label: string; definition: string }[];
  lambda_timeout_s?: number;
  draft?: boolean;
}

export interface AssistantEvalPlanContent {
  version: number;
  source_revision: number;
  source_content_hash: string;
  dataset: { name: string; locale: string; description: string };
  scenarios: {
    scenario_id: string;
    golden_test_id: string;
    turns: { input: string; expected_response?: string }[];
    expected_trajectory?: string[];
    assertions?: string[];
    note?: string;
    review_required?: boolean;
  }[];
  evaluators: AssistantEvalPlanEvaluator[];
  recommendations: {
    index: number;
    text: string;
    mapped_to: string[];
    status: "mapped" | "unresolved" | "declined";
    note?: string;
  }[];
  blocked_golden_tests: { golden_test_id: string; reason: string }[];
  grant_workspace_execution_role: boolean;
  summary?: string;
}

export interface AssistantEvalPlanSummary {
  scenarios: number;
  blocked_golden_tests: number;
  evaluators_by_kind: Record<string, number>;
  cloud_evaluators: number;
  lambda_functions: number;
  iam_roles: number;
  role_grants: number;
  unresolved_recommendations: number;
}

export interface AssistantEvalPlan {
  id: string;
  conversation_id: string;
  proposal_id: string;
  source_revision: number;
  source_content_hash: string;
  revision: number;
  source: "platform" | "member" | "model";
  status: AssistantEvalPlanStatus;
  content: Partial<AssistantEvalPlanContent> & Record<string, unknown>;
  content_hash: string;
  validation_errors: string[];
  summary: AssistantEvalPlanSummary | null;
  created_by: string;
  created_at: string | null;
  operation_id: string | null;
}

export type AssistantEvalOperationStatus =
  | "queued"
  | "running"
  | "succeeded"
  | "partial"
  | "failed"
  | "cleaning"
  | "cleaned";

export interface AssistantEvalResource {
  kind: string;
  key: string;
  plan_key?: string;
  /** The code evaluator that owns this resource chain; absent on legacy operations. */
  code_group?: string;
  name: string;
  status: string;
  definition?: string;
  error?: string | null;
  digest?: string;
  reference_dependent?: boolean;
  attempts?: number;
  result?: Record<string, unknown> | null;
  cleanup?: { at: string; ok: boolean; note: string | null } | null;
  owned?: boolean;
  recovered?: boolean;
  /** SE-049: review-required marker of the Lambda first-initialization RevisionId change. */
  review?: { kind: string; observed_revision_id?: string | null;
             observed_last_modified?: string | null; resolved_by?: string } | null;
  /** SE-049: append-only reviewed-recovery audit entries (no CloudTrail actor). */
  reviews?: Record<string, unknown>[];
  link?: string;
}

export interface AssistantEvalOperation {
  id: string;
  conversation_id: string;
  plan_id: string;
  plan_revision: number;
  plan_hash: string;
  proposal_revision: number;
  approved_by: string;
  account_id: string;
  region: string;
  pinned: Record<string, string | null>;
  status: AssistantEvalOperationStatus;
  attempts: number;
  max_attempts: number;
  dataset_id: string | null;
  error: string | null;
  resources: AssistantEvalResource[];
  created_at: string | null;
  updated_at: string | null;
  running: boolean;
  /** Legacy shared or unknown Lambda rules require a new reviewed plan revision. */
  requires_new_plan: boolean;
}

export interface AssistantEvalPlanState {
  plans: AssistantEvalPlan[];
  operations: AssistantEvalOperation[];
  disclosure: string;
}

/* ── governance ────────────────────────────────────────────────────────── */

export type GovernanceGatewayMode = "LOG_ONLY" | "ENFORCE";
export type GovernancePolicyMode = "LOG_ONLY" | "ACTIVE";
export type GovernanceEvidenceRange = "1h" | "6h" | "24h" | "7d";
export type GovernanceAuthorizationModel = "allowlist" | "preserve_traffic" | "custom" | "guardrail";
export type GovernanceOperationStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "failed"
  | "partial"
  | "interrupted";

export interface GovernancePolicyEngine {
  id: string;
  arn: string;
  /** Null when the Gateway references an Engine that no longer exists. */
  name: string | null;
  status: string;
  status_reasons: string[];
  updated_at: string | null;
  mode: GovernanceGatewayMode | null;
  /** The referenced Engine was deleted out-of-band; the stale ARN remains. */
  missing: boolean;
}

export interface GovernanceRegistryRecord {
  record_id: string;
  name: string;
  description: string;
  status: string;
  version: string | null;
  url: string;
}

export interface GovernanceAttachability {
  attachable: boolean;
  reason: string | null;
  auth_type: "aws_iam" | "none" | "oauth" | null;
}

export interface GovernanceGatewaySummary {
  id: string;
  arn: string;
  name: string;
  description: string;
  status: string;
  status_reasons: string[];
  protocol_type: string;
  authorizer_type: string;
  url: string | null;
  role_arn: string | null;
  managed: boolean;
  target_count: number;
  targets: {
    id: string;
    name: string;
    status: string;
    description: string;
  }[];
  policy_engine: GovernancePolicyEngine | null;
  shared_gateways: {
    id: string;
    arn: string;
    name: string;
  }[];
  shared_engine: boolean;
  attachability: GovernanceAttachability;
  policy_test_available: boolean;
  registry_record?: GovernanceRegistryRecord | null;
  legacy_record_count?: number;
  updated_at: string | null;
}

export type GovernanceTargetSyncBlocker =
  | "not_mcp_server"
  | "static_tool_schema"
  | "pending_auth"
  | "synchronizing"
  | "not_ready";

export type GovernanceTargetProtocol = "mcp" | "http" | "inference" | "unknown";

/**
 * Which `TargetConfiguration` union member the target uses. `variant` is the
 * protocol's own union key (`lambda`, `mcpServer`, `passthrough`, `provider`, …)
 * and `null` when AWS set none the backend could name.
 */
export interface GovernanceTargetKind {
  protocol: GovernanceTargetProtocol;
  variant: string | null;
}

export interface GovernanceGatewayTarget {
  id: string;
  name: string;
  status: string;
  status_reasons: string[];
  description: string;
  kind: GovernanceTargetKind;
  listing_mode: string | null;
  last_synchronized_at: string | null;
  /** Server-derived SynchronizeGatewayTargets eligibility; never re-derive AWS rules here. */
  synchronizable: boolean;
  not_synchronizable_reason: GovernanceTargetSyncBlocker | null;
}

export interface GovernanceGatewayAction {
  name: string;
  target_id: string;
  target_name: string;
  description: string;
  input_schema: Record<string, unknown>;
  verified: boolean;
  source: "control_schema" | "live_tools_list" | "manual";
}

export interface GovernanceIamPreflight {
  status: "pass" | "fail" | "unknown";
  missing_actions: string[];
  reason: string | null;
  operator_error?: string | null;
  remediation: Record<string, unknown>;
}

export interface GovernanceGatewayDetail extends GovernanceGatewaySummary {
  authorizer_configuration: Record<string, unknown> | null;
  protocol_configuration: Record<string, unknown> | null;
  targets: GovernanceGatewayTarget[];
  actions: GovernanceGatewayAction[];
  /** Names of `http` / `inference` targets — they carry no tool schema, so `actions` is empty for them by design. */
  actions_uncovered_targets: string[];
  iam_preflight: GovernanceIamPreflight | null;
  external_tools_list_command?: string | null;
}

export interface GovernanceGatewayListResponse {
  gateways: GovernanceGatewaySummary[];
  account_id?: string | null;
  region?: string;
  cached?: boolean;
  cache_age_seconds?: number | null;
}

export interface GovernanceManageResult {
  gateway_id: string;
  managed: boolean;
}

export interface GovernanceRegistryPreview {
  gateway_id: string;
  gateway_name: string;
  gateway_url: string;
  proposed: {
    name: string;
    description: string;
    descriptors: Record<string, unknown>;
  };
  exact_record: GovernanceRegistryRecord | null;
  name_conflict: GovernanceRegistryRecord | null;
  legacy_records: GovernanceRegistryRecord[];
  outcome: "created" | "reused" | "changed" | "conflicted";
  changed: boolean;
}

export interface GovernanceRegistryImportResult {
  outcome: "created" | "reused" | "updated";
  record: GovernanceRegistryRecord;
  submitted: boolean;
  created: number;
  reused: number;
  updated: number;
  skipped: number;
  conflicted: number;
  legacy_records: GovernanceRegistryRecord[];
}

export interface GovernanceValidationFinding {
  type: string;
  message: string;
  severity: string;
  location: string | null;
}

export interface GovernancePolicy {
  id: string;
  arn: string;
  name: string;
  description: string;
  status: string;
  status_reasons: string[];
  enforcement_mode: GovernancePolicyMode;
  statement: string;
  updated_at: string | null;
  candidate_for?: string;
  candidate_id?: string;
  audit_id?: string;
  /** `guardrail`: a guardrail check in the condition / a guardrail-only effect */
  kind?: "guardrail" | "cedar";
  /** the statement's effect keyword (`permit`, `forbid`, `redactOutput`, …) */
  effect?: string | null;
  /** the `AgentCore::Action::"…"` names the statement scopes */
  actions?: string[];
}

export interface GovernancePolicyListResponse {
  gateway: {
    id: string;
    arn: string;
    name: string;
    status: string;
    updated_at: string | null;
    policy_engine_configuration: {
      arn?: string;
      mode?: GovernanceGatewayMode;
    } | null;
  };
  engine: GovernancePolicyEngine | null;
  policies: GovernancePolicy[];
}

export interface GovernanceMutationEnvelope {
  expected_gateway_updated_at?: string | null;
  expected_policy_updated_at?: string | null;
  acknowledged_gateway_ids?: string[];
  confirmation_name?: string | null;
  override_reason?: string | null;
}

export interface GovernanceEngineRequest extends GovernanceMutationEnvelope {
  name?: string | null;
  mode: GovernanceGatewayMode;
  authorization_model: GovernanceAuthorizationModel;
  high_risk_acknowledged: boolean;
}

export interface GovernancePolicyCreateRequest extends GovernanceMutationEnvelope {
  name: string;
  statement: string;
  description?: string | null;
  authorization_model: GovernanceAuthorizationModel;
  high_risk_acknowledged: boolean;
  manual_actions: string[];
}

export interface GovernancePolicyUpdateRequest extends GovernanceMutationEnvelope {
  statement: string;
  description?: string | null;
  manual_actions: string[];
}

export type GovernancePolicyDeleteRequest = GovernanceMutationEnvelope;

export interface GovernancePolicyTransitionRequest extends GovernanceMutationEnvelope {
  evidence_range: GovernanceEvidenceRange;
  audit_id?: string | null;
}

export interface GovernanceGatewayModeRequest extends GovernancePolicyTransitionRequest {
  mode: GovernanceGatewayMode;
}

export interface GovernanceRegistryImportRequest extends GovernanceMutationEnvelope {
  record_name?: string | null;
  apply_update: boolean;
}

export interface GovernanceRetireLegacyRequest extends GovernanceMutationEnvelope {
  record_ids: string[];
}

export interface GovernanceGenerationRequest extends GovernanceMutationEnvelope {
  text: string;
  name: string;
}

export interface GovernanceGeneration {
  id: string;
  status: string;
  status_reasons: string[];
  findings: unknown;
  assets: {
    id: string | null;
    statement: string;
    findings: unknown;
    raw_text_fragment: string | null;
  }[];
}

export type GovernancePolicyTestIdentity = "demo" | "admin";
export type GovernancePolicyTestOutcome = "ALLOW" | "DENY" | "ERROR";

export interface GovernancePolicyTestRequest {
  tool: string;
  arguments: Record<string, unknown>;
  username: GovernancePolicyTestIdentity;
}

export interface GovernancePolicyTestResult {
  principal: string;
  tool: string;
  outcome: GovernancePolicyTestOutcome;
  detail: string;
  policy_id: string | null;
  decision_id: string | null;
  recorded: boolean;
  /** false: the Gateway has no Policy Engine — no Cedar policy decided, nothing journaled */
  enforced: boolean;
  policy_engine_id: string | null;
  note: string | null;
  /** what a guardrail policy did to this call, when one acted */
  guardrail?: GovernancePolicyTestGuardrail | null;
}

/** `output_blocked`: a guardrail blocked the result but its effect could not be read. */
export type GuardrailOutcome =
  | "interrupted"
  | "suppressed"
  | "redacted_output"
  | "redacted_input"
  | "output_blocked";

export interface GovernancePolicyTestGuardrail {
  outcome: GuardrailOutcome;
  policy_ids: string[];
  /** `{EMAIL}`-style masks found in the result (redactions only) */
  labels: string[];
}

/* ---- Policy guardrails (providers on the engine + guardrail policy authoring) ---- */

export type GuardrailEffect = "suppressOutput" | "interruptOutput" | "redactOutput" | "redactInput";
export type GuardrailProviderId = "CheckPoint" | "Netskope" | "PromptSecurity" | "Rubrik" | "Zscaler";

export interface GuardrailProvider {
  id: string;
  label: string;
  /** `BedrockGuardrails` — built in, managed by the service, cannot be removed */
  builtin: boolean;
  url: string | null;
  default_url: string | null;
  credential: {
    type: "iam" | "api_key" | "unknown";
    arn: string | null;
    name: string | null;
    /** an AgentCore Identity key provider Launchpad created (`lp-guardrail-…`) */
    launchpad_managed: boolean;
  };
  window_size: number | null;
  checks: string[];
  /** the engine is UPDATE_FAILED and its status reason names this provider */
  failed: boolean;
  status_reason: string | null;
}

export interface GuardrailAvailableProvider {
  id: GuardrailProviderId;
  label: string;
  default_url: string | null;
  url_required: boolean;
  url_hint: string;
  redact_checks: string[];
  registered: boolean;
}

export interface GuardrailCheck {
  name: string;
  provider: string;
  categories: string[];
  categorized: boolean;
  methods: string[];
  /** how a template compares it: aggregations, a confidenceScore, a level, a profile */
  result: "methods" | "score" | "level" | "profile" | "unknown";
  /** reports finding locations — the only checks redactOutput / redactInput accept */
  redact: boolean;
  levels: string[];
}

export interface GuardrailAction {
  name: string;
  target_name: string | null;
  protocol: string;
  /** an inference operation the target may or may not serve (no tool schema) */
  inferred: boolean;
  effects: GuardrailEffect[];
  paths: Record<GuardrailEffect, string[]>;
}

export interface GuardrailIssue {
  code: string;
  message: string;
  params: Record<string, unknown>;
}

export interface GuardrailValidation {
  guardrail: boolean;
  effect: string | null;
  actions: string[];
  checks: { name: string; provider: string; categories: string[] | null; profile: string | null; paths: string[] }[];
  errors: GuardrailIssue[];
  warnings: GuardrailIssue[];
  valid: boolean;
  validation_mode: "IGNORE_ALL_FINDINGS" | "FAIL_ON_ANY_FINDINGS";
}

export interface GuardrailIamPreflight {
  status: "pass" | "fail" | "unknown";
  reason: string | null;
  missing_actions: string[];
  remediation: Record<string, unknown>;
  operator_error?: string;
}

export interface GuardrailEngineView {
  id: string;
  arn: string;
  name: string;
  status: string;
  status_reasons: string[];
  updated_at: string | null;
}

export interface GuardrailCatalog {
  gateway: { id: string; arn: string; name: string; status: string };
  engine: GuardrailEngineView | null;
  providers: GuardrailProvider[];
  available_providers: GuardrailAvailableProvider[];
  checks: GuardrailCheck[];
  effects: { effect: GuardrailEffect; phase: "input" | "output"; redact_only_checks: boolean; streaming: boolean }[];
  actions: GuardrailAction[];
  policies: {
    id: string;
    name: string;
    enforcement_mode: GovernancePolicyMode;
    status: string;
    kind: "guardrail" | "cedar";
    effect: string | null;
    actions: string[];
  }[];
  iam: GuardrailIamPreflight | null;
}

export interface GuardrailDraftRequest {
  effect: GuardrailEffect;
  action: string;
  check: string;
  categories: string[];
  paths: string[];
  threshold?: string;
  level?: string | null;
  profile?: string | null;
}

export interface GuardrailProviderRequest {
  /** write-only: stored in AgentCore Identity, never returned */
  api_key?: string | null;
  credential_provider_arn?: string | null;
  url?: string | null;
  reset_url?: boolean;
  acknowledged_gateway_ids?: string[];
  expected_engine_updated_at?: string | null;
}

export interface GuardrailProviderResult {
  engine: GuardrailEngineView | null;
  provider: GuardrailProvider | null;
  providers: GuardrailProvider[];
  registered?: boolean;
  /** a rejected registration was rolled back to the previous working state */
  restored?: boolean;
  /** the vendor's / engine's reasons, e.g. `Zscaler: Invalid credentials … (HTTP 401)` */
  failure_reasons?: string[];
  removed?: boolean;
}

export interface GovernanceGuardrailCounts {
  totals: Record<"suppressed" | "interrupted" | "redacted_output" | "redacted_input", number>;
  /** `engine`: AWS publishes the output counters per Policy Engine — shared gateways included */
  scope: Record<"suppressed" | "interrupted" | "redacted_output" | "redacted_input", "gateway" | "engine" | null>;
  by_policy: ({ policy_id: string } & Record<"suppressed" | "interrupted" | "redacted_output" | "redacted_input", number>)[];
}

export interface GovernanceOperation {
  id: string;
  gateway_id: string;
  gateway_name: string;
  engine_id: string | null;
  policy_id: string | null;
  candidate_policy_id: string | null;
  operation: string;
  operator: string;
  status: GovernanceOperationStatus;
  before: Record<string, unknown>;
  requested: Record<string, unknown>;
  after: Record<string, unknown> | null;
  expected_updated_at: string | null;
  override_reason: string | null;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  completed_at: string | null;
}

/** `invocation` = a tool call was authorized (or refused) at call time.
 *  `tool_listing` = `PartiallyAuthorizeActions` withheld the tool from the model at
 *  `tools/list` time — nothing was blocked mid-call, the tool was never offered.
 *  Under ENFORCE this is the only DENY that can occur, so it is the common case. */
export type GovernanceDecisionEvaluation = "invocation" | "tool_listing";

export interface GovernancePolicyDecision {
  at: string | null;
  gateway_id: string | null;
  gateway_arn: string | null;
  engine_id: string | null;
  policy_id: string | null;
  determining_policies: string[];
  mismatched_policies: string[];
  /** What a LOG_ONLY candidate policy would have matched — visible even from an
   *  ENFORCE-mode span, and not expressible in the metric channel. */
  log_only_matched_policies: string[];
  /** Always null: the Harness authenticates to the Gateway with an OAuth M2M
   *  client credential, so no span in the trace carries a human principal. */
  principal: string | null;
  /** Human-readable denial reason. Present on DENY only — the span carries it just
   *  for denials, and `tool_listing` rows never have one. */
  reason: string | null;
  action: string | null;
  outcome: "ALLOW" | "DENY" | null;
  engine_mode: GovernanceGatewayMode | null;
  /** Always null: spans carry only the Gateway attachment mode. */
  policy_mode: GovernancePolicyMode | null;
  trace_id: string | null;
  span_id: string | null;
  session_id: string | null;
  evaluation: GovernanceDecisionEvaluation;
  /** `[policy, effect]` pairs of the policies that acted (RedactOutput, InterruptOutput, …) */
  effects?: { policy_id: string; effect: string }[];
  /** what a guardrail did to this call; interrupted / suppressed rows are DENY */
  guardrail?: Exclude<GuardrailOutcome, "output_blocked"> | null;
  /** the Gateway's HTTP status for the call (an ALLOW answered 403 = a blocked result
   *  whose Policy span has not been ingested yet) */
  http_status?: number | null;
  guardrail_scores?: {
    policy_id: string;
    category: string;
    filter: string;
    score: number | null;
    log_only: boolean;
  }[];
  /** the Gateway request id; present on rows read from its application logs */
  request_id?: string;
  source: "aws";
}

/** `per_call` = one decision per gateway call (`AuthorizeAction`). `per_tool` =
 *  one decision per (call, tool), which is the only granularity AWS publishes for
 *  `PartiallyAuthorizeActions` — so such totals are tool-level, not call-level. */
export type GovernanceEvidenceBasis = "per_call" | "per_tool";

export interface GovernanceEvidenceOperationRow {
  operation: string;
  allow: number;
  deny: number;
  basis: GovernanceEvidenceBasis;
}

export interface GovernanceEvidenceModeRow {
  mode: string;
  allow: number;
  deny: number;
}

export interface GovernanceEvidencePolicyRow {
  policy_id: string;
  allow: number;
  deny: number;
}

export interface GovernanceEvidenceToolRow {
  tool: string;
  allow: number;
  deny: number;
}

export interface GovernanceDecisionResponse {
  range: GovernanceEvidenceRange;
  /** Per-decision rows require Policy spans; empty while the source is metrics only. */
  decisions: GovernancePolicyDecision[];
  /** `decisions.length` — not the evidence total. */
  count: number;
  /** Whether the telemetry channel could be read at all. `true` with
   *  `evidence_count: 0` means a readable channel and a quiet window. */
  available: boolean;
  unavailable_reason: string | null;
  source: "metrics" | "spans" | "metrics+spans" | "metrics+logs";
  /** Where `decisions` come from: the trace spans, or — when the Gateway has no trace
   *  delivery — its own APPLICATION_LOGS (read-only fallback). */
  decisions_source?: "traces" | "application_logs";
  /** Why the application-logs fallback has no rows: `no_policy_engine`,
   *  `log_group_missing`, or the AWS error code (e.g. `AccessDeniedException`). */
  app_logs_unavailable_reason?: string | null;
  evidence_count: number;
  /** Subset of `evidence_count` in LOG_ONLY mode — what the cutover gate needs. */
  log_only_count: number;
  totals: { allow: number; deny: number };
  by_operation: GovernanceEvidenceOperationRow[];
  by_mode: GovernanceEvidenceModeRow[];
  /** Breakdowns, not a decomposition: AWS only publishes the `Policy` dimension
   *  for decisions that had a determining policy, so these need not sum to the
   *  total. */
  by_policy: GovernanceEvidencePolicyRow[];
  by_tool: GovernanceEvidenceToolRow[];
  mismatch: { determining: number; no_determining: number; errors: number };
  /** Guardrail effect counters (SuppressOutputs / InterruptOutputs / RedactOutputs / RedactInputs). */
  guardrails?: GovernanceGuardrailCounts;
  /** Some metric streams or span rows were dropped by a per-request cap. */
  truncated: boolean;
  /** Set when the span channel could not be read; the aggregates are still valid. */
  spans_unavailable_reason: string | null;
  /** Live configuration state for the selected Gateway's TRACES delivery. */
  span_channel_status: "ready" | "missing" | "unknown";
  /** Missing component or AWS error code explaining a non-ready channel. */
  span_channel_reason: string | null;
  /** A policy filter was applied but some operations publish no `Policy`
   *  dimension, so their decisions are unattributable and excluded. */
  policy_filter_partial: boolean;
  cache: ObsCache;
}

export interface GovernancePolicyChange {
  id: string;
  gateway_id: string;
  gateway_name: string;
  engine_id: string | null;
  policy_id: string | null;
  candidate_policy_id: string | null;
  operation: string;
  operator: string;
  status: GovernanceOperationStatus;
  before: Record<string, unknown>;
  requested: Record<string, unknown>;
  after: Record<string, unknown> | null;
  expected_updated_at: string | null;
  override_reason: string | null;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface GovernanceAuditResponse {
  changes: GovernancePolicyChange[];
}

export type GovernanceRatePeriod = "second" | "minute";
export type GovernanceRateMetric = "requests" | "tokens" | "connections";

export interface GovernanceRateConfig {
  rate: number;
  period: GovernanceRatePeriod;
}

/** One `LimitEntry`: dimension values (in the parent's key set) + per-metric rate. */
export interface GovernanceRateLimitEntry {
  dimensions: Record<string, string>;
  requests?: GovernanceRateConfig[];
  tokens?: GovernanceRateConfig[];
  connections?: GovernanceRateConfig[];
}

export interface GovernanceRateLimit {
  id: string;
  gateway_id: string | null;
  description: string;
  /** Immutable after creation; `*` is only allowed in trailing positions. */
  dimension_keys: string[];
  entries: GovernanceRateLimitEntry[];
  status: string; // CREATING | ACTIVE | UPDATING | DELETING
  created_at: string | null;
  updated_at: string | null;
}

export interface GovernanceRateLimitListResponse {
  rate_limits: GovernanceRateLimit[];
}

export interface GovernanceRateLimitCreateRequest {
  dimension_keys: string[];
  entries: GovernanceRateLimitEntry[];
  description?: string | null;
}

export interface GovernanceRateLimitUpdateRequest {
  entries: GovernanceRateLimitEntry[];
  description?: string | null;
}

export interface GovernanceRateLimitDeleteResult {
  deleted: boolean;
  id: string;
  status: string;
}

export interface GovernanceToolInfo {
  name: string;
  source: "gateway" | "builtin";
  target?: string;
  description: string;
  inputSchema: Record<string, unknown>;
  auth: string;
}

export interface GovernanceToolCatalog {
  tools: GovernanceToolInfo[];
  gateway_url: string | null;
}

export interface CodeInterpreterDemoResult {
  stdout: string;
  session_id: string;
  latency_ms: number;
}

export interface BrowserDemoResult {
  url: string;
  title: string;
  session_id: string;
  latency_ms: number;
  live_view_url: string;
  live_view_expires_in: number;
  viewport: {
    width: number;
    height: number;
  };
  browser_identifier: string;
  web_bot_auth: boolean;
  profile_identifier: string | null;
  save_profile: boolean;
}

export interface BrowserDemoBrowserOption {
  identifier: string;
  name: string;
  description: string;
  status: string;
  web_bot_auth: boolean;
}

export interface BrowserDemoProfileOption {
  identifier: string;
  name: string;
  description: string;
  status: string;
  last_saved_at: string | null;
  last_saved_browser_identifier: string | null;
}

export interface BrowserDemoOptions {
  browsers: BrowserDemoBrowserOption[];
  profiles: BrowserDemoProfileOption[];
}

export interface BrowserDemoRequest {
  url: string;
  web_bot_auth: boolean;
  browser_identifier: string | null;
  profile_identifier: string | null;
  save_profile: boolean;
}

/* ── memory (AgentCore Memory console — read-only) ─────────────────────── */

export interface MemoryStrategy {
  strategy_id: string | null;
  name: string | null;
  description: string | null;
  /** SEMANTIC | USER_PREFERENCE | SUMMARIZATION | CUSTOM */
  type: string | null;
  status: string | null;
  namespaces: string[];
  namespace_templates: string[];
  created_at: string | null;
  updated_at: string | null;
}

export interface MemoryResource {
  id: string;
  arn: string | null;
  name: string | null;
  description: string | null;
  status: string | null;
  failure_reason: string | null;
  event_expiry_days: number | null;
  encryption_key_arn: string | null;
  execution_role_arn: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface MemorySibling {
  id: string | null;
  arn: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** true for the singleton this console manages */
  is_platform: boolean;
}

export interface MemoryOverview {
  /** false before `make bootstrap` has provisioned the memory resource */
  configured: boolean;
  memory: MemoryResource | null;
  strategies: MemoryStrategy[];
  actor_count: number;
  /** the count above is one page only; true means there are more actors */
  actor_count_truncated: boolean;
  other_memories: MemorySibling[];
}

/** One row of the memory *resource management* view (`/api/memory/resources`). */
export interface MemoryResourceRow {
  id: string | null;
  arn: string | null;
  /** derived from the id (`{name}-{suffix}`) — ListMemories carries no name */
  name: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  /** the workspace's bootstrap memory — delete-protected default */
  is_default: boolean;
  /** live agents whose spec pins this memory (default users excluded) */
  agents: { id: string; name: string }[];
  /** the workspace manages it (bootstrap, console-created or adopted). Anything
   *  else in the account is detected, not managed: no detail/edit/delete, and no
   *  agent may pin it — an administrator can adopt it. */
  managed: boolean;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

export interface MemoryResourceList {
  items: MemoryResourceRow[];
  default_id: string | null;
}

/** One long-term strategy as `GET/PUT /api/memory/resources/{id}` project it. */
export interface MemoryResourceStrategy {
  strategy_id: string | null;
  name: string | null;
  type: string | null;
  status: string | null;
  namespaces: string[];
}

/** Flexible namespace variable key as defined on the resource. */
export interface MemoryResourceNamespaceKey {
  key: string | null;
  allowed_values: string[] | null;
  regex_pattern: string | null;
}

/** Full detail of one memory resource (`GET /api/memory/resources/{id}`; also the
 *  reply of `POST /api/memory/resources` and `PUT /api/memory/resources/{id}`).
 *  No `agents` here — that annotation exists on the list rows only. */
export interface MemoryResourceDetail {
  id: string | null;
  arn: string | null;
  name: string | null;
  description: string | null;
  status: string | null;
  failure_reason: string | null;
  event_expiry_days: number | null;
  execution_role_arn: string | null;
  created_at: string | null;
  updated_at: string | null;
  is_default: boolean;
  strategies: MemoryResourceStrategy[];
  namespace_keys: MemoryResourceNamespaceKey[];
  /** always true — the per-id routes answer 404 `memory.not_managed` otherwise */
  managed: boolean;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

/** `PUT /api/memory/resources/{id}` — both optional, at least one required.
 *  Only these two fields are editable from the console: strategies, namespace
 *  keys, execution role, indexed keys and stream delivery are never sent. */
export interface MemoryResourceUpdateInput {
  /** 1–4096 chars — UpdateMemory can replace a description but never clear it */
  description?: string;
  /** 7–365 days */
  event_expiry_days?: number;
}

export interface MemoryResourceCreateInput {
  /** CreateMemory name constraint: `[a-zA-Z][a-zA-Z0-9_]{0,47}` */
  name: string;
  description?: string;
  event_expiry_days?: number;
  /** subset of "semantic" | "user_preference" | "summarization" | "episodic" */
  strategies?: string[];
  /** flexible namespace variables — up to 5 keys per memory resource */
  namespace_keys?: MemoryNamespaceKeyInput[];
}

/** One custom namespace variable key (CreateMemory `namespaceKeys` entry).
 *  Values are supplied at runtime via CreateEvent's
 *  `extractionConfig.namespaceVariables`; both rules apply when both are set. */
export interface MemoryNamespaceKeyInput {
  /** lowercase alphanumeric, starts with a letter, max 32 chars */
  key: string;
  /** up to 10 permitted values: `[a-z0-9][a-z0-9_-]*`, max 64 chars each */
  allowed_values?: string[];
  /** regex the runtime value must match, max 64 chars */
  regex_pattern?: string;
}

/** Which memory a dual-read row came from (projects §10.4): an isolated project's own
 *  memory, or the workspace's shared one it moved from. Absent outside dual-read. */
export type MemorySource = "project" | "shared";

/** AgentCore keys memory on actorId alone, so the platform folds the agent in:
 *  `<agent_id>__<human>`. These fields are that id decoded. */
export interface MemoryActor {
  actor_id: string;
  agent_id: string | null;
  agent_name: string | null;
  /** the agent row is gone or soft-deleted — a re-created namesake is a different partition */
  agent_deleted: boolean;
  human_actor: string;
  scoped: boolean;
  source?: MemorySource;
}

export interface MemorySessionLedger {
  agent_id: string;
  agent_name: string | null;
  human_actor: string;
  turns: number;
  message_count: number;
}

export interface MemorySessionRow {
  session_id: string;
  actor_id: string;
  created_at: string | null;
  /** null for sessions the console never wrote (eval runs, /v1 callers) */
  ledger: MemorySessionLedger | null;
  source?: MemorySource;
}

export interface MemoryEventPayload {
  /** `json` = an AgentCore JSON event payload (`{json: {content}}`), not a turn */
  kind: "conversational" | "blob" | "json";
  /** conversational role; always null for json and blob entries */
  role: string | null;
  /** conversational: the turn text. json: the value serialized as canonical
   *  JSON text (so `null`, `false`, `0` and `""` arrive as `"null"`, `"false"`,
   *  `"0"`, `'""'` — never as a missing payload). blob: null. */
  text: string | null;
  /** Harness message-envelope part kinds (text / toolUse / toolResult …); empty
   *  for plain-text turns. Lets a tool-only turn render as itself. */
  parts: string[];
  blob_bytes: number | null;
}

export interface MemoryEvent {
  event_id: string | null;
  at: string | null;
  branch: { name: string | null; root_event_id: string | null } | null;
  metadata: Record<string, unknown>;
  payload: MemoryEventPayload[];
}

export interface MemoryNamespace {
  strategy_id: string | null;
  strategy_name: string | null;
  strategy_type: string | null;
  template: string;
  namespace: string;
  /** false when a placeholder other than {actorId} remains unresolved in the
   *  middle of the path (trailing ones collapse into a prefix instead) */
  resolvable: boolean;
  /** true when trailing `{sessionId}`-style segments were dropped, so the
   *  namespace addresses every session of the actor (AWS matches by prefix) */
  prefix: boolean;
  source?: MemorySource;
}

export interface MemoryRecord {
  record_id: string | null;
  /** AWS system metadata; older records may not declare a type. */
  record_type?: string | null;
  /** Human-readable line: prose for SEMANTIC records, the extracted display
   *  field for strategies that store a structured object. */
  text: string;
  /** Parsed payload when the strategy stores JSON (USER_PREFERENCE,
   *  SUMMARIZATION), else null. */
  structured: Record<string, unknown> | null;
  /** The payload exactly as stored — never lost to the display transform. */
  raw_text: string;
  strategy_id: string | null;
  namespaces: string[];
  created_at: string | null;
  /** populated only by semantic retrieval */
  score: number | null;
  metadata: Record<string, unknown>;
  source?: MemorySource;
}

export interface MemoryPage<T> {
  items: T[];
  next_token: string | null;
}

export interface MemoryReadScope {
  workspaceId?: string | null;
  projectId?: string | null;
}

export interface MemoryRecordPage extends MemoryPage<MemoryRecord> {
  namespace: string;
  shared_error?: string;
  query?: string;
}

export interface MemorySearchInput {
  query: string;
  record_type?: "FULL_SESSION";
  actor_id?: string | null;
  strategy_id?: string | null;
  namespace?: string | null;
  top_k?: number;
}

/** Drops empty/nullish params so the backend never sees `?x=` (the preview
 *  memory API rejects empty strings inside its filter shape). */
function memoryQuery(params: Record<string, string | number | boolean | null | undefined>) {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === null || value === undefined || value === "") continue;
    search.set(key, String(value));
  }
  const qs = search.toString();
  return qs ? `?${qs}` : "";
}

/* ── observability ─────────────────────────────────────────────────────── */

export interface ObsCache {
  hit: boolean;
  age_seconds: number;
}

export interface ObsTokens {
  input: number;
  output: number;
  total: number;
  cache_read?: number;
  cache_write?: number;
}

export interface ObsPricesMeta {
  updated_at?: string;
  source?: string;
  source_models?: number;
  updated?: string[];
  added?: string[];
}

/** Where a cost figure came from: AgentCore Observability's own span estimate
 *  (`aws.cost.total`), the platform's token × price-map estimate, or both. */
export type ObsCostSource = "aws" | "estimate" | "mixed";

/** Cost-source fields every observability cost figure carries (absent on older
 *  backends / cache entries). `cost_partial`: some spans could not be priced. */
export interface ObsCostLabel {
  cost_source?: ObsCostSource | null;
  cost_partial?: boolean;
}

export interface ObsDashboard {
  range: string;
  prices_meta?: ObsPricesMeta | null;
  tiles: {
    traces: { total: number; ok: number; error: number };
    sessions: { total: number; agents: number };
    error_rate: number;
    latency: { p50_ms: number; p95_ms: number };
    tokens: { input: number; output: number; total: number; est_cost_usd: number | null } & ObsCostLabel;
  };
  series: { bucket: string; traces: number; errors: number; p50_ms: number; p95_ms: number }[];
  tokens_by_model: ({
    model: string;
    input: number;
    output: number;
    total: number;
    est_cost_usd: number | null;
  } & ObsCostLabel)[];
  /** AgentCore-priced spend by resource type (`Runtime`, `Gateway`, `Memory`…;
   *  `inference` = model calls, already in tokens_by_model). */
  cost_by_resource?: {
    resource_type: string;
    usd: number;
    priced_spans: number;
    unavailable_spans: number;
  }[];
  top_tools: { tool: string; calls: number; errors: number; success_rate: number | null }[];
  cache: ObsCache;
}

export interface ObsTraceRow extends ObsCostLabel {
  trace_id: string;
  time: string | null;
  root_operation: string;
  service: string | null;
  agent: string;
  session_id: string | null;
  duration_ms: number;
  span_count: number;
  llm_count: number;
  error_count: number;
  status: "ok" | "error";
  model: string | null;
  multi_model: boolean;
  tokens: ObsTokens;
  est_cost_usd: number | null;
  /** the project the spans named (R10-obs); absent on older spans */
  project?: string;
}

export interface ObsTraces {
  range: string;
  traces: ObsTraceRow[];
  count: number;
  limit: number;
  cache: ObsCache;
}

export interface ObsSpan {
  span_id: string | null;
  parent_span_id: string | null;
  name: string;
  category: "llm" | "tool" | "memory" | "gateway" | "http" | "agent" | "other";
  kind: string | null;
  status: string;
  start_offset_ms: number;
  duration_ms: number;
  offset_pct: number;
  width_pct: number;
  model: string | null;
  finish_reason: string | string[] | null;
  tool_name: string | null;
  tokens: { input: number; output: number; cache_read: number; cache_write: number } | null;
  est_cost_usd: number | null;
  cost_source?: ObsCostSource | null;
  /** AgentCore marked this span's cost `unavailable` */
  cost_unavailable?: boolean;
  /** AgentCore resource the span's cost is for (`Runtime`, `Gateway`…) */
  resource_type?: string | null;
}

export interface ObsSpanNode extends ObsSpan {
  depth: number;
  children: ObsSpanNode[];
}

export interface ObsMessageBlock {
  type: "text" | "tool_use" | "tool_result" | "other";
  text?: string;
  name?: string | null;
  input?: string;
  status?: string | null;
}

export interface ObsSpanMessage {
  role: string | null;
  finish_reason?: string;
  blocks: ObsMessageBlock[];
}

export interface ObsSpanMessages {
  input?: ObsSpanMessage[];
  output?: ObsSpanMessage[];
}

export interface ObsTraceDetail {
  trace_id: string;
  range: string;
  meta: {
    root_operation: string | null;
    service: string | null;
    agent: string;
    session_id: string | null;
    start: string | null;
    duration_ms: number;
    span_count: number;
    llm_count: number;
    status: "ok" | "error";
    tokens: ObsTokens;
    est_cost_usd: number | null;
  } & ObsCostLabel;
  tree: ObsSpanNode[];
  spans: (ObsSpan & {
    attributes: Record<string, unknown>;
    messages?: ObsSpanMessages | null;
  })[];
  cache: ObsCache;
}

export interface ObsSessionRow extends ObsCostLabel {
  session_id: string;
  service: string | null;
  agent: string;
  traces: number;
  llm_calls: number;
  errors: number;
  tokens: ObsTokens;
  est_cost_usd: number | null;
  first: string | null;
  last: string | null;
  platform: boolean;
  /** the project the spans named (R10-obs); absent on older spans */
  project?: string;
}

export interface ObsSessions {
  range: string;
  sessions: ObsSessionRow[];
  count: number;
  limit: number;
  cache: ObsCache;
}

export interface ObsTranscriptTurn {
  role: string;
  text: string;
  at: string;
}

export interface ObsTranscript {
  available: boolean;
  reason?: string;
  detail?: string;
  actor_id?: string;
  agent_id?: string;
  agent_name?: string | null;
  // "experiment"/"external": sessions with no platform ledger row, resolved
  // straight from memory (A/B gateway traffic, /v1 callers, direct invokes)
  source?: "chat" | "eval" | "experiment" | "external";
  origin?: "memory" | "logs";
  run_id?: string | null;
  experiment_id?: string | null;
  experiment_name?: string | null;
  turns?: ObsTranscriptTurn[];
  long_term_records?: number | null;
}

export interface ObsSessionTranscript {
  session_id: string;
  transcript: ObsTranscript;
}

/** `GET /api/observability/session-previews` — one trajectory-picker row:
 *  the first user input and last agent reply (clipped server-side), or
 *  `available: false` with a `reason` (`not_found` · `read_failed` ·
 *  `not_platform_session` · `memory_unavailable` · `no_turns`). */
export interface ObsSessionPreview {
  session_id: string;
  available: boolean;
  reason: string | null;
  input: string | null;
  output: string | null;
  user_turns: number;
}

export interface ObsSessionDetail {
  session_id: string;
  range: string;
  summary: {
    agent: string | null;
    traces: number;
    llm_calls: number;
    errors: number;
    tokens: ObsTokens;
    est_cost_usd: number | null;
    first: string | null;
    last: string | null;
  } & ObsCostLabel;
  traces: ObsTraceRow[];
  transcript: ObsTranscript;
  /** online evaluation results for this session (additive; absent on older backends) */
  online_scores?: OnlineSessionScores;
  cache: ObsCache;
}

/** SCORE NOW — one evaluator's result from the data-plane `Evaluate` call.
 *  `value`/`label`/`explanation` are null when `error_code` is set: the
 *  evaluator failed on this session and the row is an error row. */
export interface ObsSessionScoreResult {
  evaluator_id: string;
  evaluator_name: string | null;
  evaluator_arn: string | null;
  value: number | null;
  label: string | null;
  explanation: string | null;
  span_context: { sessionId?: string; traceId?: string; spanId?: string } | null;
  token_usage: { input: number | null; output: number | null; total: number | null } | null;
  error_code: string | null;
  error_message: string | null;
}

/** `POST /api/observability/sessions/{id}/evaluate` — synchronous, not
 *  persisted (re-run any time); 409 `observability.session_spans_missing`
 *  while the session's spans have not landed in CloudWatch yet. */
export interface ObsSessionScore {
  session_id: string;
  range: string;
  /** span documents sent to Evaluate (capped server-side) */
  span_count: number;
  results: ObsSessionScoreResult[];
}

export interface ObsSessionScoreBody {
  /** 1..5 evaluator ids (`Builtin.*`, `ThirdParty.*` or a custom evaluator id) */
  evaluator_ids: string[];
  range?: "1h" | "6h" | "24h" | "7d";
}

/** One judged result record (online evaluation) for a session. */
export interface OnlineSessionScoreRecord {
  time: string | null;
  evaluator_id: string;
  level: string | null;
  score: number | null;
  label: string | null;
  explanation: string | null;
  trace_id: string | null;
}

export interface OnlineSessionScoreConfig {
  config_id: string;
  config_name: string | null;
  owner: OnlineEvalOwner;
  agent: { id: string; name: string } | null;
  records: OnlineSessionScoreRecord[];
}

export interface OnlineSessionScores {
  configs: OnlineSessionScoreConfig[];
  total: number;
  /** the results query failed — traces/transcript are still valid */
  unavailable: boolean;
  /** the workspace has at least one agent-owned online config */
  configs_exist: boolean;
}

/** ONLINE QUALITY · 24h tile — polarity-normalised mean over agent-owned configs. */
export interface OnlineQuality {
  range: string;
  mean: number | null;
  scores: number;
  sessions: number;
  agents: number;
  configs: number;
  evaluators: { evaluator_id: string; mean: number; count: number; polarity: number }[];
  cached: boolean;
}

function obsQuery(range: string, force: boolean): string {
  return `range=${encodeURIComponent(range)}${force ? "&force=true" : ""}`;
}

function governanceGatewayPath(gatewayId: string): string {
  return `/api/governance/gateways/${encodeURIComponent(gatewayId)}`;
}

export interface OverviewInfo {
  registry_assets: { agents: number; tools: number; skills: number; total: number };
  active_sessions: number;
  /** mean of every completed run's scores (lower-is-better evaluators turned around), and
   *  the first and last run that has one */
  eval_score: { mean: number | null; scores: number; runs: number; from: string | null; to: string | null };
  eval_runs: number;
  services: Record<string, boolean>;
  /** verified = read from AWS for this answer; configured = set up, not checked; unknown = the check failed */
  service_state: Record<string, "verified" | "configured" | "missing" | "unknown">;
  service_detail: Record<string, string>;
}

/** GET /api/overview/ttfa (admin-only) — Time to First Agent per registered account. */
export interface TtfaUser {
  username: string;
  /** null until the account's first agent deployment succeeded */
  ttfa_seconds: number | null;
  /** null = logged in before the stamp existed (TTFA used created_at) or never */
  first_login_at: string | null;
  first_agent_at: string | null;
}

export interface TtfaInfo {
  median_seconds: number | null;
  samples: number;
  users: TtfaUser[];
}

/** Global console role: `operator` approves and runs releases without editing
 *  agents; `steward` (organization admin) manages structure only and never sees
 *  project data (projects design §11.4). */
export type ConsoleRole = "admin" | "member" | "operator" | "steward";

/* ── AgentCore Identity: Connections, bound Gateway targets, agent identity ── */

export type ConnectionKind = "oauth2" | "api_key";
export type ActingMode = "as_agent" | "as_user" | "obo";

/** `ToolRef.auth` as posted (backend `ToolAuth`). */
export interface ToolAuthInput {
  connection: string;
  kind: ConnectionKind;
  mode?: string;
  scopes?: string[];
  audience?: string;
  api_key?: { in: "header" | "query"; name: string };
}

export interface ConnectionReference {
  type: "agent" | "gateway_target";
  id: string;
  name: string;
}

/** One credential provider in the workspace token vault. Never carries a secret. */
export interface ConnectionInfo {
  name: string;
  kind: ConnectionKind;
  vendor: string;
  arn: string;
  /** OAuth2 only: the redirect URI to register at the identity provider */
  callback_url: string | null;
  client_id: string | null;
  scopes: string[];
  template: string | null;
  description: string | null;
  created_at: string;
  created_by: string;
  system: boolean;
  source: "system" | "launchpad" | "external";
  status: "ready" | "missing";
  referenced_by: ConnectionReference[];
  /** create/Get echo only: the provider's on-behalf-of token-exchange config */
  obo?: OboConfig | null;
}

/** A CustomOauth2 provider's `onBehalfOfTokenExchangeConfig` (docs/identity.md §8.3). */
export interface OboConfig {
  /** RFC 8693 token-exchange or RFC 7523 jwt-bearer */
  grant_type: "TOKEN_EXCHANGE" | "JWT_AUTHORIZATION_GRANT";
  actor_token_content?: "NONE" | "M2M";
  /** M2M actor token only */
  actor_token_scopes?: string[];
}

export type ConnectionTemplateField =
  | "client_id"
  | "client_secret"
  | "discovery_url"
  | "issuer"
  | "authorization_endpoint"
  | "token_endpoint"
  | "scopes"
  | "api_key";

export interface ConnectionTemplate {
  id: string;
  kind: ConnectionKind;
  vendor: string;
  fields: ConnectionTemplateField[];
  discovery_hint?: string;
}

export interface CreateOauth2ConnectionInput {
  name: string;
  vendor: string;
  template?: string;
  description?: string;
  client_id: string;
  client_secret: string;
  discovery_url?: string;
  authorization_endpoint?: string;
  token_endpoint?: string;
  issuer?: string;
  scopes?: string[];
  /** CustomOauth2 only; refused (422) for IdPs without RFC 8693 / 7523 */
  obo?: OboConfig;
}

export interface CreateApiKeyConnectionInput {
  name: string;
  description?: string;
  api_key: string;
}

export interface IdentityGatewayTarget {
  target_id: string;
  name: string;
  description: string | null;
  status: string;
  status_reasons: string[];
  source: string;
  system: boolean;
  /** oauth2 | api_key | gateway_iam_role | none | … */
  auth: string;
  connection: string | null;
  mode: ActingMode | null;
  scopes: string[];
  /** create response only: non-blocking hints (e.g. `identity.obo_issuer_mismatch`) */
  warnings?: TargetWarning[];
}

export interface TargetWarning {
  code: string;
  message: string;
  detail: { connection?: string; connection_issuer?: string; gateway_issuer?: string };
}

export interface CreateIdentityGatewayTargetInput {
  name: string;
  description?: string;
  source: "openapi" | "mcp";
  openapi_schema?: string;
  mcp_endpoint?: string;
  connection: string;
  kind: ConnectionKind;
  mode?: ActingMode;
  scopes?: string[];
  api_key?: { location: "HEADER" | "QUERY_PARAMETER"; parameter_name: string; prefix?: string };
}

export interface AgentIdentityDownstream {
  type: "tool" | "gateway" | "gateway_target";
  name: string;
  tool_type: string;
  via: "agent" | "gateway";
  mode: string;
  connection: string | null;
  kind: ConnectionKind;
  scopes: string[];
  connection_status: "ready" | "missing" | "unbound";
}

export interface AgentIdentityInfo {
  agent_id: string;
  name: string;
  method: string;
  workload_identity: {
    status: "ready" | "none" | "managed" | "not_deployed" | "missing";
    name: string | null;
    arn: string | null;
    allowed_return_urls: string[];
  };
  inbound: AgentInboundInfo;
  downstreams: AgentIdentityDownstream[];
}

/** An agent's inbound auth as read back from AWS (`source: "aws"`), or from the
 * ledger snapshot when the runtime cannot be read. */
export interface AgentInboundInfo {
  mode: InboundAuthMode;
  source: "aws" | "ledger" | "managed";
  /** the live authorizer; custom claims are listed by name only */
  jwt: (Omit<JwtInboundConfig, "custom_claims"> & { custom_claims: string[] }) | null;
  /** an HTTP Runtime method — the only agents a JWT authorizer can front */
  capable: boolean;
  /** the spec's pin; null ⇒ the agent inherits the workspace default */
  pinned: InboundAuthMode | null;
  ledger_mode: InboundAuthMode;
  /** the Runtime's HTTPS invocation URL (bearer callers); null before deploy */
  invoke_url: string | null;
}

/* ── inbound auth (how callers authenticate to an agent's Runtime) ─────── */

export type InboundAuthMode = "iam" | "jwt";

export interface InboundCustomClaim {
  name: string;
  value_type: "STRING" | "STRING_ARRAY";
  match_operator: "EQUALS" | "CONTAINS" | "CONTAINS_ANY";
  match_values: string[];
}

export interface JwtInboundConfig {
  discovery_url: string;
  allowed_clients: string[];
  allowed_audience: string[];
  allowed_scopes: string[];
  custom_claims: InboundCustomClaim[];
  /** display-only: the Connection the discovery URL was picked from; never
   * reaches the authorizer */
  source_connection?: string | null;
}

/** One inbound-auth choice: IAM (SigV4) or a JWT authorizer. */
export interface InboundAuth {
  mode: InboundAuthMode;
  jwt?: JwtInboundConfig | null;
}

export interface InboundAuthDefaultResult {
  workspace_id: string;
  /** the stored default; implicit IAM when `configured` is false */
  default: InboundAuth;
  configured: boolean;
  /** a ready-to-use JWT config for this workspace's own Cognito pool
   * (console + M2M clients pre-listed), or null before bootstrap */
  cognito: JwtInboundConfig | null;
  /** the workspace pool's issuer (`https://cognito-idp.{region}.amazonaws.com/{pool}`)
   * — the only issuer platform invokes can present — or null before bootstrap */
  cognito_issuer?: string | null;
}

/** An OAuth2 Connection whose OIDC discovery URL is derivable (the inbound
 * JWT picker). Carries no client id: that is the agent's outbound client. */
export interface OidcSource {
  name: string;
  vendor: string;
  discovery_url: string;
  issuer: string;
  derived_from: "discovery_url" | "issuer";
}

/* ── as_user (3LO): consent completion, my grants, revoke ── */

/** The `auth_required` chat event: the user must consent at the IdP first. */
export interface AuthRequiredEvent {
  provider: string;
  tool: string;
  /** single-use authorization URL — never persisted, never reusable */
  url: string;
  scopes: string[];
  agent_id: string;
}

export type UserGrantStatus = "none" | "pending" | "authorized" | "revoked";

export interface UserGrantInfo {
  connection: string;
  agent_id: string;
  agent_name: string | null;
  tool: string;
  scopes: string[];
  status: Exclude<UserGrantStatus, "none">;
  /** a revocation is in force: the next call restarts consent */
  force_reauth: boolean;
  created_at: string | null;
  updated_at: string | null;
  authorized_at: string | null;
  revoked_at: string | null;
}

export interface UserGrantState {
  connection: string;
  agent_id: string;
  status: UserGrantStatus;
  force_reauth: boolean;
  authorized_at: string | null;
}

export interface CompleteOauthSessionResult {
  completed: boolean;
  provider: string;
  agent_id: string;
  agent_name: string | null;
  tool: string;
}

/* ── COA context layer (`/api/context-layer`) ── */

/** The caller's own console grant for the layer's Connection. */
export type ContextLayerAuthStatus = "none" | "pending" | "authorized" | "revoked";

/** Whose COA account a consent used: the shared demo account, or the member's own. */
export type ContextLayerIdentity = "demo" | "own";

/** The layer's shared COA demo account, as any member sees it (never the password). */
export interface ContextLayerDemoAccount {
  available: boolean;
  username: string | null;
}

/** `GET /api/context-layer/demo-account` — plus the layer's Connection, which a Chat
 *  consent card matches its ask's provider against. */
export interface ContextLayerDemoInfo extends ContextLayerDemoAccount {
  connection: string | null;
}

/** `POST /api/context-layer/demo-account/reveal` (`Cache-Control: no-store`). Keep it
 *  in component state only: never storage, never a log. */
export interface ContextLayerDemoCredentials {
  username: string;
  password: string;
}

/** `GET /api/context-layer`. Everything past `can_manage` is present only when
 *  `connected`; the callback/client fields only for administrators. Live probes
 *  that failed read `null` (unknown), never false. No secret is ever included. */
export interface ContextLayerStatus {
  connected: boolean;
  can_manage: boolean;
  name?: string;
  prefix?: string;
  env?: string;
  region?: string;
  console_url?: string;
  api_endpoint?: string;
  issuer?: string;
  mcp_runtime_arn?: string;
  serve_runtime_arn?: string;
  connection?: string;
  console_workload?: string;
  runtimes?: { mcp: string | null; serve: string | null };
  ready?: boolean;
  agent_oauth_enabled?: boolean | null;
  callback_registered?: boolean | null;
  /** `identity` only while authorized: whose COA account the vaulted token is
   *  (null = unknown, e.g. no demo account to compare with) */
  authorization?: { status: ContextLayerAuthStatus; authorized_at: string | null; identity?: ContextLayerIdentity | null };
  demo_account?: ContextLayerDemoAccount;
  /** COA's web-client `/logout` (ends the COA browser session); null when unknown */
  sign_out_url?: string | null;
  /** agents attaching the layer; a hidden agent keeps its slot with null id/name */
  referenced_by?: { type: string; id: string | null; name: string | null }[];
  /** the managed COA gateway, from the ledger only (live: `getContextLayerGateway`) */
  gateway?: ContextLayerGatewaySummary;
  created_by_name?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
  probe_errors?: { probe: string; code: string }[];
  // administrators only
  callback_url?: string | null;
  agent_client_id?: string | null;
  user_pool_id?: string | null;
  callback_context_key?: string;
  /** the demo account's SSM parameter name (never its value) */
  demo_account_param?: string | null;
}

/** `GET /api/context-layer` → `gateway`: whether an admin enabled the managed COA gateway. */
export interface ContextLayerGatewaySummary {
  enabled: boolean;
  gateway_id: string | null;
}

/** The managed gateway's lifecycle, read back from AWS. `missing`: the ledger names a
 *  gateway or target AWS no longer has; `unknown`: AWS could not be read. */
export type ContextLayerGatewayState = "ready" | "creating" | "failed" | "missing" | "disabled" | "unknown";

/** Drift a re-enable repairs. */
export type ContextLayerGatewayIssue = "protocol" | "authorizer" | "endpoint" | "connection" | "return_url" | "tools";

/** `GET /api/context-layer/gateway` (and the answer of enable / refresh). Allow-listed:
 *  no secret, no tool schema body. `usable` = `ready` with no `issues`. */
export interface ContextLayerGatewayStatus {
  enabled: boolean;
  state: ContextLayerGatewayState;
  usable: boolean;
  gateway_name: string;
  gateway_id: string | null;
  gateway_url: string | null;
  gateway_status: string | null;
  target_status: string | null;
  status_reasons: string[];
  /** COA's tool names in the target's inline schema */
  tools: string[];
  protocol_versions: string[];
  /** whether the console's `/auth/return` is on the gateway workload identity's allow-list */
  return_url_ok: boolean | null;
  trusts_workspace_users: boolean | null;
  issues: ContextLayerGatewayIssue[];
  /** agents using gateway mode; a hidden agent keeps its slot with null id/name */
  agents: { id: string | null; name: string | null; method: string }[];
  probe_errors: { probe: string; code: string }[];
}

export interface ContextLayerConnectInput {
  prefix: string;
  env: string;
  region: string;
  /** adopt an existing OAuth2 Connection; omitted ⇒ create (or re-adopt) `coa-<prefix>` */
  connection?: string | null;
  /** the demo account's SSM parameter, under `/<prefix>/launchpad/`; "" clears it */
  demo_account_param?: string | null;
}

export interface ContextLayerAuthorizeResult {
  authorized: boolean;
  /** single-use, only when `authorized` is false */
  authorization_url?: string;
  connection: string;
}

/** One namespace COA lets the signed-in member see. `description` and `owner`
 *  come with the list and the single read alike (both may be null). */
export interface ContextLayerNamespace {
  namespace_id: string;
  name: string;
  display_name: string | null;
  description?: string | null;
  owner?: string | null;
  status: string | null;
  source_count: number | null;
  created_at: string | null;
  updated_at: string | null;
}

/** `GET /api/context-layer/namespaces/{id}/sources` — every source type. COA
 *  statuses are passed through verbatim (an unknown one renders as-is). */
export interface ContextLayerSource {
  source_id: string;
  name: string;
  source_type: string | null;
  source_subtype: string | null;
  status: string | null;
  tables_discovered: number | null;
  created_at: string | null;
  updated_at: string | null;
}

/** One governed metric (`GET …/metrics`): only what COA returns to the member. */
export interface ContextLayerMetric {
  name: string;
  description: string;
  unit: string | null;
  return_type: string | null;
  default_time_grain: string | null;
  synonyms: string[];
  dialects: { dialect: string; expression: string }[];
  source_table: string | null;
  data_source_id: string | null;
}

export interface ContextLayerOntology {
  ontology_id: string;
  title: string;
  description: string | null;
  ontology_type: string | null;
  status: string | null;
  class_count: number | null;
  property_count: number | null;
  updated_at: string | null;
}

export interface ContextLayerOntologyClass {
  uri: string;
  label: string;
  description: string | null;
  ontology_id: string;
  /** the owning ontology's title */
  ontology: string;
}

/** `GET …/ontology`: the namespace's ontologies and their classes. `failed` lists
 *  ontologies whose overview COA could not answer; `truncated` = more classes (or
 *  ontologies) exist than were read. */
export interface ContextLayerOntologyView {
  namespace_id: string;
  ontologies: ContextLayerOntology[];
  classes: ContextLayerOntologyClass[];
  failed: string[];
  truncated: boolean;
}

/** `GET /api/context-layer/health`. `coa` is COA's own `/system-health` read as
 *  the member — null without consent (`authorization_required`) or when COA
 *  refused (`coa_error`). A runtime probe that failed reads `null`. */
export interface ContextLayerHealth {
  runtimes: { mcp: string | null; serve: string | null };
  ready: boolean;
  authorization_required: boolean;
  coa: { status: string | null; components: { key: string; status: string | null }[] } | null;
  coa_error: { code: string; status: number | null } | null;
  probe_errors: { probe: string; code: string }[];
}

export type ContextLayerMode = "standard" | "deep-reasoning";
export type ContextLayerStrategy =
  | "best"
  | "ontop"
  | "nl_to_sql"
  | "ontop_first"
  | "nl_to_sql_first"
  | "deep-reasoning";

/** `POST /api/context-layer/playground` body. `session_id` is COA's conversation
 *  id from the previous turn's `done` (omitted ⇒ a new conversation). */
export interface ContextLayerPlaygroundInput {
  namespace_id: string;
  query: string;
  session_id?: string | null;
  mode?: ContextLayerMode | null;
  strategy?: ContextLayerStrategy | null;
}

/** Playground SSE events (the backend's normalization of COA Serve frames). */
export interface ContextLayerStepEvent {
  name: string;
  status: string;
  duration_ms: number | null;
  tool: string | null;
  detail: string | null;
}

export interface ContextLayerDoneEvent {
  answer: string | null;
  tier: number | null;
  confidence: number | null;
  rationale: string | null;
  columns: string[];
  rows: Record<string, unknown>[];
  row_count: number;
  rows_truncated: boolean;
  partial: boolean;
  guardrail_blocked: boolean;
  data_sources: string[];
  citations: { name: string | null; text: string | null; score: number | null }[];
  total_ms: number | null;
  session_id: string | null;
}

export interface ContextLayerErrorEvent {
  code: string;
  message: string;
  status: number | null;
  coa_error: string | null;
}

/** `/api/context-layer/namespaces/{id}{rest}` — the id is one encoded path segment. */
function contextNsPath(id: string, rest = ""): string {
  return `/api/context-layer/namespaces/${encodeURIComponent(id)}${rest}`;
}

/** `AgentSpec.context_layer`: one COA namespace (harness + HTTP zip_runtime). */
/** The AWS Context Agent Context an agent reads with its own execution role
 *  (`AgentSpec.agent_context`; harness, HTTP zip_runtime, container). */
export type AgentContextTool = "AgenticRetrieveStream" | "SearchAgentContext" | "TraverseAgentContext" | "ExecuteSql" | "AgenticRetrieve";

export interface AgentContextRef {
  agent_context_id: string;
  via?: "direct" | "gateway";
  gateway_id?: string;
  /** denormalized display name (the save path refreshes it from AWS) */
  name?: string;
  /** the AWS Context read operations the agent may call (absent ⇒ AgenticRetrieveStream) */
  tools?: AgentContextTool[];
  /** server-owned: the data sources the agent's role reads (resolved at save) */
  sources?: { kind: "knowledge_base" | "glue_database"; arn: string; s3_locations?: string[] }[];
  /** server-owned: why a connection got no grant */
  skipped?: string[];
}

export interface ContextLayerRef {
  namespace_id: string;
  namespace_name?: string;
  /** gateway mode: COA through the workspace's managed COA gateway. Absent ⇒ direct
   *  (the backend never stores `"direct"`). */
  via?: "direct" | "gateway";
}

export interface ConsentPortalInfo {
  id: string;
  name: string;
  status: string;
  status_reason: string | null;
  portal_url: string | null;
  execution_role_arn: string | null;
  connection: string | null;
  scopes: string[];
  audience: string | null;
  callbacks: { idp_callback: string; target_return: string } | null;
}

export interface CreateConsentPortalInput {
  name: string;
  description?: string;
  connection: string;
  scopes?: string[];
  audience?: string;
  execution_role_arn: string;
}

/** Member-grantable agent-management capabilities (default granted). */
export type AgentPermission =
  | "agents.deploy"
  | "agents.import"
  | "agents.delete"
  | "agents.convert"
  | "eval.run"
  // T19: the release surface. `request` is default-granted; `approve` is the
  // operator's (or a member an administrator granted it explicitly).
  | "promotion.request"
  | "promotion.approve"
  | "identity.manage"
  | "identity.grant"
  | "memory.manage"
  // Agent-DLC: `criteria.manage` edits the ruler; the rest decide what "good" means and
  // are granted to named people (business owner, risk owner, signer), never by role.
  | "criteria.manage"
  | "criteria.sign"
  | "golden.admit"
  | "judge.calibrate"
  | "waiver.approve"
  | "release.sign"
  // account-only (not a project key): the budget authority. Where it reaches comes
  // from the identity — organization level for admin / steward, the departments a
  // department administrator administers.
  | "budget.manage";

export const AGENT_PERMISSIONS: AgentPermission[] = [
  "agents.deploy",
  "agents.import",
  "agents.delete",
  "agents.convert",
  "eval.run",
  "promotion.request",
  "promotion.approve",
  "identity.manage",
  "identity.grant",
  "memory.manage",
  "criteria.manage",
  "criteria.sign",
  "golden.admit",
  "judge.calibrate",
  "waiver.approve",
  "release.sign",
  "budget.manage",
];

/**
 * The `permissions` body for flipping one chip. The backend treats the map as the
 * account's whole permission set (an unsent key falls back to the role default),
 * so a one-key map silently reverted every other override; sending the full
 * effective map with this one key changed keeps them.
 */
export function togglePermission(
  current: Partial<Record<AgentPermission, boolean>> | null | undefined,
  key: AgentPermission,
  granted: boolean,
): Record<AgentPermission, boolean> {
  const next = {} as Record<AgentPermission, boolean>;
  for (const k of AGENT_PERMISSIONS) next[k] = current?.[k] !== false;
  next[key] = granted;
  return next;
}

export interface AuthStatus {
  auth_required: boolean;
  authenticated: boolean;
  registration_enabled: boolean;
  /** new registrations wait in `pending` until an admin approves them */
  registration_requires_approval: boolean;
  username: string | null;
  role: ConsoleRole | null;
  email: string | null;
  /** account validity (registered users); null = built-in admin / never expires */
  account_expires_at: string | null;
  /** granted agent-management permissions ([] until authenticated) */
  permissions: AgentPermission[];
  /** the config-driven built-in admin (no ledger row) */
  builtin?: boolean;
  /** the enabled identity providers (sso §2.7); only present when at least one is */
  sso_providers?: { id: string; name: string; kind: "oidc" | "saml"; preset: string }[];
  /** 'sso' — the session came from an identity provider (sso §2.7); absent before sign-in */
  account_source?: "local" | "sso";
  /** present only while an operator closed registration (gate on): the sign-in page's
   *  notice; "" = show the console's generic "contact an administrator" copy */
  registration_closed_notice?: string;
}

export interface AuthLoginResult extends AuthStatus {
  ok: boolean;
  /** session-cookie expiry (epoch seconds), clamped to the account validity */
  expires_at: number | null;
}

export interface RegisterResult {
  ok: boolean;
  username: string;
  email: string;
  status: "pending" | "active";
  requires_approval: boolean;
  /** null while pending — the validity window starts at approval */
  expires_at: string | null;
  valid_days: number;
}

/* ── evaluators (custom evaluator CRUD on `?view=evaluators`) ─────────────── */

/** The three custom-evaluator definitions `POST /api/eval/evaluators` builds:
 *  `judge` = llmAsAJudge (instructions + rating scale + model), `derived` =
 *  a managed base evaluator's prompt on a chosen model, `code` = a Lambda
 *  in the workspace Region (`codeBased.lambdaConfig`). */
export type EvaluatorDefinition = "judge" | "derived" | "code";

/** One row of `GET /api/eval/evaluators`. `definition` is set for custom rows
 *  only (ListEvaluators carries no config, so it is read off `evaluatorType`). */
export interface EvaluatorRow {
  id: string;
  name?: string | null;
  level: string;
  status?: string | null;
  source: "builtin" | "custom" | "third_party";
  requires_ground_truth?: boolean;
  evaluator_type?: string | null;
  provider?: string | null;
  definition?: EvaluatorDefinition | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

/** Why the account's evaluators could not be listed (`code` is an `apiErrors.*` key;
 *  `message` is a generic sentence, never the raw AWS text). */
export interface EvaluatorsUnavailable {
  code: string;
  message: string;
}

/** `GET /api/eval/evaluators` — builtins first, then the account's custom and
 *  third-party rows; `custom_unavailable` is present only when that listing failed
 *  (the list then holds builtins only). */
export interface EvaluatorCatalog {
  evaluators: EvaluatorRow[];
  builtin_count: number;
  custom_unavailable?: EvaluatorsUnavailable;
}

export interface ScalePoint {
  value: number;
  label: string;
  definition: string;
}

/** `GET /api/eval/evaluators/{id}` — the projection of GetEvaluator. Fields of
 *  the other definitions are empty/null: a code-based evaluator has no
 *  `instructions`, `rating_scale` or `model_id`; only it carries `lambda_arn`
 *  and `lambda_timeout_s`. */
export interface EvaluatorDetail {
  id: string;
  name: string | null;
  level: string | null;
  description: string | null;
  definition: EvaluatorDefinition;
  instructions: string | null;
  rating_scale: ScalePoint[];
  model_id: string | null;
  base_evaluator_id: string | null;
  lambda_arn: string | null;
  lambda_timeout_s: number | null;
  status: string | null;
  /** From the config, as the run gate reads it; null = unknown (external code). */
  requires_ground_truth?: boolean | null;
  evaluator_type?: string | null;
  provider?: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

/** Exactly one definition per body (`instructions` | `base_evaluator_id` |
 *  `lambda_arn`) — anything else is 400 `evaluator.definition_ambiguous`.
 *  `rating_scale` is judge-only; `lambda_timeout_s` (1–300, default 60) is
 *  code-only and the Lambda must be in the workspace Region
 *  (422 `evaluator.lambda_region_mismatch`). */
export interface EvaluatorJudgeBody {
  instructions: string;
  model_id: string;
  level: string;
  description: string;
  rating_scale: ScalePoint[];
}
export interface EvaluatorDerivedBody {
  base_evaluator_id: string;
  model_id: string;
  description: string;
}
export interface EvaluatorCodeBody {
  lambda_arn: string;
  lambda_timeout_s: number;
  level: string;
  description: string;
}
/** `PUT /api/eval/evaluators/{id}` full-replaces the config and must carry
 *  the evaluator's current kind (else 400 `evaluator.definition_mismatch`). */
export type EvaluatorUpdateBody = EvaluatorJudgeBody | EvaluatorDerivedBody | EvaluatorCodeBody;
/** `POST /api/eval/evaluators` → 201 `{evaluator_id, arn, model_fallback}`. */
export type EvaluatorCreateBody = EvaluatorUpdateBody & { name: string };
/** Set on create/update replies when AgentCore refused the requested judge model
 *  and the evaluator was saved on the fallback model instead; null otherwise. */
export interface JudgeModelFallback {
  requested: string;
  used: string;
  reason: string;
}

/* ── online evaluation (continuous, sampled scoring of live sessions) ───── */

export type OnlineEvalOwner = "agent" | "experiment" | "external";

/** The record behind an `owner: "experiment"` config, resolved from the ledger by the
 *  8-char id prefix in its name: `exp_<id8>_…` = a configuration A/B experiment (its
 *  `_oe1` scores both arms → `arm: null`), `can_<id8>_oec` / `_oet` = a runtime canary's
 *  control / treatment arm. `agent_name` = the experiment's agent / the canary's
 *  champion. A record gone from the ledger keeps `kind` + `arm` (read off the name)
 *  with `id` / `name` / `status` / `agent_name` null. */
export interface OnlineEvalParent {
  kind: "experiment" | "canary";
  id: string | null;
  name: string | null;
  status: string | null;
  agent_name: string | null;
  arm: "control" | "treatment" | null;
}

/** `scores` = evaluators judge each sampled session; `insights` = sampled
 *  sessions are clustered into recurring failure / intent / summary reports.
 *  Derived server-side (`insights` non-empty → insights); immutable after create. */
export type OnlineEvalMode = "scores" | "insights";
export type OnlineEvalFrequency = "DAILY" | "WEEKLY" | "MONTHLY";
export type OnlineEvalRange = "1h" | "6h" | "24h" | "7d";

export type OnlineEvalFilterOperator =
  | "Equals"
  | "NotEquals"
  | "GreaterThan"
  | "LessThan"
  | "GreaterThanOrEqual"
  | "LessThanOrEqual"
  | "Contains"
  | "NotContains";

/** Exactly one of the value branches is set (AWS `rule.filters[].value`). */
export interface OnlineEvalFilter {
  key: string;
  operator: OnlineEvalFilterOperator;
  value: { stringValue?: string; doubleValue?: number; booleanValue?: boolean };
}

/**
 * One shape for list rows and Get details — `detailed` tells which: list
 * summaries of experiment-owned configs carry no evaluators/rule (AWS lists
 * lack them and the page does not enrich those rows).
 */
export interface OnlineEvalConfigRow {
  config_id: string;
  arn: string | null;
  name: string | null;
  description: string;
  owner: OnlineEvalOwner;
  status: string | null;
  execution_status: string | null;
  failure_reason: string | null;
  agent_id: string | null;
  agent_name: string | null;
  matched_agent: { id: string; name: string } | null;
  /** Set on `owner: "experiment"` rows only, null on every other owner. */
  parent: OnlineEvalParent | null;
  detailed: boolean;
  mode: OnlineEvalMode;
  evaluators: string[];
  sampling_percentage: number | null;
  session_timeout_minutes: number | null;
  filter_count: number;
  filters: OnlineEvalFilter[];
  data_source: { log_groups: string[]; service_name: string | null; service_names?: string[] };
  insights: string[];
  clustering_frequencies: string[];
  execution_role_arn: string | null;
  results_log_group: string;
  duplicate_enabled: boolean;
  created_at: string | null;
  updated_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

/** `POST /api/eval/online`. Exactly one kind per mode: `evaluators` for scores,
 *  `insights` (+ `clustering_frequencies`) for insights — mixing → 422
 *  `online_eval.mode_conflict`. Omitting `sampling_percentage` takes the AWS
 *  default (10 for scores, 100 for insights). */
export interface OnlineEvalConfigCreate {
  agent_id: string;
  mode?: OnlineEvalMode;
  evaluators?: string[];
  insights?: string[];
  clustering_frequencies?: OnlineEvalFrequency[];
  sampling_percentage?: number;
  session_timeout_minutes: number;
  filters: OnlineEvalFilter[];
  description?: string | null;
  enable_on_create: boolean;
  /** scores mode: acknowledges the daily estimate above the confirm threshold
   *  (eval-cost §1.1; else 409 `run.cost_confirm_required`) */
  confirm_cost?: boolean;
}

/** `PATCH /api/eval/online/{id}` — only changed fields travel; the rule is
 *  merged server-side. `insights` / `clustering_frequencies` are complete
 *  lists (insights mode only), `evaluators` is scores mode only. */
export interface OnlineEvalConfigPatch {
  description?: string;
  evaluators?: string[];
  insights?: string[];
  clustering_frequencies?: OnlineEvalFrequency[];
  sampling_percentage?: number;
  session_timeout_minutes?: number;
  filters?: OnlineEvalFilter[];
}

export interface OnlineEvalResultsEvaluator {
  evaluator_id: string;
  level: string | null;
  mean: number | null;
  count: number;
  sessions: number;
  labels: Record<string, number>;
}

export interface OnlineEvalResultsPoint {
  bucket: string;
  mean: number | null;
  count: number;
}

export interface OnlineEvalResultsRecord {
  time: string | null;
  session_id: string | null;
  trace_id: string | null;
  evaluator_id: string | null;
  level: string | null;
  score: number | null;
  label: string | null;
  explanation: string | null;
  error: string | null;
}

export interface OnlineEvalResults {
  range: string;
  log_group: string;
  evaluators: OnlineEvalResultsEvaluator[];
  series: Record<string, OnlineEvalResultsPoint[]>;
  recent: OnlineEvalResultsRecord[];
  errors: { count: number; first_message: string | null };
}

/** Session counters of one report (a batch evaluation). `total` is null until
 *  the batch exists. */
export interface OnlineEvalReportSessions {
  completed: number;
  failed: number;
  in_progress: number;
  total: number | null;
}

/**
 * One insights report of an online config. `aws_scheduled` reports are created
 * by AWS on the clustering cadence; `console` reports are on-demand runs
 * (also visible on the Runs page as `online:<configId>` insights runs).
 * `status` is the AWS batch status, or the uppercased run status for a console
 * run that has no batch yet (e.g. "QUEUED"); `batch_id` is null in that case.
 */
export interface OnlineEvalReportRow {
  batch_id: string | null;
  name: string | null;
  status: string | null;
  run_status: string | null;
  created_at: string | null;
  updated_at: string | null;
  insights: string[];
  sessions: OnlineEvalReportSessions;
  origin: "console" | "aws_scheduled";
  run_id: string | null;
  error: string | null;
}

export interface OnlineEvalReports {
  config_id: string;
  mode: OnlineEvalMode;
  /** newest first */
  reports: OnlineEvalReportRow[];
  /** insights batches that could not be attributed to any config (best-effort;
   *  absent when attribution is exact) */
  unattributed?: OnlineEvalReportRow[];
  /** ListBatchEvaluations failed — only console (ledger) rows are present */
  aws_unavailable?: boolean;
}

export interface OnlineEvalReportDetail {
  batch_id: string;
  name: string | null;
  status: string | null;
  created_at: string | null;
  updated_at: string | null;
  time_range: { startTime?: string | null; endTime?: string | null } | null;
  sessions: OnlineEvalReportSessions;
  /** same trees the Runs page renders for a batch insights run */
  insights: InsightTrees;
  error_details: string[];
}

export interface OnlineEvalRunReportAck {
  run_id: string;
  status: string;
  queue_position: number | null;
  range: OnlineEvalRange;
  config_id: string;
}

/* ── workspaces (the environment a request targets) ────────────────────── */

export type WorkspaceBootstrapStatus = "registered" | "bootstrapping" | "ready" | "failed";
/** T05: `prod` refuses member agent mutations (403 `workspace.prod_protected`). */
export type WorkspaceTier = "dev" | "staging" | "prod";
export const WORKSPACE_TIERS: WorkspaceTier[] = ["dev", "staging", "prod"];

/**
 * Who sees a workspace's member-created resources. `shared` (the default):
 * everyone sees everything. `isolated`: a member sees only what they created,
 * plus resources created by an admin or with no recorded creator; admins see all.
 */
export type ResourceVisibility = "shared" | "isolated";

export interface Workspace {
  id: string;
  name: string;
  account_id: string;
  region: string;
  /** reached through an assumed role in another account */
  cross_account: boolean;
  /** the assumed role, for admins only — absent from a member's list */
  role_arn?: string | null;
  bootstrap_status: WorkspaceBootstrapStatus;
  tier: WorkspaceTier;
  /** the hub's own environment: cannot be deleted or bootstrapped from here */
  is_default: boolean;
  /** absent on an older backend — read as `shared` */
  resource_visibility?: ResourceVisibility;
  created_at: string | null;
  updated_at: string | null;
}

/** `GET /api/workspaces/{id}/role-template` (backend `services/spoke_template.py`):
 *  is the spoke account's LaunchpadWorkspaceRole stack on the current template? */
export type RoleTemplateStatus = "current" | "outdated" | "newer" | "not_applicable" | "unknown";

export interface WorkspaceRoleTemplate {
  workspace_id: string;
  status: RoleTemplateStatus;
  /** the stack's `launchpad:template-version`; null when untagged or unreadable */
  deployed: number | null;
  expected: number;
  /** `launchpad:role` tag: `workspace` or `workspace-prod` */
  variant: string | null;
  /** repo path of the template to deploy; null for a same-account workspace */
  template: string | null;
  /** the `aws cloudformation deploy` update, without parameter values */
  stack_command: string | null;
  /** `unreadable` (the role cannot read itself: a pre-tag stack) or an AWS error code */
  reason?: string;
}

export interface WorkspaceListResult {
  workspaces: Workspace[];
  /** true when the caller is an admin, i.e. the list is every workspace */
  all_workspaces: boolean;
  /** AgentCore regions offered as suggestions in the registration form (backend
   *  `core/regions.py`); never an allowlist — the form also takes a typed region. */
  suggested_regions?: string[];
}

export type ResourceMappingKind = "kb" | "memory" | "gateway" | "mcp_record" | "skill";

export interface ResourceMapping {
  id: string;
  workspace_id: string;
  kind: ResourceMappingKind;
  name: string;
  key: string;
  resource_id: string;
  note: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

export interface ResourceMappingList {
  workspace_id: string;
  kinds: ResourceMappingKind[];
  mappings: ResourceMapping[];
}

/** One entry of the promotion gate `resource_mapping` (`unmapped` / `resolved`). */
export interface MappingReference {
  kind: ResourceMappingKind;
  logical: string;
  path: string;
  source_id: string;
  target_id?: string;
  via?: string;
  reason?: string;
}

export interface WorkspaceGrantUser {
  id: string;
  username: string;
  email: string;
  role: ConsoleRole;
  /** derived account state, as on the Users page */
  status: UserState;
  /** whether this account holds the workspace being listed */
  granted: boolean;
}

export type WorkspaceGrantFilter = "all" | "granted" | "ungranted";

/**
 * One page of the member accounts a workspace can be granted to.
 *
 * Admins are deliberately absent: they reach every workspace by role, so a row
 * offering to revoke would be a lie. `total` follows the search and filter (it
 * drives the pager); `granted_total` is a property of the workspace and does
 * not, so it stays put while the operator types.
 */
export interface WorkspaceGrants {
  workspace_id: string;
  users: WorkspaceGrantUser[];
  total: number;
  granted_total: number;
  limit: number;
  offset: number;
}

/** What a batch grant/revoke actually changed. */
export interface WorkspaceGrantsResult {
  workspace_id: string;
  added: number;
  removed: number;
  granted_total: number;
}

export interface WorkspaceBootstrapAck {
  job_id: string;
  workspace_id: string;
  bootstrap_status: WorkspaceBootstrapStatus;
  stages: StageInfo[];
}

/** The bootstrap job's per-stage records live on its payload, not on a
 * Deployment row (there is no agent involved). */
export interface WorkspaceBootstrapJob extends JobInfo {
  payload?: { workspace_id?: string; stages?: StageInfo[] } | null;
}

/**
 * The verdict of an access probe on a cross-account pair.
 *
 * `ok: false` arrives as a 200 — a refused AssumeRole is the answer to the
 * question, not a failure of the request — so the diagnostic renders inline
 * instead of as a thrown error.
 */
export interface WorkspacePreflightResult {
  ok: boolean;
  /** the account the assumed role actually reached, when ok */
  caller_account: string | null;
  /** operator-actionable text when the role could not be assumed */
  diagnostic: string | null;
}

/**
 * What a purge removed, or — with `dry_run` — would remove.
 *
 * `rows` is keyed by ledger table; `resource_keys` names the resource kinds a
 * failed bootstrap had already provisioned in AWS, which a purge does NOT
 * delete. Values are never disclosed, only which kinds exist.
 */
export interface WorkspacePurgeResult {
  purged: boolean;
  dry_run: boolean;
  workspace_id: string;
  rows: Record<string, number>;
  resource_keys: string[];
}

/* ── console accounts (admin user management) ──────────────────────────── */

export type UserState = "pending" | "active" | "expired" | "disabled";
/** `expiring`: the accounts the home page says are about to expire */
export type UserStatusFilter = "all" | UserState | "expiring";

export interface ConsoleUser {
  id: string;
  username: string;
  email: string;
  role: ConsoleRole;
  status: "pending" | "active" | "disabled";
  state: UserState;
  expires_at: string | null;
  days_remaining: number | null;
  /** active, and ends within the days the backend gives notice of (`users.EXPIRY_NOTICE_DAYS`) */
  expires_soon?: boolean;
  /** null only on the built-in admin, which has no ledger row */
  created_at: string | null;
  last_login_at: string | null;
  login_count: number;
  first_login_at: string | null;
  created_by: string;
  /** effective agent-management permission map (admins: all true) */
  permissions: Record<AgentPermission, boolean>;
  /** granted workspace ids; empty for an admin, who reaches every workspace */
  workspaces: string[];
  /** only present on a password reset / creation the platform generated */
  generated_password?: string;
  /** the config-driven built-in admin: only its password can change */
  builtin?: boolean;
  /** built-in admin: "config" (auth_password) or "console" (a password set here) */
  password_source?: "config" | "console";
  password_changed_at?: string | null;
  /** project memberships, on the routes that list them (`GET /api/users`, `/api/users/{id}`) */
  projects?: UserProject[];
  /** where the account signs in (sso §2.7): the console's password, or an identity provider */
  source?: "local" | "sso";
  external_idp_id?: string | null;
  external_subject?: string | null;
}

export interface UserListResult {
  items: ConsoleUser[];
  total: number;
  limit: number;
  offset: number;
  /** the built-in admin when it matches the search/state filter — outside `items`/`total` */
  builtin?: ConsoleUser | null;
}

/** `POST /api/users` — an admin-created account, active at once. */
export interface UserCreateBody {
  username: string;
  email: string;
  /** omitted ⇒ the backend generates one and returns it once */
  password?: string;
  role?: ConsoleRole;
  permissions?: Partial<Record<AgentPermission, boolean>>;
  /** omitted ⇒ ["default"]; must be empty for an administrator */
  workspaces?: string[];
  /** pick at most one of these; none ⇒ the default validity */
  valid_days?: number;
  expires_at?: string;
  never_expires?: boolean;
}

export interface UserStats {
  total: number;
  pending: number;
  active: number;
  expired: number;
  disabled: number;
  expiring_soon: number;
  registered_last_7d: number;
  active_last_7d: number;
  registrations: { date: string; count: number }[];
  top_domains: { domain: string; count: number }[];
  valid_days: number;
}

export interface UserPatchBody {
  /** "active" on a pending account approves it and starts its validity window */
  status?: "pending" | "active" | "disabled";
  role?: ConsoleRole;
  extend_days?: number;
  /** ISO timestamp, or null for "never expires" */
  expires_at?: string | null;
  /** null asks the backend to generate one and return it once */
  password?: string | null;
  /** partial map; unsent keys stay granted, null resets to all-granted */
  permissions?: Partial<Record<AgentPermission, boolean>> | null;
  /** full replacement of the account's workspace grants */
  workspaces?: string[];
}

/* ── platform model defaults ──────────────────────────────────────────── */

/**
 * `GET /api/models/defaults` — the server's configured model defaults (operator
 * env overrides included), so a console never hard-codes which model is the
 * default in an account that may lack OpenAI or Anthropic models. All strings;
 * `judge_fallback_model_id` is `""` when the judge fallback is disabled.
 */
export interface ModelDefaults {
  /** intents + suggestions (server-side only) */
  platform_model_id: string;
  /** default LLM-as-judge model of custom/derived evaluators */
  judge_model_id: string;
  judge_fallback_model_id: string;
  /** default model of the agents the architect assistant proposes */
  assistant_model_id: string;
  /** system architect agent install default */
  architect_model_id: string;
  /** default simulated-user (actor) model of persona scenarios */
  actor_model_id: string;
  /** Claude Agent SDK (container method) default */
  claude_sdk_model_id: string;
  /** AWS Greenlight steward preset install default */
  greenlight_steward_model_id: string;
  /** backend `AgentSpec` DEFAULT_MODEL_ID — what a stored spec without `model_id` means */
  agent_default_model_id: string;
  prompt_opt_default_model_id: string;
  skill_lab_judge_model_id: string;
  skill_lab_target_model_id: string;
  skill_lab_codex_target_model_id: string;
}

/** One text-output, on-demand-invocable model or inference profile the active
 *  workspace's account offers in its Region (`GET /api/model-catalog`). "Offered"
 *  is not "entitled": a model may still be denied at invoke. */
export interface ModelCatalogEntry {
  model_id: string;
  provider: string;
  name: string;
  kind: "inference_profile" | "foundation_model";
  /** false = known not to accept tool use (`toolConfig`); null/absent = unknown */
  tool_use?: boolean | null;
}

/** `models` is empty with `error` set when the listing failed — pickers then
 *  fall back to their static lists. */
export interface ModelCatalog {
  region: string;
  models: ModelCatalogEntry[];
  error?: string;
}

/** Which configuration layer a model role's effective value comes from. */
export type ModelSettingSource = "default" | "config" | "env" | "console";

/** One model role of `GET /api/models/settings` (admin, hub-global). */
export interface ModelSettingRole {
  field: string;
  env: string;
  /** the effective value (console override > env > default) */
  value: string;
  default: string;
  env_value: string | null;
  console_value: string | null;
  source: ModelSettingSource;
  probe: "converse" | "judge" | "actor";
  /** provider families the role's feature can drive (e.g. `["anthropic"]`); null = any */
  families: string[] | null;
  /** `""` is a valid value (judge fallback: disabled) */
  allow_empty: boolean;
  /** the role's feature runs tools: a model without tool use is not offered */
  needs_tools?: boolean;
  updated_by: string | null;
  updated_at: string | null;
}

export interface ModelProbeCheck {
  name: "converse" | "tool_choice" | "evaluator";
  ok: boolean;
  error: string | null;
  latency_ms: number;
}

/** `POST /api/model-probe` — live checks of one model for one role in the
 *  active workspace's account/Region. */
export interface ModelProbeResult {
  ok: boolean;
  model_id: string;
  region: string;
  checks: ModelProbeCheck[];
}

/* ── skill lab (skill evaluation & optimization) ────────────────────────── */

export interface SkillLabStatus {
  provisioned: boolean;
  /** workspace resource keys the exec worker still needs */
  missing: string[];
  venv_ready: boolean;
  /** how this host's packages compare with the lock file; for administrators, else null */
  venv?: {
    state: "matches" | "differs" | "not_installed" | "unusable" | "custom";
    /** a version is null on the side that does not have the package */
    differences: { package: string; locked: string | null; installed: string | null }[];
  } | null;
  /** programs of this host that the checks of a task's files cannot run; for administrators */
  unreachable_programs?: string[];
  /** platform defaults a job runs with when its params omit the models */
  default_target_model: string;
  default_judge_model: string;
  /** blank-model default for the codex_exec backend (an inference-profile id codex invokes) */
  default_codex_target_model: string;
  /** target reasoning effort a job runs with when its params omit `effort` */
  default_effort: SkillLabEffort;
  /** the efforts a job may pick, in ascending order */
  efforts: SkillLabEffort[];
  /** exec backends baked into the worker image */
  target_backends: SkillLabTargetBackend[];
  judge_modes: SkillLabJudgeMode[];
  /** host-side sandbox launcher present. The SHARED agentic-judge prerequisite
   *  only: the judge also shells out to the CLI its route resolves to, so this
   *  being true does not by itself mean artifact tasks can be judged. */
  agentic_judge_ready: boolean;
  /** host codex CLI present — an openai-family judge model routes the
   *  agentic judge to codex, so auto/agentic needs it for artifact tasks */
  judge_codex_ready: boolean;
  /** host claude CLI present — every non-openai judge model routes there.
   *  Its absence is what made prod report "ready" while every artifact task
   *  died with FileNotFoundError. */
  judge_claude_ready: boolean;
  /** readiness for the CONFIGURED DEFAULT judge model's route, for callers that
   *  do not reimplement the routing rule. The wizards use the two probes above,
   *  since they know which model is selected. */
  judge_cli_ready: boolean;
}

export type SkillLabTargetBackend = "claude_code_exec" | "codex_exec";
/** auto = per task (chat for text-only, agentic when artifacts need inspection) */
export type SkillLabJudgeMode = "auto" | "chat" | "agentic";
/** target rollout / generation reasoning effort (codex model_reasoning_effort, claude --effort) */
export type SkillLabEffort = "low" | "medium" | "high" | "xhigh" | "max";

export type SkillLabTasksetMode = "single" | "split";

export interface SkillLabTasksetInfo {
  id: string;
  name: string;
  description: string;
  mode: SkillLabTasksetMode;
  /** built-in demo sample: read-only (update/delete/expansion refuse with 409) */
  sample: boolean;
  /** {tasks: n} in single mode, {train, val, test?} in split mode */
  counts: Record<string, number>;
  created_at: string | null;
  updated_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

/**
 * One skilleval task. `id`/`question`/`rubric` are required by the vendored
 * loader; every other key (`files`, `judge_mode`, `artifact_checks`, anything
 * the CLI grows later) is carried through untouched on edit.
 */
export interface SkillLabTask {
  id: string;
  question: string;
  rubric: string;
  task_type?: string;
  /**
   * taskgen only, and only until import: names of the attached documents this
   * task needs. The backend replaces it with `files` asset descriptors when the
   * reviewed output is saved, so a stored task never carries it.
   */
  attachments?: string[];
  [key: string]: unknown;
}

export interface SkillLabAssetDescriptor {
  asset?: `sha256:${string}`;
  staged_asset?: string;
  name: string;
  media_type: string;
  size: number;
}

export interface SkillLabTaskAssetUploadResponse {
  assets: SkillLabAssetDescriptor[];
}

export interface SkillLabTasksetDetail {
  info: SkillLabTasksetInfo;
  tasks_by_split: Record<string, SkillLabTask[]>;
  /** true when a split was capped at the preview size (ask for full) */
  truncated: boolean;
}

export interface SkillLabTasksetBody {
  name: string;
  description?: string;
  mode: SkillLabTasksetMode;
  tasks_by_split: Record<string, SkillLabTask[]>;
}

/** 422 `skill_lab.taskset_invalid` detail: the validator's own message per split. */
export interface SkillLabTasksetIssue {
  split: string;
  message: string;
}

export type SkillLabJobStatus =
  | "queued"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | "interrupted";

/** Where the evaluated skill came from; `record_id` only on registry sources. */
export interface SkillLabSkillSource {
  kind: "registry" | "upload";
  /** absent on multi-skill taskgen sources (which carry `names` instead) */
  name?: string;
  record_id?: string;
  version?: string;
  /** taskgen multi-skill source only */
  record_ids?: string[];
  names?: string[];
}

export type SkillLabGateMetric = "hard" | "soft" | "mixed";

export interface SkillLabJobParams {
  /** exec backend running the tasks (default claude_code_exec) */
  target_backend?: SkillLabTargetBackend;
  target_model: string;
  judge_model: string;
  /** eval/train: how verdicts are produced (default auto) */
  judge_mode?: SkillLabJudgeMode;
  /** eval/train/taskgen: target reasoning effort (default `status.default_effort`) */
  effort?: SkillLabEffort;
  /** taskgen only: the generation agent's model (no judge/target split) */
  model?: string;
  /** taskgen only: how many tasks to author (1-30) */
  count?: number;
  /** taskgen only: free-text steering folded into the generation prompt */
  guidance?: string;
  /**
   * taskgen only: names of the documents the job was submitted with, recorded at
   * submission so the panel can show them for a running or failed job too
   * (`gen_summary` only exists once generation succeeded).
   */
  attachment_names?: string[];
  /** taskgen only: present once the operator saved the reviewed output */
  imported_taskset_id?: string;
  /** taskgen expansion only: true once applied to the target task set */
  expanded?: boolean;
  workers: number;
  timeout: number;
  limit: number;
  /** train jobs only */
  epochs?: number;
  /** train jobs only: max edits accepted per step ("learning rate") */
  learning_rate?: number;
  /** train jobs only: which score the held-out gate compares */
  gate_metric?: SkillLabGateMetric;
  /** train jobs only: extra skill files (relative paths) that co-evolve with
   *  SKILL.md as one bundle; empty/omitted = SKILL.md-only training */
  trainable_files?: string[];
}

export interface SkillLabJobInfo {
  id: string;
  type: "eval" | "train" | "taskgen";
  status: SkillLabJobStatus;
  /** 0 unless the job is still waiting behind another one in the queue. */
  queue_position: number;
  /** Live phrase derived from the CLI log tail ("rollout 3 tasks"); never stored. */
  progress: string;
  skill_source: SkillLabSkillSource | null;
  taskset_id: string;
  taskset_name: string;
  /** "" for single-mode task sets. */
  split: string;
  params: SkillLabJobParams;
  error: string | null;
  created_at: string | null;
  started_at: string | null;
  finished_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

/**
 * Body for `POST /api/skill-lab/jobs`; params fall back to platform defaults.
 * `split` is an evaluation-only choice — training always uses the whole task
 * set (single-mode sets are auto-split 4:3:3 by the loader).
 */
export interface SkillLabJobBody {
  type: "eval" | "train" | "taskgen";
  skill_source:
    | { kind: "registry"; record_id: string }
    | { kind: "registry"; record_ids: string[] }
    | { kind: "upload"; staging_id: string; index: number };
  /** required for eval/train; for taskgen it names the expansion target */
  taskset_id?: string;
  split?: string;
  /** taskgen expansion only: the split the generated tasks will extend */
  target_split?: string;
  /**
   * taskgen only: staged task-asset tokens the generation agent authors
   * against. The agent reads them at `data/<name>` and names the ones a task
   * needs; the backend turns those names into asset descriptors on import.
   */
  attachments?: { staged_asset: string }[];
  params?: Partial<SkillLabJobParams>;
}

/** `GET /jobs/{id}/results` for a taskgen job (eval jobs return SkillLabJobResults). */
export interface SkillLabTaskgenResults {
  type: "taskgen";
  count: number;
  tasks: SkillLabTask[];
  summary: Record<string, unknown>;
}
/**
 * One reviewed generated row for `import-taskset` / `apply-expansion`: WHICH
 * original row (its index in the job's `generated_tasks.json`) plus the only
 * author fields a reviewer may change. Omitted fields keep the generated value;
 * `task_type: ""` clears it. Rows absent from the selection are excluded. The
 * server rebuilds files/attachments from the job's own artifacts and rejects
 * any other key (`extra="forbid"`), so this is deliberately not a `SkillLabTask`.
 */
export interface SkillLabTaskgenRowEdit {
  index: number;
  id?: string;
  question?: string;
  rubric?: string;
  task_type?: string;
}

/**
 * Token counters one side (target rollout or judge) reported for one task, as
 * validated by the backend. Every counter is `null` when it was not reported —
 * unknown, never zero. The judge producers report input/output only (the
 * agentic judge folds cache reads/writes into `input`), so judge cache counters
 * are always `null`. `unattributed` is what a transcript reported only as a
 * total (the codex form) — tokens that exist but cannot be split by kind.
 * `malformed` means a counter failed validation and was dropped, not coerced.
 */
export interface SkillLabUsageRecord {
  status: "reported" | "missing" | "malformed";
  input: number | null;
  cache_write: number | null;
  cache_read: number | null;
  output: number | null;
  unattributed: number | null;
}

export type SkillLabUsageCounter = keyof Omit<SkillLabUsageRecord, "status">;

/**
 * One side summed over every task row (invalid-score rows included: the tokens
 * were spent whether or not a verdict came). A counter no row reported stays
 * `null`. Two kinds of completeness: `reports_complete` = report coverage
 * (every row reported cleanly); `complete` = breakdown completeness (reports
 * complete AND every counter anyone reported was reported by every row). A
 * counter reported by only some rows is a partial sum — `counter_rows` /
 * `counter_complete` say so per counter — and must never read as a run total.
 */
export interface SkillLabUsageSide {
  rows: number;
  reported_rows: number;
  missing_rows: number;
  malformed_rows: number;
  reports_complete: boolean;
  complete: boolean;
  input: number | null;
  cache_write: number | null;
  cache_read: number | null;
  output: number | null;
  unattributed: number | null;
  counter_rows: Record<SkillLabUsageCounter, number>;
  counter_complete: Record<SkillLabUsageCounter, boolean>;
}

/**
 * One judged task. `score_valid === false` marks an infrastructure failure (the
 * rollout or the judge never produced a verdict) — those rows are counted as
 * `invalid` and excluded from the pass-rate denominator, never scored as zero.
 */
export interface SkillLabResultRow {
  id: string;
  task_type: string | null;
  hard: number | null;
  soft: number | null;
  score_valid: boolean | null;
  duration_s: number | null;
  judge_status: string | null;
  judge_reason: string | null;
  judge_error: string | null;
  error: string | null;
  /** raw producer reports, kept for compatibility — render `token_usage` */
  usage: Record<string, unknown> | null;
  judge_usage: Record<string, unknown> | null;
  token_usage: { target: SkillLabUsageRecord; judge: SkillLabUsageRecord };
  /** Excerpted server-side. */
  response: string;
  artifacts: { path: string | null; size: number | null   /** the host judge CLI this row's failure blames, when that is the cause */
  judge_prerequisite?: string | null;
}[];
}

export interface SkillLabJobResults {
  summary: {
    tasks: number;
    passed: number;
    invalid: number;
    pass_rate: number;
    soft_mean: number;
    duration_s: number;
    /** host judge CLIs a judge failure named as missing — an operator-fixable
     *  prerequisite rather than a bad task, stated once for the whole run */
    judge_prerequisite_missing: string[];
    /** observed token usage as the transcripts reported it — `scope` is always
     *  "reported": coverage says how much of the run it covers; it is not a
     *  billing total and carries no cost estimate */
    token_usage: { scope: "reported"; target: SkillLabUsageSide; judge: SkillLabUsageSide };
  };
  rows: SkillLabResultRow[];
}

/** `GET /jobs/{id}/artifacts` returns a directory listing or one file's body. */
export type SkillLabArtifactListing =
  | { kind: "dir"; path: string; dirs: string[]; files: { name: string; size: number }[] }
  | { kind: "text"; path: string; size: number; truncated: boolean; content: string }
  | { kind: "binary"; path: string; size: number };

/**
 * One optimizer step, straight out of the trainer's history record. `action`
 * carries the gate verdict as a substring ("accept" / "reject" / "skip…"), and
 * a null `selection_hard` means the step never reached the gate.
 */
export interface SkillLabTrainStep {
  step: number | null;
  epoch: number | null;
  action: string | null;
  selection_hard: number | null;
  selection_soft: number | null;
  current_score: number | null;
  best_score: number | null;
  best_step: number | null;
  skill_len: number | null;
  wall_time_s: number | null;
  gate_reasons: unknown;
  excluded_failures: unknown;
}

/**
 * `GET /jobs/{id}/train-summary` — readable MID-RUN: `steps` grows as the
 * trainer appends to history.json, while `finished` (and the totals/test
 * scores read from summary.json) only turn real at the end.
 */
export interface SkillLabTrainSummary {
  steps: SkillLabTrainStep[];
  finished: boolean;
  /** score of the seed skill on the val split; only known once finished */
  baseline_selection_hard: number | null;
  best_step: number | null;
  best_score: number | null;
  test_scores: { baseline: number | null; final: number | null };
  totals: {
    steps: number | null;
    accepts: number | null;
    rejects: number | null;
    skips: number | null;
    wall_time_s: number | null;
  };
}

/** `GET /jobs/{id}/diff` — SEED (skill_v0000.md) vs BEST (best_skill.md). */
export interface SkillLabSkillDiff {
  seed: string;
  best: string;
  /** false means no edit was ever accepted — publishing is refused */
  changed: boolean;
  diff: string;
}

/** `POST /jobs/{id}/publish` result; the update settles the record into DRAFT. */
export interface SkillLabPublishResult {
  record_id: string;
  name: string | null;
  new_version: string;
  status_before: string;
  status_after: string;
  reapproved: boolean;
}

/** One recommend-stage generator (`GET /api/experiments/providers`). */
export interface RecommendProviderInfo {
  id: string;
  label: string;
  /** Needs a pinned evaluation run (scored evidence) — the rolling window has none. */
  requires_source: boolean;
  supports: string[];
  /** Empty for AgentCore: the job picks its own judge; the model picker is hidden. */
  models: { model_id: string; label: string }[];
  default_model_id: string | null;
}

/** GET /api/registry/records/{id}/live-agent-card — the card the runtime serves
 *  now (GetAgentCard) vs. the card stored on the record. A data-plane read;
 *  the backend resolves record → ledger agent → ARN, never the browser. */
export interface LiveAgentCard {
  agent_id: string;
  runtime_arn: string | null;
  status_code: number | null;
  card: Record<string, unknown>;
  diff: {
    identical: boolean;
    fields: { field: string; record: unknown; live: unknown }[];
    skills_only_in_live: string[];
    skills_only_in_record: string[];
  };
}

/** One row of `GET /api/registry/records/discoverable` — the consumer view of the
 *  workspace registry (data-plane `ListDiscoverableRegistryRecords`). A summary:
 *  identity, type, status, version — never `descriptors`; open the record
 *  (`GET /api/registry/records/{id}`) for the payload. Control-plane records absent
 *  from this list are the ones approval has not exposed (DRAFT / PENDING_APPROVAL /
 *  REJECTED / DEPRECATED). */
export interface DiscoverableRegistryRecord {
  record_id: string;
  name: string;
  display_name: string | null;
  description: string;
  type: "A2A" | "MCP" | "AGENT_SKILLS";
  /** GA descriptor kinds the record carries (e.g. `mcpServer`); may be empty. */
  descriptor_types: string[];
  status: string;
  status_reason?: string | null;
  version: string | null;
  created_at: string | null;
  updated_at: string | null;
}

// ---- V2 registry ----
/** One skill `POST /api/registry/skills/inspect` found (zip upload, url or git source). */
export interface RegistryInspectedSkill {
  index?: number;
  name: string;
  description: string;
  version: string;
  files: string[];
  skill_md_excerpt?: string;
  valid: boolean;
  errors: string[];
}

export interface RegistryInspectResponse {
  skills: RegistryInspectedSkill[];
  staging_id: string;
}

/** Acquisition source for a url / git inspect (`token` is used in memory only). */
export type RegistrySkillSource =
  | { kind: "url"; url: string }
  | { kind: "git"; url: string; ref?: string; subdir?: string; token?: string };

export interface RegistryImportSelection {
  index?: number;
  name: string;
  name_override?: string;
  description_override?: string;
}

/** `POST /api/registry/skills/import` — one row per selection, in selection order. */
export interface RegistryImportResponse {
  records: { name: string; ok: boolean; record?: RegistryRecordOut; error?: string }[];
}

/** `GET /api/registry/skills/capabilities` — members may be absent on older servers. */
export interface RegistrySkillCapabilities {
  git?: {
    available?: boolean;
    version?: string | null;
    fallback_hosts?: string[];
    install?: { auto_installable?: boolean; package_manager?: string | null; hint?: string };
  };
}

export interface RegistryGitInstallResult {
  ok: boolean;
  git_version?: string;
  error?: string;
  hint?: string;
}

/** `POST /api/registry/records` — MCP carries `url`, an inline skill `skill_md`. */
export interface RegistryCreateBody {
  type: "MCP" | "AGENT_SKILLS";
  name: string;
  description: string;
  url?: string;
  skill_md?: string;
}

/** `PUT /api/registry/records/{id}` — only the changed members; a zip replace sends
 *  `staging_id` + `index` from a prior inspect. */
/** POST /api/registry/records/{id}/action. An edit of a PENDING_APPROVAL or APPROVED
 *  record sends it back to DRAFT (AWS Agent Registry lifecycle; consumers keep the last
 *  approved revision meanwhile); `republish` submits and approves it again in one call. */
export type RegistryAction = "submit" | "approve" | "publish" | "reject" | "disable" | "republish";

/** What a Skill record's delete did with the `skills/<name>/` files the platform wrote:
 *  kept while a live agent of this hub (`agents`) or any Harness of the account and
 *  region (`harnesses` — another hub on the same account shares the bucket) mounts
 *  them, or another same-name record shares the prefix; `kept_unverified` = the
 *  Harness scan could not be completed (`reason`), so nothing was deleted;
 *  `not_platform` = the bundle is not one the platform wrote. */
export interface RegistrySkillFilesOutcome {
  status: "deleted" | "kept_in_use" | "kept_shared" | "kept_unverified" | "not_platform" | "failed";
  prefix?: string;
  agents?: string[];
  harnesses?: string[];
  reason?: string;
}

export interface RegistryDeleteResult {
  deleted: boolean;
  record_id: string;
  /** `null` for a record that is not a Skill */
  files: RegistrySkillFilesOutcome | null;
}

export interface RegistryUpdateBody {
  description?: string;
  url?: string;
  skill_md?: string;
  staging_id?: string;
  index?: number;
}

/** One entry of a Delegation turn's trace (backend `delegation_support` template): a
 *  discover or invoke, or the single `truncated` marker once the trace hit its cap. */
export interface RegistryA2ATraceEntry {
  stage: "discover" | "invoke" | "truncated";
  query?: string;
  hits?: {
    name?: string;
    description?: string;
    transport?: string;
    skills?: { name?: string; description?: string; tags?: string[] }[];
  }[];
  target?: string;
  transport?: string;
  reason?: string;
  request_excerpt?: string;
  response_excerpt?: string;
  /** invoke: `true` when the Specialist call failed or was refused; discover: the
   *  reason the Registry could not be searched */
  error?: boolean | string;
}

export interface RegistryA2ADemoResult {
  answer: string;
  trace: RegistryA2ATraceEntry[];
  session_id?: string;
  latency_ms: number;
}

/**
 * The A2A demo's answer from its SSE response: heartbeats are skipped, the `result`
 * frame resolves, an `error` frame rejects with the `ApiError` its envelope names
 * (so `errorMessage` localizes `apiErrors.<code>`). A refusal before the stream
 * opened (404 / 400 / 409) is a plain JSON error, thrown as by `request`; a stream
 * that ends without either frame rejects with `registry.a2a_demo_stream_ended`.
 */
export async function readA2ADemoStream(path: string, res: Response): Promise<RegistryA2ADemoResult> {
  if (!res.ok) return parseResponse<RegistryA2ADemoResult>(path, res);
  for await (const { event, data } of sseEvents<unknown>(res)) {
    if (event === "result") return data as RegistryA2ADemoResult;
    if (event === "error") throw envelopeError(data, "http.500", "the A2A demo failed");
  }
  throw envelopeError(
    null, "registry.a2a_demo_stream_ended", "the A2A demo stream ended before the agent answered",
  );
}


/* ── console V2 evaluation module ─────────────────────────────────────────
 * Wrappers for the evaluation endpoints the V2 pages bind to. The V1 pages
 * still call several of these with page-local fetches; V2 goes through here. */

/** A local dataset as `GET /api/eval/datasets` returns it (items included). */
export interface V2Dataset {
  id: string;
  name: string;
  kind: "legacy" | "predefined" | "simulated" | string;
  locale: string;
  description: string;
  item_count: number;
  items: Record<string, unknown>[];
  cloud: {
    dataset_id?: string;
    status?: string;
    draft_status?: string;
    /** what the latest sync-to-aws did to the AWS draft, diffed by scenario_id */
    last_sync?: { added: number; updated: number; deleted: number; unchanged: number } | null;
  } | null;
  has_ground_truth: boolean;
  created_at: string | null;
  /** Agent-DLC: `golden` for a golden set and its splits, else `scratch`. */
  role?: "scratch" | "golden" | string;
  /** dev / regression / holdout on a golden split, null otherwise. */
  split?: string | null;
  /** The criteria lineage a golden set serves — a split's run is scored against it. */
  criteria_lineage_id?: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

export interface V2DatasetCreate {
  name: string;
  description?: string;
  locale?: string;
  items: Record<string, unknown>[];
}

export interface V2DatasetUpdate {
  name?: string;
  description?: string;
  items?: Record<string, unknown>[];
}

export type V2Range = "1h" | "6h" | "24h" | "7d";

/** `POST /api/eval/datasets/from-sessions` — exactly one of `dataset_id` / `name`. */
export interface V2FromSessionsBody {
  session_ids: string[];
  range?: V2Range;
  dataset_id?: string;
  name?: string;
  description?: string;
  first_turn_only?: boolean;
  dedupe?: boolean;
}

export interface V2SkippedSession {
  session_id: string;
  reason:
    | "not_found"
    | "no_transcript"
    | "no_exchange"
    | "duplicate"
    | "dataset_full"
    // agentcore source (P2)
    | "too_fresh"
    | "already_in_dataset"
    | "generation_failed"
    | "interrupt_transcript"
    | "invalid_example"
    | "unexpected_session"
    | string;
  /** the AWS error code behind the skip (agentcore source), e.g. `SPANS_INCOMPLETE` */
  code?: string;
}

export interface V2FromSessionsResult {
  dataset: V2Dataset;
  added: number;
  skipped: V2SkippedSession[];
}

/** How a 运行日志 record becomes turns (`pipeline_logs.LogFormat`): fields are JSON
 *  dot paths, `@logStream` makes one stream one session. */
export interface V2LogFormat {
  preset: "genai" | "message" | "exchange";
  session_field?: string | null;
  role_field?: string | null;
  text_field?: string | null;
  user_roles?: string[];
  assistant_roles?: string[];
  input_field?: string | null;
  output_field?: string | null;
}

/** `PipelineSource.redaction` of an agentcore source: CloudWatch managed data
 *  identifiers (≤100, `^[A-Z0-9_]+$`) plus custom regex identifiers (≤10). */
export interface V2PipelineRedaction {
  identifiers: string[];
  custom: { name: string; regex: string }[];
}

export interface V2PipelineSource {
  /** absent on rows saved before log sources existed = "traces"; "agentcore" =
   *  AgentCore StartDatasetGeneration over the picked agent's sessions */
  type?: "traces" | "logs" | "agentcore";
  agent: string | null;
  range: V2Range;
  status: "all" | "ok" | "error";
  /** 1..50 for traces; 1..25 for agentcore */
  max_sessions: number;
  log_groups?: string[];
  keyword?: string | null;
  format?: V2LogFormat | null;
  /** agentcore only: the platform `Agent.id` whose sessions are sent */
  agent_id?: string | null;
  /** agentcore only, default FIXED */
  scenario_type?: "FIXED" | "DYNAMIC";
  /** agentcore FIXED only (default true): copy the observed tool calls as ground truth */
  expected_trajectory?: boolean;
  /** agentcore only: service-side PII redaction, null = off */
  redaction?: V2PipelineRedaction | null;
  /** agentcore only (P3): read the sessions of this completed evaluators run (an
   *  EvalRun id) through its AWS batch evaluation instead of recent traffic;
   *  null = recent traffic. With a run, `range` / `status` are ignored. */
  batch_run_id?: string | null;
  /** agentcore + batch_run_id: keep sessions whose LOWEST normalized score is below
   *  this (0..1, default 0.7 = the console's bad-case line); null = every scored session */
  max_score?: number | null;
}

export interface V2PipelineConfig {
  source: V2PipelineSource;
  processing: { first_turn_only: boolean; dedupe: boolean; min_input_chars: number; keep_replies?: boolean };
  output: { dataset_id?: string | null; dataset_name?: string | null };
}

/** `POST /api/eval/pipelines/preview-logs` — what a logs source extracts now. */
export interface V2LogsPreview {
  events: number;
  truncated: boolean;
  parsed: number;
  failed: Record<string, number>;
  sessions_found: number;
  /** records left out because the caller may not read them; null = not said (keyword set) */
  withheld?: number | null;
  sessions: { session_id: string; stream: string; log_group: string; last: string | null; records: number; turns: { role: string; text: string }[] }[];
  samples: { stream: string; timestamp: string | null; message: string }[];
  paths: string[];
}

export interface V2PipelineRun {
  at: string;
  scanned: number;
  matched: number;
  added: number;
  skipped: V2SkippedSession[];
  dataset_id: string | null;
  error: string | null;
  /** a logs source's parse stats */
  log?: { events: number; parsed: number; failed: Record<string, number>; truncated: boolean; withheld?: number | null };
  /** an agentcore source's dataset generation */
  generation?: V2PipelineGeneration;
}

/** `last_run.generation` of an agentcore run — the AWS StartDatasetGeneration
 *  it drove (counts are AWS's `generationResults`, verbatim). */
export interface V2PipelineGeneration {
  /** AWS generationId; null before the start call returned */
  id: string | null;
  cloud_dataset_id: string | null;
  /** the evaluation run the sessions came from (P3); null / absent = recent traffic */
  batch_run_id?: string | null;
  scenario_type: "FIXED" | "DYNAMIC";
  stage: "starting" | "generating" | "merging" | "done";
  status: "IN_PROGRESS" | "COMPLETED" | "COMPLETED_WITH_ERRORS" | "FAILED" | null;
  /** sessions sent */
  requested: number;
  /** absent / null until the generation is terminal */
  results?: Partial<{
    sessionsMatched: number;
    sessionsSelected: number;
    sessionsUnscored: number;
    sessionsFailed: number;
    scenariosGenerated: number;
    scenariosDeduplicated: number;
    examplesWritten: number;
    examplesWithGroundTruth: number;
  }> | null;
  error_details?: { code: string; message: string; count: number; session_ids: string[] }[];
  redaction?: { scanned: number; findings: Record<string, number> } | null;
  failure_reason?: string | null;
}

export interface V2Pipeline {
  id: string;
  name: string;
  description: string;
  config: V2PipelineConfig;
  status: "idle" | "running" | "succeeded" | "failed";
  last_run: V2PipelineRun | null;
  created_at: string | null;
  updated_at: string | null;
  /** `users.id` of the creating account (the ownership key); null for the config
   *  admin / auth-disabled operator, system-created and legacy rows. */
  created_by?: string | null;
  /** Creator's username at creation time (display only); null when unknown —
   *  legacy rows and resources created outside the console. */
  created_by_name?: string | null;
}

export interface V2PipelineBody extends V2PipelineConfig {
  name: string;
  description?: string;
}

/** `POST /api/eval/runs` with every scope the backend accepts (exactly one of
 *  dataset_id / cloud_dataset_id / session_ids / lookback_hours). */
export interface V2RunCreate {
  /** exactly one target: a platform agent or a CloudWatch `log_source` */
  agent_id?: string;
  log_source?: LogSource;
  name?: string;
  description?: string;
  /** `insights` clusters the sessions (failure analysis / intent) instead of scoring them */
  mode?: "evaluators" | "insights";
  evaluators: string[];
  /** insight-type subset, insights mode only */
  insights?: string[];
  dataset_id?: string;
  cloud_dataset_id?: string;
  session_ids?: string[];
  /** where `session_ids` came from — `logs` = picked runtime log streams (display only) */
  session_source?: "logs";
  lookback_hours?: number;
  wait_seconds?: number;
  /** pass^k: replay each dataset scenario k times (opt-in, priced first) */
  repeats?: number;
  /** acknowledges the estimate when the workspace policy asks for confirmation — a
   *  dataset replay and a passive run (session_ids / lookback_hours) alike (eval-cost §1.1) */
  confirm_cost?: boolean;
  /** the Bedrock model that plays the user — required for a simulated-persona dataset */
  actor_model_id?: string;
  /** lets a dataset replay write shared-state storage in a gated workspace
   *  (storage-mounts §8.2; sent after a `storage.write_confirm_required`, `lib/storage-confirm.ts`) */
  confirm_storage?: boolean;
}

/** One stream of an agent's runtime log group (`GET /api/eval/agents/{id}/log-streams`). */
export interface V2LogStream {
  stream: string;
  /** the runtime session the row belongs to; null for a shared / per-microVM stream */
  session_id: string | null;
  /** `session` = a per-session stream; `otel_session` = one session's slice of the shared
   *  `otel-rt-logs` (Harness runtimes name no stream after a session); `shared` = not selectable */
  kind: "session" | "otel_session" | "shared";
  first_event: string | null;
  last_event: string | null;
  /** how a keyword matched: the stream name or its log content; null without a keyword */
  match: "name" | "content" | null;
  matches: number | null;
  snippet: string | null;
  /** traces of the session (CloudWatch-source session listing only) */
  traces?: number;
}

export interface V2LogStreams {
  log_group: string;
  streams: V2LogStream[];
  /** a scan cap was hit — narrow the time window or the keyword */
  truncated: boolean;
  hours: number;
  q: string | null;
}

/** A service name seen in spans (`GET /api/eval/log-services`). */
export interface V2LogService {
  service_name: string;
  spans: number;
  sessions: number;
  last_seen: string | null;
  /** the input log groups a batch evaluation needs: aws/spans + the content log group */
  log_group_names: string[];
  /** the platform agent that owns this service, when one does */
  agent: { id: string; name: string } | null;
  /** instrumentation scopes of its spans */
  scopes: string[];
  /** whether AgentCore Evaluation reads any of those scopes as agent spans; null = unknown */
  evaluable: boolean | null;
}

export interface V2LogGroup {
  name: string;
  created_at: string | null;
  retention_days: number | null;
  stored_bytes: number | null;
}

export type RefundWorkshop = { enabled: false } | {
  enabled: true;
  name: string;
  recipe: { runtime: { model_id: string; system_prompt: string } };
};

export interface AgentTemplateInfo {
  key: string;
  label_key: string;
  description_key: string;
  method: "harness" | "zip_runtime";
  system_prompt: string;
  knowledge: "required" | "suggested" | "none";
  toolkits: string[];
  memory_long_term: boolean;
  guardrail: boolean;
  sample_questions: string[];
  tags: string[];
  /** the Routing agent preset: the wizard switches Delegation on (`delegation: {allow: []}`) */
  delegation: boolean;
}

/** T20 — an immutable record of exactly what was tested. */
export interface ReleaseBundleInfo {
  id: string;
  agent_id: string;
  agent_name: string;
  display_name?: string | null;
  method: string;
  snapshot_seq: number | null;
  digest: string;
  artifact: Record<string, unknown>;
  evaluation: Record<string, unknown>;
  policy: Record<string, unknown>;
  workspace_id: string | null;
  created_by: string | null;
  note: string | null;
  created_at: string | null;
}

export interface PromotionGate {
  key: string;
  ok: boolean;
  detail: string;
  /** T26 — set by the execution-time evaluation only */
  blocking?: boolean;
  next_allowed_at?: string | null;
}

/** T27 — one stage of an execution (or rollback). */
export interface PromotionStage {
  name: string;
  status: "pending" | "running" | "succeeded" | "skipped" | "failed";
  detail: string;
  started_at?: string;
  ended_at?: string;
}

export interface PromotionPlanItem {
  key: string;
  action: string;
  detail: string;
}

export interface PromotionPlan {
  promotion_id: string;
  target_workspace_id: string;
  target_tier: string;
  mode: "create" | "replace";
  items: PromotionPlanItem[];
  observe_seconds: number;
  gates: {
    checks: PromotionGate[];
    blocking_failures: string[];
    next_allowed_at: string | null;
  };
  can_execute: boolean;
  blocked_by: string[];
}

export interface PromotionLogLine {
  ts: string | null;
  stage: string;
  level: string;
  msg: string;
}

export interface SpecDiffRow {
  field: string;
  before: string;
  after: string;
  kind: "added" | "removed" | "changed";
  /** env / code / BYOC: the change is reported, the values are not */
  redacted?: boolean;
}

/** T21 — one request to release a bundle into another environment. */
export interface PromotionInfo {
  /** the caller reads one sentence of a failure and no value set in the spec (see DetailsHiddenNote) */
  details_hidden?: boolean;
  id: string;
  bundle_id: string;
  bundle: ReleaseBundleInfo | null;
  source_workspace_id: string | null;
  target_workspace_id: string;
  status:
    | "pending"
    | "approved"
    | "rejected"
    | "cancelled"
    | "executing"
    | "succeeded"
    | "failed"
    | "rolled_back";
  requested_by: string | null;
  change_note: string;
  rollback_note: string;
  reviewed_by: string | null;
  review_note: string | null;
  reviewed_at: string | null;
  gates: { checks?: PromotionGate[]; blocking_failures?: string[]; evaluated_at?: string };
  job_id: string | null;
  error: string | null;
  /** T27 */
  stages?: PromotionStage[];
  previous_bundle_id?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  failed_stage?: string | null;
  action?: "execute" | "rollback" | null;
  created_at: string | null;
  updated_at: string | null;
  /** detail only */
  target_agent?: { id: string; status: string; version: string | null } | null;
  diff?: SpecDiffRow[];
  /** false ⇒ the caller has no grant on the target, so target data is withheld */
  target_visible?: boolean;
}

/** T37 — one workspace's row in the fleet table. */
export interface FleetRow {
  id: string;
  name: string;
  account_id: string;
  region: string;
  tier: string;
  cross_account: boolean;
  bootstrap_status: string;
  /** false ⇒ the environment cannot serve anything; the counts are null, not zero */
  readable: boolean;
  agents_active: number | null;
  agents_deploying: number | null;
  agents_failed: number | null;
  jobs_failed: number | null;
  promotions_pending: number | null;
  alerts_firing: number | null;
}

export interface FleetReport {
  generated_at: string;
  workspaces: FleetRow[];
  totals: {
    workspaces: number;
    readable: number;
    agents_active: number;
    alerts_firing: number;
    promotions_pending: number;
    needs_attention: number;
  };
  source: string;
}

/** T39 — one governance finding, with the link that fixes it. */
export interface GovernanceFinding {
  key: string;
  severity: "action" | "warn" | "info";
  count: number;
  to: string;
  sample: string[];
}

export interface GovernanceHealth {
  workspace_id: string;
  generated_at: string;
  score: number;
  grade: "good" | "fair" | "poor";
  findings: GovernanceFinding[];
  agents_considered: number;
}

/** T38 — an agent published as a reusable starting point. */
export interface SharedTemplateInfo {
  id: string;
  title: string;
  summary: string;
  method: string;
  spec: Record<string, unknown>;
  requirements: { kind: string; label: string; detail: string }[];
  source_workspace_id: string;
  source_agent_name: string;
  published_by: string | null;
  uses: number;
  /** true ⇒ published by the current workspace, so it may be withdrawn here */
  own: boolean;
  created_at: string | null;
  updated_at: string | null;
}

/* ── evaluation scorecards: run versions, benchmarks, two-run compare ─────
 * `backend/app/evaluation/scorecard.py`. Ledger facts only: the composite score and
 * the regression math stay in the console (`v2/compare.ts`), which owns polarity. */

/** How a run's agent version is known: `stamped` at submit, `inferred` for an older
 *  row from the snapshot timeline, `observed` for a passive scope (a time window,
 *  chosen sessions, log streams), whose sessions predate the run. */
export type RunSnapshotSource = "stamped" | "inferred" | "observed";

/** The agent version a run evaluated: `seq` = the spec snapshot number (`#N` on the
 *  Agent page). Null for a log-source run or an agent with no deployed snapshot. */
export interface RunSnapshotRef {
  seq: number;
  source: RunSnapshotSource;
}

/** What a run was measured on: one local dataset (`ds:<id>`), one cloud dataset
 *  (`cloud:<id>`), or the agent's live traffic (`live`, every passive run). */
export interface RunBenchmark {
  kind: "dataset" | "cloud" | "live";
  key: string;
  /** the local dataset's current name, else the name stored on the run; null for live */
  label: string | null;
  dataset_id: string | null;
  /** fingerprint (local), `v<N>` / `draft:<fingerprint>` (cloud); null when unknown */
  revision: string | null;
  /** the replayed scenario count; null when unknown */
  size: number | null;
}

/** One run of `GET /api/eval/runs/compare-pair`: the run payload plus its benchmark. */
export type RunCompareRun = EvaluationRunInfo & { benchmark: RunBenchmark };

/** One side of a compared case: the session that replayed it and its judge records
 *  (empty when that side's results stream could not be read). */
export interface RunCompareSide {
  session_id: string;
  results: EvaluationRunResultRow[];
}

/** One scenario of two aligned runs; a side is null when that run has no session for it. */
export interface RunCompareCase {
  scenario_id: string;
  /** the scenario's first user input, ≤ 200 chars */
  input: string;
  a: RunCompareSide | null;
  b: RunCompareSide | null;
}

export type RunCompareAlignment = "scenario" | "order" | "none";

/** Why two runs compare overall scores only (`alignment: "none"`). */
export type RunCompareAlignmentReason =
  | "live_traffic"
  | "different_benchmark"
  | "scenarios_skipped"
  | "session_count_mismatch"
  | "dataset_unavailable"
  | "no_dataset"
  | "unaligned";

/** Whether one side's per-session results could be read. */
export interface RunCompareResultsStatus {
  available: boolean;
  reason?: EvaluationRunResultsReason;
  detail?: string;
  truncated?: boolean;
}

/** A snapshot between the two compared versions (after the lower seq, up to the higher). */
export interface RunCompareBetween {
  seq: number;
  aws_version: string | null;
  note: string | null;
  created_at: string | null;
  created_by_name: string | null;
}

/** The agent's configuration change between the two runs' versions. Null when a version
 *  is unknown, the runs are of different agents, or the agent is hidden from the viewer. */
export type RunCompareConfig =
  | { agent_id: string; from_seq: number; to_seq: number; between: RunCompareBetween[]; same?: undefined }
  | { same: true; agent_id: string; seq: number }
  | null;

/** `GET /api/eval/runs/compare-pair?a=&b=`. */
export interface RunCompare {
  runs: { a: RunCompareRun; b: RunCompareRun };
  alignment: RunCompareAlignment;
  alignment_reason: RunCompareAlignmentReason | null;
  /** B's scenario order, then the scenarios only A has; empty when not aligned */
  cases: RunCompareCase[];
  /** null when not aligned (no results are read) */
  results: { a: RunCompareResultsStatus; b: RunCompareResultsStatus } | null;
  config: RunCompareConfig;
}

/** One run of `GET /api/eval/scorecard` (evaluator-mode runs only). */
export interface ScorecardRun {
  id: string;
  name: string | null;
  /** the agent id, or `logs:<service_name>` for a log-source run */
  agent_key: string;
  status: EvaluationRunStatus;
  error: string | null;
  created_at: string | null;
  updated_at: string | null;
  evaluators: string[];
  scores: EvaluationScore[];
  /** the run's session count */
  sessions: number;
  scope: "dataset" | "cloud" | "window" | "sessions" | "logs";
  /** the scope as stored (`window:24h`, `cloud:<name>`, …) */
  dataset_name: string | null;
  dataset_version: string | null;
  benchmark: RunBenchmark;
  snapshot: RunSnapshotRef | null;
  created_by_name: string | null;
}

/** One spec snapshot of a scorecard agent's timeline. */
export interface ScorecardVersion {
  seq: number;
  aws_version: string | null;
  created_at: string | null;
  created_by_name: string | null;
  note: string | null;
  /** with `agent_id` only: the diff groups against the deployed snapshot before it */
  changes?: SpecChangeGroup[];
}

export interface ScorecardAgent {
  key: string;
  /** null for a log-source run's service */
  agent_id: string | null;
  name: string;
  method: string | null;
  log_source: LogSource | null;
  deleted: boolean;
  /** the newest deployed snapshot */
  current_seq: number | null;
  versions: ScorecardVersion[];
}

/** `GET /api/eval/scorecard?agent_id=` — ledger-only, no AWS call. */
export interface EvaluationScorecard {
  /** the newest 1000, oldest first */
  runs: ScorecardRun[];
  /** newest evaluation first */
  agents: ScorecardAgent[];
  /** older runs were left out */
  truncated: boolean;
}

/** T28 — estimated spend for a window, attributed. */
export interface CostRow {
  service: string;
  agent_id: string | null;
  display_name: string | null;
  known: boolean;
  tokens: number;
  llm_calls: number;
  est_cost_usd: number | null;
  /** the project the spend is attributed to (R10-obs) and how it was known */
  project_id?: string | null;
  project_source?: "span" | "inference_profile" | "agent" | null;
}

/** R10-obs — spend per project (null = unattributed), costliest first. */
export interface CostProjectRow {
  project_id: string | null;
  agents: number;
  tokens: number;
  est_cost_usd: number;
}

export interface CostActorRow {
  actor: string;
  sessions: number;
  tokens: number;
  est_cost_usd: number;
}

export interface CostReport {
  range: string;
  hours: number;
  generated_at: string;
  total_est_cost_usd: number;
  total_tokens: number;
  by_agent: CostRow[];
  by_actor: CostActorRow[];
  /** absent from a backend without per-project attribution */
  by_project?: CostProjectRow[];
  /** every call priced at its own model's rate; absent from an older backend */
  by_model?: CostModelRow[];
  /** the window the figures cover (UTC ISO); absent from an older backend */
  period?: { start: string; end: string };
  unpriced_models: string[];
  estimate: boolean;
}

/** One model's spend in the window. `est_cost_usd` null = no rate in the price map. */
export interface CostModelRow {
  model: string;
  agents: number;
  llm_calls: number;
  tokens_in: number;
  tokens_out: number;
  cache_tokens: number;
  tokens: number;
  est_cost_usd: number | null;
}

/** T29 — one watched threshold and what it last saw. */
export type AlertKind = "error_rate" | "latency_p95_ms" | "online_quality" | "cost_mtd_usd";

export interface AlertRuleInfo {
  id: string;
  kind: AlertKind;
  name: string;
  comparison: "above" | "below";
  threshold: number;
  window: string;
  enabled: boolean;
  has_webhook: boolean;
  state: "ok" | "firing" | "unknown";
  last_value: number | null;
  last_detail: string | null;
  last_checked_at: string | null;
  last_fired_at: string | null;
  last_notified_at: string | null;
  created_by: string | null;
  created_at: string | null;
  skipped?: string;
}

/** One thing to handle: its name, one sentence of why, and the page to do it on. */
export interface InboxEntry {
  id: string;
  /** the job type, or `promotion_review` */
  type: string;
  name: string | null;
  reason: string | null;
  at: string | null;
  to: string;
  /** the inbox is cross-project; null for a workspace-level row */
  project: { id: string; name: string } | null;
  /** a release: where it comes from and goes to */
  source?: { id: string; name: string };
  target?: { id: string; name: string };
  /** `to` opens only in this other workspace: switch there first */
  workspace?: { id: string; name: string } | null;
  /** network interfaces a deleted agent left behind */
  resources?: string[];
  /** an agent whose outside access is paused: why, as codes (`ExternalEntryState.reasons`) */
  reasons?: string[];
}

/** T22 — one kind of work waiting on a human; `info` is a note and is not in `total`. */
export interface InboxItem {
  key: string;
  severity: "action" | "warn" | "info";
  count: number;
  /** one thing to handle, whatever number it names; otherwise each of `count` is one */
  as_one?: boolean;
  to: string;
  sample: string[];
  /** failed work and releases to review, one by one */
  entries?: InboxEntry[];
}

export interface InboxInfo {
  workspace_id: string;
  generated_at: string;
  total: number;
  items: InboxItem[];
}

export interface GuardrailInfo {
  provisioned: boolean;
  id?: string;
  version?: string;
  status?: string;
  name?: string;
  error?: string;
  entities: string[];
}

export const api = {
  videoCatalog: () => request<VideoCatalog>("/api/videos"),
  modelDefaults: () => request<ModelDefaults>("/api/models/defaults"),
  /** the active (or the pinned) workspace's account/Region model catalog */
  modelCatalog: (workspaceId?: string | null) =>
    request<ModelCatalog>("/api/model-catalog", { headers: pinnedWorkspace(workspaceId) }),
  modelSettings: () => request<{ roles: ModelSettingRole[] }>("/api/models/settings"),
  updateModelSetting: (field: string, modelId: string) =>
    request<ModelSettingRole>(`/api/models/settings/${encodeURIComponent(field)}`, {
      method: "PUT",
      body: JSON.stringify({ model_id: modelId }),
    }),
  resetModelSetting: (field: string) =>
    request<ModelSettingRole>(`/api/models/settings/${encodeURIComponent(field)}`, { method: "DELETE" }),
  probeModel: (field: string, modelId: string) =>
    request<ModelProbeResult>("/api/model-probe", {
      method: "POST",
      body: JSON.stringify({ field, model_id: modelId }),
    }),
  manageVideos: () => request<ManagedVideoCatalog>("/api/videos/manage"),
  getManagedVideo: (id: string) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}`),
  createVideo: (content: VideoContent) =>
    request<ManagedVideo>("/api/videos/manage", {
      method: "POST", body: JSON.stringify(content),
    }),
  saveVideo: (id: string, content: VideoContent, expectedRevision: number) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}`, {
      method: "PUT", body: JSON.stringify({ ...content, expected_revision: expectedRevision }),
    }),
  publishVideo: (id: string, expectedRevision: number) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}/publish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  unpublishVideo: (id: string, expectedRevision: number) =>
    request<ManagedVideo>(`/api/videos/manage/${encodeURIComponent(id)}/unpublish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  deleteVideo: (id: string, expectedRevision: number) =>
    request<{ deleted: true }>(
      `/api/videos/manage/${encodeURIComponent(id)}?expected_revision=${expectedRevision}`,
      { method: "DELETE" },
    ),
  listAnnouncements: (limit = 3, offset = 0, signal?: AbortSignal) =>
    request<AnnouncementPage<PublicAnnouncement>>(
      `/api/announcements?limit=${limit}&offset=${offset}`, { signal },
    ),
  manageAnnouncements: (limit = 20, offset = 0, signal?: AbortSignal) =>
    request<AnnouncementPage<Announcement>>(
      `/api/announcements/manage?limit=${limit}&offset=${offset}`, { signal },
    ),
  getAnnouncement: (id: string, signal?: AbortSignal) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}`, { signal }),
  createAnnouncement: (content: AnnouncementContent) =>
    request<Announcement>("/api/announcements", {
      method: "POST", body: JSON.stringify(content),
    }),
  saveAnnouncement: (id: string, content: AnnouncementContent, expectedRevision: number) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}`, {
      method: "PUT", body: JSON.stringify({ ...content, expected_revision: expectedRevision }),
    }),
  publishAnnouncement: (id: string, expectedRevision: number) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}/publish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  unpublishAnnouncement: (id: string, expectedRevision: number) =>
    request<Announcement>(`/api/announcements/${encodeURIComponent(id)}/unpublish`, {
      method: "POST", body: JSON.stringify({ expected_revision: expectedRevision }),
    }),
  deleteAnnouncement: (id: string, expectedRevision: number) =>
    request<{ deleted: true }>(
      `/api/announcements/${encodeURIComponent(id)}?expected_revision=${expectedRevision}`,
      { method: "DELETE" },
    ),
  /** Consumer view of the registry; `type` is optional (`A2A` / `MCP` / `AGENT_SKILLS`). */
  registryDiscoverable: (type?: string) =>
    request<{ records: DiscoverableRegistryRecord[]; count: number }>(
      `/api/registry/records/discoverable${type ? `?type=${encodeURIComponent(type)}` : ""}`,
    ),
  registryLiveAgentCard: (recordId: string) =>
    request<LiveAgentCard>(
      `/api/registry/records/${encodeURIComponent(recordId)}/live-agent-card`,
    ),
  // ---- V2 registry ----
  registryRecords: () => request<{ records: RegistryRecordOut[] }>("/api/registry/records"),
  /** SearchDiscoverableRegistryRecords: `searchType` picks the ranking (server default
   *  HYBRID; a Region without semantic search answers KEYWORD), `type` narrows to one
   *  record type server-side; pages are followed up to a cap (`truncated`). */
  registrySearch: (q: string, opts: { searchType?: RegistrySearchType; type?: string } = {}) => {
    const qs = new URLSearchParams({ q });
    if (opts.searchType) qs.set("search_type", opts.searchType);
    if (opts.type) qs.set("type", opts.type);
    return request<RegistrySearchResult>(`/api/registry/records/search?${qs.toString()}`);
  },
  registryRecord: (recordId: string) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}`),
  /** Lifecycle action: `submit` | `approve` | `reject` | `disable`. */
  /** `republish` = submit + approve again, for a record an edit sent back to DRAFT. */
  registryAction: (recordId: string, action: RegistryAction | string) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}/action`, {
      method: "POST",
      body: JSON.stringify({ action }),
    }),
  registryCreate: (body: RegistryCreateBody) =>
    request<RegistryRecordOut>("/api/registry/records", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  registryUpdate: (recordId: string, body: RegistryUpdateBody) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** 404 `registry.record_not_found` for an id that names no record. */
  registryDelete: (recordId: string) =>
    request<RegistryDeleteResult>(`/api/registry/records/${encodeURIComponent(recordId)}`, {
      method: "DELETE",
    }),
  /** Re-acquire a git/url skill from its stored source; bumps the record version. */
  registryReimport: (recordId: string) =>
    request<RegistryRecordOut>(
      `/api/registry/records/${encodeURIComponent(recordId)}/reimport`,
      { method: "POST" },
    ),
  registryInspectZip: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return requestForm<RegistryInspectResponse>("/api/registry/skills/inspect", form);
  },
  registryInspectSource: (source: RegistrySkillSource) =>
    request<RegistryInspectResponse>("/api/registry/skills/inspect", {
      method: "POST",
      body: JSON.stringify({ source }),
    }),
  registryImport: (stagingId: string, selections: RegistryImportSelection[]) =>
    request<RegistryImportResponse>("/api/registry/skills/import", {
      method: "POST",
      body: JSON.stringify({ staging_id: stagingId, selections }),
    }),
  registrySkillCapabilities: () =>
    request<RegistrySkillCapabilities>("/api/registry/skills/capabilities"),
  registryGitInstall: () =>
    request<RegistryGitInstallResult>("/api/registry/skills/capabilities/git-install", {
      method: "POST",
    }),
  /** `POST /api/registry/a2a-demo`: an SSE stream (heartbeats while the turn runs,
   *  then one `result` or `error`) read to its outcome by `readA2ADemoStream`. */
  registryA2ADemo: async (agentId: string, question: string) => {
    const path = "/api/registry/a2a-demo";
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify({ agent_id: agentId, question }),
    });
    return readA2ADemoStream(path, res);
  },
  authStatus: () => request<AuthStatus>("/api/auth/status"),
  /** `POST /api/eval/runs/{id}/stop` (202). With a batch on AWS: StopBatchEvaluation,
   *  the row follows STOPPING → STOPPED and comes back `stop_requested`; a queued run
   *  is cancelled locally and returns `stopped` at once. Terminal runs → 409
   *  `run.not_active`. */
  stopEvaluationRun: (runId: string) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}/stop`, {
      method: "POST",
    }),
  /** `POST /api/eval/runs/{id}/recheck` (202) — re-reads a `failed` run's batch from AWS:
   *  a terminal batch settles the row (e.g. `completed` with scores), one still running
   *  resumes polling (`evaluating`). Reads only; other runs → 409 `run.not_recheckable`. */
  recheckEvaluationRun: (runId: string) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}/recheck`, {
      method: "POST",
    }),
  /** `DELETE /api/eval/runs/{id}` — removes the ledger row of a `failed` or `stopped`
   *  run (no result to keep). Completed runs are history and answer 409
   *  `run.not_deletable`, as do active runs (stop first). An AWS batch that existed is
   *  left in place and named in the answer. Needs `eval.run`. */
  deleteEvaluationRun: (runId: string) =>
    request<{ deleted: boolean; run_id: string; status: string;
              aws_batch_left_in_place: string | null }>(
      `/api/eval/runs/${encodeURIComponent(runId)}`, { method: "DELETE" },
    ),
  /** `POST /api/eval/runs` — the same request the New Run form sends (dataset
   *  scope, evaluators mode). Needs `eval.run`; invokes the agent and starts a
   *  billable batch evaluation. */
  createEvaluationRun: (input: {
    agent_id: string;
    dataset_id: string;
    evaluators: string[];
    wait_seconds?: number;
    /** storage-mounts §8.2, see `V2RunCreate.confirm_storage` */
    confirm_storage?: boolean;
  }) =>
    request<EvaluationRunInfo>("/api/eval/runs", {
      method: "POST",
      body: JSON.stringify({ mode: "evaluators", wait_seconds: 180, ...input }),
    }),
  batchFindings: (id: string) => request<BatchFindings>(`/api/eval/runs/${encodeURIComponent(id)}/findings`),
  insightStore: () => request<InsightStore>("/api/eval/insight-store"),
  agentFindings: (id: string, cursor?: string | null) =>
    request<AgentFindingsPage>(`/api/eval/agents/${encodeURIComponent(id)}/findings${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`),
  agentFinding: (agentId: string, id: string) =>
    request<AgentFinding>(`/api/eval/agents/${encodeURIComponent(agentId)}/findings/${encodeURIComponent(id)}`),
  /** `GET /api/eval/runs/{id}` — one run's ledger row (status, scores, error). */
  getEvaluationRun: (runId: string) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}`),
  /** `GET /api/eval/runs` — newest-first page, optionally narrowed to one agent and/or
   *  one local Dataset (the NEXT STEPS run history). */
  listEvaluationRuns: (params: {
    agent_id?: string;
    dataset_id?: string;
    mode?: "evaluators" | "insights";
    limit?: number;
  }) => {
    const q = new URLSearchParams();
    if (params.agent_id) q.set("agent_id", params.agent_id);
    if (params.dataset_id) q.set("dataset_id", params.dataset_id);
    if (params.mode) q.set("mode", params.mode);
    if (params.limit) q.set("limit", String(params.limit));
    return request<{ runs: EvaluationRunInfo[]; total: number }>(`/api/eval/runs?${q.toString()}`);
  },
  /** `GET /api/eval/runs/{id}/results` — per-session scores + judge explanations
   *  of a terminal evaluators run, read on demand from the batch's results log
   *  stream (never persisted). `available=false` + `reason` when there is
   *  nothing to read yet. */
  evaluationRunResults: (runId: string) =>
    request<EvaluationRunResults>(`/api/eval/runs/${encodeURIComponent(runId)}/results`),
  /** `GET /api/eval/runs/compare-pair?a=&b=` — two finished evaluator runs side by side: how
   *  their sessions align, the per-case judge records when aligned (≤ 2 AWS reads, each
   *  side degrading alone) and the snapshots between their versions. 422
   *  `run.compare_unsupported` for an insights or still-active run. */
  compareEvaluationRuns: (a: string, b: string) => {
    const q = new URLSearchParams({ a, b });
    return request<RunCompare>(`/api/eval/runs/compare-pair?${q.toString()}`);
  },
  /** `GET /api/eval/scorecard?agent_id=` — the workspace's scored runs the viewer may
   *  see, each with its benchmark and version, plus their agents' snapshot timelines.
   *  Ledger-only; `agent_id` narrows to one agent and adds each version's diff groups. */
  evaluationScorecard: (params: { agent_id?: string } = {}) => {
    const q = new URLSearchParams();
    if (params.agent_id) q.set("agent_id", params.agent_id);
    const qs = q.toString();
    return request<EvaluationScorecard>(`/api/eval/scorecard${qs ? `?${qs}` : ""}`);
  },
  /** `POST /api/eval/runs/{id}/rerun` (201) — evaluate the run's target again, as it is
   *  now, on the run's own scope: the same local dataset, the same cloud dataset and
   *  pinned version, or the same window length, with the same evaluators. Same checks
   *  and project budget gate as `POST /runs`. 422 `run.rerun_unsupported` for chosen
   *  sessions / log streams / insights; 400 `agent.not_active`; 404 `run.not_found` /
   *  `dataset.not_found`; 409 `project.budget_exhausted`. */
  rerunEvaluationRun: (runId: string, body: { name?: string } = {}) =>
    request<EvaluationRunInfo>(`/api/eval/runs/${encodeURIComponent(runId)}/rerun`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** `GET /api/eval/runs/{id}/recommendation-inputs` — the current system prompt +
   *  tool descriptions a recommendation from this run would revise, and where they
   *  came from (a Managed Harness is read live; other agents fall back to the spec,
   *  then to operator input). */
  runRecommendationInputs: (runId: string) =>
    request<RunRecommendationInputs>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendation-inputs`,
    ),
  /** `GET /api/eval/runs/{id}/recommendations` — newest first; a non-terminal job is
   *  refreshed from GetRecommendation on every read. */
  runRecommendations: (runId: string) =>
    request<{ recommendations: RunRecommendation[] }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations`,
    ),
  /** `POST /api/eval/runs/{id}/recommendations` (201) — one StartRecommendation per
   *  kind, traces pinned to the run's batch evaluation. Needs `eval.run`; 409 for a
   *  run that is not completed, 422 for missing inputs or a categorical judge. */
  createRunRecommendations: (
    runId: string,
    input: {
      kinds: RunRecommendationKind[];
      input_source: RunRecommendationSource;
      system_prompt?: string;
      evaluator?: string;
      tools?: { name: string; description: string }[];
      /** the system-prompt generator: the AgentCore job (default) or a 3rd-party provider */
      provider?: string;
      model_id?: string;
    },
  ) =>
    request<{ recommendations: RunRecommendation[] }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations`,
      { method: "POST", body: JSON.stringify(input) },
    ),
  /** `PUT …/recommendations/{recId}/edit` — save (or with null / the unchanged text,
   *  drop) a manual revision of a completed, not yet accepted system-prompt
   *  recommendation. Ledger-only; needs `eval.run`. */
  editRunRecommendation: (runId: string, recId: string, systemPrompt: string | null) =>
    request<{ recommendation: RunRecommendation }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations/${encodeURIComponent(recId)}/edit`,
      { method: "PUT", body: JSON.stringify({ system_prompt: systemPrompt }) },
    ),
  /** `POST …/recommendations/{recId}/accept` (202) — re-publishes the run's Harness
   *  with the recommended system prompt (a NEW Harness version, DEFAULT follows it).
   *  Needs `agents.deploy`; accepted once (409 afterwards). */
  /** `systemPrompt` = the operator-reviewed text to publish (the saved revision, else
   *  the recommendation as generated, when omitted). */
  acceptRunRecommendation: (runId: string, recId: string, systemPrompt?: string) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string; recommendation: RunRecommendation }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/recommendations/${encodeURIComponent(recId)}/accept`,
      { method: "POST", body: JSON.stringify(systemPrompt === undefined ? {} : { system_prompt: systemPrompt }) },
    ),
  experimentProviders: () =>
    request<{ providers: RecommendProviderInfo[] }>("/api/experiments/providers"),
  login: (username: string, password: string) =>
    request<AuthLoginResult>("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    }),
  register: (username: string, email: string, password: string) =>
    request<RegisterResult>("/api/auth/register", {
      method: "POST",
      body: JSON.stringify({ username, email, password }),
    }),
  logout: () => request<{ ok: boolean }>("/api/auth/logout", { method: "POST" }),
  listUsers: (params: {
    q?: string;
    status?: UserStatusFilter;
    limit?: number;
    offset?: number;
  } = {}) => {
    const query = new URLSearchParams();
    if (params.q) query.set("q", params.q);
    if (params.status && params.status !== "all") query.set("status", params.status);
    if (params.limit !== undefined) query.set("limit", String(params.limit));
    if (params.offset !== undefined) query.set("offset", String(params.offset));
    const suffix = query.toString();
    return request<UserListResult>(`/api/users${suffix ? `?${suffix}` : ""}`);
  },
  userStats: () => request<UserStats>("/api/users/stats"),
  listWorkspaces: () => request<WorkspaceListResult>("/api/workspaces"),
  /** The hub's own account and role — what a spoke's trust policy must name. */
  getHubIdentity: () =>
    request<{ account_id: string; caller_arn: string; role_arn: string }>(
      "/api/workspaces/hub-identity",
    ),
  createWorkspace: (body: {
    id: string;
    name: string;
    account_id: string;
    region: string;
    /** both together, or neither: a cross-account workspace */
    role_arn?: string;
    external_id?: string;
    /** defaults to `dev` server-side */
    tier?: WorkspaceTier;
  }) =>
    request<Workspace>("/api/workspaces", { method: "POST", body: JSON.stringify(body) }),
  /** Probe an AssumeRole before registering anything; writes nothing. */
  preflightWorkspace: (body: {
    account_id: string;
    region: string;
    role_arn: string;
    external_id: string;
  }) =>
    request<WorkspacePreflightResult>("/api/workspaces/preflight", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** Rename and/or re-tier. Moving into or out of `prod` needs `confirm_tier_change`
   *  (else 409 `workspace.tier_change_unconfirmed`). */
  patchWorkspace: (
    id: string,
    body: { name?: string; tier?: WorkspaceTier; confirm_tier_change?: boolean },
  ) =>
    request<Workspace>(`/api/workspaces/${id}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteWorkspace: (id: string) =>
    request<{ deleted: boolean; workspace_id: string }>(`/api/workspaces/${id}`, {
      method: "DELETE",
    }),
  /**
   * Delete a failed or never-bootstrapped registration, ledger rows and all.
   *
   * `dryRun` runs the same guardrails and reports what would go without
   * deleting anything — the confirm dialog calls it on open, so a purge that
   * would be refused (the workspace turned READY, an agent appeared) says so
   * before the operator confirms rather than after.
   */
  getWorkspaceRoleTemplate: (id: string, opts: { refresh?: boolean } = {}) =>
    request<WorkspaceRoleTemplate>(
      `/api/workspaces/${id}/role-template${opts.refresh ? "?refresh=true" : ""}`,
    ),
  purgeWorkspace: (id: string, opts: { dryRun?: boolean } = {}) =>
    request<WorkspacePurgeResult>(
      `/api/workspaces/${id}/purge${opts.dryRun ? "?dry_run=true" : ""}`,
      { method: "POST" },
    ),
  listWorkspaceGrants: (
    id: string,
    params: {
      q?: string;
      granted?: WorkspaceGrantFilter;
      limit?: number;
      offset?: number;
    } = {},
  ) => {
    const search = new URLSearchParams();
    if (params.q) search.set("q", params.q);
    if (params.granted && params.granted !== "all") search.set("granted", params.granted);
    if (params.limit != null) search.set("limit", String(params.limit));
    if (params.offset) search.set("offset", String(params.offset));
    const query = search.toString();
    return request<WorkspaceGrants>(
      `/api/workspaces/${id}/grants${query ? `?${query}` : ""}`,
    );
  },
  /**
   * Grant or revoke a workspace for several accounts at once.
   *
   * The workspace-side bulk shape; `updateUser({workspaces})` remains the
   * per-user full replacement. Both write only the grant table.
   */
  updateWorkspaceGrants: (id: string, body: { grant?: string[]; revoke?: string[] }) =>
    request<WorkspaceGrantsResult>(`/api/workspaces/${id}/grants`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  /** The workspace's member-visibility mode (admin only; hub-global route). */
  getWorkspaceVisibility: (id: string) =>
    request<{ resource_visibility: ResourceVisibility }>(
      `/api/workspaces/${id}/settings/visibility`,
    ),
  /** Switch member visibility; takes effect on the next request, moves no data. */
  putWorkspaceVisibility: (id: string, value: ResourceVisibility) =>
    request<{ resource_visibility: ResourceVisibility }>(
      `/api/workspaces/${id}/settings/visibility`,
      { method: "PUT", body: JSON.stringify({ resource_visibility: value }) },
    ),
  bootstrapWorkspace: (id: string) =>
    request<WorkspaceBootstrapAck>(`/api/workspaces/${id}/bootstrap`, { method: "POST" }),
  /** The latest bootstrap run, so a browser that did not start it can watch. */
  getWorkspaceBootstrap: (id: string) =>
    request<{
      workspace_id: string;
      bootstrap_status: string;
      job: { id: string; status: string; stages: StageInfo[] } | null;
    }>(`/api/workspaces/${id}/bootstrap`),
  /**
   * A job of a workspace other than the current selection.
   *
   * `GET /api/jobs/{id}` is workspace-scoped and 404s across workspaces, so
   * watching a bootstrap has to name its target explicitly instead of letting
   * the global header stamp the selected one.
   */
  getWorkspaceJob: (jobId: string, workspaceId: string) =>
    request<WorkspaceBootstrapJob>(`/api/jobs/${jobId}`, {
      headers: { "X-Workspace": workspaceId },
    }),
  /** T23: logical → real resource ids for one workspace (pinned, not the selection). */
  listResourceMappings: (workspaceId: string) =>
    request<ResourceMappingList>("/api/resource-mappings", {
      headers: pinnedWorkspace(workspaceId),
    }),
  putResourceMapping: (
    workspaceId: string,
    kind: ResourceMappingKind,
    name: string,
    body: { resource_id: string; note?: string | null },
  ) =>
    request<ResourceMapping>(
      `/api/resource-mappings/${kind}/${encodeURIComponent(name)}`,
      { method: "PUT", body: JSON.stringify(body), headers: pinnedWorkspace(workspaceId) },
    ),
  deleteResourceMapping: (workspaceId: string, kind: ResourceMappingKind, name: string) =>
    request<{ deleted: boolean; key: string }>(`/api/resource-mappings/${kind}/${encodeURIComponent(name)}`, {
      method: "DELETE",
      headers: pinnedWorkspace(workspaceId),
    }),
  createUser: (body: UserCreateBody) =>
    request<ConsoleUser>("/api/users", { method: "POST", body: JSON.stringify(body) }),
  /** The signed-in account's own password; other sessions end, this one continues. */
  changePassword: (currentPassword: string, newPassword: string) =>
    request<{ ok: boolean; expires_at: number }>("/api/auth/password", {
      method: "POST",
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    }),
  updateUser: (id: string, patch: UserPatchBody) =>
    request<ConsoleUser>(`/api/users/${id}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  deleteUser: (id: string) =>
    request<{ ok: boolean }>(`/api/users/${id}`, { method: "DELETE" }),
  /** Stage a BYOC source zip; the returned upload_id goes into spec.byoc. */
  uploadByocArtifact: (file: File, pythonVersion?: ByocPythonVersion, cpuArchitecture?: CpuArchitecture) => {
    const form = new FormData();
    form.append("file", file);
    const params = new URLSearchParams();
    if (pythonVersion) params.set("python_version", pythonVersion);
    // the requirements dry-resolve targets this CPU architecture's wheels (default ARM64)
    if (cpuArchitecture && cpuArchitecture !== "ARM64") params.set("cpu_architecture", cpuArchitecture);
    const query = params.size ? `?${params.toString()}` : "";
    return requestForm<ByocUploadInfo>(`/api/agents/uploads${query}`, form);
  },
  byocImagePlatforms: (imageUri: string) =>
    request<ByocImagePlatforms>(`/api/agents/byoc/image-platforms?image_uri=${encodeURIComponent(imageUri)}`),
  getByocUpload: (uploadId: string) =>
    request<ByocUploadInfo>(`/api/agents/uploads/${encodeURIComponent(uploadId)}`),
  createAgent: (spec: AgentSpecInput) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>("/api/agents", {
      method: "POST",
      body: JSON.stringify(spec),
      headers: pinnedProject(spec.project_id),
    }),
  /** Server-filtered: the business projects the caller may create an agent in. */
  agentEligibleProjects: (permission: AgentCreatePermission = "agents.deploy") =>
    request<EligibleAgentProjects>(
      `/api/agents/eligible-projects?permission=${encodeURIComponent(permission)}`,
    ),
  /** Admin: may new agents be filed under a workspace `default` project? */
  agentProjectSettings: () => request<AgentProjectSettings>("/api/settings/agent-projects"),
  /** Admin: set the console override (`null` clears it: back to env / yaml / default). */
  setAgentProjectSettings: (allowDefaultProject: boolean | null) =>
    request<AgentProjectSettings>("/api/settings/agent-projects", {
      method: "PUT",
      body: JSON.stringify({ allow_default_project: allowDefaultProject }),
    }),
  listAgents: () => request<{ agents: AgentInfo[] }>("/api/agents"),
  /** T10: the wizard's scenario-template gallery (static, hub-global). */
  agentTemplates: () => request<{ templates: AgentTemplateInfo[] }>("/api/agent-templates"),
  refundWorkshop: (project: string) => request<RefundWorkshop>(
    "/api/refund-workshop", { headers: pinnedProject(project) },
  ),
  /** T12: the workspace's PII guardrail preset. */
  guardrailPreset: () => request<GuardrailInfo>("/api/governance/guardrail"),
  provisionGuardrail: () =>
    request<GuardrailInfo>("/api/governance/guardrail", { method: "POST" }),
  /**
   * System presets. Every call takes the workspace the caller is DISPLAYING and
   * pins it as the request's `X-Workspace` header, so a read or save from this
   * surface can never follow the shared localStorage selection into a workspace
   * another tab switched to meanwhile. Omitted ⇒ the global stamp (legacy callers).
   */
  listSystemPresets: (workspaceId?: string | null) =>
    request<{ workspace_id: string; presets: SystemPresetInfo[] }>("/api/system-agents", {
      headers: pinnedWorkspace(workspaceId),
    }),
  installSystemPreset: (
    key: string,
    input: SystemPresetInstallInput = {},
    workspaceId?: string | null,
  ) =>
    request<SystemPresetInstallResult>(
      `/api/system-agents/${encodeURIComponent(key)}/install`,
      { method: "POST", body: JSON.stringify(input), headers: pinnedWorkspace(workspaceId) },
    ),
  /** SE-043: register / verify the installed preset's published Skill release as its
   * own Registry record. Administrator only; the workspace is pinned like every other
   * preset write. No body — the resource is server-selected. */
  registerSystemPresetSkill: (key: string, workspaceId?: string | null) =>
    request<SystemSkillRegistrationResult>(
      `/api/system-agents/${encodeURIComponent(key)}/skill-registration`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  /** 202: claims the row (`uninstalling`) and queues the teardown job; repeated calls
   * return the same live job, a failed teardown gets a new attempt. */
  uninstallSystemPreset: (key: string, workspaceId?: string | null) =>
    request<{
      agent: AgentInfo;
      job_id: string;
      operation: "uninstall";
      attempt: number;
      started: boolean;
      preset: SystemPresetInfo;
    }>(`/api/system-agents/${encodeURIComponent(key)}`, {
      method: "DELETE",
      headers: pinnedWorkspace(workspaceId),
    }),
  /** The managed KB catalog of ONE workspace (`GET /api/knowledge-bases`), typed and
   * pinned like the preset calls: a failure is an `ApiError` (401 raises the global
   * unauthorized event), never an empty list. */
  /** `projectId`: read in that project rather than the console's (the create wizard's
   *  picked project — a project's own Skills and KBs are what its agents may mount). */
  registryAttachables: (projectId?: string | null) =>
    request<RegistryAttachables>("/api/registry/attachables", { headers: pinnedProject(projectId) }),
  listAttachableKnowledgeBases: (workspaceId?: string | null, projectId?: string | null) =>
    request<{ items: AttachableKnowledgeBase[] }>("/api/knowledge-bases", {
      headers: { ...pinnedWorkspace(workspaceId), ...pinnedProject(projectId) },
    }),
  createKnowledgeBase: (
    input: { name: string; description: string; source: KBSourceBody }, workspaceId: string,
  ) => request<KnowledgeBaseDetail>("/api/knowledge-bases", {
    method: "POST", body: JSON.stringify(input), headers: pinnedWorkspace(workspaceId),
  }),
  getKnowledgeBase: (id: string, workspaceId: string) =>
    request<KnowledgeBaseDetail>(`/api/knowledge-bases/${encodeURIComponent(id)}`, {
      headers: pinnedWorkspace(workspaceId),
    }),
  uploadKnowledgeBaseFiles: (id: string, files: File[], workspaceId: string) => {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    return requestForm<{ keys: string[] }>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/files`, form, workspaceId,
    );
  },
  syncKnowledgeBase: (id: string, sourceId: string, workspaceId: string) =>
    request<Record<string, unknown>>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/data-sources/${encodeURIComponent(sourceId)}/sync`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  addKnowledgeBaseSource: (id: string, source: KBSourceBody, workspaceId: string) =>
    request<Record<string, unknown>>(
      `/api/knowledge-bases/${encodeURIComponent(id)}/data-sources`,
      { method: "POST", body: JSON.stringify(source), headers: pinnedWorkspace(workspaceId) },
    ),
  /* ── architect assistant (SE-039) ── */
  assistantStatus: () => request<AssistantStatus>("/api/assistant/architect"),
  assistantConversations: () =>
    request<{ conversations: AssistantConversationSummary[] }>(
      "/api/assistant/architect/conversations",
    ),
  assistantCreateConversation: (title = "") =>
    request<AssistantConversationDetail>("/api/assistant/architect/conversations", {
      method: "POST",
      body: JSON.stringify({ title }),
    }),
  assistantConversation: (id: string, workspaceId?: string | null) =>
    request<AssistantConversationDetail>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}`,
      { headers: pinnedWorkspace(workspaceId) },
    ),
  /** Admin-only: open (or close) the conversation to every workspace member. */
  assistantSetSharing: (id: string, shared: boolean) =>
    request<AssistantConversationSummary>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/sharing`,
      { method: "PUT", body: JSON.stringify({ shared }) },
    ),
  /** What CLEAR would remove for a conversation (deployed Agents, evaluation-assets
   *  operations with their cloud resources, local Datasets) and what blocks it. */
  assistantConversationFootprint: (id: string) =>
    request<AssistantConversationFootprint>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/footprint`,
    ),
  /** Delete the conversation AND everything it created (fenced asset cleanup, local
   *  Datasets, deployed Agents, then the ledger rows). 409 while busy / when a cleanup
   *  stalls; 403 for a member when cloud assets or an Agent are involved. */
  assistantDeleteConversation: (id: string) =>
    request<AssistantConversationPurgeResult>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}`,
      { method: "DELETE" },
    ),
  assistantRefreshCatalog: (id: string, workspaceId?: string | null) =>
    request<{ catalog: AssistantCatalog; conversation?: AssistantConversationDetail }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/catalog`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  assistantSavePreparation: (
    id: string,
    input: {
      expected_revision: number; knowledge_bases: string[]; skills: string[];
      /** Omitted preserves prior choices; an explicit empty list clears them. */
      tools?: string[];
    },
    workspaceId: string,
  ) => request<AssistantConversationDetail>(
    `/api/assistant/architect/conversations/${encodeURIComponent(id)}/preparation`,
    { method: "PUT", body: JSON.stringify(input), headers: pinnedWorkspace(workspaceId) },
  ),
  assistantImportSkills: (
    id: string,
    input: { expected_revision: number; staging_id: string; selections: { index: number }[] },
    workspaceId: string,
  ) => request<{
    conversation: AssistantConversationDetail;
    results: { name: string; ok: boolean; key?: string; error?: string }[];
  }>(
    `/api/assistant/architect/conversations/${encodeURIComponent(id)}/preparation/skills`,
    { method: "POST", body: JSON.stringify(input), headers: pinnedWorkspace(workspaceId) },
  ),
  /** A member edit is a NEW revision that needs its own approval. */
  assistantEditProposal: (id: string, content: AssistantProposalContent) =>
    request<{ proposal: AssistantProposal }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/proposal`,
      { method: "PUT", body: JSON.stringify({ content }) },
    ),
  assistantRejectProposal: (id: string, revision: number) =>
    request<{ proposal: AssistantProposal }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/proposal/reject`,
      { method: "POST", body: JSON.stringify({ revision }) },
    ),
  /** The only executor: names the exact revision + content hash that was shown. */
  assistantApproveProposal: (id: string, revision: number, contentHash: string, projectId?: string) =>
    request<AssistantApproveResult>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/proposal/approve`,
      {
        method: "POST",
        body: JSON.stringify({
          revision,
          content_hash: contentHash,
          ...(projectId ? { project_id: projectId } : {}),
        }),
        headers: pinnedProject(projectId),
      },
    ),
  /* ── SE-047 evaluation-assets plan (private to the conversation owner) ──
     Every call pins the workspace the panel is DISPLAYING (`X-Workspace`), so a
     workspace switch in another tab can never redirect a prepare/approve/cleanup. */
  assistantEvalPlan: (id: string, workspaceId: string | null) =>
    request<AssistantEvalPlanState>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan`,
      { headers: pinnedWorkspace(workspaceId) },
    ),
  /** Draft a plan revision from one proposal revision — no resource side effects. */
  assistantEvalPlanPrepare: (id: string, revision: number, workspaceId: string | null) =>
    request<{ plan: AssistantEvalPlan } & AssistantEvalPlanState>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan/prepare`,
      { method: "POST", body: JSON.stringify({ revision }), headers: pinnedWorkspace(workspaceId) },
    ),
  /** A member edit is a NEW plan revision (draft or invalid with its errors). */
  assistantEvalPlanEdit: (
    id: string,
    content: Record<string, unknown>,
    workspaceId: string | null,
  ) =>
    request<{ plan: AssistantEvalPlan } & AssistantEvalPlanState>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan`,
      { method: "PUT", body: JSON.stringify({ content }), headers: pinnedWorkspace(workspaceId) },
    ),
  /** Admin + owner: create the assets of exactly this plan revision/hash. */
  assistantEvalPlanMaterialize: (
    id: string,
    planRevision: number,
    planHash: string,
    workspaceId: string | null,
  ) =>
    request<{ operation: AssistantEvalOperation; started: boolean }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan/materialize`,
      {
        method: "POST",
        body: JSON.stringify({
          plan_revision: planRevision,
          plan_hash: planHash,
          acknowledge_disclosure: true,
        }),
        headers: pinnedWorkspace(workspaceId),
      },
    ),
  assistantEvalOperation: (id: string, operationId: string, workspaceId: string | null) =>
    request<{ operation: AssistantEvalOperation }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan/operations/${encodeURIComponent(operationId)}`,
      { headers: pinnedWorkspace(workspaceId) },
    ),
  assistantEvalOperationRetry: (id: string, operationId: string, workspaceId: string | null) =>
    request<{ operation: AssistantEvalOperation; started: boolean }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan/operations/${encodeURIComponent(operationId)}/retry`,
      { method: "POST", headers: pinnedWorkspace(workspaceId) },
    ),
  assistantEvalOperationCleanup: (id: string, operationId: string, workspaceId: string | null) =>
    request<{ operation: AssistantEvalOperation }>(
      `/api/assistant/architect/conversations/${encodeURIComponent(id)}/evaluation-plan/operations/${encodeURIComponent(operationId)}/assets`,
      { method: "DELETE", headers: pinnedWorkspace(workspaceId) },
    ),
  listChatSessions: (agentId: string) =>
    request<{ sessions: ChatSessionInfo[] }>(`/api/chat/${encodeURIComponent(agentId)}/sessions`),
  stopChatSession: (agentId: string, sessionId: string) =>
    request<ChatSessionStopResult>(
      `/api/chat/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/stop`,
      { method: "POST" },
    ),
  discoverRuntimes: () =>
    request<RuntimeDiscoveryResponse>("/api/agents/discovery"),
  importRuntimes: (runtimeIds: string[], harnessIds: string[] = [], projectId?: string) =>
    request<RuntimeImportResult>("/api/agents/discovery/import", {
      method: "POST",
      body: JSON.stringify({
        runtime_ids: runtimeIds,
        harness_ids: harnessIds,
        ...(projectId ? { project_id: projectId } : {}),
      }),
      headers: pinnedProject(projectId),
    }),
  /** The twin is filed under `projectId` (when given) or the request's project. */
  convertAgent: (id: string, projectId?: string) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>(
      `/api/agents/${id}/convert`,
      projectId
        ? { method: "POST", body: JSON.stringify({ project_id: projectId }), headers: pinnedProject(projectId) }
        : { method: "POST" },
    ),
  /** Runtime twins converted from this agent (ledger read, newest first). */
  listAgentConversions: (id: string) =>
    request<AgentConversionsResult>(`/api/agents/${id}/conversions`),
  /** Config-bundle experiments of the workspace (summary projection). */
  listExperiments: () =>
    request<{ experiments: ExperimentSummary[] }>("/api/experiments"),
  redeployStudioAgent: (id: string, body: StudioRedeployInput, keepExternalEntry = false) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>(
      `/api/agents/${encodeURIComponent(id)}/studio-redeploy${keepExternalEntry ? "?keep_external_entry=true" : ""}`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  /** `keepExternalEntry`: an administrator's word that it stays allowed for outside callers */
  redeployAgent: (id: string, spec: AgentSpecInput, keepExternalEntry = false) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>(
      `/api/agents/${id}/redeploy${keepExternalEntry ? "?keep_external_entry=true" : ""}`,
      { method: "POST", body: JSON.stringify(spec) },
    ),
  externalEntry: (id: string) =>
    request<ExternalEntryState>(`/api/agents/${encodeURIComponent(id)}/external-entry`),
  allowExternalEntry: (id: string, seen: string, note: string) =>
    request<ExternalEntryState>(`/api/agents/${encodeURIComponent(id)}/external-entry/allow`, {
      method: "POST", body: JSON.stringify({ seen, note }),
    }),
  revokeExternalEntry: (id: string) =>
    request<ExternalEntryState>(`/api/agents/${encodeURIComponent(id)}/external-entry/revoke`, { method: "POST" }),
  /** The project's agents that had an entry for outside callers and do not answer it. */
  pausedExternalEntries: () => request<{ paused: string[] }>("/api/external-entries"),
  getOverview: () => request<OverviewInfo>("/api/overview"),
  overviewOnlineQuality: () => request<OnlineQuality>("/api/overview/online-quality"),
  overviewTtfa: () => request<TtfaInfo>("/api/overview/ttfa"),
  /** `workspaceId` pins the read like the system-preset calls (the shared editor's
   * deploy poll for a preset must follow the workspace it saved into, not another
   * tab's later selection); omitted ⇒ the global stamp. */
  getAgent: (id: string, workspaceId?: string | null) =>
    request<AgentInfo>(`/api/agents/${id}`, { headers: pinnedWorkspace(workspaceId) }),
  agentVersions: (id: string) => request<AgentVersionsInfo>(`/api/agents/${id}/versions`),
  agentPromptDrift: (id: string) =>
    request<AgentPromptDrift>(`/api/agents/${encodeURIComponent(id)}/prompt-drift`),
  /** re-publishes with the AWS prompt; `awsVersion` is the version reviewed (stale → 409) */
  adoptAgentPrompt: (id: string, awsVersion: string) =>
    request<{ job_id: string; deployment_id: string; adopted_from_version: string }>(
      `/api/agents/${encodeURIComponent(id)}/prompt-drift/adopt`,
      { method: "POST", body: JSON.stringify({ aws_version: awsVersion }) },
    ),
  agentSource: (id: string, path?: string) =>
    request<AgentSourceInfo>(
      `/api/agents/${id}/source${path ? `?path=${encodeURIComponent(path)}` : ""}`,
    ),
  agentMcp: (id: string) => request<McpServerStatus>(`/api/agents/${id}/mcp`),
  // T20/T21 — release bundles and promotions
  createReleaseBundle: (id: string, body: { snapshot_seq?: number; note?: string } = {}) =>
    request<ReleaseBundleInfo>(`/api/agents/${encodeURIComponent(id)}/release-bundles`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  agentReleaseBundles: (id: string) =>
    request<{ bundles: ReleaseBundleInfo[] }>(
      `/api/agents/${encodeURIComponent(id)}/release-bundles`,
    ),
  listPromotions: (params: { status?: string; target?: string } = {}) => {
    const query = new URLSearchParams();
    if (params.status) query.set("status", params.status);
    if (params.target) query.set("target", params.target);
    const suffix = query.toString();
    return request<{ promotions: PromotionInfo[] }>(`/api/promotions${suffix ? `?${suffix}` : ""}`);
  },
  getPromotion: (id: string) =>
    request<PromotionInfo>(`/api/promotions/${encodeURIComponent(id)}`),
  createPromotion: (body: {
    bundle_id: string;
    target_workspace_id: string;
    change_note: string;
    rollback_note: string;
  }) => request<PromotionInfo>("/api/promotions", { method: "POST", body: JSON.stringify(body) }),
  reviewPromotion: (id: string, body: { decision: "approve" | "reject"; note?: string }) =>
    request<PromotionInfo>(`/api/promotions/${encodeURIComponent(id)}/review`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  // T26/T27 — plan preview, execution, rollback
  promotionPlan: (id: string) =>
    request<PromotionPlan>(`/api/promotions/${encodeURIComponent(id)}/plan`),
  promotionExecution: (id: string) =>
    request<{ promotion: PromotionInfo; log: PromotionLogLine[] }>(
      `/api/promotions/${encodeURIComponent(id)}/execution`,
    ),
  executePromotion: (id: string) =>
    request<{ promotion: PromotionInfo; job_id: string }>(
      `/api/promotions/${encodeURIComponent(id)}/execute`,
      { method: "POST" },
    ),
  rollbackPromotion: (id: string) =>
    request<{ promotion: PromotionInfo; job_id: string }>(
      `/api/promotions/${encodeURIComponent(id)}/rollback`,
      { method: "POST" },
    ),
  // T22 — the administrator inbox
  inbox: () => request<InboxInfo>("/api/inbox"),
  // T37/T39 — fleet and governance health
  fleet: () => request<FleetReport>("/api/fleet"),
  governanceHealth: () => request<GovernanceHealth>("/api/governance/health"),
  // T38 — the template marketplace
  sharedTemplates: () =>
    request<{ templates: SharedTemplateInfo[] }>("/api/marketplace/templates"),
  publishTemplate: (body: { agent_id: string; title: string; summary?: string }) =>
    request<SharedTemplateInfo>("/api/marketplace/templates", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  useSharedTemplate: (id: string) =>
    request<SharedTemplateInfo>(`/api/marketplace/templates/${encodeURIComponent(id)}/use`, {
      method: "POST",
    }),
  unpublishTemplate: (id: string) =>
    request<{ deleted: string }>(`/api/marketplace/templates/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  // T28 — spend attribution
  /** `range`: a trailing window (1h…30d) or a UTC calendar period (today, this_week,
   *  last_week, this_month, last_month, custom + `period` dates, inclusive) */
  costs: (range: string, force = false, period?: { start: string; end: string }) =>
    request<CostReport>(
      `/api/costs?range=${encodeURIComponent(range)}${force ? "&force=true" : ""}` +
        (period ? `&start=${encodeURIComponent(period.start)}&end=${encodeURIComponent(period.end)}` : ""),
    ),
  costsMonthToDate: () =>
    request<{ workspace_id: string; est_cost_usd: number }>("/api/costs/month-to-date"),
  // T29 — alert rules
  alertRules: () =>
    request<{ rules: AlertRuleInfo[]; firing: number; kinds: AlertKind[] }>("/api/alerts"),
  createAlertRule: (body: {
    kind: AlertKind;
    name?: string;
    threshold: number;
    window?: string;
    webhook_url?: string | null;
  }) => request<AlertRuleInfo>("/api/alerts", { method: "POST", body: JSON.stringify(body) }),
  updateAlertRule: (
    id: string,
    body: { name?: string; threshold?: number; window?: string; enabled?: boolean; webhook_url?: string | null },
  ) =>
    request<AlertRuleInfo>(`/api/alerts/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  deleteAlertRule: (id: string) =>
    request<{ deleted: string }>(`/api/alerts/${encodeURIComponent(id)}`, { method: "DELETE" }),
  /** `notify: false` re-reads without delivering — what a console refresh wants. */
  evaluateAlerts: (notify = false) =>
    request<{
      rules: AlertRuleInfo[]; firing: number; unknown: number; failed: number; evaluated_at: string;
    }>(
      `/api/alerts/evaluate?notify=${notify}`,
      { method: "POST" },
    ),
  /** One page of the agent's Runtime stdout/stderr; the log group is server-derived. */
  agentRuntimeLogs: (id: string, query: string) =>
    request<RuntimeLogsPage>(`/api/agents/${encodeURIComponent(id)}/runtime-logs${query}`),
  /** The agent's spec snapshots (one per publish), newest first, without specs. */
  agentSnapshots: (id: string) =>
    request<{ snapshots: SpecSnapshotInfo[] }>(`/api/agents/${encodeURIComponent(id)}/snapshots`),
  snapshotDiff: (id: string, fromSeq: number, toSeq: number) =>
    request<SnapshotDiff>(
      `/api/agents/${encodeURIComponent(id)}/snapshots/diff?from_seq=${fromSeq}&to_seq=${toSeq}`,
    ),
  rollbackSnapshot: (id: string, seq: number, keepExternalEntry = false) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>(
      `/api/agents/${encodeURIComponent(id)}/snapshots/${seq}/rollback${keepExternalEntry ? "?keep_external_entry=true" : ""}`,
      { method: "POST" },
    ),
  /** `GET /api/agents/{id}/suggested-questions` — 3-5 starter questions (model or fallback). */
  suggestedQuestions: (id: string, lang: string) =>
    request<{ questions: string[]; source: "model" | "fallback" }>(
      `/api/agents/${encodeURIComponent(id)}/suggested-questions?lang=${encodeURIComponent(lang)}`,
    ),
  agentIdentity: (id: string) => request<AgentIdentityInfo>(`/api/agents/${id}/identity`),
  /** Switch inbound auth in place: pins `inbound_auth` on the stored spec
   * (`null` ⇒ inherit the workspace default) and re-publishes the same runtime. */
  switchInboundAuth: (id: string, inbound_auth: InboundAuth | null) =>
    request<{ agent: AgentInfo; job_id: string; deployment_id: string }>(
      `/api/agents/${id}/inbound-auth`,
      { method: "POST", body: JSON.stringify({ inbound_auth }) },
    ),
  /** The workspace's inbound-auth default (what agents inherit on deploy).
   * `workspaceId` pins the read to the workspace a detail view displays. */
  getInboundAuthDefault: (workspaceId?: string | null) =>
    request<InboundAuthDefaultResult>("/api/identity/inbound-auth/default", {
      headers: pinnedWorkspace(workspaceId),
    }),
  /** Persists the default; a JWT config is probed (discovery document GET)
   * before saving and rejected with the reason if unreachable. Deployed
   * agents keep their current authorizer until redeployed. */
  putInboundAuthDefault: (auth: InboundAuth, workspaceId?: string | null) =>
    request<InboundAuthDefaultResult>("/api/identity/inbound-auth/default", {
      method: "PUT", body: JSON.stringify(auth), headers: pinnedWorkspace(workspaceId),
    }),
  listConnections: () =>
    request<{ connections: ConnectionInfo[] }>("/api/identity/connections"),
  /** OAuth2 Connections with a derivable OIDC discovery URL (inbound JWT picker). */
  listOidcSources: (workspaceId?: string | null) =>
    request<{ sources: OidcSource[] }>("/api/identity/connections/oidc-sources", {
      headers: pinnedWorkspace(workspaceId),
    }),
  connectionTemplates: () =>
    request<{ templates: ConnectionTemplate[] }>("/api/identity/connections/templates"),
  getConnection: (kind: ConnectionKind, name: string) =>
    request<ConnectionInfo>(
      `/api/identity/connections/${kind}/${encodeURIComponent(name)}`,
    ),
  createOauth2Connection: (input: CreateOauth2ConnectionInput) =>
    request<ConnectionInfo>("/api/identity/connections/oauth2", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  createApiKeyConnection: (input: CreateApiKeyConnectionInput) =>
    request<ConnectionInfo>("/api/identity/connections/api-key", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  deleteConnection: (kind: ConnectionKind, name: string) =>
    request<{ deleted: boolean }>(
      `/api/identity/connections/${kind}/${encodeURIComponent(name)}`,
      { method: "DELETE" },
    ),
  listIdentityGatewayTargets: () =>
    request<{ gateway_id: string | null; targets: IdentityGatewayTarget[] }>(
      "/api/identity/gateway-targets",
    ),
  createIdentityGatewayTarget: (input: CreateIdentityGatewayTargetInput) =>
    request<IdentityGatewayTarget>("/api/identity/gateway-targets", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  deleteIdentityGatewayTarget: (targetId: string) =>
    request<{ deleted: boolean }>(
      `/api/identity/gateway-targets/${encodeURIComponent(targetId)}`,
      { method: "DELETE" },
    ),
  completeOauthSession: (sessionId: string) =>
    request<CompleteOauthSessionResult>("/api/identity/oauth/complete", {
      method: "POST",
      body: JSON.stringify({ session_id: sessionId }),
    }),
  listMyGrants: () => request<{ grants: UserGrantInfo[] }>("/api/identity/grants"),
  userTokenStatus: (connection: string, agentId: string) =>
    request<UserGrantState>(
      `/api/identity/grants/${encodeURIComponent(connection)}/status?agent_id=${encodeURIComponent(agentId)}`,
    ),
  revokeUserToken: (connection: string) =>
    request<{ revoked: boolean; provider: string; agents: number }>(
      `/api/identity/grants/${encodeURIComponent(connection)}`,
      { method: "DELETE" },
    ),
  getContextLayer: () => request<ContextLayerStatus>("/api/context-layer"),
  connectContextLayer: (input: ContextLayerConnectInput) =>
    request<ContextLayerStatus>("/api/context-layer", {
      method: "PUT",
      body: JSON.stringify(input),
    }),
  disconnectContextLayer: () =>
    request<{ disconnected: boolean; connection: string; console_workload: string }>(
      "/api/context-layer",
      { method: "DELETE" },
    ),
  /** `account` is an explicit choice ("demo" needs a demo account on the layer). The
   *  consent is the same for every choice: COA uses whichever session the browser holds,
   *  or asks for credentials — nothing is prefilled. */
  authorizeContextLayer: (account?: ContextLayerIdentity) =>
    request<ContextLayerAuthorizeResult>("/api/context-layer/authorize", {
      method: "POST",
      ...(account ? { body: JSON.stringify({ account }) } : {}),
    }),
  getContextLayerDemoAccount: () => request<ContextLayerDemoInfo>("/api/context-layer/demo-account"),
  revealContextLayerDemoAccount: () =>
    request<ContextLayerDemoCredentials>("/api/context-layer/demo-account/reveal", {
      method: "POST",
      cache: "no-store",
    }),
  revokeContextLayer: () =>
    request<{ revoked: boolean; provider: string; agents: number }>(
      "/api/context-layer/revoke",
      { method: "POST" },
    ),
  getContextLayerGateway: () => request<ContextLayerGatewayStatus>("/api/context-layer/gateway"),
  /** Create or repair the managed COA gateway (admin; can take minutes). COA's tools are
   *  read with the caller's own COA consent: 409 `context_layer.authorization_required` first. */
  enableContextLayerGateway: () =>
    request<ContextLayerGatewayStatus>("/api/context-layer/gateway", { method: "PUT" }),
  refreshContextLayerGatewayTools: () =>
    request<ContextLayerGatewayStatus>("/api/context-layer/gateway/refresh", { method: "POST" }),
  /** 409 `context_layer.gateway_referenced` (with `detail.referenced_by`) while an agent uses it. */
  disableContextLayerGateway: () =>
    request<{ disabled: boolean; gateway_id: string; grants_removed: number }>(
      "/api/context-layer/gateway",
      { method: "DELETE" },
    ),
  listContextLayerNamespaces: () =>
    request<{ namespaces: ContextLayerNamespace[] }>("/api/context-layer/namespaces"),
  getContextLayerNamespace: (id: string) =>
    request<{ namespace: ContextLayerNamespace }>(contextNsPath(id)),
  listContextLayerSources: (id: string) =>
    request<{ namespace_id: string; sources: ContextLayerSource[] }>(contextNsPath(id, "/sources")),
  listContextLayerMetrics: (id: string) =>
    request<{ namespace_id: string; metrics: ContextLayerMetric[] }>(contextNsPath(id, "/metrics")),
  getContextLayerOntology: (id: string) => request<ContextLayerOntologyView>(contextNsPath(id, "/ontology")),
  getContextLayerHealth: () => request<ContextLayerHealth>("/api/context-layer/health"),
  /** `POST /api/context-layer/playground` — the raw SSE response (read it with
   *  `sseEvents`). A non-2xx answer (not connected, a vault failure, a bad body)
   *  throws an `ApiError` before any stream; COA's own refusals arrive as `error`
   *  events and missing consent as one `auth_required` event. */
  contextLayerPlayground: async (body: ContextLayerPlaygroundInput, signal?: AbortSignal): Promise<Response> => {
    const path = "/api/context-layer/playground";
    const res = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
    if (!res.ok) await parseResponse<never>(path, res);
    return res;
  },
  getConsentPortal: () =>
    request<{ gateway_id: string | null; portal: ConsentPortalInfo | null }>(
      "/api/identity/consent-portal",
    ),
  createConsentPortal: (input: CreateConsentPortalInput) =>
    request<{ gateway_id: string; portal: ConsentPortalInfo }>("/api/identity/consent-portal", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  deleteConsentPortal: () =>
    request<{ deleted: boolean }>("/api/identity/consent-portal", { method: "DELETE" }),
  getJob: (id: string, workspaceId?: string | null) =>
    request<JobInfo>(`/api/jobs/${id}`, { headers: pinnedWorkspace(workspaceId) }),
  listRuntimeCanaries: () =>
    request<{ canaries: RuntimeCanaryInfo[] }>("/api/runtime-canaries"),
  getRuntimeCanary: (id: string) =>
    request<RuntimeCanaryInfo>(`/api/runtime-canaries/${id}`),
  /** Runtime agents send `candidate` (the edit to mint); a Harness sends
   *  `harness_versions` — control (an earlier version) vs treatment (the latest).
   *  Either kind may open at 50/50 with `start_stage: 1` (skip 90/10; a Runtime
   *  canary then sends half of its live platform traffic to the candidate as soon
   *  as setup finishes), and may choose its evaluators and a primary evaluator that
   *  decides the verdict. */
  createRuntimeCanary: (input: {
    agent_id: string;
    candidate?: {
      system_prompt?: string;
      tool_description_overrides?: Record<string, string>;
      code?: string;
    };
    harness_versions?: { control: string; treatment: string };
    start_stage?: 0 | 1;
    source_experiment_id?: string;
    /** 1..10 ids scored on both arms; absent ⇒ the default pair */
    online_evaluators?: string[];
    /** must be one of `online_evaluators`; absent ⇒ the aggregate verdict */
    primary_evaluator?: string;
    /** the candidate's share of live traffic writes shared-state storage (storage-mounts §8.2) */
    confirm_storage?: boolean;
  }) =>
    request<RuntimeCanaryInfo>("/api/runtime-canaries", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  runtimeCanaryAction: (
    id: string,
    input: {
      action: string;
      dataset_id?: string;
      allow_non_significant?: boolean;
    },
  ) =>
    request<{ canary: RuntimeCanaryInfo }>(`/api/runtime-canaries/${id}/action`, {
      method: "POST",
      body: JSON.stringify(input),
    }),
  // no `invokeAgent`: console chat turns go over `POST /api/chat/{id}` (lib/chat.ts
  // `streamChat`) — the sync `/invoke` sends nothing until the answer is complete, so a
  // proxy read timeout (CloudFront: 60 s) cuts a slow turn to 504
  deleteAgent: (id: string) =>
    request<{ deleted: boolean; agent_id: string; aws_resource_deleted: boolean }>(
      `/api/agents/${id}`,
      { method: "DELETE" },
    ),
  inspectSkillZip: (file: File, workspaceId?: string | null) => {
    const form = new FormData();
    form.append("file", file);
    return requestForm<{ staging_id: string; skills: InspectedSkill[] }>(
      "/api/registry/skills/inspect",
      form,
      workspaceId,
    );
  },
  inspectSkillGit: (url: string, ref?: string, subdir?: string) =>
    request<{ staging_id: string; skills: InspectedSkill[] }>("/api/registry/skills/inspect", {
      method: "POST",
      body: JSON.stringify({ source: { kind: "git", url, ref, subdir } }),
    }),
  attachSkillSources: (stagingId: string, selections: { index: number }[]) =>
    request<{ skills: AttachedSkill[] }>("/api/agent-skills/import", {
      method: "POST",
      body: JSON.stringify({ staging_id: stagingId, selections }),
    }),
  listGovernanceGateways: (force = false) =>
    request<GovernanceGatewayListResponse>(
      `/api/governance/gateways${force ? "?refresh=true" : ""}`,
    ),
  getGovernanceGateway: (gatewayId: string) =>
    request<GovernanceGatewayDetail>(governanceGatewayPath(gatewayId)),
  manageGovernanceGateway: (gatewayId: string) =>
    request<GovernanceManageResult>(`${governanceGatewayPath(gatewayId)}/manage`, {
      method: "POST",
    }),
  unmanageGovernanceGateway: (gatewayId: string) =>
    request<GovernanceManageResult>(`${governanceGatewayPath(gatewayId)}/manage`, {
      method: "DELETE",
    }),
  governanceRegistryPreview: (gatewayId: string) =>
    request<GovernanceRegistryPreview>(
      `${governanceGatewayPath(gatewayId)}/registry-preview`,
    ),
  importGovernanceRegistry: (
    gatewayId: string,
    input: GovernanceRegistryImportRequest,
  ) =>
    request<GovernanceRegistryImportResult>(
      `${governanceGatewayPath(gatewayId)}/registry-import`,
      { method: "POST", body: JSON.stringify(input) },
    ),
  retireGovernanceLegacyRecords: (
    gatewayId: string,
    input: GovernanceRetireLegacyRequest,
  ) =>
    request<{ retired: string[]; skipped: string[] }>(
      `${governanceGatewayPath(gatewayId)}/retire-legacy-records`,
      { method: "POST", body: JSON.stringify(input) },
    ),
  attachGovernanceEngine: (gatewayId: string, input: GovernanceEngineRequest) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/engine`,
      {
        method: "POST",
        body: JSON.stringify(input),
      },
    ).then((result) => result.operation),
  listGovernancePolicies: (gatewayId: string) =>
    request<GovernancePolicyListResponse>(
      `${governanceGatewayPath(gatewayId)}/policies`,
    ),
  createGovernancePolicy: (
    gatewayId: string,
    input: GovernancePolicyCreateRequest,
  ) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/policies`,
      {
        method: "POST",
        body: JSON.stringify(input),
      },
    ).then((result) => result.operation),
  updateGovernancePolicy: (
    gatewayId: string,
    policyId: string,
    input: GovernancePolicyUpdateRequest,
  ) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/policies/${encodeURIComponent(policyId)}`,
      { method: "PUT", body: JSON.stringify(input) },
    ).then((result) => result.operation),
  deleteGovernancePolicy: (
    gatewayId: string,
    policyId: string,
    input: GovernancePolicyDeleteRequest,
  ) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/policies/${encodeURIComponent(policyId)}`,
      { method: "DELETE", body: JSON.stringify(input) },
    ).then((result) => result.operation),
  promoteGovernancePolicy: (
    gatewayId: string,
    policyId: string,
    input: GovernancePolicyTransitionRequest,
  ) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/policies/${encodeURIComponent(policyId)}/promote`,
      { method: "POST", body: JSON.stringify(input) },
    ).then((result) => result.operation),
  getGovernanceGuardrails: (gatewayId: string) =>
    request<GuardrailCatalog>(`${governanceGatewayPath(gatewayId)}/guardrails`),
  validateGovernanceGuardrail: (gatewayId: string, statement: string, policyId?: string | null) =>
    request<GuardrailValidation>(`${governanceGatewayPath(gatewayId)}/guardrails/validate`, {
      method: "POST",
      body: JSON.stringify({ statement, policy_id: policyId ?? null }),
    }),
  draftGovernanceGuardrail: (gatewayId: string, input: GuardrailDraftRequest) =>
    request<{ statement: string; validation: GuardrailValidation }>(
      `${governanceGatewayPath(gatewayId)}/guardrails/draft`,
      { method: "POST", body: JSON.stringify(input) },
    ),
  putGovernanceGuardrailProvider: (gatewayId: string, providerId: string, input: GuardrailProviderRequest) =>
    request<GuardrailProviderResult>(
      `${governanceGatewayPath(gatewayId)}/guardrail-providers/${encodeURIComponent(providerId)}`,
      { method: "PUT", body: JSON.stringify(input) },
    ),
  deleteGovernanceGuardrailProvider: (
    gatewayId: string,
    providerId: string,
    input: Pick<GuardrailProviderRequest, "acknowledged_gateway_ids" | "expected_engine_updated_at">,
  ) =>
    request<GuardrailProviderResult>(
      `${governanceGatewayPath(gatewayId)}/guardrail-providers/${encodeURIComponent(providerId)}`,
      { method: "DELETE", body: JSON.stringify(input) },
    ),
  rollbackGovernancePolicy: (
    gatewayId: string,
    policyId: string,
    input: GovernancePolicyTransitionRequest,
  ) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/policies/${encodeURIComponent(policyId)}/rollback`,
      { method: "POST", body: JSON.stringify(input) },
    ).then((result) => result.operation),
  setGovernanceGatewayMode: (
    gatewayId: string,
    input: GovernanceGatewayModeRequest,
  ) =>
    request<{ operation: GovernanceOperation }>(
      `${governanceGatewayPath(gatewayId)}/mode`,
      {
        method: "POST",
        body: JSON.stringify(input),
      },
    ).then((result) => result.operation),
  startGovernanceGeneration: (
    gatewayId: string,
    input: GovernanceGenerationRequest,
  ) =>
    request<{
      operation: GovernanceOperation;
      generation_id: string;
      status: string;
    }>(`${governanceGatewayPath(gatewayId)}/generations`, {
      method: "POST",
      body: JSON.stringify(input),
    }).then((result) => ({
      id: result.generation_id,
      status: result.status,
      status_reasons: [],
      findings: null,
      assets: [],
    })),
  getGovernanceGeneration: (gatewayId: string, generationId: string) =>
    request<GovernanceGeneration>(
      `${governanceGatewayPath(gatewayId)}/generations/${encodeURIComponent(generationId)}`,
    ),
  runGovernancePolicyTest: (input: GovernancePolicyTestRequest) =>
    request<GovernancePolicyTestResult>("/api/governance/policy-test", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  governanceDecisions: (
    gatewayId: string,
    range: GovernanceEvidenceRange,
    policyId?: string,
    force = false,
  ) => {
    const query = new URLSearchParams({ range });
    if (policyId) query.set("policy_id", policyId);
    if (force) query.set("force", "true");
    return request<GovernanceDecisionResponse>(
      `${governanceGatewayPath(gatewayId)}/decisions?${query.toString()}`,
    );
  },
  listGovernanceRateLimits: (gatewayId: string) =>
    request<GovernanceRateLimitListResponse>(
      `${governanceGatewayPath(gatewayId)}/rate-limits`,
    ),
  createGovernanceRateLimit: (gatewayId: string, input: GovernanceRateLimitCreateRequest) =>
    request<GovernanceRateLimit>(`${governanceGatewayPath(gatewayId)}/rate-limits`, {
      method: "POST",
      body: JSON.stringify(input),
    }),
  updateGovernanceRateLimit: (
    gatewayId: string,
    rateLimitId: string,
    input: GovernanceRateLimitUpdateRequest,
  ) =>
    request<GovernanceRateLimit>(
      `${governanceGatewayPath(gatewayId)}/rate-limits/${encodeURIComponent(rateLimitId)}`,
      { method: "PUT", body: JSON.stringify(input) },
    ),
  deleteGovernanceRateLimit: (gatewayId: string, rateLimitId: string) =>
    request<GovernanceRateLimitDeleteResult>(
      `${governanceGatewayPath(gatewayId)}/rate-limits/${encodeURIComponent(rateLimitId)}`,
      { method: "DELETE" },
    ),
  synchronizeGovernanceTarget: (gatewayId: string, targetId: string) =>
    request<GovernanceGatewayTarget>(
      `${governanceGatewayPath(gatewayId)}/targets/${encodeURIComponent(targetId)}/synchronize`,
      { method: "POST" },
    ),
  governanceAudit: (gatewayId: string) =>
    request<GovernanceAuditResponse>(`${governanceGatewayPath(gatewayId)}/audit`),
  governanceOperation: (operationId: string) =>
    request<{ operation: GovernanceOperation }>(
      `/api/governance/operations/${encodeURIComponent(operationId)}`,
    ).then((result) => result.operation),
  governanceToolCatalog: () => request<GovernanceToolCatalog>("/api/tools"),
  runCodeInterpreterDemo: (code: string) =>
    request<CodeInterpreterDemoResult>("/api/demos/code-interpreter", {
      method: "POST",
      body: JSON.stringify({ code }),
    }),
  browserDemoOptions: () =>
    request<BrowserDemoOptions>("/api/demos/browser/options"),
  runBrowserDemo: (input: BrowserDemoRequest) =>
    request<BrowserDemoResult>("/api/demos/browser", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  stopBrowserDemo: (sessionId: string) =>
    request<{
      session_id: string;
      stopped: boolean;
      profile_saved: boolean | null;
    }>(
      `/api/demos/browser/${encodeURIComponent(sessionId)}`,
      { method: "DELETE" },
    ),
  memoryOverview: () => request<MemoryOverview>("/api/memory/overview"),
  memoryActors: (nextToken?: string | null) =>
    request<MemoryPage<MemoryActor>>(
      `/api/memory/actors${memoryQuery({ next_token: nextToken })}`,
    ),
  memorySessions: (actorId: string, nextToken?: string | null) =>
    request<MemoryPage<MemorySessionRow>>(
      `/api/memory/sessions${memoryQuery({ actor_id: actorId, next_token: nextToken })}`,
    ),
  memoryEvents: (actorId: string, sessionId: string, nextToken?: string | null) =>
    request<MemoryPage<MemoryEvent>>(
      `/api/memory/events${memoryQuery({
        actor_id: actorId,
        session_id: sessionId,
        next_token: nextToken,
      })}`,
    ),
  memoryNamespaces: (actorId: string, sessionId?: string, scope?: MemoryReadScope) =>
    request<{ items: MemoryNamespace[]; shared_error?: string }>(
      `/api/memory/namespaces${memoryQuery({ actor_id: actorId, session_id: sessionId })}`,
      { headers: { ...pinnedWorkspace(scope?.workspaceId), ...pinnedProject(scope?.projectId) } },
    ),
  memoryRecords: (
    params: { namespace?: string; actor_id?: string; strategy_id?: string; session_id?: string; record_type?: "FULL_SESSION"; source?: MemorySource },
    nextToken?: string | null,
    scope?: MemoryReadScope,
  ) =>
    request<MemoryRecordPage>(
      `/api/memory/records${memoryQuery({ ...params, next_token: nextToken })}`,
      { headers: { ...pinnedWorkspace(scope?.workspaceId), ...pinnedProject(scope?.projectId) } },
    ),
  memorySearchRecords: (input: MemorySearchInput, scope?: MemoryReadScope) =>
    request<MemoryRecordPage>("/api/memory/records/search", {
      method: "POST",
      body: JSON.stringify(input),
      headers: { ...pinnedWorkspace(scope?.workspaceId), ...pinnedProject(scope?.projectId) },
    }),
  memoryResources: (projectId?: string | null) =>
    request<MemoryResourceList>("/api/memory/resources", { headers: pinnedProject(projectId) }),
  memoryResourceCreate: (input: MemoryResourceCreateInput) =>
    request<MemoryResourceDetail>("/api/memory/resources", {
      method: "POST",
      body: JSON.stringify(input),
    }),
  memoryResource: (memoryId: string) =>
    request<MemoryResourceDetail>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}`,
    ),
  memoryResourceUpdate: (memoryId: string, input: MemoryResourceUpdateInput) =>
    request<MemoryResourceDetail>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}`,
      { method: "PUT", body: JSON.stringify(input) },
    ),
  memoryResourceDelete: (memoryId: string) =>
    request<{ deleted: boolean; id: string }>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}`,
      { method: "DELETE" },
    ),
  /** `POST /api/memory/resources/{id}/adopt` — administrator only: brings an
   *  existing account memory under this workspace's management. */
  memoryResourceAdopt: (memoryId: string) =>
    request<MemoryResourceDetail>(
      `/api/memory/resources/${encodeURIComponent(memoryId)}/adopt`,
      { method: "POST" },
    ),
  // NOTE: `GET /api/memory/extraction-jobs` exists on the backend but is not
  // surfaced in the console — the AWS list only ever returns FAILED jobs
  // (retry backlog), which reads as "nothing extracted" to an operator.
  onlineEvalReports: (configId: string) =>
    request<OnlineEvalReports>(`/api/eval/online/${encodeURIComponent(configId)}/reports`),
  onlineEvalReport: (configId: string, batchId: string) =>
    request<OnlineEvalReportDetail>(
      `/api/eval/online/${encodeURIComponent(configId)}/reports/${encodeURIComponent(batchId)}`,
    ),
  /** Starts an on-demand insights report over the config's sampled sessions
   *  in `range` (agent-owned insights configs only; queued like any run). */
  onlineEvalRunReport: (configId: string, range: OnlineEvalRange) =>
    request<OnlineEvalRunReportAck>(
      `/api/eval/online/${encodeURIComponent(configId)}/reports`,
      { method: "POST", body: JSON.stringify({ range }) },
    ),
  obsDashboard: (range: string, force = false) =>
    request<ObsDashboard>(`/api/observability/dashboard?${obsQuery(range, force)}`),
  obsTraces: (range: string, force = false) =>
    request<ObsTraces>(`/api/observability/traces?${obsQuery(range, force)}`),
  obsTrace: (traceId: string, range: string, force = false) =>
    request<ObsTraceDetail>(
      `/api/observability/traces/${encodeURIComponent(traceId)}?${obsQuery(range, force)}`,
    ),
  obsSessions: (range: string, force = false) =>
    request<ObsSessions>(`/api/observability/sessions?${obsQuery(range, force)}`),
  obsSession: (sessionId: string, range: string, force = false) =>
    request<ObsSessionDetail>(
      `/api/observability/sessions/${encodeURIComponent(sessionId)}?${obsQuery(range, force)}`,
    ),
  /** Conversation only, no span query — `agentId` attributes an unclaimed session,
   *  `since` (its first span) lets one with nothing in Memory read the agent's content logs. */
  obsSessionTranscript: (sessionId: string, agentId?: string | null, since?: string | null) => {
    const query = new URLSearchParams([...(agentId ? [["agent_id", agentId]] : []), ...(since ? [["since", since]] : [])]).toString();
    return request<ObsSessionTranscript>(
      `/api/observability/sessions/${encodeURIComponent(sessionId)}/transcript${query ? `?${query}` : ""}`,
    );
  },
  /** First input / last output of up to 20 sessions (`first` = the session list's
   *  first-span time) — one picker page per call; a read, POSTed for the body. */
  obsSessionPreviews: (sessions: { session_id: string; first: string | null }[], agentId?: string | null) =>
    request<{ previews: ObsSessionPreview[] }>("/api/observability/session-previews", {
      method: "POST",
      body: JSON.stringify({ sessions, ...(agentId ? { agent_id: agentId } : {}) }),
    }),
  obsEvaluateSession: (sessionId: string, body: ObsSessionScoreBody) =>
    request<ObsSessionScore>(
      `/api/observability/sessions/${encodeURIComponent(sessionId)}/evaluate`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  obsRefreshPrices: () =>
    request<{ prices: Record<string, unknown>; meta: Required<ObsPricesMeta> }>(
      "/api/observability/prices/refresh",
      { method: "POST" },
    ),
  skillLabTaskAssetsUpload: (files: File[]) => {
    const form = new FormData();
    for (const file of files) form.append("files", file);
    return requestForm<SkillLabTaskAssetUploadResponse>(
      "/api/skill-lab/task-assets",
      form,
    );
  },
  skillLabStatus: () => request<SkillLabStatus>("/api/skill-lab/status"),
  skillLabTasksets: () => request<SkillLabTasksetInfo[]>("/api/skill-lab/tasksets"),
  skillLabTasksetGet: (id: string, full = false) =>
    request<SkillLabTasksetDetail>(
      `/api/skill-lab/tasksets/${encodeURIComponent(id)}${full ? "?full=true" : ""}`,
    ),
  skillLabTasksetCreate: (body: SkillLabTasksetBody) =>
    request<SkillLabTasksetInfo>("/api/skill-lab/tasksets", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  /** Full replace: `tasks_by_split` must carry every split that should exist. */
  skillLabTasksetUpdate: (
    id: string,
    body: { name?: string; description?: string; tasks_by_split: Record<string, SkillLabTask[]> },
  ) =>
    request<SkillLabTasksetInfo>(`/api/skill-lab/tasksets/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  skillLabTasksetDelete: (id: string) =>
    request<{ ok: boolean }>(`/api/skill-lab/tasksets/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  skillLabJobs: (type?: "eval" | "train" | "taskgen") =>
    request<SkillLabJobInfo[]>(`/api/skill-lab/jobs${type ? `?type=${type}` : ""}`),
  skillLabJobCreate: (body: SkillLabJobBody) =>
    request<SkillLabJobInfo>("/api/skill-lab/jobs", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  skillLabJobGet: (id: string) =>
    request<SkillLabJobInfo>(`/api/skill-lab/jobs/${encodeURIComponent(id)}`),
  skillLabJobCancel: (id: string) =>
    request<SkillLabJobInfo>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/cancel`, {
      method: "POST",
    }),
  skillLabJobDelete: (id: string) =>
    request<{ ok: boolean }>(`/api/skill-lab/jobs/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  /**
   * Byte-offset tail: append `content`, then poll again with `next_offset`.
   * `eof: false` means the server capped the chunk — keep polling to catch up.
   */
  skillLabJobLog: (id: string, offset = 0) =>
    request<{ content: string; next_offset: number; eof: boolean }>(
      `/api/skill-lab/jobs/${encodeURIComponent(id)}/log?offset=${offset}`,
    ),
  skillLabJobResults: (id: string) =>
    request<SkillLabJobResults>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/results`),
  skillLabTaskgenResults: (id: string) =>
    request<SkillLabTaskgenResults>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/results`),
  /** Save a succeeded taskgen job's reviewed tasks as a NEW single-mode task set.
   *  `tasks` (optional) is the reviewed selection; omitted → every generated row. */
  skillLabTaskgenImport: (id: string, name: string, tasks?: SkillLabTaskgenRowEdit[]) =>
    request<{ job: SkillLabJobInfo; taskset: SkillLabTasksetInfo }>(
      `/api/skill-lab/jobs/${encodeURIComponent(id)}/import-taskset`,
      { method: "POST", body: JSON.stringify(tasks ? { name, tasks } : { name }) },
    ),
  /** Append a succeeded expansion job's tasks to its target task set/split.
   *  `tasks` (optional) is the reviewed selection; omitted → every generated row. */
  skillLabTaskgenApply: (id: string, tasks?: SkillLabTaskgenRowEdit[]) =>
    request<{ job: SkillLabJobInfo; taskset: SkillLabTasksetInfo }>(
      `/api/skill-lab/jobs/${encodeURIComponent(id)}/apply-expansion`,
      tasks ? { method: "POST", body: JSON.stringify({ tasks }) } : { method: "POST" },
    ),
  /** 404 `skill_lab.results_pending` until the first optimizer step lands. */
  skillLabJobTrainSummary: (id: string) =>
    request<SkillLabTrainSummary>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/train-summary`),
  skillLabJobDiff: (id: string) =>
    request<SkillLabSkillDiff>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/diff`),
  /** Train only: re-runs the same command, which continues from the last step. */
  skillLabJobResume: (id: string) =>
    request<SkillLabJobInfo>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/resume`, {
      method: "POST",
    }),
  skillLabJobPublish: (id: string, reapprove: boolean) =>
    request<SkillLabPublishResult>(`/api/skill-lab/jobs/${encodeURIComponent(id)}/publish`, {
      method: "POST",
      body: JSON.stringify({ reapprove }),
    }),
  skillLabJobArtifacts: (id: string, path = "") =>
    request<SkillLabArtifactListing>(
      `/api/skill-lab/jobs/${encodeURIComponent(id)}/artifacts?path=${encodeURIComponent(path)}`,
    ),
  /**
   * Raw artifact bytes. Fetched (not linked): an `<a href>` navigation skips the
   * `window.fetch` wrapper that stamps `X-Workspace`, so the backend would look
   * the job up in the fallback workspace and 404 for everyone whose selection is
   * not the default one.
   */
  skillLabJobArtifactRaw: async (id: string, path: string) => {
    const url = `/api/skill-lab/jobs/${encodeURIComponent(id)}/artifacts/raw?path=${encodeURIComponent(path)}`;
    const res = await fetch(url);
    if (!res.ok) return parseResponse<never>(url, res);
    return res.blob();
  },
  // ---- V2 skill-lab ----
  /** Every AGENT_SKILLS record of the workspace, any status (a DRAFT skill is
   *  exactly what someone wants to evaluate or optimize). */
  v2SkillLabSkillRecords: () =>
    request<{ records: RegistryRecordOut[] }>("/api/registry/records?type=AGENT_SKILLS"),
  v2SkillLabRecord: (recordId: string) =>
    request<RegistryRecordOut>(`/api/registry/records/${encodeURIComponent(recordId)}`),
  // ---- end V2 skill-lab ----
  /* ── console V2 evaluation module ── */
  v2Datasets: () => request<{ datasets: V2Dataset[] }>("/api/eval/datasets"),
  v2CreateDataset: (body: V2DatasetCreate) =>
    request<V2Dataset>("/api/eval/datasets", { method: "POST", body: JSON.stringify(body) }),
  v2UpdateDataset: (id: string, body: V2DatasetUpdate) =>
    request<V2Dataset>(`/api/eval/datasets/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  v2DeleteDataset: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/datasets/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  v2DatasetFromSessions: (body: V2FromSessionsBody) =>
    request<V2FromSessionsResult>("/api/eval/datasets/from-sessions", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  v2Pipelines: () => request<{ pipelines: V2Pipeline[] }>("/api/eval/pipelines"),
  v2PreviewPipelineLogs: (source: V2PipelineSource) =>
    request<V2LogsPreview>("/api/eval/pipelines/preview-logs", { method: "POST", body: JSON.stringify({ source }) }),
  v2Pipeline: (id: string) =>
    request<V2Pipeline>(`/api/eval/pipelines/${encodeURIComponent(id)}`),
  v2CreatePipeline: (body: V2PipelineBody) =>
    request<V2Pipeline>("/api/eval/pipelines", { method: "POST", body: JSON.stringify(body) }),
  v2UpdatePipeline: (id: string, body: V2PipelineBody) =>
    request<V2Pipeline>(`/api/eval/pipelines/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  v2DeletePipeline: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/pipelines/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  v2RunPipeline: (id: string) =>
    request<V2Pipeline>(`/api/eval/pipelines/${encodeURIComponent(id)}/run`, { method: "POST" }),
  v2Evaluators: () => request<EvaluatorCatalog>("/api/eval/evaluators"),
  v2Evaluator: (id: string) =>
    request<EvaluatorDetail>(`/api/eval/evaluators/${encodeURIComponent(id)}`),
  v2CreateEvaluator: (body: EvaluatorCreateBody) =>
    request<{ evaluator_id: string; arn: string; model_fallback?: JudgeModelFallback | null }>(
      "/api/eval/evaluators",
      {
        method: "POST",
        body: JSON.stringify(body),
      },
    ),
  v2UpdateEvaluator: (id: string, body: EvaluatorUpdateBody) =>
    request<EvaluatorDetail & { model_fallback?: JudgeModelFallback | null }>(`/api/eval/evaluators/${encodeURIComponent(id)}`, {
      method: "PUT",
      body: JSON.stringify(body),
    }),
  v2DeleteEvaluator: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/evaluators/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  v2AgentLogStreams: (agentId: string, hours: number, q?: string) =>
    request<V2LogStreams>(
      `/api/eval/agents/${encodeURIComponent(agentId)}/log-streams?${new URLSearchParams({ hours: String(hours), ...(q ? { q } : {}) })}`,
    ),
  v2LogServices: (hours: number, logGroups: string[] = []) =>
    request<{ services: V2LogService[]; log_groups: string[]; hours: number }>(
      `/api/eval/log-services?${new URLSearchParams([["hours", String(hours)], ...logGroups.map((g) => ["log_group", g])])}`,
    ),
  v2LogGroups: (q?: string) =>
    request<{ log_groups: V2LogGroup[]; truncated: boolean }>(`/api/eval/log-groups${q ? `?${new URLSearchParams({ q })}` : ""}`),
  v2LogSessions: (serviceName: string, logGroups: string[], hours: number, q?: string) =>
    request<V2LogStreams>(
      `/api/eval/log-sessions?${new URLSearchParams([
        ["service_name", serviceName],
        ["hours", String(hours)],
        ...logGroups.map((g) => ["log_group", g]),
        ...(q ? [["q", q]] : []),
      ])}`,
    ),
  v2CreateRun: (body: V2RunCreate) =>
    request<EvaluationRunInfo>("/api/eval/runs", {
      method: "POST",
      body: JSON.stringify({ mode: "evaluators", wait_seconds: 180, ...body }),
    }),
  v2OnlineConfigs: () =>
    request<{ configs: OnlineEvalConfigRow[]; total: number }>("/api/eval/online"),
  v2OnlineConfig: (id: string) =>
    request<OnlineEvalConfigRow>(`/api/eval/online/${encodeURIComponent(id)}`),
  v2CreateOnlineConfig: (body: OnlineEvalConfigCreate) =>
    request<OnlineEvalConfigRow>("/api/eval/online", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  v2OnlineAction: (id: string, action: "pause" | "resume") =>
    request<OnlineEvalConfigRow>(`/api/eval/online/${encodeURIComponent(id)}/${action}`, {
      method: "POST",
    }),
  v2DeleteOnlineConfig: (id: string) =>
    request<{ deleted: boolean }>(`/api/eval/online/${encodeURIComponent(id)}`, {
      method: "DELETE",
    }),
  /** Only changed fields travel; the backend merges them into the stored rule. */
  v2UpdateOnlineConfig: (id: string, body: OnlineEvalConfigPatch) =>
    request<OnlineEvalConfigRow>(`/api/eval/online/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  /** Full experiment rows (artifacts included) — `listExperiments` is the summary. */
  v2Experiments: () => request<{ experiments: ExperimentInfo[] }>("/api/experiments"),
  v2Experiment: (id: string) => request<ExperimentInfo>(`/api/experiments/${encodeURIComponent(id)}`),
  v2ExperimentReadiness: (agentId: string, lookbackHours: number, force = false) =>
    request<ExperimentReadiness>(
      `/api/experiments/readiness?${new URLSearchParams({
        agent_id: agentId,
        lookback_hours: String(lookbackHours),
        ...(force ? { force: "true" } : {}),
      }).toString()}`,
    ),
  v2CreateExperiment: (agentId: string, lookbackHours: number) =>
    request<ExperimentInfo>("/api/experiments", {
      method: "POST",
      body: JSON.stringify({ agent_id: agentId, lookback_hours: lookbackHours }),
    }),
  /** One stage action (`recommend`, `accept`, `bundles`, `gateway`, `abtest`,
   *  `traffic`, `verdict`, `promote`, `cleanup`) with its stage-specific fields. */
  v2ExperimentAction: (id: string, action: string, extra: Record<string, unknown> = {}) =>
    request<{ experiment: ExperimentInfo }>(`/api/experiments/${encodeURIComponent(id)}/action`, {
      method: "POST",
      body: JSON.stringify({ action, ...extra }),
    }),
  v2OnlineResults: (id: string, range: V2Range) =>
    request<OnlineEvalResults>(
      `/api/eval/online/${encodeURIComponent(id)}/results?range=${encodeURIComponent(range)}`,
    ),
};

// ---- V2 chat ----

/** `GET /api/chat/{agent_id}/memory?session_id=` — the session's memory rail. */
export interface ChatMemorySummary {
  event_count: number;
  records: { namespace: string; text: string }[];
  /** Compound `<agent_id>__<human>` partition the summary was read from — the
   *  id the Memory console keys on, so a deep link needs it verbatim. */
  actor_id?: string;
}

export interface ChatTraceSpan {
  name: string;
  category: "model" | "tool" | "memory" | "policy" | "runtime" | "other";
  start_ms: number;
  duration_ms: number | null;
}

/** One file of a session's output folder (`GET /api/chat/{agent}/sessions/{sid}/files`). */
export interface SessionFile {
  /** path relative to the session folder */
  key_rel: string;
  size: number;
  last_modified: string | null;
}

export interface SessionFiles {
  /** false: the agent has no session output folder */
  enabled: boolean;
  files: SessionFile[];
  /** more than 1000 files — only the newest are listed */
  truncated: boolean;
  retention_days: number;
  mount_path?: string | null;
}

/** `GET /api/traces/{session_id}` — aws/spans for one session. */
export interface ChatTraceInfo {
  span_count: number;
  spans: ChatTraceSpan[];
  cloudwatch_url: string;
}

/** One row of `GET /api/apikeys`; `key` is present only on the create response. */
export interface ApiKeyInfo {
  id: string;
  name: string;
  prefix: string;
  enabled: boolean;
  created_at?: string | null;
  /** `users.id` of the minting account; null for the config admin and legacy keys. */
  created_by?: string | null;
  /** Display name at mint time; null only on legacy keys (creator unknown). */
  created_by_name?: string | null;
  /** Last admitted /v1 call, stamped at most once a minute (`use_count` is exact). */
  last_used_at?: string | null;
  /** Why the creator may no longer hold this key (it cannot be re-enabled), or null. */
  creator_offboarded?: "deleted" | "disabled" | "expired" | "no_workspace_grant" | null;
  key?: string;
  /** T16: empty = every agent in the workspace */
  agent_ids?: string[];
  expires_at?: string | null;
  expired?: boolean;
  rate_per_minute?: number | null;
  use_count?: number;
}

export interface ApiKeyOptions {
  agent_ids?: string[] | null;
  expires_at?: string | null;
  rate_per_minute?: number | null;
}

export interface ApiKeyUsage {
  key_id: string;
  total: number;
  last_used_at: string | null;
  days: { day: string; count: number }[];
}

export const chatApi = {
  history: (agentId: string, sessionId: string) =>
    request<{ messages: ChatHistoryMessage[] }>(
      `/api/chat/${encodeURIComponent(agentId)}/history?session_id=${encodeURIComponent(sessionId)}`,
    ),
  memory: (agentId: string, sessionId: string) =>
    request<ChatMemorySummary>(
      `/api/chat/${encodeURIComponent(agentId)}/memory?session_id=${encodeURIComponent(sessionId)}`,
    ),
  trace: (sessionId: string) =>
    request<ChatTraceInfo>(`/api/traces/${encodeURIComponent(sessionId)}`),
  /** the files the agent wrote to this session's output folder (the session's user or an admin) */
  files: (agentId: string, sessionId: string) =>
    request<SessionFiles>(
      `/api/chat/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/files`,
    ),
  /** a five-minute presigned download URL for one file (`path` is relative to the folder) */
  fileUrl: (agentId: string, sessionId: string, path: string) =>
    request<{ url: string; name: string; expires_in: number }>(
      `/api/chat/${encodeURIComponent(agentId)}/sessions/${encodeURIComponent(sessionId)}/files/download?path=${encodeURIComponent(path)}`,
    ),
  apiKeys: () => request<{ keys: ApiKeyInfo[] }>("/api/apikeys"),
  createApiKey: (name: string, options: ApiKeyOptions = {}) =>
    request<ApiKeyInfo>("/api/apikeys", { method: "POST", body: JSON.stringify({ name, ...options }) }),
  updateApiKey: (id: string, patch: ApiKeyOptions & { name?: string }) =>
    request<ApiKeyInfo>(`/api/apikeys/${encodeURIComponent(id)}`, {
      method: "PATCH",
      body: JSON.stringify(patch),
    }),
  apiKeyUsage: (id: string, days = 14) =>
    request<ApiKeyUsage>(`/api/apikeys/${encodeURIComponent(id)}/usage?days=${days}`),
  setApiKeyEnabled: (id: string, enabled: boolean) =>
    request<ApiKeyInfo>(`/api/apikeys/${encodeURIComponent(id)}/${enabled ? "enable" : "disable"}`, {
      method: "POST",
    }),
  /** `POST /api/chat/{agent_id}` — returns the raw SSE response (read it with
   *  `sseEvents`); a non-2xx answer throws with the localized envelope message.
   *  `signal` aborts the request and the stream (the console's Stop button). */
  stream: async (agentId: string, body: ChatRequest, signal?: AbortSignal): Promise<Response> => {
    const res = await fetch(`/api/chat/${encodeURIComponent(agentId)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      signal,
    });
    if (!res.ok) throw new Error(await responseMessage(res));
    return res;
  },
};

// ---- share links (T13/T14) and thumbs feedback (T15) ----
export type FeedbackVerdict = "up" | "down";

export interface ShareLinkInfo {
  id: string;
  kind: string;
  agent_id: string;
  label: string;
  prefix: string;
  state: "active" | "revoked" | "disabled" | "expired";
  created_by: string;
  expires_at: string | null;
  revoked_at: string | null;
  last_used_at: string | null;
  use_count: number;
  created_at: string | null;
  /** T30: present on Slack / Feishu links. Names which secrets are set, never a value. */
  channel?: {
    platform: ChannelPlatform;
    config: Record<string, string>;
    secrets_set: string[];
    /** Feishu: why groups get no answer. `code` is the platform's own error number. */
    problem?: ChannelProblem;
  };
}

export interface ChannelProblem {
  reason: "credentials" | "no_bot" | "unreachable";
  code?: number;
}

export type ChannelPlatform = "slack" | "feishu";

/** Creation answer: the raw `token` (and its URL) is shown exactly once. */
export interface ShareLinkCreated extends ShareLinkInfo {
  token: string;
  path: string;
  url: string;
  /** T30: chat links only - the chromeless page URL and its copy-ready `<iframe>`. */
  embed_url?: string;
  embed_snippet?: string;
}

export interface FeedbackItem {
  id: string;
  agent_id: string;
  agent_name: string;
  session_id: string;
  message_id: number;
  verdict: FeedbackVerdict;
  comment: string | null;
  actor: string;
  source: "console" | "share" | "review";
  /** T34: the answer a reviewer says it should have been */
  correction?: string | null;
  question: string;
  answer: string;
  created_at: string | null;
  updated_at: string | null;
}

export interface FeedbackList {
  counts: Record<FeedbackVerdict, number>;
  items: FeedbackItem[];
  /** distinct sessions with a thumbs-down, newest first — the input of
   *  `POST /api/eval/datasets/from-sessions` */
  down_session_ids: string[];
}

export const shareLinkApi = {
  list: (agentId: string) =>
    request<{ links: ShareLinkInfo[] }>(`/api/agents/${encodeURIComponent(agentId)}/share-links`),
  create: (agentId: string, body: { label?: string; expires_in_days?: number | null }) =>
    request<ShareLinkCreated>(`/api/agents/${encodeURIComponent(agentId)}/share-links`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  revoke: (linkId: string) =>
    request<ShareLinkInfo>(`/api/share-links/${encodeURIComponent(linkId)}/revoke`, {
      method: "POST",
    }),
  /** T30: connect the agent to Slack / Feishu. Credentials go up once and never come back. */
  createChannel: (
    agentId: string,
    body: {
      platform: ChannelPlatform;
      label?: string;
      expires_in_days?: number | null;
      credentials: Record<string, string>;
    },
  ) =>
    request<ShareLinkCreated>(`/api/agents/${encodeURIComponent(agentId)}/channel-links`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
};

// ---- T32: environment comparison and drift ----

export interface EnvironmentRow {
  workspace: { id: string; name: string; tier: string; region: string; status: string };
  current: boolean;
  present: boolean;
  vs_reference: "reference" | "same" | "differs" | "absent";
  agent: {
    id: string;
    status: string;
    method: string;
    version: string | null;
    spec_digest: string;
    image_digest: string | null;
    last_deploy: {
      status: string;
      started_at: string | null;
      ended_at: string | null;
      image_digest: string | null;
    } | null;
    updated_at: string | null;
  } | null;
}

export interface EnvironmentComparison {
  agent: string;
  environments: EnvironmentRow[];
  reference_workspace: string | null;
  summary: { present: number; distinct_spec_digests: number; aligned: boolean };
}

export type DriftState = "in_sync" | "drift" | "unknown";

export interface DriftAgent {
  agent_id: string;
  name: string;
  method: string;
  state: DriftState;
  findings: { code: string; expected: string | null; observed: string | null }[];
  reason: string | null;
}

export interface DriftReport {
  workspace_id: string;
  state: DriftState;
  checked: number;
  counts: Record<DriftState, number>;
  truncated: boolean;
  agents: DriftAgent[];
}

export const environmentApi = {
  compare: (agent: string) =>
    request<EnvironmentComparison>(
      `/api/environments/compare?${new URLSearchParams({ agent }).toString()}`,
    ),
  drift: () => request<DriftReport>("/api/environments/drift"),
};

export const feedbackApi = {
  /** `verdict: "none"` withdraws the caller's earlier verdict. */
  rate: (
    agentId: string,
    body: { session_id: string; message_id: number; verdict: FeedbackVerdict | "none"; comment?: string },
  ) =>
    request<{ message_id: number; verdict: FeedbackVerdict | null }>(
      `/api/chat/${encodeURIComponent(agentId)}/feedback`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  list: (params: { verdict?: FeedbackVerdict; agent_id?: string; limit?: number } = {}) => {
    const q = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) if (value != null) q.set(key, String(value));
    const qs = q.toString();
    return request<FeedbackList>(`/api/feedback${qs ? `?${qs}` : ""}`);
  },
};

// ---- business self-service: intents, review, curated answers, issue box (T33-T36) ----
export interface IntentSession {
  session_id: string;
  agent_id: string;
  message_id: number | null;
  question: string;
  answer: string;
  status: "down" | "unanswered" | "up" | "ok";
}

export interface IntentCluster {
  id: string;
  label: string;
  volume: number;
  thumbs_down: number;
  rated: number;
  /** null when nobody rated a session of the cluster */
  down_rate: number | null;
  unanswered: number;
  sessions: IntentSession[];
}

export interface IntentView {
  /** `model` = one Bedrock grouping call; `fallback` = mechanical grouping */
  source: "model" | "fallback";
  sessions_considered: number;
  clusters: IntentCluster[];
  unanswered: (IntentSession & { cluster: string | null })[];
  generated_at?: string;
}

export interface AnswerRuleInfo {
  id: string;
  agent_id: string;
  position: number;
  name: string;
  match: "exact" | "contains";
  pattern: string;
  answer: string;
  enabled: boolean;
  created_by: string;
  updated_by: string;
  source_issue_id: string | null;
  hit_count: number;
  last_hit_at: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface AnswerRuleList {
  agent_id: string;
  enabled: boolean;
  rules: AnswerRuleInfo[];
  limit: number;
}

export interface AnswerRuleBody {
  name?: string;
  match: "exact" | "contains";
  pattern: string;
  answer: string;
  enabled?: boolean;
  issue_id?: string;
}

export type IssueStatus = "open" | "fixed" | "wont_fix";
export type IssueFixAction = "rule" | "kb" | "dataset";

export interface IssueInfo {
  id: string;
  agent_id: string;
  agent_name: string;
  kind: "thumbs_down" | "unanswered" | "review" | "manual";
  status: IssueStatus;
  session_id: string;
  message_id: number | null;
  question: string;
  answer: string;
  comment: string | null;
  correction: string | null;
  opened_by: string;
  resolved_by: string | null;
  resolution_note: string | null;
  resolved_at: string | null;
  hours_to_close: number | null;
  fixes: { action: IssueFixAction; ref: string | null; by: string; at: string; note?: string }[];
  history: { status: IssueStatus; by: string; at: string; note?: string }[];
  created_at: string | null;
  updated_at: string | null;
}

export interface IssueDetail extends IssueInfo {
  transcript: { id: number; role: string; text: string; answered_by: string | null; flagged: boolean }[];
}

export interface IssueSummary {
  open: number;
  fixed: number;
  wont_fix: number;
  total: number;
  median_hours_to_close: number | null;
  oldest_open_hours: number | null;
}

export const intentApi = {
  view: (params: { agent_id?: string; days: number; lang: string; refresh?: boolean }) => {
    const q = new URLSearchParams({ days: String(params.days), lang: params.lang });
    if (params.agent_id) q.set("agent_id", params.agent_id);
    if (params.refresh) q.set("refresh", "true");
    return request<IntentView>(`/api/intents?${q.toString()}`);
  },
};

const rulesPath = (agentId: string, rest = "") => `/api/agents/${encodeURIComponent(agentId)}/rules${rest}`;

export const ruleApi = {
  list: (agentId: string) => request<AnswerRuleList>(rulesPath(agentId)),
  create: (agentId: string, body: AnswerRuleBody) =>
    request<AnswerRuleInfo>(rulesPath(agentId), { method: "POST", body: JSON.stringify(body) }),
  update: (agentId: string, ruleId: string, body: Partial<AnswerRuleBody>) =>
    request<AnswerRuleInfo>(rulesPath(agentId, `/${encodeURIComponent(ruleId)}`), {
      method: "PATCH",
      body: JSON.stringify(body),
    }),
  remove: (agentId: string, ruleId: string) =>
    request<{ deleted: boolean }>(rulesPath(agentId, `/${encodeURIComponent(ruleId)}`), {
      method: "DELETE",
    }),
  reorder: (agentId: string, ids: string[]) =>
    request<AnswerRuleList>(`/api/agents/${encodeURIComponent(agentId)}/rules-order`, {
      method: "PUT",
      body: JSON.stringify({ ids }),
    }),
  setEnabled: (agentId: string, enabled: boolean) =>
    request<AnswerRuleList>(`/api/agents/${encodeURIComponent(agentId)}/rules-enabled`, {
      method: "PUT",
      body: JSON.stringify({ enabled }),
    }),
  test: (agentId: string, question: string) =>
    request<{ agent_enabled: boolean; matched: boolean; rule: AnswerRuleInfo | null }>(
      rulesPath(agentId, "/test"),
      { method: "POST", body: JSON.stringify({ question }) },
    ),
};

export const issueApi = {
  list: (params: { status?: IssueStatus; agent_id?: string } = {}) => {
    const q = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) if (value) q.set(key, value);
    const qs = q.toString();
    return request<{ items: IssueInfo[]; summary: IssueSummary }>(`/api/issues${qs ? `?${qs}` : ""}`);
  },
  sync: () => request<{ opened: number }>("/api/issues/sync", { method: "POST" }),
  open: (body: { agent_id: string; session_id: string; message_id: number; kind?: "unanswered" | "manual" }) =>
    request<IssueInfo>("/api/issues", { method: "POST", body: JSON.stringify(body) }),
  get: (id: string) => request<IssueDetail>(`/api/issues/${encodeURIComponent(id)}`),
  resolve: (id: string, status: "fixed" | "wont_fix", note?: string) =>
    request<IssueInfo>(`/api/issues/${encodeURIComponent(id)}/resolve`, {
      method: "POST",
      body: JSON.stringify({ status, note }),
    }),
  reopen: (id: string, note?: string) =>
    request<IssueInfo>(`/api/issues/${encodeURIComponent(id)}/reopen`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  recordFix: (id: string, body: { action: IssueFixAction; ref?: string | null; note?: string }) =>
    request<IssueInfo>(`/api/issues/${encodeURIComponent(id)}/fixes`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
};

export const reviewLinkApi = {
  list: (agentId: string) =>
    request<{ links: ShareLinkInfo[] }>(`/api/agents/${encodeURIComponent(agentId)}/review-links`),
  create: (agentId: string, body: { label?: string; expires_in_days?: number | null }) =>
    request<ShareLinkCreated>(`/api/agents/${encodeURIComponent(agentId)}/review-links`, {
      method: "POST",
      body: JSON.stringify(body),
    }),
};

// ---- V2 knowledge bases ----
/* Typed wrappers for the managed-KB endpoints the V2 page binds to (the classic
 * page still fetches by path). A failure is an `ApiError`; a DELETE blocked by
 * mounted agents is `code === "kb.has_attached_agents"` with `detail.agents`. */
function kbPath(id: string, rest = ""): string {
  return `/api/knowledge-bases/${encodeURIComponent(id)}${rest}`;
}

export const v2KnowledgeApi = {
  list: () =>
    request<{ items: import("./knowledgeBases").KnowledgeBaseSummary[] }>("/api/knowledge-bases"),
  /** `projectId` on get / create / uploadFiles / sync: work in that project rather than
   *  the console's (the create wizard's inline KB, filed with the agent's project). */
  get: (id: string, projectId?: string | null) =>
    request<import("./knowledgeBases").KnowledgeBaseDetail>(kbPath(id), { headers: pinnedProject(projectId) }),
  /** 202 — the KB comes back while still CREATING; the backend finishes the data source. */
  create: (
    body: { name: string; description: string; source: import("./knowledgeBases").KBSourceBody },
    projectId?: string | null,
  ) =>
    request<import("./knowledgeBases").KnowledgeBaseDetail>("/api/knowledge-bases", {
      method: "POST",
      body: JSON.stringify(body),
      headers: pinnedProject(projectId),
    }),
  updateDescription: (id: string, description: string) =>
    request<Record<string, unknown>>(kbPath(id), {
      method: "PATCH",
      body: JSON.stringify({ description }),
    }),
  /** 409 `kb.delete_conflict` while the KB is CREATING; `files_removed` counts the
   *  uploaded objects purged from its artifacts-bucket prefix. */
  remove: (id: string, force: boolean) =>
    request<{ deleted: boolean; kb_id: string; files_removed?: number }>(`${kbPath(id)}?force=${force}`, { method: "DELETE" }),
  uploadFiles: (id: string, files: File[], projectId?: string | null) => {
    const form = new FormData();
    for (const f of files) form.append("files", f);
    return requestForm<{ keys: string[] }>(kbPath(id, "/files"), form, null, projectId);
  },
  /** Idempotent server-side for `upload` mode (repairs a KB left without its source). */
  addSource: (id: string, source: import("./knowledgeBases").KBSourceBody) =>
    request<Record<string, unknown>>(kbPath(id, "/data-sources"), {
      method: "POST",
      body: JSON.stringify(source),
    }),
  removeSource: (id: string, dsId: string) =>
    request<Record<string, unknown>>(kbPath(id, `/data-sources/${encodeURIComponent(dsId)}`), {
      method: "DELETE",
    }),
  sync: (id: string, dsId: string, projectId?: string | null) =>
    request<Record<string, unknown>>(kbPath(id, `/data-sources/${encodeURIComponent(dsId)}/sync`), {
      method: "POST",
      headers: pinnedProject(projectId),
    }),
  /** One token page of `ListKnowledgeBaseDocuments` (page_size 1–100). */
  documents: (id: string, dsId: string, pageSize: number, token: string | null) => {
    const qs = new URLSearchParams({ page_size: String(pageSize) });
    if (token) qs.set("token", token);
    return request<import("./knowledgeBases").KBDocumentPage>(
      kbPath(id, `/data-sources/${encodeURIComponent(dsId)}/documents?${qs.toString()}`),
    );
  },
  query: (id: string, text: string, numberOfResults: number) =>
    request<{ results: import("./knowledgeBases").QueryResultItem[] }>(kbPath(id, "/query"), {
      method: "POST",
      body: JSON.stringify({ text, number_of_results: numberOfResults }),
    }),
  /** A presigned GET (≈5 min) for a document a retrieval result cites, by its S3
   *  address; `404 kb.source_not_found` when no visible KB's data source holds it. */
  sourceLink: (uri: string) =>
    request<KbSourceLink>(`/api/knowledge-bases/source?uri=${encodeURIComponent(uri)}`),
};

// ---- Agent-DLC: criteria, golden sets, calibration, the gate, watch ----
/* Wire types live in `./dlc`. One client object per the module convention; the
 * gate and sign routes are prod-protected server-side, so a 409/403 here is the
 * answer, not a bug to work around. */
import type {
  AdmissionCandidate,
  AdmissionQueue,
  Agreement,
  AnnotationLink,
  AnnotationTask,
  AuditEntry,
  CalibrationHistory,
  CalibrationRecord,
  CaseTier,
  CostEstimate,
  CriteriaDiff,
  CriteriaSet,
  CriteriaSetPayload,
  CriterionInput,
  GateResponse,
  GoldenItem,
  GoldenSet,
  ReleaseRecord,
  ReleaseState,
  RunComparison,
  RunCriteria,
  Scorecard,
  Waiver,
  WatchView,
  WritableSplit,
} from "./dlc";

const dlcSet = (lineageId: string, rest = ""): string =>
  `/api/criteria-sets/${encodeURIComponent(lineageId)}${rest}`;
const dlcGolden = (datasetId: string, rest = ""): string =>
  `/api/golden-sets/${encodeURIComponent(datasetId)}${rest}`;
const dlcTask = (taskId: string, rest = ""): string =>
  `/api/annotation-tasks/${encodeURIComponent(taskId)}${rest}`;
const dlcAgent = (agentId: string, rest = ""): string =>
  `/api/agents/${encodeURIComponent(agentId)}${rest}`;

/** What goes with a move of `live` (`lib/releaseMove.ts`). */
export interface ReleaseMoveSent {
  request_id: string;
  expect_version: string | null;
  /** an administrator's word that it stays allowed for outside callers */
  keep_external_entry?: boolean;
}

export const dlcApi = {
  /* criteria sets */
  listSets: (params?: { kind?: "template" | "agent"; agentId?: string }) => {
    const qs = new URLSearchParams();
    if (params?.kind) qs.set("kind", params.kind);
    if (params?.agentId) qs.set("agent_id", params.agentId);
    const q = qs.toString();
    return request<{ sets: CriteriaSet[] }>(`/api/criteria-sets${q ? `?${q}` : ""}`);
  },
  createSet: (body: {
    kind?: "template" | "agent";
    name: string;
    agent_id?: string | null;
    description?: string;
    scenario?: string;
    template_lineage_id?: string | null;
    template_version?: number | null;
    from_evaluation_plan?: string | null;
  }) =>
    request<CriteriaSetPayload>("/api/criteria-sets", {
      method: "POST",
      body: JSON.stringify(body),
    }),
  getSet: (lineageId: string, version?: number) =>
    request<CriteriaSetPayload>(dlcSet(lineageId, version ? `?version=${version}` : "")),
  saveSet: (
    lineageId: string,
    body: {
      criteria: CriterionInput[];
      removals?: { key: string; reason?: string }[] | null;
      name?: string;
      description?: string;
      scenario?: string;
    },
  ) => request<CriteriaSetPayload>(dlcSet(lineageId), { method: "PUT", body: JSON.stringify(body) }),
  newSetVersion: (lineageId: string) =>
    request<CriteriaSetPayload>(dlcSet(lineageId, "/versions"), { method: "POST" }),
  publishSet: (lineageId: string) =>
    request<CriteriaSetPayload>(dlcSet(lineageId, "/publish"), { method: "POST" }),
  /** The business owner's signature; the server refuses a self-signature. */
  signSet: (lineageId: string, note: string) =>
    request<CriteriaSetPayload>(dlcSet(lineageId, "/sign"), {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  adoptTemplate: (lineageId: string, templateVersion: number) =>
    request<CriteriaSetPayload>(
      dlcSet(lineageId, `/adopt-template?template_version=${templateVersion}`),
      { method: "POST" },
    ),
  discardDraft: (lineageId: string) =>
    request<{ discarded: number }>(dlcSet(lineageId), { method: "DELETE" }),
  diffSet: (lineageId: string, a: number, b: number) =>
    request<CriteriaDiff>(dlcSet(lineageId, `/diff?a=${a}&b=${b}`)),

  /* golden sets */
  listGolden: () => request<{ golden_sets: GoldenSet[] }>("/api/golden-sets"),
  createGolden: (body: { name: string; criteria_lineage_id?: string | null; description?: string }) =>
    request<GoldenSet>("/api/golden-sets", { method: "POST", body: JSON.stringify(body) }),
  getGolden: (datasetId: string) => request<GoldenSet>(dlcGolden(datasetId)),
  /** Admin only: the set and all three splits, holdout included (409 while a run replays it). */
  deleteGolden: (datasetId: string) =>
    request<{ deleted: boolean; id: string; items: Record<string, number> }>(dlcGolden(datasetId), {
      method: "DELETE",
    }),
  addGoldenItems: (datasetId: string, split: WritableSplit, items: GoldenItem[]) =>
    request<{ added: number; golden_set: GoldenSet }>(dlcGolden(datasetId, "/items"), {
      method: "POST",
      body: JSON.stringify({ split, items }),
    }),
  /** Initial curation — the only path that writes the holdout, and it seals it. */
  seedGolden: (datasetId: string, items: GoldenItem[], shares?: [number, number, number]) =>
    request<{ counts: Record<string, number>; golden_set: GoldenSet }>(
      dlcGolden(datasetId, "/seed"),
      { method: "POST", body: JSON.stringify(shares ? { items, shares } : { items }) },
    ),
  moveGoldenItem: (datasetId: string, scenarioId: string, to: WritableSplit) =>
    request<GoldenSet>(dlcGolden(datasetId, "/move"), {
      method: "POST",
      body: JSON.stringify({ scenario_id: scenarioId, to }),
    }),
  retireGoldenItem: (
    datasetId: string,
    body: { split: "dev" | "regression" | "holdout"; scenario_id: string; reason: string },
  ) => request<GoldenSet>(dlcGolden(datasetId, "/retire"), { method: "POST", body: JSON.stringify(body) }),

  /* annotation + calibration */
  listTasks: (params?: { agentId?: string; status?: string }) => {
    const qs = new URLSearchParams();
    if (params?.agentId) qs.set("agent_id", params.agentId);
    if (params?.status) qs.set("status", params.status);
    const q = qs.toString();
    return request<{ tasks: AnnotationTask[] }>(`/api/annotation-tasks${q ? `?${q}` : ""}`);
  },
  createTask: (body: {
    agent_id?: string | null;
    criteria_lineage_id?: string | null;
    criterion_key: string;
    purpose?: "judge_calibration" | "golden_answer" | "admission";
    annotators: string[];
    adjudicator?: string | null;
    run_id?: string | null;
    dataset_id?: string | null;
    items?: Record<string, unknown>[] | null;
  }) => request<AnnotationTask>("/api/annotation-tasks", { method: "POST", body: JSON.stringify(body) }),
  getTask: (taskId: string) => request<AnnotationTask>(dlcTask(taskId)),
  /** An undecided task only (409 annotation.closed otherwise); its labels go with it. */
  deleteTask: (taskId: string) =>
    request<{ deleted: boolean; id: string; labels: number }>(dlcTask(taskId), { method: "DELETE" }),
  label: (taskId: string, body: { item_ref: string; label?: string; answer?: string; rationale?: string }) =>
    request<AnnotationTask>(dlcTask(taskId, "/labels"), { method: "POST", body: JSON.stringify(body) }),
  adjudicate: (taskId: string) =>
    request<AnnotationTask>(dlcTask(taskId, "/adjudicate"), { method: "POST" }),
  agreement: (taskId: string) => request<Agreement>(dlcTask(taskId, "/agreement")),
  /** `aligned` is refused when the numbers do not support it (`calibration.not_supported`). */
  decideCalibration: (taskId: string, verdict: "aligned" | "not_aligned", note: string) =>
    request<CalibrationRecord>(dlcTask(taskId, "/decide"), {
      method: "POST",
      body: JSON.stringify({ verdict, note }),
    }),
  /** Account-free annotation links. Refused in a prod workspace (`allowed: false`). */
  annotationLinks: (taskId: string) =>
    request<{ links: AnnotationLink[]; allowed: boolean; reason: string }>(dlcTask(taskId, "/links")),
  createAnnotationLink: (taskId: string, body: { label: string; expires_in_days?: number | null }) =>
    request<AnnotationLink & { token: string; path: string; url: string }>(dlcTask(taskId, "/links"), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  revokeAnnotationLink: (taskId: string, linkId: string) =>
    request<AnnotationLink>(dlcTask(taskId, `/links/${encodeURIComponent(linkId)}`), {
      method: "DELETE",
    }),
  calibrationHistory: (criterionKey: string, agentId?: string) =>
    request<CalibrationHistory>(
      `/api/calibration/${encodeURIComponent(criterionKey)}${agentId ? `?agent_id=${encodeURIComponent(agentId)}` : ""}`,
    ),

  /* the release gate */
  release: (agentId: string) => request<ReleaseState>(dlcAgent(agentId, "/release")),
  /** Move the agent onto named `live` / `candidate` endpoints so a gate can hold. */
  migrateRelease: (agentId: string, requestId: string) =>
    request<ReleaseState>(dlcAgent(agentId, "/release/migrate"), {
      method: "POST",
      body: JSON.stringify({ request_id: requestId }),
    }),
  evaluateRelease: (agentId: string, body: { repeats?: number; confirm_cost?: boolean }) =>
    request<ReleaseState>(dlcAgent(agentId, "/release/evaluate"), {
      method: "POST",
      body: JSON.stringify(body),
    }),
  gate: (agentId: string) => request<GateResponse>(dlcAgent(agentId, "/release/gate")),
  /** `sent.expect_version`: the candidate on the page; another one by now is refused */
  signRelease: (agentId: string, note: string, sent: ReleaseMoveSent) =>
    request<ReleaseState>(dlcAgent(agentId, "/release/sign"), {
      method: "POST",
      body: JSON.stringify({ note, ...sent }),
    }),
  blockRelease: (agentId: string, note: string) =>
    request<ReleaseState>(dlcAgent(agentId, "/release/block"), {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  /** `sent.expect_version`: the live version on the page. Asking again after a lost answer
   *  is then refused instead of going back one release more. */
  rollback: (agentId: string, note: string, sent: ReleaseMoveSent) =>
    request<ReleaseState & { rolled_back_to?: string | null }>(dlcAgent(agentId, "/release/rollback"), {
      method: "POST",
      body: JSON.stringify({ note, ...sent }),
    }),
  releaseRecords: (agentId: string) =>
    request<{ records: ReleaseRecord[] }>(
      `/api/release-records?agent_id=${encodeURIComponent(agentId)}`,
    ),
  releaseRecord: (recordId: string) =>
    request<ReleaseRecord>(`/api/release-records/${encodeURIComponent(recordId)}`),

  /* waivers — never for a red line, always with an expiry and a second person */
  requestWaiver: (
    agentId: string,
    body: {
      criterion_key: string;
      actual?: number | null;
      threshold?: number | null;
      reason: string;
      risk_owner: string;
      compensating_control?: string;
      expires_on: string;
    },
  ) => request<Waiver>(dlcAgent(agentId, "/waivers"), { method: "POST", body: JSON.stringify(body) }),
  approveWaiver: (waiverId: string, note: string) =>
    request<Waiver>(`/api/waivers/${encodeURIComponent(waiverId)}/approve`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  rejectWaiver: (waiverId: string, note: string) =>
    request<Waiver>(`/api/waivers/${encodeURIComponent(waiverId)}/reject`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  revokeWaiver: (waiverId: string) =>
    request<Waiver>(`/api/waivers/${encodeURIComponent(waiverId)}`, { method: "DELETE" }),

  /* admission */
  admissionQueue: (params?: { agentId?: string; status?: string | null; refresh?: boolean }) => {
    const qs = new URLSearchParams();
    if (params?.agentId) qs.set("agent_id", params.agentId);
    if (params?.status !== undefined) qs.set("status", params.status ?? "");
    if (params?.refresh) qs.set("refresh", "true");
    const q = qs.toString();
    return request<AdmissionQueue>(`/api/admission${q ? `?${q}` : ""}`);
  },
  candidate: (candidateId: string) =>
    request<AdmissionCandidate>(`/api/admission/${encodeURIComponent(candidateId)}`),
  admit: (
    candidateId: string,
    body: {
      split?: WritableSplit;
      dataset_id?: string | null;
      expected_response: string;
      expected_source?: "annotator" | "consensus" | "adjudicated";
      criteria_ids?: string[];
      case_tier?: CaseTier;
      scenario_id?: string | null;
    },
  ) =>
    request<{ item: GoldenItem; candidate: AdmissionCandidate }>(
      `/api/admission/${encodeURIComponent(candidateId)}/admit`,
      { method: "POST", body: JSON.stringify(body) },
    ),
  rejectCandidate: (candidateId: string, note: string) =>
    request<AdmissionCandidate>(`/api/admission/${encodeURIComponent(candidateId)}/reject`, {
      method: "POST",
      body: JSON.stringify({ note }),
    }),
  markDuplicate: (candidateId: string, duplicateOf: string) =>
    request<AdmissionCandidate>(`/api/admission/${encodeURIComponent(candidateId)}/duplicate`, {
      method: "POST",
      body: JSON.stringify({ duplicate_of: duplicateOf }),
    }),

  /* watch */
  watch: (agentId: string) => request<WatchView>(dlcAgent(agentId, "/watch")),
  putWatch: (
    agentId: string,
    body: {
      criteria_lineage_id?: string | null;
      dataset_id?: string | null;
      every?: "daily" | "weekly";
      at_hour?: number;
      tz?: string;
      repeats?: number;
      max_cost_usd?: number | null;
      enabled?: boolean;
    },
  ) => request<WatchView>(dlcAgent(agentId, "/watch"), { method: "PUT", body: JSON.stringify(body) }),
  runWatch: (agentId: string, split: "regression" | "holdout" = "regression") =>
    request<{ run_id: string; watch: WatchView["config"] }>(
      dlcAgent(agentId, `/watch/run?split=${split}`),
      { method: "POST" },
    ),

  /* run results, comparison, cost */
  runCriteria: (runId: string, criterionKey?: string) =>
    request<RunCriteria>(
      `/api/eval/runs/${encodeURIComponent(runId)}/criteria${criterionKey ? `?criterion_key=${encodeURIComponent(criterionKey)}` : ""}`,
    ),
  snapshotRun: (runId: string) =>
    request<{ snapshotted: boolean; summary: RunCriteria["summary"] }>(
      `/api/eval/runs/${encodeURIComponent(runId)}/criteria/snapshot`,
      { method: "POST" },
    ),
  compareRuns: (runIds: string[]) =>
    request<RunComparison>(`/api/eval/runs/compare?runs=${encodeURIComponent(runIds.join(","))}`),
  ladder: (agentId: string) => request<RunComparison>(dlcAgent(agentId, "/ladder")),
  /** Shown before any run is started: pass^k multiplies this by `repeats`. */
  estimate: (body: {
    agent_id?: string | null;
    dataset_id?: string | null;
    items?: number | null;
    evaluators?: string[];
    repeats?: number;
    /** price the agent's open release's gate evaluation (both golden splits, the criteria's evaluators) */
    release?: boolean;
  }) => request<CostEstimate>("/api/eval/runs/estimate", { method: "POST", body: JSON.stringify(body) }),

  /* the decision history, and one agent's five dimensions */
  audit: (params?: { target?: string; action?: string; limit?: number }) => {
    const qs = new URLSearchParams();
    if (params?.target) qs.set("target", params.target);
    if (params?.action) qs.set("action", params.action);
    if (params?.limit) qs.set("limit", String(params.limit));
    const q = qs.toString();
    return request<{ events: AuditEntry[] }>(`/api/audit${q ? `?${q}` : ""}`);
  },
  scorecard: (agentId: string) => request<Scorecard>(dlcAgent(agentId, "/scorecard")),
  /** The workspace's release policy (administrator). Unset keys use tier defaults. */
  releasePolicy: (workspaceId: string) =>
    request<ReleasePolicyView>(`/api/release-policies/${encodeURIComponent(workspaceId)}`),
  /** Replaces the policy wholesale — send back every key you read, changed or not. */
  putReleasePolicy: (workspaceId: string, policy: Record<string, unknown>) =>
    request<ReleasePolicyView>(`/api/release-policies/${encodeURIComponent(workspaceId)}`, {
      method: "PUT",
      body: JSON.stringify(policy),
    }),
};

export interface ReleasePolicyView {
  workspace_id: string;
  tier: string;
  policy: Record<string, unknown>;
  effective: Record<string, unknown>;
}

export interface KbSourceLink {
  url: string;
  name: string;
  kb_id: string;
  kb_name: string | null;
  expires_in: number;
}

// ---- coding agent (remote web IDE over the platform coding runtime) ----
/* `/api/coding/*` — parent task 10-19-coding-agent design §7.3. A repo is private
 * to its creator: a foreign or missing id is `404 coding.repo_not_found`. Every
 * non-GET answers with a JSON body (the client refuses an empty 2xx). */

export type CodingRuntimeState = "not_installed" | "installing" | "ready" | "failed" | "uninstalling";

/** The install / uninstall job behind the runtime card (`log_tail`: admins only). */
export interface CodingRuntimeJob {
  id: string;
  type: string;
  status: string;
  error: string | null;
  /** administrators only */
  log_tail?: string[];
}

/** `GET /api/coding/runtime` — the workspace's platform-owned coding runtime. */
export interface CodingRuntimeStatus {
  installed: boolean;
  status: CodingRuntimeState;
  runtime_arn: string | null;
  image_tag: string | null;
  job: CodingRuntimeJob | null;
  models: string[];
  efforts: string[];
  default_model: string;
  default_effort: string;
}

export type CodingRepoStatus = "idle" | "running";

export interface CodingRepo {
  id: string;
  name: string;
  description: string;
  status: CodingRepoStatus;
  active_turn_id: string | null;
  model: string | null;
  effort: string | null;
  /** the Agent this repo deployed (redeploys update it) */
  agent_id: string | null;
  snapshot_at: string | null;
  created_at: string;
  updated_at: string;
  created_by: string | null;
  created_by_name: string | null;
  /** the caller owns this repo — only owned rows open in the IDE (an admin's
   *  "all" view lists other members' repos for deletion only) */
  owned?: boolean;
}

export type CodingTurnStatus = "running" | "completed" | "interrupted" | "failed" | "abandoned";

/** Ledger token usage of a settled turn. */
export interface CodingTurnUsage {
  input?: number;
  cached_input?: number;
  cache_write?: number;
  output?: number;
  reasoning_output?: number;
}

/** One ledger turn (`coding_turns`); `turn_id` is codex's id, the event stream's key. */
export interface CodingTurnRow {
  id: string;
  turn_id: string | null;
  thread_id?: string | null;
  prompt: string;
  model: string;
  effort: string;
  status: CodingTurnStatus;
  error: string | null;
  usage: CodingTurnUsage | null;
  started_at: string | null;
  completed_at: string | null;
}

export interface CodingRepoDetail extends CodingRepo {
  /** latest turns (≤ 20), oldest first */
  turns: CodingTurnRow[];
  /** codex id of the running turn, if any */
  active_turn?: string | null;
}

export interface CodingTreeEntry {
  /** relative to the repo root, `/`-separated */
  path: string;
  dir: boolean;
  size: number | null;
}

/** Working tree (omitted), `HEAD`, or the tree the latest turn started from. */
export type CodingFileRev = "head" | "turn";

/** A file read. `exists: false` (absent at that revision, or deleted from the working
 *  tree) carries no content, hash, size or binary flag; a binary file has no content. */
export interface CodingFile {
  path?: string;
  content?: string | null;
  sha256?: string | null;
  size?: number | null;
  binary?: boolean;
  exists?: boolean;
}

export type CodingChangeScope = "turn" | "worktree";
export type CodingChangeStatus = "A" | "M" | "D" | "R";

export interface CodingChange {
  path: string;
  status: CodingChangeStatus;
  old_path?: string | null;
}

export interface CodingDeployRequest {
  agent_name?: string;
  description?: string;
  artifact_kind?: "code_zip" | "container_source";
  entrypoint?: string;
  python_version?: ByocPythonVersion;
  /** the business project a NEW agent is filed under (ignored on a re-publish) */
  project_id?: string;
}

/** `POST …/download` — a short-lived presigned S3 GET that answers with
 *  `Content-Disposition: attachment` (the browser saves it, the page stays). */
export interface CodingDownload {
  url: string;
  /** the name the browser saves it under (`<repo>.zip` for the archive) */
  filename: string;
  size: number | null;
  /** seconds the URL stays valid (use it at once) */
  expires_in: number;
}

export interface CodingDeployResult {
  agent_id: string;
  job_id: string;
  /** true = a new Agent, false = a redeploy of the repo's Agent */
  created: boolean;
}

function codingPath(repoId: string, rest = ""): string {
  return `/api/coding/repos/${encodeURIComponent(repoId)}${rest}`;
}

export const codingApi = {
  runtime: () => request<CodingRuntimeStatus>("/api/coding/runtime"),
  /** Install or repair (202 + job); re-read `runtime()` for the progress. */
  installRuntime: () =>
    request<{ job_id: string; status: string }>("/api/coding/runtime/install", { method: "POST" }),
  uninstallRuntime: () =>
    request<{ job_id: string; status: string }>("/api/coding/runtime", { method: "DELETE" }),
  /** Own repos; `all` (admins) lists every repo in the workspace. */
  listRepos: (all = false) =>
    request<{ repos: CodingRepo[] }>(`/api/coding/repos${all ? "?all=1" : ""}`),
  createRepo: (body: { name: string; description?: string }) =>
    request<CodingRepo>("/api/coding/repos", { method: "POST", body: JSON.stringify(body) }),
  getRepo: (id: string) => request<CodingRepoDetail>(codingPath(id)),
  updateRepo: (id: string, body: { name?: string; description?: string }) =>
    request<CodingRepo>(codingPath(id), { method: "PATCH", body: JSON.stringify(body) }),
  deleteRepo: (id: string) => request<{ deleted: boolean }>(codingPath(id), { method: "DELETE" }),
  /** Starts a turn asynchronously (`409 coding.turn_running` while one runs). */
  startTurn: (id: string, body: { prompt: string; model: string; effort: string }) =>
    request<CodingTurnRow>(codingPath(id, "/turns"), { method: "POST", body: JSON.stringify(body) }),
  interrupt: (id: string) =>
    request<{ interrupted: boolean }>(codingPath(id, "/interrupt"), { method: "POST" }),
  /** `GET …/events?after=<seq>` — the raw SSE response (`v2/pages/coding/stream.ts`
   *  parses it); a non-2xx answer throws an `ApiError` before any stream. */
  events: async (id: string, after: number, signal?: AbortSignal): Promise<Response> => {
    const path = codingPath(id, `/events?after=${Math.max(0, Math.floor(after))}`);
    const res = await fetch(path, { headers: { Accept: "text/event-stream" }, signal });
    if (!res.ok) await parseResponse<never>(path, res);
    return res;
  },
  tree: (id: string, path = ".", depth = 1) =>
    request<{ entries: CodingTreeEntry[] }>(
      codingPath(id, `/tree?${new URLSearchParams({ path, depth: String(depth) }).toString()}`),
    ),
  readFile: (id: string, path: string, rev?: CodingFileRev) => {
    const q = new URLSearchParams({ path });
    if (rev) q.set("rev", rev);
    return request<CodingFile>(codingPath(id, `/file?${q.toString()}`));
  },
  /** `409 coding.file_conflict` (detail `{sha256}`) when the file changed since
   *  `expected_sha256`; `409 coding.turn_running` while a turn runs. */
  writeFile: (id: string, body: { path: string; content: string; expected_sha256?: string | null }) =>
    request<{ sha256: string }>(codingPath(id, "/file"), { method: "PUT", body: JSON.stringify(body) }),
  changes: (id: string, scope: CodingChangeScope) =>
    request<{ changes: CodingChange[] }>(codingPath(id, `/changes?scope=${scope}`)),
  diff: (id: string, scope: CodingChangeScope) =>
    request<{ diff: string }>(codingPath(id, `/diff?scope=${scope}`)),
  /** One file (`path`, text or binary, ≤ 200 MB) or, without a path, the whole repo
   *  as a zip (the deploy export's file set, ≤ 50 MB). `404 coding.file_not_found`,
   *  `413 coding.download_too_large`; allowed while a turn runs. */
  download: (id: string, path?: string) =>
    request<CodingDownload>(codingPath(id, "/download"), {
      method: "POST",
      body: JSON.stringify(path === undefined ? {} : { path }),
    }),
  deploy: (id: string, body: CodingDeployRequest) =>
    request<CodingDeployResult>(codingPath(id, "/deploy"), {
      method: "POST",
      body: JSON.stringify(body),
      headers: pinnedProject(body.project_id),
    }),
};
