import type { ReactNode } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { AgentInfo, InboxInfo, InboxItem, ObsDashboard, OnlineQuality } from "../../../lib/api";
import type { ReleaseState } from "../../../lib/dlc";
import { HomeNotes } from "./HomeNotes";
import { headline, type HomeSources, readHome } from "./todo";
import { TodoPanel } from "./TodoPanel";
import { WorkspaceContext } from "../../../workspace/workspace-context";
import type { Workspace } from "../../../lib/api";

const agent = (id: string, status: AgentInfo["status"], over: Partial<AgentInfo> = {}) =>
  ({ id, name: id, display_name: null, status, updated_at: "2027-01-01T10:00:00", error: null, error_summary: null, ...over }) as AgentInfo;
const traffic = (total: number, error: number) =>
  ({ tiles: { traces: { total, ok: total - error, error }, error_rate: total ? error / total : 0, latency: { p50_ms: 1, p95_ms: 2 } } }) as unknown as ObsDashboard;
const quality = (mean: number | null, scores = 10) => ({ mean, scores, sessions: 3, agents: 1, configs: 1 }) as OnlineQuality;
const item = (key: string, severity: InboxItem["severity"], count: number, over: Partial<InboxItem> = {}): InboxItem =>
  ({ key, severity, count, to: "/v2/agents", sample: [], ...over });
const inbox = (...items: InboxItem[]): InboxInfo => ({ workspace_id: "default", generated_at: "", total: 0, items });
const read = <T,>(data: T | null, error: string | null = null, loading = false) => ({ data, error, loading });

/** An administrator's healthy page with the release gate hidden (the default menu). */
const healthy = (over: Partial<HomeSources> = {}): HomeSources => ({
  agents: read([agent("a", "active")]),
  releases: null,
  traffic: read(traffic(100, 1)),
  quality: read(quality(0.9)),
  inbox: read(inbox()),
  ...over,
});
const html = (node: ReactNode) => renderToStaticMarkup(<MemoryRouter>{node}</MemoryRouter>);
const title = (s: HomeSources) => headline(i18n.t.bind(i18n), readHome(s));
const sum = (s: HomeSources) => readHome(s).todo.reduce((n, row) => n + row.count, 0);

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("zh-CN");
});

describe("the headline and the list", () => {
  it("says all is well only when every source answered and nothing is waiting", () => {
    expect(title(healthy())).toBe("一切正常，没有要处理的事");
    expect(readHome(healthy()).todo).toEqual([]);
    expect(html(<TodoPanel home={readHome(healthy())} onRetry={() => undefined} />)).toContain("都检查过了");
  });

  it("never disagree: the headline counts exactly what the list holds", () => {
    const s = healthy({
      agents: read([agent("a", "active"), agent("b", "failed", { error_summary: "no permission" }), agent("c", "deploying")]),
      traffic: read(traffic(100, 98)),
      inbox: read(inbox(item("accounts_pending", "action", 3), item("accounts_expiring", "warn", 1), item("agents_unevaluated", "info", 28))),
    });
    const home = readHome(s);
    expect(home.count).toBe(6);
    expect(sum(s)).toBe(6);
    expect(title(s)).toBe("有 6 件事要处理");
    const out = html(<TodoPanel home={home} onRetry={() => undefined} />);
    expect(out).toContain('data-count="6"');
    expect(out).not.toContain("从未评估");
  });

  it("puts an error rate over the card's red line first, and not one at it", () => {
    const s = healthy({ agents: read([agent("b", "failed")]), traffic: read(traffic(182, 178)) });
    const [first, second] = readHome(s).todo;
    expect([first.kind, second.kind]).toEqual(["error_rate", "deploy_failed"]);
    expect(html(<TodoPanel home={readHome(s)} onRetry={() => undefined} />)).toContain("近 24 小时有 97.8% 的请求出错");
    expect(readHome(healthy({ traffic: read(traffic(100, 5)) })).count).toBe(0);
    expect(readHome(healthy({ traffic: read(traffic(0, 0)) })).count).toBe(0);
  });

  it("follows the online-quality card: red is on the list, no score is no problem", () => {
    expect(readHome(healthy({ quality: read(quality(0.49)) })).todo[0].kind).toBe("quality_low");
    expect(readHome(healthy({ quality: read(quality(0.5)) })).count).toBe(0);
    expect(readHome(healthy({ quality: read(quality(null, 0)) })).count).toBe(0);
  });
});

