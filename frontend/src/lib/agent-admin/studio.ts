/**
 * The retired Strands Studio canvas (方式C). No new agent is built with it; the agents
 * that exist keep running from the code and flow stored in their spec, and what is not
 * drawn on the canvas — network, provider keys — still changes by a re-publish.
 */
import type { AgentSpecInput } from "../api";
import type { UiVersion } from "../ui-version";
import { editPath } from "./edit";

/** `?retired=studio` on a create page: say why the old link landed there. */
export const RETIRED_PARAM = "retired";
export const isRetiredStudioLink = (params: URLSearchParams) => params.get(RETIRED_PARAM) === "studio";

/** Where an old link to the canvas goes: `?agent=` (the canvas's edit mode) opens that
 *  agent's settings, anything else the console's create page with a short notice. */
export function retiredStudioTarget(search: string, version: UiVersion): string {
  const agent = new URLSearchParams(search).get("agent");
  if (agent) return editPath({ id: agent, method: "studio" });
  return version === "v3" ? `/v3/create?${RETIRED_PARAM}=studio` : `/v2/agents?view=new&${RETIRED_PARAM}=studio`;
}

/** The part of a stored spec this page reads; everything else travels untouched. */
export interface StudioSpec {
  code?: string | null;
  env?: Record<string, string> | null;
  network?: AgentSpecInput["network"];
  studio_flow?: { nodes?: unknown } | null;
}

/** The env names the canvas filled from its nodes' API keys. */
const NODE_KEYS: Record<string, string> = {
  OpenAI: "OPENAI_API_KEY",
  "Amazon Bedrock (Mantle)": "BEDROCK_API_KEY",
};

/** The provider keys this agent runs with: those stored, plus the OpenAI key a flow with
 *  an OpenAI node needs even when none was ever entered (Mantle signs with IAM instead). */
export function studioKeyNames(spec: StudioSpec): string[] {
  const env = spec.env ?? {};
  const nodes = Array.isArray(spec.studio_flow?.nodes) ? spec.studio_flow.nodes : [];
  const openai = nodes.some((n) => (n as { data?: { modelProvider?: unknown } } | null)?.data?.modelProvider === "OpenAI");
  return Object.values(NODE_KEYS).filter((name) => env[name] || (openai && name === NODE_KEYS.OpenAI));
}

/**
 * The spec a redeploy sends: the stored one as it is — code, flow, requirements, mounts,
 * inbound auth — with only the network (`undefined` = untouched, `""` = public) and the
 * keys that were typed in replaced. The route takes the whole spec, so leaving a field out
 * would reset it.
 */
export function studioRedeploySpec(
  stored: StudioSpec,
  change: { networkId?: string; keys?: Record<string, string> } = {},
): AgentSpecInput {
  const keys = Object.fromEntries(
    Object.entries(change.keys ?? {}).map(([k, v]) => [k, v.trim()]).filter(([, v]) => v),
  );
  return {
    ...stored,
    ...(Object.keys(keys).length ? { env: { ...stored.env, ...keys } } : {}),
    ...(change.networkId === undefined ? {} : { network: change.networkId ? { profile_id: change.networkId } : null }),
  } as AgentSpecInput;
}
