/** The agent pages and the shell around every page: one Chinese word for an agent, one word per status. */
import { readFileSync } from "node:fs";

import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { api, type AgentInfo, type AssistantApproval, type AssistantEvalOperation } from "../../../lib/api";
import type { DeployedAgent } from "../../../lib/assistant";
import { mount, stubDom } from "../../../lib/mount-for-tests";
import zh from "../../../locales/zh-CN/common.json";
import { V2_NAV } from "../../nav";
import { V2Agents } from "../Agents";
import { NextStepsCard } from "../assistant/NextSteps";
import { Outcome } from "../assistant/Proposal";
import { RecentAgents } from "../home/RecentAgents";

vi.mock("../../../auth/auth-context", async (original) => ({
  ...(await original<object>()), useAuth: () => ({ isAdmin: true, can: () => true }),
}));
vi.mock("../../../workspace/workspace-context", async (original) => ({
  ...(await original<object>()), useWorkspace: () => ({ current: { id: "w", tier: "dev" }, workspaces: [] }),
}));
vi.mock("../../../workspace/project-context", async (original) => ({
  ...(await original<object>()), useProject: () => ({ current: null, projects: [] }),
}));

/** "Agent" for an agent — not in a product name, a path, a package or an identifier. */
const WORD =
  /(?<![\w./@-])(?!(?<=Strands |Greenlight for )Agents\b)[Aa]gents?(?!\w| (?:SDK|IDE|Context|Insights|Registry|OAuth)|-(?:to-|DLC))/;
const GAP = /智能体 [\u4e00-\u9fff]|[\u4e00-\u9fff] 智能体/;

const copy = new Map<string, string>();
(function walk(node: object, at: string) {
  for (const [key, value] of Object.entries(node)) {
    if (typeof value === "string") copy.set(at + key, value);
    else walk(value as object, `${at}${key}.`);
  }
})(zh, "");

/** Copy whose keys the pages put together, or get from the server. */
const WHOLE = new RegExp(`^(${[
  "v2\\.(agents|nav|palette|onboard|connections|myConnections|registry\\.demo|workspaces\\.tierHint)", "v3\\.(nav|create)",
  "delegation|templates|strandsBuilder|studioRetired|inboundAuth|agentTools|glossary|apiErrors",
].join("|")})\\.`);

const SOURCES = import.meta.glob<string>(
  [
    "./*.{ts,tsx}", "../Agents.tsx", "../../../lib/agent-admin/*.ts", "../../../workspace/useProdLock.ts",
    "../../../lib/{agent-spec,agent-tools-text,delegation,identity-ui,inbound-auth,storage-mounts}.ts",
    "../../{CommandPalette,V2Shell}.tsx", "../../nav.ts", "../{Connections,MyConnections}.tsx", "../connections/*.{ts,tsx}", "../registry/A2ADemo.tsx",
    "../../../v3/{CommandPalette,Shell}.tsx", "../../../v3/nav.ts", "../../../v3/pages/Create.tsx", "../../../v3/pages/create/*.{ts,tsx}", "!**/*.test.*",
  ],
  { query: "?raw", import: "default", eager: true },
);

