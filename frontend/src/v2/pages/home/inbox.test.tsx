import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { InboxInfo, Workspace } from "../../../lib/api";
import { WorkspaceContext } from "../../../workspace/workspace-context";
import { scorePeriod } from "./common";

let data: InboxInfo;
vi.mock("../../hooks", () => ({ useLoad: () => ({ data, error: null, loading: false, reload: () => undefined }) }));
import { Inbox } from "./Inbox";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("zh-CN");
});
const html = (items: InboxInfo["items"], total: number, isAdmin = true, listed: string[] = []) => {
  data = { workspace_id: "default", generated_at: "", total, items };
  return renderToStaticMarkup(
    <MemoryRouter>
      <WorkspaceContext.Provider value={{
        workspaces: listed.map((id) => ({ id })) as Workspace[], current: { id: listed[0] } as Workspace, allWorkspaces: true,
        select: () => undefined, refresh: async () => undefined,
      }}>
        <Inbox isAdmin={isAdmin} tick={0} />
      </WorkspaceContext.Provider>
    </MemoryRouter>,
  );
};
const entry = { id: "a", type: "deploy_agent", name: "门店助手", reason: "缺少权限", at: null, to: "/v2/agents?view=detail&id=a", project: { id: "shop", name: "门店" } };

it("names a failed agent and opens it in its project", () => {
  const out = html([{ key: "deploys_failed", severity: "action", count: 1, to: "/v2/agents", sample: [], entries: [entry] }], 1);
  expect(out).toContain("1 个智能体部署失败");
  expect(out).toContain("缺少权限");
  expect(out).toContain('href="/v2/agents?view=detail&amp;id=a&amp;project=shop"');
  expect(out).toContain("共 1 项");
});

it("a failed release from another workspace is a switch there, not a link that answers 404", () => {
  const release = {
    ...entry, type: "promotion_execute", to: "/v2/promotions?view=detail&id=p1",
    source: { id: "dev", name: "Dev" }, target: { id: "prod", name: "Prod" }, workspace: { id: "dev", name: "Dev" },
  };
  const items: InboxInfo["items"] = [{ key: "jobs_failed", severity: "warn", count: 1, to: "/v2/fleet", sample: [], entries: [release] }];
  const out = html(items, 1, true, ["prod", "dev"]);
  expect(out).toContain("门店助手 发布到 Prod 失败");
  expect(out).toContain("来自工作区 Dev");
  expect(out).toContain('data-workspace="dev"');
  expect(out).not.toContain("/v2/promotions");
});

it("the average score's period is one date or two", () => {
  const score = { mean: 0.9, scores: 2, runs: 2, from: "2026-07-09T12:00:00", to: "2026-10-27T12:00:00" };
  expect(scorePeriod(score, "zh-CN")).toBe("2026年7月9日 – 2026年10月27日");
  expect(scorePeriod({ ...score, to: score.from }, "zh-CN")).toBe("2026年7月9日");
});

it("notes alone are not something to handle", () => {
  const out = html([{ key: "agents_unevaluated", severity: "info", count: 28, to: "/v2/eval/tasks?view=new", sample: [] }], 0);
  expect(out).toContain("没有要处理的事，下面只是提示");
});

it("accounts about to expire are one thing, the expired ones a note, each with its list", () => {
  const out = html([
    { key: "accounts_expiring", severity: "warn", count: 7, as_one: true, to: "/v2/users?status=expiring", sample: ["an.li", "bo.sun"] },
    { key: "accounts_expired", severity: "info", count: 120, to: "/v2/users?status=expired", sample: [] },
  ], 1);
  expect(out).toContain("共 1 项");
  expect(out).toContain("7 个账号将在 3 天内到期");
  expect(out).toContain("最早到期：an.li、bo.sun");
  expect(out).toContain('href="/v2/users?status=expiring"');
  expect(out).toContain("120 个账号已过期");
  expect(out).toContain('href="/v2/users?status=expired"');
});

it("a member sees nothing", () => {
  expect(html([{ key: "deploys_failed", severity: "action", count: 1, to: "/v2/agents", sample: [], entries: [entry] }], 1, false)).toBe("");
});

it("an agent whose outside access is paused is named, with the reason and a link to the decision", () => {
  const paused = {
    ...entry, type: "external_entry_paused", reason: null, reasons: ["shell", "specialist"],
    to: "/v2/agents?view=detail&id=a&focus=external-entry",
  };
  const out = html([{ key: "external_entry_paused", severity: "action", count: 1, to: "/v2/agents", sample: [], entries: [paused] }], 1);
  expect(out).toContain("1 个智能体的对外入口已停用");
  expect(out).toContain("它有 Shell 工具，能运行命令。它会把问题转给能运行命令的智能体。");
  expect(out).toContain('href="/v2/agents?view=detail&amp;id=a&amp;focus=external-entry&amp;project=shop"');
});