describe("a source that did not answer", () => {
  const broken: [string, Partial<HomeSources>][] = [
    ["agents", { agents: read<AgentInfo[]>(null, "boom") }],
    ["traffic", { traffic: read<ObsDashboard>(null, "boom") }],
    ["quality", { quality: read<OnlineQuality>(null, "boom") }],
    ["inbox", { inbox: read<InboxInfo>(null, "boom") }],
    ["releases", { releases: { ...read({ states: {}, unavailable: 0, unchecked: 3 }) } }],
  ];
  it.each(broken)("%s: nothing found is not all well", (key, over) => {
    const home = readHome(healthy(over));
    expect(home.missing).toEqual([key]);
    expect(title(healthy(over))).toBe("有状态没读到，还不能确定是否正常");
    expect(html(<TodoPanel home={home} onRetry={() => undefined} />)).not.toContain("都检查过了");
  });

  it("is a floor for the count when something was found", () => {
    expect(title(healthy({ agents: read([agent("b", "failed")]), traffic: read<ObsDashboard>(null, "boom") })))
      .toBe("至少有 1 件事要处理");
  });

  it("says how many agents' releases were not read", () => {
    const home = readHome(healthy({ releases: read({ states: {}, unavailable: 1, unchecked: 27 }) }));
    expect(html(<TodoPanel home={home} onRetry={() => undefined} />)).toContain("28 个智能体的发布放行");
  });

  it("stays unread when it failed again after an earlier answer", () => {
    expect(readHome(healthy({ traffic: read(traffic(100, 1), "boom") })).missing).toEqual(["traffic"]);
  });

  it("still loading is neither: the page says it is checking", () => {
    const loading = healthy({ traffic: read<ObsDashboard>(null, null, true) });
    expect(title(loading)).toBe("正在检查……");
    expect(title({ ...loading, agents: read([agent("b", "failed")]) })).toBe("有 1 件事要处理");
  });
});

describe("failed deploys", () => {
  const failed = agent("b", "failed", { display_name: "门店助手", error_summary: "执行角色缺少权限" });
  const entry = (id: string, over = {}) => ({
    id, type: "deploy_agent", name: id, to: `/v2/agents?view=detail&id=${id}`, at: "2027-01-01T09:00:00", reason: "r", project: null, ...over,
  });

  it("names the agent, says why, and opens it", () => {
    const out = html(<TodoPanel home={readHome(healthy({ agents: read([failed]) }))} onRetry={() => undefined} />);
    expect(out).toContain("门店助手");
    expect(out).toContain("执行角色缺少权限");
    expect(out).toContain('href="/v3/agents?id=b"');
  });

  it("is one row for an agent both reads know, and the list's word wins", () => {
    const both = inbox(item("deploys_failed", "action", 2, { entries: [entry("b"), entry("a")] }));
    const home = readHome(healthy({ agents: read([failed, agent("a", "active")]), inbox: read(both) }));
    expect(home.todo.map((r) => r.key)).toEqual(["deploy_failed:b"]);
  });

  it("of another project opens it in that project", () => {
    const other = inbox(item("deploys_failed", "action", 1, { entries: [entry("z", { project: { id: "shop", name: "门店" } })] }));
    const home = readHome(healthy({ inbox: read(other) }));
    expect(home.todo[0].to).toBe("/v3/agents?id=z&project=shop");
    expect(html(<TodoPanel home={home} onRetry={() => undefined} />)).toContain("门店");
  });
});

