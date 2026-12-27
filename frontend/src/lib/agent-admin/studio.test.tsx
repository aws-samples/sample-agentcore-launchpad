import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";

import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../i18n";
import en from "../../locales/en/common.json";
import zh from "../../locales/zh-CN/common.json";
import { V2_NAV } from "../../v2/nav";
import { palettePages } from "../../v2/palette";
import { StudioAgentSettings } from "../../v2/pages/agents/StudioAgentSettings";
import { hostedGroups } from "../../v3/nav";
import type { AgentInfo } from "../api";
import { editPath } from "./edit";
import { isRetiredStudioLink, retiredStudioTarget, studioKeyNames, studioRedeploySpec } from "./studio";

vi.mock("../../auth/auth-context", async (load) => ({
  ...(await load<object>()),
  useAuth: () => ({ can: () => true, isAdmin: true }),
}));

const SPEC = {
  name: "flow-agent",
  method: "studio",
  system_prompt: "s",
  code: "print('from the canvas')",
  requirements: ["strands-agents[openai]==1.68.0"],
  env: { OPENAI_API_KEY: "old", OTHER: "x" },
  network: { profile_id: "np-1" },
  filesystem: { mounts: [{ storage_id: "st-1" }] },
  inbound_auth: { mode: "jwt" },
  studio_flow: { nodes: [{ data: { modelProvider: "OpenAI" } }], edges: [], graphMode: false },
};

describe("old canvas links", () => {
  it("open the create page with a notice, in the console the member uses", () => {
    expect(retiredStudioTarget("", "v3")).toBe("/v3/create?retired=studio");
    expect(retiredStudioTarget("", "v2")).toBe("/v2/agents?view=new&retired=studio");
    for (const version of ["v2", "v3"] as const) {
      expect(isRetiredStudioLink(new URL(retiredStudioTarget("", version), "http://x").searchParams)).toBe(true);
    }
    expect(isRetiredStudioLink(new URLSearchParams("view=new"))).toBe(false);
  });

  it("open the agent's settings when they carried one, never the canvas again", () => {
    const to = retiredStudioTarget("?agent=a%201", "v3");
    expect(to).toBe("/v2/agents?view=edit&id=a%201");
    expect(editPath({ id: "a 1", method: "studio" })).toBe(to);
  });

  it("the route redirects instead of answering not-found", () => {
    const app = readFileSync(join(SRC, "App.tsx"), "utf-8");
    expect(app).toContain('<Route path="create/studio" element={<RetiredStudioRedirect />} />');
  });
});

const SRC = fileURLToPath(new URL("../../", import.meta.url));

