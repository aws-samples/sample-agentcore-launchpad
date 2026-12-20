import { type AgentContextChoice, DEFAULT_AGENT_CONTEXT_TOOLS } from "../../../lib/agent-spec";
import { AGENT_CONTEXT_ID_RE, type ContextGateway } from "../../../lib/api/awsContext";

/**
 * "Create an agent" / "Bind to an agent" from an Agent Context's detail page: a new
 * agent opens the V2 wizard, an existing one its re-publish editor, both with the
 * Agent Context prefilled through `agent_context` / `agent_context_name`. The wizard
 * reads them once, when its draft is created; saving is the ordinary create /
 * redeploy, which checks the Agent Context again (ACTIVE, this account and region).
 */

export const AGENT_CONTEXT_PARAM = "agent_context";
export const AGENT_CONTEXT_NAME_PARAM = "agent_context_name";
/** `AgentContextRef.name` max length (backend schema). */
export const AGENT_CONTEXT_NAME_MAX = 256;

/** The Agent Context a wizard URL prefills, or null; a malformed id is ignored. */
export function agentContextPrefill(params: URLSearchParams): AgentContextChoice | null {
  const id = (params.get(AGENT_CONTEXT_PARAM) ?? "").trim();
  if (!id || id.length > 180 || !AGENT_CONTEXT_ID_RE.test(id)) return null;
  const name = (params.get(AGENT_CONTEXT_NAME_PARAM) ?? "").trim().slice(0, AGENT_CONTEXT_NAME_MAX);
  return { id, name, tools: [...DEFAULT_AGENT_CONTEXT_TOOLS] };
}

function prefillQuery(ac: { id: string; name: string }): string {
  const q = new URLSearchParams({ [AGENT_CONTEXT_PARAM]: ac.id });
  const name = ac.name.trim().slice(0, AGENT_CONTEXT_NAME_MAX);
  if (name) q.set(AGENT_CONTEXT_NAME_PARAM, name);
  return q.toString();
}

/** The wizard for a new agent of `method`, on its configure step. */
export const newAgentLink = (ac: { id: string; name: string }, method: "harness" | "zip_runtime" | "container" = "harness"): string =>
  `/v2/agents?view=new&method=${method}&${prefillQuery(ac)}`;

/** An existing agent's re-publish editor. */
export const editAgentLink = (agentId: string, ac: { id: string; name: string }): string =>
  `/v2/agents?view=edit&id=${encodeURIComponent(agentId)}&${prefillQuery(ac)}`;

/**
 * What the detail page offers for "Create an agent with it". A Context with a Gateway is
 * bound through it, and the backend refuses every binding (and every invoke of one)
 * while the Gateway's Project access is "Administrators only", an administrator's
 * save included. So that state shows the button disabled with the reason, rather than
 * hiding it (the spike's learners had no button and no clue) or offering a save that
 * fails. Anything else the Gateway is missing (verification, suspended, user identity
 * pending) keeps it hidden, as before.
 */
export type NewAgentState = "open" | "needs_access" | "hidden";

export function newAgentState(gateway: ContextGateway | null | undefined): NewAgentState {
  if (!gateway) return "open";
  if (!gateway.verified || gateway.disabled || gateway.require_user) return "hidden";
  return gateway.visibility === "admins" ? "needs_access" : "open";
}
