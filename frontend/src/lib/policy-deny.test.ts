import { describe, expect, it } from "vitest";

import { livePolicyDeny, policyDenyHref, policyIdFrom, rangeAround, restoredPolicyDeny } from "./policy-deny";

const DEFAULT_REASON = "No policy applies to the request (denied by default).";
const POLICY_REASON = "Policy evaluation denied due to launchpad_payout_admin_only-qtv_30w04g";

describe("policyIdFrom", () => {
  it("reads the determining policy", () => {
    expect(policyIdFrom(POLICY_REASON)).toBe("launchpad_payout_admin_only-qtv_30w04g");
  });
  it("is null for a default deny", () => {
    expect(policyIdFrom(DEFAULT_REASON)).toBeNull();
  });
});

const NOW = Date.parse("2026-12-21T08:00:00Z");

describe("livePolicyDeny", () => {
  it("maps the SSE payload and deep-links the gateway's decisions tab", () => {
    const deny = livePolicyDeny(
      {
        tool: "hr-database___create_payout",
        reason: DEFAULT_REASON,
        policy_id: null,
        gateway_id: "launchpad-gw-abc",
      },
      NOW,
    );
    expect(deny).toEqual({
      tool: "hr-database___create_payout",
      reason: DEFAULT_REASON,
      policyId: null,
      gatewayId: "launchpad-gw-abc",
      stage: "input",
      at: NOW,
    });
    expect(policyDenyHref(deny, NOW + 30_000)).toBe(
      "/v2/governance?view=gateway&gateway=launchpad-gw-abc&section=decisions&range=1h",
    );
  });

  it("falls back to the landing page without a gateway", () => {
    const deny = livePolicyDeny({ tool: "x", reason: POLICY_REASON, gateway_id: null });
    expect(deny.policyId).toBe("launchpad_payout_admin_only-qtv_30w04g");
    expect(policyDenyHref(deny)).toBe("/v2/governance");
  });
});

describe("restoredPolicyDeny", () => {
  it("rebuilds the card from a history row", () => {
    const deny = restoredPolicyDeny({ text: POLICY_REASON, name: "hr-database___create_payout" });
    expect(deny).toEqual({
      tool: "hr-database___create_payout",
      reason: POLICY_REASON,
      policyId: "launchpad_payout_admin_only-qtv_30w04g",
      gatewayId: null,
      stage: "input",
      at: null,
    });
    expect(policyDenyHref(deny)).toBe("/v2/governance");
  });

  it("links to the agent's gateway, over a window that reaches the saved call", () => {
    const deny = restoredPolicyDeny({
      text: POLICY_REASON,
      name: "shop___refund",
      gateway_id: "shopgw-1",
      at: "2026-12-21T04:30:00Z", // 3.5 h before NOW
    });
    expect(deny.gatewayId).toBe("shopgw-1");
    expect(policyDenyHref(deny, NOW)).toBe(
      "/v2/governance?view=gateway&gateway=shopgw-1&section=decisions&range=6h",
    );
  });
});

describe("restoredPolicyDeny time", () => {
  it("reads a zone-less ledger timestamp as UTC, whatever the browser's zone", () => {
    const naive = restoredPolicyDeny({ text: POLICY_REASON, name: "x", gateway_id: "g", at: "2026-12-21T07:30:00.123456" });
    const zoned = restoredPolicyDeny({ text: POLICY_REASON, name: "x", gateway_id: "g", at: "2026-12-21T07:30:00.123Z" });
    expect(naive.at).toBe(Date.parse("2026-12-21T07:30:00.123Z"));
    expect(zoned.at).toBe(naive.at);
    expect(policyDenyHref(naive, NOW)).toContain("range=1h");
  });
});

describe("rangeAround", () => {
  it("picks the narrowest Decisions window that still holds the call", () => {
    const at = (hoursAgo: number) => NOW - hoursAgo * 3_600_000;
    expect(rangeAround(at(0), NOW)).toBe("1h");
    expect(rangeAround(at(0.99), NOW)).toBe("1h");
    expect(rangeAround(at(1), NOW)).toBe("6h");
    expect(rangeAround(at(7), NOW)).toBe("24h");
    expect(rangeAround(at(30), NOW)).toBe("7d");
    expect(rangeAround(null, NOW)).toBe("1h");
  });
});

describe("guardrail output blocks", () => {
  const BLOCKED = "Output blocked by policy: Policy evaluation denied due to g_interrupt-_u4z0d_68n";

  it("carries the output stage from the live event", () => {
    const deny = livePolicyDeny({ tool: "crm___lookup", reason: "Policy evaluation denied due to g_interrupt-_u4z0d_68n", stage: "output" });
    expect(deny.stage).toBe("output");
    expect(deny.policyId).toBe("g_interrupt-_u4z0d_68n");
  });

  it("is recognised again from a restored history row", () => {
    const deny = restoredPolicyDeny({ text: `Tool execution failed: ${BLOCKED}`, name: "crm___lookup" });
    expect(deny.stage).toBe("output");
    expect(deny.policyId).toBe("g_interrupt-_u4z0d_68n");
  });
});
