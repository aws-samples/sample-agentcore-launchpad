/** What the agents list does when it is used: its "⋯" menus over a list that refreshes itself,
 *  the actions behind them, and the order and filters. */
import { act } from "react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { api, type AgentInfo } from "../../../lib/api";
import { layout, mount, stubDom } from "../../../lib/mount-for-tests";
import { V2Agents } from "../Agents";

const caller = vi.hoisted(() => ({ isAdmin: true, tier: "dev", can: true }));
const dialog = vi.hoisted(() => ({ props: null as null | { open: boolean; title: string; onConfirm: () => void } }));
vi.mock("../../../auth/auth-context", async (original) => ({
  ...(await original<object>()), useAuth: () => ({ isAdmin: caller.isAdmin, can: () => caller.can }),
}));
vi.mock("../../../workspace/workspace-context", async (original) => ({
  ...(await original<object>()), useWorkspace: () => ({ current: { id: "w", tier: caller.tier }, workspaces: [] }),
}));
vi.mock("../../../workspace/project-context", async (original) => ({
  ...(await original<object>()), useProject: () => ({ current: null, projects: [] }),
}));
vi.mock("../../../lib/useAgentProjectPick", () => ({ useAgentProjectPick: () => ({ projectId: "p" }) }));
vi.mock("./ProjectCard", async (original) => ({ ...(await original<object>()), ProjectField: () => null }));
// the real one needs a browser's focus and keys
vi.mock("../../ui", async (original) => ({
  ...(await original<object>()),
  Confirm: (props: { open: boolean; title: string; body: React.ReactNode; onConfirm: () => void }) => {
    dialog.props = props;
    return props.open ? <div data-testid="confirm">{props.title}{props.body}</div> : null;
  },
}));

const agent = (name: string, updated: number, over: Partial<AgentInfo> = {}): AgentInfo =>
  ({
    id: `id-${name}`, name, display_name: null, method: "harness", status: "active", error: null, spec: {}, system: null,
    version: "1", revision: 1, invoke_capability: { eligible: true },
    created_at: "2026-07-01T00:00:00", updated_at: `2026-07-10T00:00:${String(updated).padStart(2, "0")}`, ...over,
  }) as AgentInfo;
/** a deploy somewhere in the list: the page then reads it again every few seconds */
const busy = agent("zzz", 1, { status: "deploying" });
const three = () => [agent("aaa", 30), agent("bbb", 20), agent("ccc", 10), busy];

const list = vi.spyOn(api, "listAgents");
const remove = vi.spyOn(api, "deleteAgent").mockResolvedValue(undefined as never);
const convert = vi.spyOn(api, "convertAgent").mockResolvedValue({ agent: agent("bbb-rt", 40) } as never);
vi.spyOn(api, "getAgent").mockReturnValue(new Promise(() => undefined));

let page: ReturnType<typeof mount>;
let url = "";
let poll: () => void;
let listeners: Record<string, Set<() => void>>;
const Url = () => {
  const { pathname, search } = useLocation();
  url = pathname + search;
  return null;
};
beforeAll(async () => {
  stubDom();
  await i18n.changeLanguage("en");
});
beforeEach(() => {
  Object.assign(caller, { isAdmin: true, tier: "dev", can: true });
  vi.clearAllMocks();
  dialog.props = null;
  listeners = {};
  Object.assign(window, {
    innerHeight: 900,
    setInterval: (run: () => void) => { poll = run; return 1; },
    clearInterval: () => undefined,
    addEventListener: (type: string, run: () => void) => (listeners[type] ??= new Set()).add(run),
    removeEventListener: (type: string, run: () => void) => listeners[type]?.delete(run),
  });
  Object.assign(document.documentElement, { clientWidth: 1280 });
  page = mount();
  // rows of 60 px: an element is where its row is
  layout.rect = (node) => {
    const row = page.all("data-testid", "v2-agents-table")[0]?.childNodes[1]?.childNodes.findIndex((tr) => tr.contains(node)) ?? 0;
    return { top: 300 + row * 60, bottom: 328 + row * 60, left: 1180, right: 1208 };
  };
});
afterEach(async () => {
  await page.unmount();
  layout.rect = () => ({});
});

