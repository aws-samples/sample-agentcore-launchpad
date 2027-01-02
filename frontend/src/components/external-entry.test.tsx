import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import type { ExternalEntryState } from "../lib/api";

let isAdmin = true;
let loaded: ExternalEntryState | null = null;
vi.mock("../auth/auth-context", () => ({ useAuth: () => ({ isAdmin }) }));
vi.mock("../lib/agent-admin/load", () => ({
  useAdminLoad: () => ({ data: loaded, error: null, loading: false, reload: () => undefined }),
}));
import { entryReasonsShort } from "../lib/external-entry";
import { ExternalEntryFacts, KeepExternalEntry } from "./ExternalEntryFacts";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: { lang: "" } });
  await i18n.changeLanguage("zh-CN");
});

const state = (over: Partial<ExternalEntryState> = {}): ExternalEntryState => ({
  agent_id: "a", state: "paused", reasons: ["shell"], specialists: [], specialists_hidden: 0, secrets: [],
  entries: { share_links: 2, channels: 1, api_keys: 3 }, seen: "d", can_allow: false, allowed: null, ended: null, ...over,
});
const facts = (over?: Partial<ExternalEntryState>) => renderToStaticMarkup(<ExternalEntryFacts state={state(over)} />);

describe("why an agent does not answer outside callers", () => {
  it("says what is stopped, why, and what brings it back", () => {
    const out = facts();
    expect(out).toContain("它有 Shell 工具，能运行命令。");
    expect(out).toContain("分享链接 2 个，IM 渠道 1 个，API 密钥 3 个");
    expect(out).toContain("去掉这些能力后重新发布");
    expect(out).toContain("放行要找管理员");
    expect(facts({ can_allow: true })).not.toContain("放行要找管理员");
  });

  it("an old template is brought back by publishing it again", () => {
    expect(facts({ reasons: ["old_template"] })).toContain("重新发布一次");
  });

  it("names the agents it hands on to, and counts those the reader may not see", () => {
    const one = { id: "w", name: "worker", display_name: "仓库助手" };
    expect(facts({ reasons: ["specialist"], specialists: [one] })).toContain("能运行命令的智能体：仓库助手。");
    expect(facts({ reasons: ["specialist"], specialists: [one], specialists_hidden: 2 })).toContain("另有 2 个你无权查看");
    const hidden = facts({ reasons: ["specialist"], specialists_hidden: 1 });
    expect(hidden).toContain("1 个能运行命令的智能体，你无权查看它们的名称");
  });

  it("says that an agent it hands on to was removed and may still run", () => {
    const gone = { id: "w", name: "worker", removed: true };
    const out = facts({ reasons: ["specialist"], specialists: [gone] });
    expect(out).toContain("worker 已从控制台移除");
    expect(out).toContain("先在 AWS 确认");
    const unknown = facts({ reasons: ["specialist"], specialists_missing: 1 });
    expect(unknown).toContain("已经没有记录");
    expect(unknown).not.toContain("你无权查看");
  });

  it("does not say it hands nothing on when it does", () => {
    expect(facts({ state: "open", reasons: [] })).toContain("也不会把问题转给能运行命令的智能体");
    const on = facts({ state: "open", reasons: [], specialists_allowed: 1 });
    expect(on).toContain("已由管理员放行");
    expect(on).not.toContain("也不会把问题转给");
  });

  it("says which version it goes by when that is not the last one published", () => {
    expect(facts({ live: { confirmed: true, serves: "1", latest: "1" } })).not.toContain("external-entry-live");
    expect(facts({ live: { confirmed: true, serves: "1", latest: "2" } })).toContain("正在对外服务的版本 1");
    expect(facts({ live: { confirmed: true, serves: "1", latest: "2" } })).toContain("签署放行");
    expect(facts({ live: { confirmed: false, serves: "1", latest: "2" } })).toContain("AWS 还没有确认");
  });

  it("writes the time as the page's language does", () => {
    expect(facts({ ended: { reason: "changed", at: "2027-01-02T00:00:00Z", by: null } })).toMatch(/2027\/1\/\d \d/);
  });

  it("says when an earlier permission ended by itself", () => {
    expect(facts({ ended: { reason: "changed", at: "2027-01-01T00:00:00Z", by: null } })).toContain("自动失效");
    expect(facts({ ended: { reason: "revoked", at: null, by: "ann" } })).toContain("ann");
  });

  it("a reason this page does not know still has a sentence", () => {
    expect(facts({ reasons: ["something_new"] })).toContain("平台判断不了它能做什么");
  });

  it("every reason the backend gives has its own sentence in both languages", async () => {
    const codes = ["shell", "files", "harness_tools_unknown", "old_template", "local_program", "environment", "custom_tool", "own_code",
      "canvas_code", "imported", "version_unknown", "not_deployed", "specialist"];
    for (const lang of ["zh-CN", "en"]) {
      await i18n.changeLanguage(lang);
      const other = i18n.t("externalEntry.reason.other");
      const said = codes.map((c) => entryReasonsShort(i18n.t, [c]));
      expect(new Set(said).size).toBe(codes.length);
      expect(said).not.toContain(other);
    }
    await i18n.changeLanguage("zh-CN");
  });
});

describe("keeping it allowed while publishing", () => {
  const keep = (checked = false) =>
    renderToStaticMarkup(<KeepExternalEntry agentId="a" checked={checked} onChange={() => undefined} />);
  it("is offered to an administrator for an allowed agent only, and is off until ticked", () => {
    loaded = state({ state: "allowed", can_allow: true });
    expect(keep()).toContain("继续放行控制台以外的人");
    expect(keep()).not.toContain("checked");
    isAdmin = false;
    expect(keep()).toBe("");
    isAdmin = true;
    for (const other of ["open", "paused"] as const) {
      loaded = state({ state: other, can_allow: true });
      expect(keep()).toBe("");
    }
    loaded = state({ state: "allowed", can_allow: false }); // a structure-only administrator
    expect(keep()).toBe("");
  });
});