/** The keys a source names: whole ones, and every key under the start of a template (`a.b.${x}`). */
function keysIn(source: string): string[] {
  const named = [...source.matchAll(/["'`]([A-Za-z]\w*(?:\.\w+)+)["'`]/g)].map((m) => m[1]).filter((key) => copy.has(key));
  const starts = [...source.matchAll(/`([A-Za-z]\w*\.(?:\w+\.)*)\$\{/g)].map((m) => m[1]);
  return [...named, ...[...copy.keys()].filter((key) => starts.some((start) => key.startsWith(start)))];
}

describe("the Chinese copy of the agent pages and the shell", () => {
  const keys = new Set([
    ...Object.values(SOURCES).flatMap(keysIn),
    ...[...copy.keys()].filter((key) => WHOLE.test(key)),
  ]);

  it("is found", () => {
    expect(Object.keys(SOURCES).length).toBeGreaterThan(40);
    for (const key of [
      "v2.agents.new", "create.configure.byocModelsHint", "identity.mode.as_agent", "network.sub", "storage.mount.noteByo",
      "v2.contextLayer.wizard.noteStrands", "apiErrors.agent.not_found", "apiErrors.promotion.v1_retired",
      "v2.nav.groupBuild", "v2.palette.placeholder", "v2.workspaces.tierHint.prod", "v2.myConnections.empty", "registry.a2aDemo.noHits", "v3.create.wayIdeSub",
    ]) expect(keys, key).toContain(key);
  });

  it("calls an agent 智能体, without a space next to Chinese", () => {
    // the glossary entry also gives the English word, to look it up by
    expect(copy.get("glossary.name.agent")).toBe("智能体（Agent）");
    const wrong = [...keys].filter((key) => key !== "glossary.name.agent" && (WORD.test(copy.get(key)!) || GAP.test(copy.get(key)!)));
    expect(wrong.map((key) => `${key}: ${copy.get(key)}`)).toEqual([]);
  });

  it("calls the management page and the card of an agent the same on every page of V2 and V3", () => {
    const everywhere = import.meta.glob<string>(["../../**/*.{ts,tsx}", "../../../v3/**/*.{ts,tsx}", "!**/*.test.*"], { query: "?raw", import: "default", eager: true });
    const used = [...new Set(Object.values(everywhere).flatMap(keysIn))].map((key) => `${key}: ${copy.get(key)}`);
    expect(used.filter((line) => /智能体(管理|名片)/.test(line)).length).toBeGreaterThan(10);
    expect(used.filter((line) => /agent ?(管理|名片)/i.test(line))).toEqual([]);
  });

  it("names a menu group the same where another page does", () => {
    const { categories, sections } = JSON.parse(readFileSync(new URL("../../../../../backend/app/data/video_sections.json", import.meta.url), "utf8")) as {
      categories: { id: string; title: Record<string, string> }[];
      sections: { id: string; title: Record<string, string> }[];
    };
    for (const lng of ["en", "zh-CN"]) {
      const t = i18n.getFixedT(lng);
      expect(categories.map(({ id, title }) => [id, title[lng]])).toEqual(V2_NAV.map((group) => [group.key, t(group.labelKey)]));
    }
    expect(sections.filter(({ title }) => WORD.test(title["zh-CN"]))).toEqual([]);
    expect(copy.get("v3.greenlight.eyebrow")).toBe(`${copy.get("v2.nav.groupRun")} · Greenlight`);
  });

  it("tells an agent from a product name", () => {
    for (const bad of ["新建 Agent", "子 Agent（内置）", "Claude Agent SDK Agent", "Strands Agent", "3 个 agents"]) expect(bad).toMatch(WORD);
    for (const good of [
      "Claude Agent SDK", "AgentCore Runtime", "Agent IDE", "Agent Context", "Agent-to-Agent 协议", "Agent-DLC", "Agent OAuth 客户端",
      "AWS Greenlight for Agents", "Strands Agents", ".claude/agents", "strands-agents-tools", "agentic",
    ]) expect(good).not.toMatch(WORD);
  });
});

describe("an agent's status", () => {
  let page: ReturnType<typeof mount>;
  let opened = 0;
  beforeAll(() => {
    stubDom();
    // a deploying agent makes the page poll
    Object.assign(window, { setInterval: () => 0, clearInterval: () => undefined });
    vi.stubGlobal("fetch", () => new Promise(() => undefined));
  });
  beforeEach(() => {
    page = mount();
  });
  afterEach(() => page.unmount());

  const show = async (over: Partial<AgentInfo>, lng: string) => {
    await i18n.changeLanguage(lng);
    vi.spyOn(api, "getAgent").mockResolvedValue({
      id: "a1", name: "lab-service", display_name: null, method: "zip_runtime", status: "active", error: null, spec: {},
      arn: "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/lab", system: null, version: "1", revision: 1,
      invoke_capability: { eligible: false }, deployments: [], created_at: "2026-07-01T00:00:00", updated_at: "2026-07-10T00:00:00",
      ...over,
    } as unknown as AgentInfo);
    vi.spyOn(api, "agentVersions").mockResolvedValue({
      latest_version: "3", ledger_version: "3",
      versions: [{ version: "3", status: "READY" }, { version: "2", status: "UPDATE_FAILED" }, { version: "1", status: "SOMETHING_NEW" }],
      endpoints: [{ name: "DEFAULT", live_version: "3", target_version: "3", status: "UPDATING" }],
    } as unknown as Awaited<ReturnType<typeof api.agentVersions>>);
    await page.render(<MemoryRouter key={++opened} initialEntries={["/v2/agents?view=detail&id=a1"]}><V2Agents /></MemoryRouter>);
    return page.text();
  };

  it("has the list's words on the home page and in the architect too", async () => {
    await i18n.changeLanguage("en");
    for (const [status, word] of [["active", "Running"], ["deploying", "Deploying"], ["failed", "Failed"], ["something_new", "something_new"]]) {
      const agent = { id: "a1", name: "lab-service", display_name: null, method: "harness", status, created_at: null, deployments: [] } as unknown as AgentInfo;
      await page.render(<MemoryRouter><RecentAgents agents={[agent]} loading={false} error={null} onRetry={() => undefined} /></MemoryRouter>);
      expect(page.text()).toContain(word);
      expect(page.text()).not.toContain(status.toUpperCase());
      const approval = { agent_name: "lab-service", agent_status: status, job_id: "j1", job_status: null } as unknown as AssistantApproval;
      await page.render(<MemoryRouter><Outcome revision={1} approval={approval} job={null} agent={null} /></MemoryRouter>);
      expect(page.text()).toContain(`lab-service${word}`);
    }
  });

  it("has the list's words in the architect's next steps", async () => {
    vi.spyOn(api, "listEvaluationRuns").mockReturnValue(new Promise(() => undefined));
    const operation = { resources: [] } as unknown as AssistantEvalOperation;
    const says = async (deployed: Partial<DeployedAgent>, lng: string) => {
      await i18n.changeLanguage(lng);
      await page.render(<MemoryRouter><NextStepsCard operation={operation} proposal={null} deployed={{ agentId: null, agentName: "lab", agentStatus: null, jobStatus: null, ...deployed }} /></MemoryRouter>);
      return page.text();
    };
    expect(await says({ agentStatus: "deploying", jobStatus: "running" }, "en")).toContain("(Deploying)");
    expect(await says({ agentStatus: "deploying", jobStatus: "running" }, "zh-CN")).toContain("（部署中）");
    expect(await says({ agentStatus: "something_new" }, "zh-CN")).toContain("（something_new）");
    expect(await says({ jobStatus: "queued" }, "en")).toContain("(queued)");
  });

  it("has the list's words for a status, not the stored value", async () => {
    for (const [status, en, cn] of [["active", "Running", "运行中"], ["deploying", "Deploying", "部署中"], ["failed", "Failed", "失败"], ["deleted", "Deleted", "已删除"]] as const) {
      const text = await show({ status }, "en");
      expect(text).toContain(`lab-service${en}`);
      expect(text).not.toContain(status.toUpperCase());
      expect(await show({ status }, "zh-CN")).toContain(`lab-service${cn}`);
    }
  });

  it("says what AWS reports for a version in those words too, and a value it does not know as it is", async () => {
    const en = await show({}, "en");
    for (const word of ["Ready", "Failed", "Deploying", "SOMETHING_NEW"]) expect(en).toContain(word);
    expect(en).not.toMatch(/READY|UPDATE_FAILED|UPDATING/);
    const cn = await show({}, "zh-CN");
    for (const word of ["就绪", "失败", "部署中", "SOMETHING_NEW"]) expect(cn).toContain(word);
  });
});
