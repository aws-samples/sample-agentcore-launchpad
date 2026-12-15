/**
 * AWS Context's console client (`/api/aws-context`): the workspace's Agent Contexts
 * (GLOSSARY.md) — read with the workspace's own credentials in its own account and
 * region — and the streaming playground over AgenticRetrieveStream. Read-only: Agent
 * Contexts are created and curated in the AWS console.
 */
import { getJson, postStream, sendJson } from "../api";
import type { AgentContextTool } from "../api";

const enc = encodeURIComponent;

export type AgentContextStatus = "CREATING" | "ACTIVE" | "UPDATING" | "DELETING" | "FAILED" | "UNKNOWN";

/** `services/aws_context.AGENT_CONTEXT_ID_RE` */
export const AGENT_CONTEXT_ID_RE = /^[a-z0-9]+(-[a-z0-9]+)*$/;

export interface AgentContextSummary {
  gateway?: ContextGateway;
  id: string;
  arn: string | null;
  name: string;
  description: string;
  status: AgentContextStatus | string;
  created_at: string | null;
  updated_at: string | null;
}

export interface AgentContextList {
  agent_contexts: AgentContextSummary[];
  account_id: string;
  region: string;
  /** the AWS-hosted MCP server agents reach every Agent Context in the region through */
  mcp_endpoint: string;
}

export type AgentContextConnectionType =
  | "GLUE_DATA_CATALOG"
  | "BEDROCK_KNOWLEDGE_BASE"
  | "DATABRICKS"
  | "SNOWFLAKE"
  | string;

export interface AgentContextConnection {
  connection_id: string;
  type: AgentContextConnectionType | null;
  ontology_ids: string[];
  /** `<level>:<id>` path segments, e.g. `glueDatabase:anyhr` */
  path: string[];
  name: string | null;
  status: string | null;
  source_arn: string | null;
  /** why the connection could not be read (an AWS error code), null when it was */
  error: string | null;
}

/** An agent bound to the Agent Context; one the caller may not see has no id or name. */
export interface AgentContextBoundAgent {
  via?: "direct" | "gateway";
  status?: string;
  id: string | null;
  name: string | null;
  method: string;
  tools: string[];
}

export interface AgentContextDetail extends AgentContextSummary {
  gateway_projects?: { id: string; name: string }[];
  binding_count?: number;
  mcp_server_url: string;
  region: string;
  entity_resolution: string | null;
  trace_analysis: string | null;
  workforce_sign_in: string | null;
  encryption: string | null;
  connections: AgentContextConnection[];
  /** the workspace's agents bound to it (absent on a console before agent binding) */
  agents?: AgentContextBoundAgent[];
}

export interface AgentContextTurn {
  role: "user" | "assistant";
  content: string;
}

export interface AgentContextPlaygroundInput {
  query: string;
  history: AgentContextTurn[];
  session_id?: string | null;
}

/** Playground SSE events (`services/aws_context` normalizes AgenticRetrieveStream). */
export interface AgentContextStepEvent {
  id?: string | null;
  occurred_at?: string | null;
  elapsed_ms?: number;
  step: "Planning" | "Retrieval" | string | null;
  status: "IN_PROGRESS" | "SUCCEEDED" | "FAILED" | string | null;
  message: string;
  actions: { query: string; sources: string[] }[];
  warnings: string[];
  failures: string[];
}

export interface AgentContextReference {
  kind: "document" | "node" | "edge";
  id: string;
}

export interface AgentContextSource {
  connectionIds?: string[];
  tableArn?: string;
  ontology?: boolean;
  fragmentCount?: number;
  queryResult?: boolean;
  vendor?: string;
  nodeType?: string;
  tableNodeId?: string;
  schemaName?: string;
  fromId?: string;
  toId?: string;
  databaseName?: string;
  tableName?: string;
  dataType?: string;
  kind: "document" | "node" | "edge" | string;
  id: string;
  label: string;
  snippet: string;
}

export interface ContextQueryResult {
  id: string;
  query: string;
  query_truncated: boolean;
  summary: string;
  truncated: boolean;
  row_count: number | null;
}

export interface AgentContextDoneEvent {
  query_results?: ContextQueryResult[];
  query_result_count?: number;
  answer: string;
  citations: { start: number | null; end: number | null; references: AgentContextReference[] }[];
  sources: AgentContextSource[];
  source_count: number;
  total_ms: number | null;
}

export interface AgentContextErrorEvent {
  code: string;
  message: string;
}

export const listAgentContexts = (projectId?: string | null) =>
  getJson<AgentContextList>("/api/aws-context", projectId);

export function canAsk(row: AgentContextSummary) {
  const gw = row.gateway;
  return row.status === "ACTIVE" && (!gw ||
    (!gw.disabled && !gw.require_user && gw.tools.includes("AgenticRetrieveStream")));
}

export const getAgentContext = (id: string) =>
  getJson<{ agent_context: AgentContextDetail }>(`/api/aws-context/${enc(id)}`);

export interface ContextGateway {
  existing_gateway?: boolean;
  migration?: { direct: number; residual: number; unverified: number; clear: number };
  revision: number;
  gateway_id: string | null;
  target_id: string | null;
  owned: boolean;
  disabled: boolean;
  verified: boolean;
  visibility: "admins" | "all" | "selected";
  projects?: string[];
  tools: AgentContextTool[];
  require_user: boolean;
  skipped?: string[];
  role_arn?: string;
  url?: string;
}

export interface ContextGatewayChange {
  action: "create" | "link" | "sync" | "validate" | "enable" | "disable" | "access" | "delete" | "unlink";
  revision: number;
  tools?: AgentContextTool[];
  visibility?: ContextGateway["visibility"];
  projects?: string[];
  require_user?: boolean;
  gateway_id?: string;
  target_id?: string;
  confirm?: string;
}

export const updateContextGateway = (id: string, change: ContextGatewayChange) =>
  sendJson<ContextGateway>(`/api/aws-context/${enc(id)}/gateway`, "POST", change);

export const testContextGateway = (id: string, projectId: string | null) =>
  sendJson<{ tools: AgentContextTool[]; gateway_id: string }>(
    `/api/aws-context/${enc(id)}/gateway/test`, "POST", {}, projectId,
  );

export const agentContextPlayground = (id: string, body: AgentContextPlaygroundInput, signal?: AbortSignal) =>
  postStream(`/api/aws-context/${enc(id)}/playground`, body, signal);

export interface ContextSchema {
  items: AgentContextSource[];
  limited: boolean;
}

export type TableStorage = { location: string; format: string };

export const getContextTableStorage = (id: string, connectionId: string, tableId: string) =>
  sendJson<{ storage: TableStorage | null }>(`/api/aws-context/${enc(id)}/schema`, "POST", {
    connection_id: connectionId, table_id: tableId, storage_only: true,
  });

export const browseContextSchema = (id: string, connectionId: string, tableId?: string) =>
  sendJson<ContextSchema>(`/api/aws-context/${enc(id)}/schema`, "POST", {
    connection_id: connectionId, table_id: tableId,
  });
