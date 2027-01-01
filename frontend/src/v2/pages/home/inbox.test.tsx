import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { InboxInfo } from "../../../lib/api";

let data: InboxInfo;
vi.mock("../../hooks", () => ({ useLoad: () => ({ data, error: null, loading: false, reload: () => undefined }) }));
import { Inbox } from "./Inbox";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("zh-CN");
});
const html = (items: InboxInfo["items"], total: number, isAdmin = true) => {
  data = { workspace_id: "default", generated_at: "", total, items };
  return renderToStaticMarkup(<MemoryRouter><Inbox isAdmin={isAdmin} tick={0} /></MemoryRouter>);
};
const entry = { id: "a", type: "deploy_agent", name: "门店助手", reason: "缺少权限", at: null, to: "/v2/agents?view=detail&id=a", project: { id: "shop", name: "门店" } };

it("names a failed agent and opens it in its project", () => {
  const out = html([{ key: "deploys_failed", severity: "action", count: 1, to: "/v2/agents", sample: [], entries: [entry] }], 1);
  expect(out).toContain("1 个智能体部署失败");
  expect(out).toContain("缺少权限");
  expect(out).toContain('href="/v2/agents?view=detail&amp;id=a&amp;project=shop"');
  expect(out).toContain("共 1 项");
});

it("notes alone are not something to handle", () => {
  const out = html([{ key: "agents_unevaluated", severity: "info", count: 28, to: "/v2/eval/tasks?view=new", sample: [] }], 0);
  expect(out).toContain("没有要处理的事，下面只是提示");
});

it("a member sees nothing", () => {
  expect(html([{ key: "deploys_failed", severity: "action", count: 1, to: "/v2/agents", sample: [], entries: [entry] }], 1, false)).toBe("");
});
