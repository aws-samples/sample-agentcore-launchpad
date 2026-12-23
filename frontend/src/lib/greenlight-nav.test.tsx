import type { ReactElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../auth/auth-context";
import i18n from "../i18n";
import { closePalette, openPalette } from "../v2/palette";
import { V2Shell } from "../v2/V2Shell";
import type { Command } from "../v3/CommandPalette";
import { NORMAL_HIDDEN } from "../v3/nav";
import { V3Shell } from "../v3/Shell";
import { ProjectContext, type ProjectContextValue } from "../workspace/project-context";
import { WorkspaceContext, type WorkspaceContextValue } from "../workspace/workspace-context";
import type { Workspace } from "./api";
import { greenlightApi, type GreenlightStatus } from "./api/greenlight";
import type { AccessProject } from "./api/projects";
import { greenlightQuestion, loadGreenlightOffer, resetGreenlightOfferForTests } from "./greenlight-nav";
import { setNavMode } from "./nav-mode";

// The Greenlight entry of both consoles' menus and ⌘K: whoever may neither use nor read
// Greenlight does not see it. The shells are rendered whole, so the wiring is under test too.

// Static rendering wants a server snapshot, which most of the shells' stores do not give,
// and warns about every layout effect, which it does not run.
vi.mock("react", async (original) => {
  const react = await original<typeof import("react")>();
  return {
    ...react,
    useLayoutEffect: () => undefined,
    useSyncExternalStore: <T,>(subscribe: (l: () => void) => () => void, get: () => T) =>
      react.useSyncExternalStore(subscribe, get, get),
  };
});

/** What `GET /api/nav/hidden-modules` answered, for either shell's `useLoad`. */
const menu = vi.hoisted(() => ({ hidden: null as string[] | null }));
const canned = vi.hoisted(() => (original: object) => ({
  ...original,
  useLoad: (_fetch: unknown, key: string) => ({
    data: /shell-hidden/.test(key) && menu.hidden
      ? { hidden: menu.hidden, updated_by: "admin", updated_at: "2026-12-01T00:00:00" } : null,
    error: null, failure: null, loading: false, reload: () => undefined,
  }),
}));
vi.mock("../v2/hooks", async (original) => canned(await original<object>()));
vi.mock("../v3/hooks", async (original) => canned(await original<object>()));
/** V3's ⌘K renders nothing while closed: its page commands are read off the props. */
const palette = vi.hoisted(() => ({ pages: [] as { id: string }[] }));
vi.mock("../v3/CommandPalette", () => ({
  CommandPalette: ({ pages }: { pages: Command[] }) => {
    palette.pages = pages;
    return null;
  },
}));

const project = (id: string, permissions = ["project.use"]): AccessProject => ({
  id, name: id, status: "active", is_default: false, is_workspace_default: false, permissions,
  role_sources: [], bypass: false, department_id: null, department_name: null,
});
interface Caller {
  isAdmin?: boolean;
  project?: AccessProject | null;
  workspaceId?: string;
}

const READABLE: GreenlightStatus = { enabled: true, read_only: true, refund_lab: false };
const OPERABLE = { enabled: true, installed: true, admin_only: false } as GreenlightStatus;
const RESTRICTED: GreenlightStatus = { enabled: true, restricted: true };
const DISABLED: GreenlightStatus = { enabled: false };

const status = vi.spyOn(greenlightApi, "status");

const questionOf = ({ isAdmin = false, project: p = project("p1"), workspaceId = "w1" }: Caller) =>
  greenlightQuestion({ isAdmin, username: "kim", workspaceId, project: p });

/** What the shell's effect does for this caller (static rendering runs no effects). */
async function ask(caller: Caller) {
  const question = questionOf(caller);
  if (question) await loadGreenlightOffer(question);
}

function render(shell: ReactElement, caller: Caller, at: string) {
  const { isAdmin = false, project: p = project("p1"), workspaceId = "w1" } = caller;
  const auth = {
    authRequired: true, username: "kim", role: isAdmin ? "admin" : "member", email: null,
    accountExpiresAt: null, builtin: false, accountSource: "local", isAdmin,
    can: () => isAdmin, logout: async () => undefined,
  } as AuthContextValue;
  const workspace = { id: workspaceId, name: workspaceId, region: "us-east-1" } as Workspace;
  const workspaces: WorkspaceContextValue = {
    workspaces: [workspace], current: workspace, allWorkspaces: isAdmin,
    select: () => undefined, refresh: async () => undefined,
  };
  const projects: ProjectContextValue = {
    projects: p ? [p] : [], current: p, switchable: false, boundProjects: 1,
    select: () => undefined, refresh: async () => undefined, managedDepartments: [],
  };
  return renderToStaticMarkup(
    <MemoryRouter initialEntries={[at]}>
      <AuthContext.Provider value={auth}>
        <WorkspaceContext.Provider value={workspaces}>
          <ProjectContext.Provider value={projects}>{shell}</ProjectContext.Provider>
        </WorkspaceContext.Provider>
      </AuthContext.Provider>
    </MemoryRouter>,
  );
}

/** Where the entry shows: each console's simplified and full menu, and its ⌘K. */
function seen(caller: Caller) {
  const out: Record<string, boolean> = {};
  for (const mode of ["business", "expert"] as const) {
    setNavMode(mode);
    openPalette();
    const v2 = render(<V2Shell />, caller, "/v2");
    closePalette();
    const v3 = render(<V3Shell />, caller, "/v3");
    // the menus did render: an entry everyone keeps is there
    expect(v2).toContain('data-testid="v2-nav-/v2/observability"');
    expect(v3).toContain('href="/v3/observability"');
    expect(palette.pages.map((c) => c.id)).toContain("p:/v3/observability");
    expect(v2).toContain('data-testid="v2-cmdk-opt-page:/v2/observability"');
    out[`v2 ${mode}`] = v2.includes('data-testid="v2-nav-/v2/greenlight"');
    out[`v3 ${mode}`] = v3.includes('href="/v3/greenlight"');
    out[`v2 ⌘K ${mode}`] = v2.includes('data-testid="v2-cmdk-opt-page:/v2/greenlight"');
    out[`v3 ⌘K ${mode}`] = palette.pages.some((c) => c.id === "p:/v3/greenlight");
  }
  return out;
}
const everywhere = (value: boolean) => Object.fromEntries(
  ["business", "expert"].flatMap((m) => [`v2 ${m}`, `v3 ${m}`, `v2 ⌘K ${m}`, `v3 ⌘K ${m}`]).map((k) => [k, value]),
);

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {}, querySelector: () => null });
  // V3's module groups start folded: open the one Greenlight is in
  vi.stubGlobal("localStorage", {
    getItem: (key: string) => (key === "launchpad_v3_rail_open" ? '{"run":true}' : null),
    setItem: () => undefined,
  });
  await i18n.changeLanguage("en");
});

