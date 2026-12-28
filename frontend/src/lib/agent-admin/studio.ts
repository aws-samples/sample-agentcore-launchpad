/**
 * The retired Strands Studio canvas (方式C). No new agent is built with it; the agents
 * that exist keep running from the code and flow stored in their spec, and what is not
 * drawn on the canvas — network, provider keys — still changes by a re-publish.
 */
import type { AgentSpecInput, StudioPublishView, StudioRedeployInput } from "../api";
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
 * The body of a redeploy: only what changes. The backend re-publishes the code, flow and
 * settings it has stored — the page never sends them back, since what it read may have
 * been masked. `networkId`: `undefined` = untouched, `""` = public. `models` is the whole
 * field, which opens with the ids in `storedModels`; emptied, it clears them.
 */
export function studioRedeployBody(
  change: { networkId?: string; keys?: Record<string, string>; models?: string } = {},
  storedModels: string[] = [],
): StudioRedeployInput {
  const keys = Object.fromEntries(
    Object.entries(change.keys ?? {}).map(([k, v]) => [k, v.trim()]).filter(([, v]) => v),
  );
  const models = change.models === undefined ? storedModels : modelIds(change.models);
  return {
    ...(change.networkId === undefined ? {} : { network: change.networkId ? { profile_id: change.networkId } : null }),
    ...(Object.keys(keys).length ? { provider_keys: keys } : {}),
    ...(models.join() === storedModels.join() ? {} : { allowed_models: models.length ? models : null }),
  };
}

/** Model ids typed one per line or separated by commas. */
export const modelIds = (text: string): string[] => [...new Set(text.split(/[\s,，]+/).filter(Boolean))];

/** Why this agent cannot be redeployed as it is; null = it can. */
export function studioBlocked(view: StudioPublishView | undefined, models: string): "noCode" | "models" | null {
  if (view && !view.has_code) return "noCode";
  return view?.unresolved.length && !modelIds(models).length ? "models" : null;
}
