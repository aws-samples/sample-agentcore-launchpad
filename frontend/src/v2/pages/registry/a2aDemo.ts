// The A2A demo's pure helpers (`?view=a2a-demo`, A2ADemo.tsx).
import type { AgentInfo, RegistryA2ATraceEntry } from "../../../lib/api";
import { isDelegating } from "../../../lib/delegation";

/** The agents the demo can drive: deployed, with Delegation on (the backend's rule). */
export const demoCandidates = (agents: AgentInfo[]) => agents.filter(isDelegating);

/** The trace split by stage; `truncated` is the marker the agent appends once its
 *  trace hits the cap, so the page notes it instead of rendering an entry. */
export function traceParts(trace: RegistryA2ATraceEntry[] | null | undefined) {
  const entries = trace ?? [];
  return {
    discovers: entries.filter((e) => e.stage === "discover"),
    invokes: entries.filter((e) => e.stage === "invoke"),
    truncated: entries.some((e) => e.stage === "truncated"),
  };
}

/** The Routing agent preset in the V2 wizard. */
export const ROUTING_AGENT_WIZARD = "/v2/agents?view=new&scenario=routing-agent";