beforeEach(() => {
  menu.hidden = null;
  status.mockReset();
  resetGreenlightOfferForTests();
});

afterEach(() => closePalette());

describe("the Greenlight entry in V2, V3 and both ⌘K", () => {
  it.each([
    ["may read it (members_read)", READABLE, true],
    ["may operate it (admin_only off)", OPERABLE, true],
    ["is kept out (admin_only without members_read)", RESTRICTED, false],
    ["has Greenlight off or misconfigured", DISABLED, false],
  ])("a member who %s", async (_name, answer, shown) => {
    status.mockResolvedValue(answer);
    await ask({});
    expect(status).toHaveBeenCalledExactlyOnceWith("p1");
    expect(seen({})).toEqual(everywhere(shown));
  });

  it("is not there before the status answers", async () => {
    let answer: (value: GreenlightStatus) => void = () => undefined;
    status.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    expect(seen({})).toEqual(everywhere(false));
    const asked = ask({});
    expect(seen({})).toEqual(everywhere(false));
    answer(READABLE);
    await asked;
    expect(seen({})).toEqual(everywhere(true));
  });

  it("is not there when the status failed, also after it had answered", async () => {
    status.mockResolvedValueOnce(READABLE);
    await ask({});
    status.mockRejectedValueOnce(new Error("boom"));
    await ask({});
    expect(seen({})).toEqual(everywhere(false));
  });

  it("a project viewer (no project.use) does not see it, and nothing is asked", async () => {
    const viewer = { project: project("p1", []) };
    await ask(viewer);
    expect(status).not.toHaveBeenCalled();
    expect(seen(viewer)).toEqual(everywhere(false));
    // nor on what the same project answered while they still held the key
    status.mockResolvedValue(READABLE);
    await ask({});
    expect(seen(viewer)).toEqual(everywhere(false));
  });

  it("a caller in no project does not see it, and nothing is asked", async () => {
    await ask({ project: null });
    expect(status).not.toHaveBeenCalled();
    expect(seen({ project: null })).toEqual(everywhere(false));
  });

  it("an administrator always sees it, and nothing is asked", async () => {
    await ask({ isAdmin: true });
    expect(status).not.toHaveBeenCalled();
    expect(seen({ isAdmin: true })).toEqual(everywhere(true));
    expect(seen({ isAdmin: true, project: null })).toEqual(everywhere(true));
  });

  it("stays hidden when Menu settings hid it, for whoever may read it and for an administrator", async () => {
    status.mockResolvedValue(READABLE);
    await ask({});
    menu.hidden = ["/v2/greenlight"];
    expect(seen({})).toEqual(everywhere(false));
    expect(seen({ isAdmin: true })).toEqual(everywhere(false));
    // the Normal preset does not hide it
    menu.hidden = [...NORMAL_HIDDEN];
    expect(seen({})).toEqual(everywhere(true));
  });
});

describe("switching project or workspace", () => {
  const other = { project: project("p2") };

  it("does not carry one project's answer over, and asks the next one", async () => {
    status.mockImplementation(async (id) => (id === "p1" ? READABLE : RESTRICTED));
    await ask({});
    expect(seen({})).toEqual(everywhere(true));
    // the first render after the switch, before the new question is even asked
    expect(seen(other)).toEqual(everywhere(false));
    await ask(other);
    expect(status).toHaveBeenLastCalledWith("p2");
    expect(seen(other)).toEqual(everywhere(false));
    await ask({});
    expect(seen({})).toEqual(everywhere(true));
  });

  it("asks again for the same project in another workspace, and for another account", () => {
    const base = { isAdmin: false, username: "kim", workspaceId: "w1", project: project("p1") };
    const key = greenlightQuestion(base)?.key;
    expect(greenlightQuestion({ ...base })?.key).toBe(key);
    for (const change of [{ workspaceId: "w2" }, { username: "lee" }, { project: project("p2") }]) {
      expect(greenlightQuestion({ ...base, ...change })?.key).not.toBe(key);
    }
  });

  it("drops an answer that arrives after the switch", async () => {
    let late: (value: GreenlightStatus) => void = () => undefined;
    status.mockReturnValueOnce(new Promise((resolve) => { late = resolve; }));
    const first = ask({});
    status.mockResolvedValueOnce(READABLE);
    await ask(other);
    late(RESTRICTED);
    await first;
    expect(seen(other)).toEqual(everywhere(true));
  });
});
