import { describe, expect, it } from "vitest";
import { buildAgentSpec, type AgentFormCatalogs } from "./agent-spec";
import { matchesRecipe, recipeText, refundForm, type ReadyLab } from "./refund-workshop";

const local: ReadyLab = {
  enabled: true, name: "other-lab",
  recipe: { runtime: { model_id: "global.amazon.nova-2-lite-v1:0", system_prompt: "Use sources" } },
};
const catalogs: AgentFormCatalogs = {
  gatewayTargets: [], remoteMcp: [], storedGatewayConfig: {},
  kbInfo: (id) => ({ kb_id: id, name: id, description: "" }),
};
const fixture = (s: string) => {
  const bytes = new TextEncoder().encode(s);
  return { size: bytes.length, arrayBuffer: async () => bytes.buffer } as File;
};

describe("classroom export and rebind", () => {
  it("exports only the trusted recipe and resets every previous identifier", async () => {
    const file = recipeText(local);
    expect(file).not.toContain("other-lab");
    expect(await matchesRecipe(fixture(file), local)).toBe(true);
    const form = refundForm(local, "new-project");
    expect(form.agentContext).toBeNull();
    form.agentContext = { id: "ac-new", name: "New", via: "direct", tools: ["AgenticRetrieveStream"] };
    const spec = buildAgentSpec(form, catalogs);
    expect(spec).toMatchObject({
      method: "zip_runtime", protocol: "http", refund_workshop: true, strands_harness: true,
      memory: { short_term: false, long_term: false }, inbound_auth: { mode: "iam" },
      tools: [], agent_context: { agent_context_id: "ac-new", via: "direct" },
    });
    expect(spec).not.toHaveProperty("env");
  });

  it.each(["arbitrary", "credential", "approval", "code", "session", "account", "__proto__"])(
    "rejects additional keys including %s", async (field) => {
      const file = JSON.stringify({ ...local.recipe, [field]: true }, null, 2);
      expect(await matchesRecipe(fixture(file), local)).toBe(false);
    },
  );

  it("rejects same-length edits, duplicate keys and oversized files without parsing them", async () => {
    const original = recipeText(local);
    // A normal parser would keep the final key. Match the byte length as well
    // so the duplicate must be rejected by the content comparison.
    const runtime = JSON.stringify(local.recipe.runtime);
    const duplicate = `{"runtime":1,"runtime":${runtime}}`.padEnd(original.length);
    expect(JSON.parse(duplicate)).toEqual(local.recipe);
    expect(fixture(duplicate).size).toBe(fixture(original).size);
    for (const value of [original.replaceAll("Use", "Run"), duplicate, "a".repeat(70000)]) {
      expect(await matchesRecipe(fixture(value), local)).toBe(false);
    }
  });
});

it.each(["np-default", "np-manual", ""])("serializes the reviewed local placement %s", (id) => {
  const form = { ...refundForm(local, "shop-a"), networkVpc: !!id, networkProfileId: id };
  const spec = JSON.parse(JSON.stringify(buildAgentSpec(form, catalogs)));
  expect(spec.network).toEqual(id ? { profile_id: id } : undefined);
  expect(recipeText(local)).not.toContain("network");
});