function sources(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sources(path);
    return /\.(ts|tsx)$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

describe("no entrance is left", () => {
  it("only the redirect and the breadcrumb table know the old path", () => {
    const hits = sources(SRC)
      .filter((path) => /["'`]\/?create\/studio/.test(readFileSync(path, "utf-8")))
      .map((path) => path.slice(SRC.length));
    expect(hits.sort()).toEqual(["App.tsx", "layout/nav.ts"]);
  });

  it("not in the V2 sidebar, the V3 rail or the command palette", () => {
    const text = JSON.stringify([
      V2_NAV.map((g) => g.items.map((i) => [i.to, i.also])),
      hostedGroups(true).map((g) => g.items.map((i) => [i.to, i.also])),
      palettePages(true, new Set()).map((p) => p.to),
    ]);
    expect(text).not.toContain("studio");
  });

  it("no page calls a removed endpoint", () => {
    const gone = /\/api\/(execute|conversations|fix-code|generate-code)\b/;
    expect(sources(SRC).filter((path) => gone.test(readFileSync(path, "utf-8")))).toEqual([]);
  });

  it("the copy that still says Studio is about existing agents, usage history or AWS Workshop Studio", () => {
    const strings = (node: unknown, path = ""): [string, string][] =>
      typeof node === "string" ? [[path, node]] :
        Object.entries(node as object).flatMap(([k, v]) => strings(v, path ? `${path}.${k}` : k));
    const allowed = /^(studioRetired\.|topbar\.labGuideTitle$|apiErrors\.agent\.(studio_retired|inbound_auth_unsupported)$|evalPage\.newRun\.sub$|canaryPage\.candidateCode|v2\.pipelines\.ac\.method\.studio$|v2\.usage\.source\.|v2\.budgets\.turnEstimateHint$|v[23]\.models\.role\.studio_fallback_model_id\.|v3\.agent\.editMenu\.studio$)/;
    for (const tree of [en, zh]) {
      const left = strings(tree).filter(([key, text]) => /studio/i.test(text) && !allowed.test(key));
      expect(left).toEqual([]);
    }
  });
});

describe("studioRedeploySpec", () => {
  it("sends the stored spec as it is when nothing was changed", () => {
    expect(studioRedeploySpec(SPEC)).toEqual(SPEC);
    expect(studioRedeploySpec(SPEC, { keys: { OPENAI_API_KEY: "  " } })).toEqual(SPEC);
  });

  it("changes only the network, and public is an explicit null", () => {
    expect(studioRedeploySpec(SPEC, { networkId: "np-2" })).toEqual({ ...SPEC, network: { profile_id: "np-2" } });
    expect(studioRedeploySpec(SPEC, { networkId: "" })).toEqual({ ...SPEC, network: null });
  });

  it("rotates a key and keeps the rest of env", () => {
    expect(studioRedeploySpec(SPEC, { keys: { OPENAI_API_KEY: " new " } })).toEqual({
      ...SPEC, env: { OPENAI_API_KEY: "new", OTHER: "x" },
    });
  });
});

describe("studioKeyNames", () => {
  it("lists the stored provider keys, and OpenAI's for an OpenAI node without one", () => {
    expect(studioKeyNames(SPEC)).toEqual(["OPENAI_API_KEY"]);
    expect(studioKeyNames({ ...SPEC, env: null })).toEqual(["OPENAI_API_KEY"]);
    expect(studioKeyNames({ env: { BEDROCK_API_KEY: "b" } })).toEqual(["BEDROCK_API_KEY"]);
    // Mantle without a key signs with the execution role: nothing to enter
    expect(studioKeyNames({ studio_flow: { nodes: [{ data: { modelProvider: "Amazon Bedrock (Mantle)" } }, null] } })).toEqual([]);
  });
});

describe("a Studio agent's settings page", () => {
  beforeAll(() => {
    vi.stubGlobal("document", { documentElement: {} });
  });

  const render = async (lng: "en" | "zh-CN", patch: Partial<AgentInfo> = {}) => {
    await i18n.changeLanguage(lng);
    const agent = { id: "a1", name: "flow-agent", method: "studio", status: "active", spec: SPEC, ...patch } as unknown as AgentInfo;
    return renderToStaticMarkup(<MemoryRouter><StudioAgentSettings agent={agent} /></MemoryRouter>);
  };

  it("says the canvas is retired and where to go on, in both languages", async () => {
    const html = await render("en");
    expect(html).toContain("The Strands Studio canvas is retired");
    expect(html).toContain("Bring your own code");
    expect(await render("zh-CN")).toContain("Strands Studio 画布已下线");
  });

  it("offers the code, a redeploy, the network and the key, but never the stored key's value", async () => {
    const html = await render("en");
    for (const id of ["v2-studio-source", "v2-studio-byoc", "v2-studio-download", "v2-studio-redeploy-submit", "v2-agent-network", "v2-studio-key-OPENAI_API_KEY"]) {
      expect(html).toContain(`data-testid="${id}"`);
    }
    expect(html).not.toContain('value="old"');
  });

  it("locks the settings while a deploy runs and says so when no code is stored", async () => {
    const html = await render("en", { status: "deploying", spec: { ...SPEC, code: null } as unknown as AgentInfo["spec"] });
    expect(html).toContain("A deployment is in progress");
    expect(html).not.toContain("v2-studio-redeploy-submit");
    expect(html).toContain("No generated code is stored");
  });
});