describe("other work", () => {
  it("lists each failed job by what it was, not as a number", () => {
    const jobs = inbox(item("jobs_failed", "warn", 1, {
      entries: [{ id: "j", type: "storage_provision", name: null, to: "/v3/storage", at: null, reason: "bucket is taken", project: null }],
    }));
    const out = html(<TodoPanel home={readHome(healthy({ inbox: read(jobs) }))} onRetry={() => undefined} />);
    expect(out).toContain("创建或删除存储失败");
    expect(out).toContain("bucket is taken");
    expect(out).toContain('href="/v3/storage"');
  });

  it("outside access that is paused opens the agent's access tab, in its project", () => {
    const box = inbox(item("external_entry_paused", "action", 1, {
      entries: [{ id: "z", type: "external_entry_paused", name: "门店助手", to: "/v2/agents?view=detail&id=z&focus=external-entry", at: null,
        reason: null, reasons: ["old_template"], project: { id: "shop", name: "门店" } }],
    }));
    const home = readHome(healthy({ inbox: read(box) }));
    expect(home.todo[0].to).toBe("/v3/agents?id=z&tab=access&project=shop");
    const out = html(<TodoPanel home={home} onRetry={() => undefined} />);
    expect(out).toContain("门店助手 的对外入口已停用");
    expect(out).toContain("它是用旧模板发布的，能运行命令。");
  });

  const release = (over = {}) => ({
    id: "p1", type: "promotion_execute", name: "门店助手", to: "/v2/promotions?view=detail&id=p1", at: null, reason: "smoke test failed",
    project: { id: "shop", name: "门店" }, source: { id: "dev", name: "Dev" }, target: { id: "prod", name: "Prod" }, workspace: null, ...over,
  });
  const inWorkspace = (current: string, listed: string[], node: ReactNode) => {
    const workspaces = listed.map((id) => ({ id, name: id })) as Workspace[];
    return html(
      <WorkspaceContext.Provider value={{
        workspaces, current: { id: current } as Workspace, allWorkspaces: true, select: () => undefined, refresh: async () => undefined,
      }}>{node}</WorkspaceContext.Provider>);
  };
  const panel = (entry: ReturnType<typeof release>) => {
    const box = inbox(item("jobs_failed", "warn", 1, { entries: [entry] }));
    return <TodoPanel home={readHome(healthy({ inbox: read(box), projectId: "shop" }))} onRetry={() => undefined} />;
  };

  it("a failed release says what went where and opens that release", () => {
    const out = html(panel(release()));
    expect(out).toContain("门店助手 发布到 Prod 失败");
    expect(out).toContain('href="/v3/releases?id=p1"');
    expect(out).not.toContain("来自工作区");
  });

  it("one from another workspace says so and switches there, project included", () => {
    const entry = release({ workspace: { id: "dev", name: "Dev" } });
    const out = inWorkspace("prod", ["prod", "dev"], panel(entry));
    expect(out).toContain("来自工作区 Dev");
    expect(out).toContain('data-workspace="dev"');
    expect(out).not.toContain("/v3/releases");
    const [row] = readHome(healthy({ inbox: read(inbox(item("jobs_failed", "warn", 1, { entries: [entry] }))), projectId: "shop" })).todo;
    expect(row.to).toBe("/v3/releases?id=p1&project=shop");
  });

  it("a workspace the console does not list is no dead link", () => {
    const out = inWorkspace("prod", ["prod"], panel(release({ workspace: { id: "dev", name: "Dev" } })));
    expect(out).toContain('href="/v2/workspaces"');
    expect(out).not.toContain("data-workspace");
  });

  it("each release to review is a row with its agent, its project and its own link", () => {
    const review = (id: string, project: string) =>
      ({ ...release(), id, type: "promotion_review", name: `助手${id}`, to: `/v2/promotions?view=detail&id=${id}`, reason: "新提示词", project: { id: project, name: project } });
    const home = readHome(healthy({
      projectId: "shop", inbox: read(inbox(item("promotions_pending", "action", 2, { entries: [review("p1", "shop"), review("p2", "hr")] }))),
    }));
    expect(home.count).toBe(2);
    const out = html(<TodoPanel home={home} onRetry={() => undefined} />);
    expect(out).toContain("助手p1 申请发布到 Prod，等待审批");
    expect(out).toContain('href="/v3/releases?id=p1"');
    expect(out).toContain('href="/v3/releases?id=p2&amp;project=hr"');
    expect(out).toContain("hr · 新提示词");
  });

  it("a failed project purge names the project and opens its settings", () => {
    const out = html(panel({ ...release(), type: "project_purge", name: "旧项目", to: "/v3/projects?id=old&tab=settings", project: null as never }));
    expect(out).toContain("清除项目 旧项目 失败");
    expect(out).toContain('href="/v3/projects?id=old&amp;tab=settings"');
  });

  it("keeps a kind it does not know rather than dropping it", () => {
    const home = readHome(healthy({ inbox: read(inbox(item("brand_new", "action", 2))) }));
    expect(home.count).toBe(2);
    expect(html(<TodoPanel home={home} onRetry={() => undefined} />)).toContain("2 项待办");
  });

  it("says how many things are folded away, so the page adds up to its headline", () => {
    const home = readHome(healthy({
      agents: read(Array.from({ length: 6 }, (_, i) => agent(`f${i}`, "failed"))),
      inbox: read(inbox(item("accounts_pending", "action", 3))),
    }));
    expect(home.count).toBe(9);
    expect(html(<TodoPanel home={home} onRetry={() => undefined} />)).toContain("还有 4 项");
  });

  it("shows five rows and folds the rest", () => {
    const home = readHome(healthy({ agents: read(Array.from({ length: 8 }, (_, i) => agent(`f${i}`, "failed"))) }));
    const out = html(<TodoPanel home={home} onRetry={() => undefined} />);
    expect(out.match(/data-testid="v3-todo-row"/g)).toHaveLength(5);
    expect(out).toContain("还有 3 项");
  });

  it("counts releases waiting, blocked or undecided", () => {
    const pending = (verdict: string | null) =>
      ({ state: { endpoint_mode: "live" }, pending: { decision: "pending", gate_report: verdict ? { verdict } : {}, created_at: "2027-01-01" } }) as unknown as ReleaseState;
    const s = healthy({
      agents: read([agent("w", "active"), agent("x", "active"), agent("y", "active")]),
      releases: read({ states: { w: pending(null), x: pending("BLOCKED"), y: pending("INVALID") }, unavailable: 0, unchecked: 0 }),
    });
    expect(readHome(s).todo.map((r) => r.kind)).toEqual(["gate_blocked", "gate_invalid", "release_waiting"]);
  });
});