const show = async (agents: AgentInfo[], search = "") => {
  list.mockResolvedValue({ agents });
  await page.render(<MemoryRouter initialEntries={[`/v2/agents${search}`]}><Url /><V2Agents /></MemoryRouter>);
};
const refresh = async (agents: AgentInfo[]) => {
  list.mockResolvedValue({ agents });
  await act(async () => poll());
};
const click = (testId: string) => act(async () => (page.props(testId)?.onClick as () => void)());
const openMenu = (name: string) => click(`v2-agents-row-menu-${name}`);
const menus = () => page.all("role", "menu").length;
const focused = () => ((document.activeElement as unknown) === page.find("v2-agents-row-menu-bbb") ? "bbb's button" : "elsewhere");
const names = () => page.all("data-testid", "v2-agents-table")[0].childNodes[1].childNodes.map((tr) => tr.childNodes[0].childNodes[0].childNodes[0].textContent);

describe("an open menu while the list refreshes", () => {
  beforeEach(async () => {
    await show(three());
    await openMenu("bbb");
    expect(menus()).toBe(1);
  });

  it("stays when nothing moved", async () => {
    await refresh(three());
    expect(menus()).toBe(1);
  });

  it.each([
    ["another agent moves above it", () => [agent("aaa", 30), agent("bbb", 20), agent("ccc", 40), busy]],
    ["a new agent appears above it", () => [agent("ddd", 50), ...three()]],
    ["an agent above it is gone", () => three().slice(1)],
  ])("closes, and gives the focus back to its own button, when %s", async (_, next) => {
    await refresh(next());
    expect(menus()).toBe(0);
    expect(focused()).toBe("bbb's button");
  });

  it("goes away with its agent, and leaves no listener behind", async () => {
    await refresh(three().filter((a) => a.name !== "bbb"));
    expect(menus()).toBe(0);
    expect([...(listeners.scroll ?? [])]).toEqual([]);
  });

  it("closes when what it offers changes, so that no other entry slides under the pointer", async () => {
    await refresh(three().map((a) => (a.name === "bbb" ? { ...a, status: "deploying" as const } : a)));
    expect(menus()).toBe(0);
    expect(focused()).toBe("bbb's button");
  });

  it("closes when the permissions go, and does not open by itself when they return", async () => {
    caller.can = false;
    await refresh(three());
    expect(menus()).toBe(0);
    caller.can = true;
    await refresh(three());
    expect(page.find("v2-agents-row-menu-bbb")).not.toBeNull();
    expect(menus()).toBe(0);
  });

  it("closes when the page scrolls", async () => {
    await act(async () => listeners.scroll.forEach((run) => run()));
    expect(menus()).toBe(0);
  });
});

describe("what an entry does", () => {
  it("edits the menu's own agent", async () => {
    await show(three());
    await openMenu("bbb");
    await click("v2-agent-edit-bbb");
    expect(url).toBe("/v2/agents?view=edit&id=id-bbb");
  });

  it.each([
    ["delete", "Delete agent", remove, ["id-bbb"]],
    ["convert", "Convert to runtime", convert, ["id-bbb", "p"]],
  ] as const)("%s asks first, and then acts on that agent though the list changed meanwhile", async (key, title, call, args) => {
    await show(three());
    await openMenu("bbb");
    await click(`v2-agent-${key}-bbb`);
    expect(page.find("confirm")?.textContent).toContain(title);
    expect(page.find("confirm")?.textContent).toContain("bbb");
    expect(menus()).toBe(0);
    await refresh([agent("ddd", 50), agent("ccc", 40), agent("aaa", 30), agent("bbb", 20), busy]);
    expect(page.find("confirm")?.textContent).toContain("bbb");
    expect(remove).not.toHaveBeenCalled();
    expect(convert).not.toHaveBeenCalled();
    await act(async () => dialog.props?.onConfirm());
    expect(call.mock.calls).toEqual([args]);
    expect(remove.mock.calls.length + convert.mock.calls.length).toBe(1);
  });

  it("removes an imported runtime behind its own question", async () => {
    await show([agent("imp", 5, { method: "discovered_runtime" })]);
    await openMenu("imp");
    await click("v2-agent-delete-imp");
    expect(page.find("confirm")?.textContent).toContain("Remove imported runtime");
    expect(remove).not.toHaveBeenCalled();
  });

  it("is nothing when the entry is grey", async () => {
    Object.assign(caller, { isAdmin: false, tier: "prod" });
    await show(three());
    await openMenu("bbb");
    for (const key of ["edit", "convert", "delete"]) {
      expect(page.props(`v2-agent-${key}-bbb`)?.["aria-disabled"]).toBe(true);
      await click(`v2-agent-${key}-bbb`);
    }
    expect(url).toBe("/v2/agents");
    expect(page.find("confirm")).toBeNull();
    expect(menus()).toBe(1);
  });
});

