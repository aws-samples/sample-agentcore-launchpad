import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { mount, stubDom } from "../lib/mount-for-tests";
import { V2Shell } from "./V2Shell";

// names a narrow top bar cuts with "…"
const WORKSPACE = "Production · ap-northeast-1";
const USER = "alexandra.montgomery";
const bound = vi.hoisted(() => ({ switchable: true }));
vi.mock("../auth/auth-context", async (original) => ({
  ...(await original<object>()),
  useAuth: () => ({ isAdmin: true, authRequired: true, username: USER, logout: async () => undefined, can: () => true }),
}));
vi.mock("../workspace/workspace-context", async (original) => {
  const workspace = { id: "w", name: "Production", region: "ap-northeast-1", tier: "dev" };
  return { ...(await original<object>()), useWorkspace: () => ({ workspaces: [workspace], current: workspace, select: () => undefined }) };
});
vi.mock("../workspace/project-context", async (original) => {
  const project = { id: "p", name: "customer-service-platform", role: "member", permissions: [] };
  return {
    ...(await original<object>()),
    useProject: () => ({ projects: [project], current: project, switchable: bound.switchable, boundProjects: 2, select: () => undefined }),
  };
});
vi.mock("../workspace/useProjectLabel", () => ({ useProjectLabel: () => (p: { name: string }) => p.name }));

describe("the names in the top bar", () => {
  let page: ReturnType<typeof mount>;
  beforeAll(async () => {
    stubDom();
    Object.assign(document, { querySelector: () => null, body: { classList: { add: () => undefined, remove: () => undefined } } });
    vi.stubGlobal("localStorage", { getItem: () => null, setItem: () => undefined });
    vi.stubGlobal("fetch", () => new Promise(() => undefined));
    await i18n.changeLanguage("en");
  });
  beforeEach(() => { page = mount(); });
  afterEach(() => page.unmount());
  const draw = () => page.render(<MemoryRouter initialEntries={["/v2/agents"]}><V2Shell /></MemoryRouter>);

  it.each([
    ["v2-workspace-select", WORKSPACE, true],
    ["v2-project-select", "customer-service-platform", true],
    ["v2-project-chip", "customer-service-platform", false],
    ["v2-user-name", USER, true],
  ])("%s: whole in its text, for a screen reader, and on hover", async (testId, name, switchable) => {
    bound.switchable = switchable;
    await draw();
    // "…" is drawn by CSS: the text itself is never cut (topbar-css.test.ts has the rules)
    expect(page.find(testId)?.textContent).toContain(name);
    expect(page.props(testId)?.title).toContain(name);
    expect(page.props(testId)?.className).toMatch(/v2-top-scope|v2-user-name/);
  });
});