describe("accounts that expire", () => {
  const soon = (count: number, names: string[]) =>
    item("accounts_expiring", "warn", count, { as_one: true, to: "/v2/users?status=expiring", sample: names });
  const expired = (count: number) => item("accounts_expired", "info", count, { to: "/v2/users?status=expired" });
  const five = ["an.li", "bo.sun", "chen.wu", "dan.xu", "er.hu"];
  const real = healthy({ inbox: read(inbox(soon(7, five), expired(120))) });

  it("are one thing to handle, however many", () => {
    const home = readHome(real);
    expect([home.count, sum(real), title(real)]).toEqual([1, 1, "有 1 件事要处理"]);
    const out = html(<TodoPanel home={home} onRetry={() => undefined} />);
    expect(out).toContain('data-count="1"');
    expect(out).toContain("7 个账号将在 3 天内到期");
    expect(out).toContain("最早到期：an.li、bo.sun、chen.wu、dan.xu、er.hu");
    expect(out).toContain('href="/v3/users?status=expiring"');
    expect(out).not.toContain("120");
  });

  it("names them plainly when it names them all", () => {
    const out = html(<TodoPanel home={readHome(healthy({ inbox: read(inbox(soon(1, ["an.li"]))) }))} onRetry={() => undefined} />);
    expect(out).toContain("1 个账号将在 3 天内到期");
    expect(out).toContain("an.li");
    expect(out).not.toContain("最早到期");
  });

  it("already expired are a quiet line under the list, with their list", () => {
    const out = html(<HomeNotes home={readHome(real)} />);
    expect(out).toContain("120 个账号已过期");
    expect(out).toContain('href="/v3/users?status=expired"');
    expect(title(healthy({ inbox: read(inbox(expired(120))) }))).toBe("一切正常，没有要处理的事");
  });

  it("say the same in English, one or many", async () => {
    await i18n.changeLanguage("en");
    try {
      const panel = (n: number, names: string[]) =>
        html(<TodoPanel home={readHome(healthy({ inbox: read(inbox(soon(n, names))) }))} onRetry={() => undefined} />);
      expect(title(real)).toBe("1 thing needs handling");
      expect(panel(7, five)).toContain("7 accounts expire within 3 days");
      expect(panel(7, five)).toContain("Soonest: an.li, bo.sun");
      expect(panel(1, ["an.li"])).toContain("1 account expires within 3 days");
      expect(html(<HomeNotes home={readHome(real)} />)).toContain("120 accounts have expired");
      expect(html(<HomeNotes home={readHome(healthy({ inbox: read(inbox(expired(1))) }))} />)).toContain("1 account has expired");
    } finally {
      await i18n.changeLanguage("zh-CN");
    }
  });

  it("registrations still count one by one", () => {
    expect(readHome(healthy({ inbox: read(inbox(item("accounts_pending", "action", 3), soon(7, five))) })).count).toBe(4);
  });
});

