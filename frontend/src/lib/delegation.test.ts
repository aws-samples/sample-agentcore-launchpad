import { describe, expect, it } from "vitest";

import type { AgentInfo } from "./api";
import {
  delegationBlock,
  delegationFormFromSpec,
  delegationSpec,
  delegationSupported,
  delegationValid,
  isDelegating,
  MAX_DELEGATION_ALLOW,
  toggleDelegation,
  withLabels,
} from "./delegation";

const agent = (over: Partial<AgentInfo>): AgentInfo =>
  ({ id: "a1", name: "faq", method: "zip_runtime", status: "active", arn: "arn:rt", spec: {}, ...over }) as AgentInfo;

describe("delegation", () => {
  it("is supported on HTTP zip_runtime and container only", () => {
    expect(delegationSupported({ method: "zip_runtime", protocol: "http" })).toBe(true);
    expect(delegationSupported({ method: "container", protocol: "http" })).toBe(true);
    expect(delegationSupported({ method: "zip_runtime", protocol: "a2a" })).toBe(false);
    expect(delegationSupported({ method: "harness", protocol: "http" })).toBe(false);
    expect(delegationSupported({ method: "byoc", protocol: "http" })).toBe(false);
  });

  it("builds the spec: undefined omits (carried on re-publish), null or unsupported sends null", () => {
    const base = { method: "zip_runtime", protocol: "http" } as const;
    expect(delegationSpec({ ...base, delegation: undefined })).toEqual({});
    expect(delegationSpec({ ...base, delegation: null })).toEqual({ delegation: null });
    expect(delegationSpec({ ...base, protocol: "a2a", delegation: { allow: [] } })).toEqual({ delegation: null });
    expect(delegationSpec({ ...base, delegation: { allow: [{ agentId: "a1", label: "FAQ" }] } }))
      .toEqual({ delegation: { allow: [{ agent_id: "a1" }] } });
  });

  it("round-trips a stored spec", () => {
    expect(delegationFormFromSpec(undefined)).toBeNull();
    expect(delegationFormFromSpec(null)).toBeNull();
    expect(delegationFormFromSpec({ allow: [{ agent_id: "a1", arn: "x" }] })).toEqual({ allow: [{ agentId: "a1", label: "a1" }] });
  });

  it("mirrors the backend eligibility for allow-list candidates", () => {
    expect(delegationBlock(agent({}), "router")).toBeNull();
    expect(delegationBlock(agent({ method: "harness" }), "router")).toBeNull();
    expect(delegationBlock(agent({ name: "router" }), "router")).toBe("self");
    expect(delegationBlock(agent({ status: "failed" }), "router")).toBe("not_deployed");
    expect(delegationBlock(agent({ arn: null }), "router")).toBe("not_deployed");
    expect(delegationBlock(agent({ spec: { protocol: "mcp" } }), "router")).toBe("protocol");
    expect(delegationBlock(agent({ spec: { protocol: "a2a" } }), "router")).toBeNull();
    expect(delegationBlock(agent({ inbound_auth_mode: "jwt" }), "router")).toBe("jwt_inbound");
    expect(delegationBlock(agent({ method: "byoc" }), "router")).toBeNull(); // a runtime
    expect(delegationBlock(agent({ method: "studio_canvas" as AgentInfo["method"] }), "router")).toBe("not_agent");
    // a discovered Harness is a harness: its spec protocol is never a runtime's
    expect(
      delegationBlock(agent({ method: "discovered_runtime", spec: { protocol: "mcp", discovery: { resource_type: "harness" } } }), "router"),
    ).toBeNull();
  });

  it("tells a delegating agent by presence, not truthiness", () => {
    expect(isDelegating(agent({ spec: { delegation: { allow: [] } } }))).toBe(true);
    expect(isDelegating(agent({ spec: {} }))).toBe(false);
    expect(isDelegating(agent({ spec: { delegation: null } }))).toBe(false);
    expect(isDelegating(agent({ status: "failed", spec: { delegation: { allow: [] } } }))).toBe(false);
  });

  it("caps the allow-list", () => {
    const rows = (n: number) => Array.from({ length: n }, (_, i) => ({ agentId: `a${i}`, label: `a${i}` }));
    const base = { method: "zip_runtime", protocol: "http" } as const;
    expect(delegationValid({ ...base, delegation: undefined })).toBe(true);
    expect(delegationValid({ ...base, delegation: { allow: rows(MAX_DELEGATION_ALLOW) } })).toBe(true);
    expect(delegationValid({ ...base, delegation: { allow: rows(MAX_DELEGATION_ALLOW + 1) } })).toBe(false);
    // an unsupported form posts null, so its rows never block
    expect(delegationValid({ ...base, protocol: "a2a", delegation: { allow: rows(MAX_DELEGATION_ALLOW + 1) } })).toBe(true);
  });

  it("fills id-only labels from the loaded agents", () => {
    const form = { allow: [{ agentId: "a1", label: "a1" }, { agentId: "gone", label: "gone" }] };
    expect(withLabels(form, [agent({ display_name: "FAQ desk" })])).toEqual({
      allow: [{ agentId: "a1", label: "FAQ desk" }, { agentId: "gone", label: "gone" }],
    });
    // nothing to change → the same object (no re-render loop)
    const named = { allow: [{ agentId: "a1", label: "FAQ desk" }] };
    expect(withLabels(named, [agent({ display_name: "FAQ desk" })])).toBe(named);
  });

  it("restores the allow-list when the toggle comes back on", () => {
    const allow = [{ agentId: "a1", label: "FAQ" }];
    const off = toggleDelegation({ allow }, false, []);
    expect(off).toEqual({ delegation: null, remembered: allow });
    expect(toggleDelegation(off.delegation, true, off.remembered).delegation).toEqual({ allow });
    // never switched on before → an empty list
    expect(toggleDelegation(null, true, []).delegation).toEqual({ allow: [] });
    // switching off twice keeps what was remembered
    expect(toggleDelegation(null, false, allow).remembered).toBe(allow);
  });
});
