/** The agents list, mounted: its words, its order, what a row offers and the failure line. */
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { agentPermissions } from "../../../lib/agent-admin/permissions";
import { api, type AgentInfo } from "../../../lib/api";
import { mount, stubDom } from "../../../lib/mount-for-tests";
import { rowEntries } from "../../../v3/pages/agents-list/rows";
import { V2Agents } from "../Agents";
import { menuTop } from "./menuTop";

const caller = vi.hoisted(() => ({ isAdmin: true, tier: "dev" }));
vi.mock("../../../auth/auth-context", async (original) => ({
  ...(await original<object>()), useAuth: () => ({ isAdmin: caller.isAdmin, can: () => true }),
}));
vi.mock("../../../workspace/workspace-context", async (original) => ({
  ...(await original<object>()), useWorkspace: () => ({ current: { id: "w", tier: caller.tier }, workspaces: [] }),
}));
vi.mock("../../../workspace/project-context", async (original) => ({
  ...(await original<object>()), useProject: () => ({ current: null, projects: [] }),
}));

const agent = (over: Partial<AgentInfo> = {}): AgentInfo =>
  ({
    id: "a1", name: "lab-service", display_name: null, method: "zip_runtime", status: "active", error: null, spec: {},
    system: null, version: "1", revision: 1, invoke_capability: { eligible: true },
    created_at: "2026-07-01T00:00:00", updated_at: "2026-07-10T00:00:00", ...over,
  }) as AgentInfo;

describe("what a row's menu offers", () => {
  const methods: AgentInfo["method"][] = ["harness", "zip_runtime", "container", "studio", "byoc", "discovered_runtime"];
  const statuses: AgentInfo["status"][] = ["draft", "deploying", "active", "failed"];
  const flags = [true, false];
  const PRESET = { managed: true as const, key: "x", label: "X", skill_version: "1", protected_actions: [] };

  it("is usable exactly when the row's buttons were", () => {
    let usable = 0;
    for (const method of methods) for (const status of statuses) for (const system of [null, PRESET])
      for (const canDeploy of flags) for (const canDelete of flags) for (const canConvert of flags)
        for (const isAdmin of flags) for (const locked of flags) {
          const perms = agentPermissions({ canDeploy, canDelete, canConvert, isAdmin, locked, lockTitle: "prod" });
          const a = agent({ method, status, system });
          const before = [
            perms.canEdit(a) && !locked && "edit",
            perms.canConvert(a) && !locked && "convert",
            perms.canDelete(a) && !locked && (method === "discovered_runtime" ? "remove" : "delete"),
          ].filter(Boolean);
          const now = rowEntries(a, perms).filter((e) => !e.disabled).map((e) => e.key);
          expect(now, JSON.stringify({ method, status, system: !!system, canDeploy, canDelete, canConvert, isAdmin, locked })).toEqual(before);
          usable += now.length;
        }
    expect(usable).toBeGreaterThan(0);
  });
});

describe("where the menu opens", () => {
  it("is under its button, above it when the window ends, and never off the screen", () => {
    expect(menuTop({ top: 100, bottom: 120 }, 130, 900)).toBe(126);
    expect(menuTop({ top: 840, bottom: 860 }, 130, 900)).toBe(704);
    expect(menuTop({ top: 60, bottom: 80 }, 200, 220)).toBe(12);
  });
});

describe("the list", () => {
  const list = vi.spyOn(api, "listAgents");
  let page: ReturnType<typeof mount>;
  let opened = 0;
  beforeAll(() => {
    stubDom();
    // a deploying agent makes the page poll
    Object.assign(window, { setInterval: () => 0, clearInterval: () => undefined });
  });
  beforeEach(() => {
    Object.assign(caller, { isAdmin: true, tier: "dev" });
    page = mount();
  });
  afterEach(() => page.unmount());
  const show = async (agents: AgentInfo[], lng: string, search = "") => {
    await i18n.changeLanguage(lng);
    list.mockResolvedValue({ agents });
    // a new key: each call opens the page afresh
    await page.render(<MemoryRouter key={++opened} initialEntries={[`/v2/agents${search}`]}><V2Agents /></MemoryRouter>);
    return page.text();
  };

  it("opens in the order of the time it shows", async () => {
    const text = await show([
      agent({ id: "1", name: "first", updated_at: "2026-07-10T00:00:00" }),
      agent({ id: "2", name: "second", updated_at: "2026-07-15T00:00:00" }),
      agent({ id: "3", name: "third", updated_at: "2026-07-09T00:00:00" }),
    ], "en");
    expect([..."second first third".split(" ")].map((n) => text.indexOf(n))).toEqual(
      [..."second first third".split(" ")].map((n) => text.indexOf(n)).sort((a, b) => a - b));
  });

  it("offers chat, and no separate View", async () => {
    const text = await show([agent()], "zh-CN");
    expect(text).toContain("对话");
    for (const gone of ["查看", "编辑配置", "删除"]) expect(text).not.toContain(gone);
  });

  it("says why a deploy failed in one line, from the masked summary and never from the raw error", async () => {
    const failed = { status: "failed" as const, error: "ValidationException: api_key=sk-live-1 refused" };
    const text = await show([agent({ ...failed, error_summary: "the role is missing a permission" })], "en");
    expect(text).toContain("the role is missing a permission");
    expect(text).not.toContain("sk-live-1");
    expect(await show([agent(failed)], "en")).not.toContain("sk-live-1");
    // a member reads the same sentence
    caller.isAdmin = false;
    const member = await show([agent({ ...failed, error_summary: "the role is missing a permission" })], "en");
    expect(member).toContain("the role is missing a permission");
    expect(member).not.toContain("sk-live-1");
    // a reason left over from an earlier attempt is not shown on a running agent
    expect(await show([agent({ error_summary: "old reason" })], "en")).not.toContain("old reason");
  });

  it("uses one word for a status in the cards and in the rows", async () => {
    const text = await show([agent(), agent({ id: "2", status: "deploying" }), agent({ id: "3", status: "failed" })], "en");
    for (const word of ["Running", "Deploying", "Failed"]) expect(text.split(word).length - 1).toBe(2);
    expect(text).not.toMatch(/ACTIVE|DEPLOYING|FAILED/);
  });

  it("calls it 智能体 in Chinese, in every state of the page", async () => {
    const word = /(?<![A-Za-z])Agents?(?![A-Za-z]| SDK)/;
    expect(await show([agent({ system: { managed: true, key: "x", label: "X", skill_version: "1", protected_actions: [] } })], "zh-CN")).not.toMatch(word);
    expect(await show([], "zh-CN")).not.toMatch(word);
    Object.assign(caller, { isAdmin: false, tier: "prod" });
    const locked = await show([agent()], "zh-CN", "?q=zzz");
    expect(locked).toContain("这是生产工作区");
    expect(locked).not.toMatch(word);
  });

  it("offers a way out when the filters match nothing, not when there is nothing to filter", async () => {
    expect(await show([agent()], "zh-CN", "?q=zzz")).toContain("清除筛选");
    expect(await show([], "zh-CN", "?q=zzz")).not.toContain("清除筛选");
    expect(await show([agent()], "zh-CN")).not.toContain("清除筛选");
  });
});