describe("why an entry is grey", () => {
  const why = (testId: string) => {
    const id = page.props(testId)?.["aria-describedby"] as string | undefined;
    return id ? page.all("id", id).map((n) => n.textContent).join() : null;
  };

  it("is each entry's own reason", async () => {
    Object.assign(caller, { isAdmin: false, tier: "prod" });
    await show([agent("bbb", 20, { status: "deploying" })]);
    await openMenu("bbb");
    expect(why("v2-agent-edit-bbb")).toBe("A deploy is in progress for this agent.");
    expect(why("v2-agent-delete-bbb")).toMatch(/^This is a production workspace/);
  });

  it("is said once for entries that share it, and not for one that works", async () => {
    Object.assign(caller, { isAdmin: false, tier: "prod" });
    await show([agent("bbb", 20)]);
    await openMenu("bbb");
    expect(["edit", "convert", "delete"].map((k) => why(`v2-agent-${k}-bbb`))).toEqual(Array(3).fill(why("v2-agent-edit-bbb")));
    expect(page.find("v2-agents-row-menu-bbb") && page.text().split("This is a production workspace").length - 1).toBe(2); // the page's notice, and the menu
    Object.assign(caller, { isAdmin: true, tier: "dev" });
    await refreshPage([agent("ccc", 20, { status: "deploying" })]);
    await openMenu("ccc");
    expect(why("v2-agent-edit-ccc")).toBe("A deploy is in progress for this agent.");
    expect(why("v2-agent-delete-ccc")).toBeNull();
  });
  const refreshPage = async (agents: AgentInfo[]) => {
    await page.unmount();
    page = mount();
    await show(agents);
  };
});

describe("the order and the filters", () => {
  const many = () => Array.from({ length: 30 }, (_, i) => agent(`agent-${String(i).padStart(2, "0")}`, i));
  const next = () => act(async () => {
    const button = page.all("type", "button").find((n) => n.textContent === "Next") as unknown as Record<string, { onClick: () => void }>;
    button[Object.keys(button).find((k) => k.startsWith("__reactProps$"))!].onClick();
  });

  it("start from the first page again when either changes", async () => {
    await show(many());
    await next();
    expect(page.text()).toContain("2 / 3");
    await click("v2-agents-table-sort-name");
    expect(page.text()).toContain("1 / 3");
    expect(names()[0]).toBe("agent-00");
    await next();
    await act(async () => (page.props("v2-agents-search")?.onChange as (e: unknown) => void)({ target: { value: "agent" } }));
    expect(page.text()).toContain("1 / 3");
  });

  it("keep apart: clearing the filters keeps the order", async () => {
    await show(three(), "?q=nothing&status=failed&method=byoc&sort=-name");
    await click("v2-agents-clear");
    expect(url).toBe("/v2/agents?sort=-name");
    expect(names()).toEqual(["zzz", "ccc", "bbb", "aaa"]);
  });
});