describe("an archived project", () => {
  it("has nothing anyone can handle: its failed agents and releases are not on the list", () => {
    const blocked = { state: { endpoint_mode: "live" }, pending: { decision: "pending", gate_report: { verdict: "BLOCKED" }, created_at: "2027-01-01" } } as unknown as ReleaseState;
    const s = healthy({
      agents: read([agent("b", "failed"), agent("x", "active")]), releases: read({ states: { x: blocked }, unavailable: 0, unchecked: 0 }),
    });
    expect(readHome(s).count).toBe(2);
    expect(readHome({ ...s, readOnly: true }).todo).toEqual([]);
  });
});

describe("notes and work in progress", () => {
  const s = healthy({
    agents: read([agent("c", "deploying", { display_name: "导购" }), agent("d", "deploying")]),
    inbox: read(inbox(
      item("agents_unevaluated", "info", 28),
      item("workspaces_bootstrapping", "info", 1),
      item("network_leftovers", "info", 1, {
        to: "/v3/network",
        entries: [{ id: "n", type: "agent_eni_release", name: "vpc-helper", to: "/v3/network", at: null, reason: null, project: null, resources: ["eni-1", "eni-2"] }],
      }),
    )),
  });

  it("are apart from the list and never counted", () => {
    expect(title(s)).toBe("一切正常，没有要处理的事");
    const out = html(<HomeNotes home={readHome(s)} />);
    expect(out).toContain("2 个部署中");
    expect(out).toContain("导购");
    expect(out).toContain('href="/v3/agents?id=c"');
    expect(out).toContain("28 个运行中的智能体从未评估过");
  });

  it("a leftover says whose it is and what to do", () => {
    const out = html(<HomeNotes home={readHome(s)} />);
    expect(out).toContain("vpc-helper");
    expect(out).toContain("eni-1");
    expect(out).toContain("EC2");
  });

  it("nothing to note renders nothing", () => {
    expect(html(<HomeNotes home={readHome(healthy())} />)).toBe("");
  });
});

describe("a member's page", () => {
  const member = (over: Partial<HomeSources> = {}) => healthy({ inbox: null, ...over });

  it("does not wait for, or miss, what only an administrator reads", () => {
    expect(title(member())).toBe("一切正常，没有要处理的事");
    expect(readHome(member()).checked).not.toContain("inbox");
  });

  it("lists the failures of the agents the member can see", () => {
    const home = readHome(member({ agents: read([agent("mine", "failed", { error_summary: "no permission" })]) }));
    expect(home.todo.map((r) => r.name)).toEqual(["mine"]);
  });
});
