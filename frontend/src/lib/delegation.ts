import type { AgentInfo, DelegationSpec } from "./api";

/** One Delegation allow-list entry as the wizard holds it; `label` is display-only. */
export interface DelegationAllowRow {
  agentId: string;
  label: string;
}

/** Delegation (GLOSSARY.md) as form state: on, with an optional allow-list (empty ⇒
 *  every discoverable card). On a form it is `undefined` when the form does not own it
 *  (the classic wizard ⇒ a re-publish carries the stored value) and `null` when off. */
export interface DelegationForm {
  allow: DelegationAllowRow[];
}

/** The backend's `schemas.delegation.MAX_DELEGATION_ALLOW`. */
export const MAX_DELEGATION_ALLOW = 20;

type DelegationPlace = { method: string; protocol: string };

/** Where Delegation can sit: an HTTP Strands runtime or a container agent (the hop
 *  counter travels only in the platform payload, ADR-0001). */
export const delegationSupported = (f: DelegationPlace) =>
  (f.method === "zip_runtime" || f.method === "container") && f.protocol === "http";

/** The spec's `delegation`: omitted when the form does not own it, `null` when off (or
 *  the method / protocol cannot carry it), else the allow-list as agent ids only —
 *  `kind` / `arn` are server-owned. */
export function delegationSpec(
  f: DelegationPlace & { delegation?: DelegationForm | null },
): { delegation?: DelegationSpec | null } {
  if (f.delegation === undefined) return {};
  if (!f.delegation || !delegationSupported(f)) return { delegation: null };
  return { delegation: { allow: f.delegation.allow.map((r) => ({ agent_id: r.agentId })) } };
}

/** A stored `spec.delegation` as form state; labels start as the ids and are filled in
 *  once the wizard has the agent list (`withLabels`). */
export const delegationFormFromSpec = (spec: DelegationSpec | null | undefined): DelegationForm | null =>
  spec ? { allow: (spec.allow ?? []).map((a) => ({ agentId: a.agent_id, label: a.agent_id })) } : null;

/** The allow-list fits the backend's cap (a form that posts `null` never blocks). */
export const delegationValid = (f: DelegationPlace & { delegation?: DelegationForm | null }) =>
  !f.delegation || !delegationSupported(f) || f.delegation.allow.length <= MAX_DELEGATION_ALLOW;

/** The toggle: switching off remembers the allow-list, switching back on restores it,
 *  so an off-and-on never silently widens an agent to every discoverable card. */
export function toggleDelegation(
  current: DelegationForm | null | undefined,
  on: boolean,
  remembered: DelegationAllowRow[],
): { delegation: DelegationForm | null; remembered: DelegationAllowRow[] } {
  if (!on) return { delegation: null, remembered: current?.allow ?? remembered };
  return { delegation: current ?? { allow: remembered }, remembered };
}

/** `form` with each row's label taken from the loaded agents; the same object when no
 *  label changes, so an effect applying it settles. */
export function withLabels(form: DelegationForm, agents: AgentInfo[]): DelegationForm {
  let changed = false;
  const allow = form.allow.map((row) => {
    const agent = agents.find((a) => a.id === row.agentId);
    const label = agent ? agent.display_name || agent.name : row.label;
    if (label === row.label) return row;
    changed = true;
    return { ...row, label };
  });
  return changed ? { allow } : form;
}

const RUNTIME_METHODS = ["zip_runtime", "studio", "container", "byoc"];
export type DelegationBlock = "self" | "not_agent" | "not_deployed" | "protocol" | "jwt_inbound";

/** runtime | harness | null — the AWS resource family behind an agent row
 *  (backend `invoke_access.resource_kind`; a discovered row names its own). */
function resourceKind(agent: AgentInfo): "runtime" | "harness" | null {
  if (agent.method === "harness") return "harness";
  if (RUNTIME_METHODS.includes(agent.method)) return "runtime";
  if (agent.method === "discovered_runtime") {
    const discovery = (agent.spec?.discovery ?? {}) as { resource_type?: string };
    return discovery.resource_type === "harness" ? "harness" : "runtime";
  }
  return null;
}

/** Why an agent cannot go on the allow-list (backend `services.delegation.eligibility`),
 *  or null. Unlike an Agent tool, a Harness can be a Specialist. `selfName` is the
 *  agent being built: names are unique in a workspace, so the name tells it in both a
 *  create and a re-publish. */
export function delegationBlock(agent: AgentInfo, selfName: string): DelegationBlock | null {
  if (selfName && agent.name === selfName) return "self";
  const kind = resourceKind(agent);
  if (!kind) return "not_agent";
  if (agent.status !== "active" || !agent.arn) return "not_deployed";
  const protocol = (agent.spec?.protocol as string | undefined) || "http";
  if (kind === "runtime" && protocol !== "http" && protocol !== "a2a") return "protocol";
  if (agent.inbound_auth_mode === "jwt") return "jwt_inbound";
  return null;
}

/** The V2 wizard seeded from the Routing agent scenario template. */
export const ROUTING_AGENT_WIZARD = "/v2/agents?view=new&scenario=routing-agent";

/** A deployed agent with Delegation on — told by presence (`!= null`), the same rule as
 *  the backend's A2A demo. */
export const isDelegating = (agent: AgentInfo) =>
  agent.status === "active" && (agent.spec as { delegation?: unknown } | undefined)?.delegation != null;
