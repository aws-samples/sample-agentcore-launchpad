/** What the accounts pages, the Command center and the rail do with an account that ends and a
 *  project that is archived — mounted, since the parts are tested on their own elsewhere. */
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { mount, stubDom } from "../lib/mount-for-tests";
import { V2Users } from "../v2/pages/Users";
import { V3Home } from "./pages/Home";
import { V3Users } from "./pages/Users";
import { V3Shell } from "./Shell";

const at = vi.hoisted(() => ({ project: "active" }));
vi.mock("../auth/auth-context", async (original) => ({
  ...(await original<object>()),
  useAuth: () => ({ isAdmin: true, role: "admin", authRequired: true, username: "admin", builtin: true, logout: async () => undefined, can: () => true }),
}));
vi.mock("../workspace/workspace-context", async (original) => {
  const workspace = { id: "w", name: "Dev", region: "us-west-2", tier: "dev" };
  return { ...(await original<object>()), useWorkspace: () => ({ workspaces: [workspace], current: workspace, select: () => undefined }) };
});
vi.mock("../workspace/project-context", async (original) => ({
  ...(await original<object>()),
  useProject: () => {
    const project = { id: "p", name: "shop", status: at.project, permissions: [] };
    return { projects: [project], current: project, switchable: false, boundProjects: 1, select: () => undefined, managedDepartments: [] };
  },
}));

vi.mock("./ThemeSwitch", () => ({ ThemeSwitch: () => null }));

const account = (username: string, source: "local" | "sso") => ({
  id: username, username, email: `${username}@example.com`, role: "member", status: "active", state: "expired", source,
  expires_at: "2026-12-30T00:00:00+00:00", days_remaining: 0, expires_soon: false, created_at: "2026-12-01T00:00:00+00:00",
  last_login_at: null, login_count: 0, permissions: {}, workspaces: [], projects: [],
});
const agent = { id: "a", name: "helper", display_name: "门店助手", method: "harness", status: "failed", version: "1", error: null, error_summary: "缺少权限", updated_at: "2027-01-01T00:00:00" };
const ANSWERS: [RegExp, unknown][] = [
  [/^\/api\/users\/stats/, { total: 2, pending: 0, active: 0, expired: 2, disabled: 0, expiring_soon: 0, registrations: [], top_domains: [], valid_days: 7 }],
  [/^\/api\/users\?/, { items: [account("corp", "sso"), account("local", "local")], total: 2, limit: 25, offset: 0, builtin: null }],
  [/^\/api\/agents$/, { agents: [agent] }],
  [/^\/api\/inbox/, { workspace_id: "w", generated_at: "", total: 0, items: [] }],
  [/^\/api\/nav\/hidden-modules/, { hidden: ["/v3/gate"] }],
  [/^\/api\/observability\/dashboard/, { tiles: { traces: { total: 0, ok: 0, error: 0 }, error_rate: 0, latency: { p50_ms: null, p95_ms: null }, sessions: { total: 0, agents: 0 }, tokens: { est_cost_usd: null } }, series: [] }],
  [/^\/api\/overview\/online-quality/, { mean: null, scores: 0, sessions: 0, agents: 0, configs: 0 }],
];

let page: ReturnType<typeof mount>;
const asked: string[] = [];
beforeAll(async () => {
  stubDom();
  Object.assign(document, { querySelector: () => null, body: { classList: { add: () => undefined, remove: () => undefined } } });
  Object.assign(window, { setInterval: () => 0, clearInterval: () => undefined, setTimeout: () => 0, clearTimeout: () => undefined });
  vi.stubGlobal("localStorage", { getItem: () => null, setItem: () => undefined, removeItem: () => undefined });
  vi.stubGlobal("fetch", async (url: string) => {
    asked.push(url);
    const hit = ANSWERS.find(([path]) => path.test(url));
    return hit ? new Response(JSON.stringify(hit[1]), { status: 200 }) : new Promise(() => undefined);
  });
  await i18n.changeLanguage("zh-CN");
});
beforeEach(() => { at.project = "active"; asked.length = 0; page = mount(); });
afterEach(() => page.unmount());
const open = async (path: string, node: ReactNode) => {
  await page.render(<MemoryRouter key={path} initialEntries={[path]}>{node}</MemoryRouter>);
  // one read waits for another: the release states for the agents and the menu
  for (let i = 0; i < 5; i++) await page.render(<MemoryRouter key={path} initialEntries={[path]}>{node}</MemoryRouter>);
  return page.text();
};

describe("the accounts pages", () => {
  it("V3 offers the filter the home page links to, and asks the backend for it", async () => {
    expect(await open("/v3/users?status=expiring", <V3Users />)).toContain("待审批有效3 天内到期已过期已禁用");
    expect(asked.filter((u) => u.startsWith("/api/users?"))[0]).toContain("status=expiring");
  });

  const SSO = "下次登录时会自动续期，不需要手动延期";
  const LOCAL = "延长有效期即可恢复访问";
  it.each([["V2", <V2Users key="2" />, "/v2/users"], ["V3", <V3Users key="3" />, "/v3/users"]])(
    "%s: an expired single sign-on account's page does not ask for an extension", async (_, node, path) => {
      const sso = await open(`${path}?view=detail&user=corp`, node);
      expect(sso).toContain(SSO);
      expect(sso).not.toContain(LOCAL);
      const local = await open(`${path}?view=detail&user=local`, node);
      expect(local).toContain(LOCAL);
      expect(local).not.toContain(SSO);
    });
});

describe("a failed agent of the current project", () => {
  it("is something to handle on the Command center, and nothing once the project is archived", async () => {
    expect(await open("/v3", <V3Home />)).toContain("有 1 件事要处理");
    at.project = "archived";
    const archived = await open("/v3?again", <V3Home />);
    expect(archived).toContain("一切正常，没有要处理的事");
    expect(archived).not.toContain("门店助手 部署失败");
  });

  it("is counted beside 智能体 in the rail on the same terms", async () => {
    expect(await open("/v3/agents", <V3Shell />)).toMatch(/智能体1对话/);
    at.project = "archived";
    expect(await open("/v3/agents?again", <V3Shell />)).toMatch(/智能体对话/);
  });
});
