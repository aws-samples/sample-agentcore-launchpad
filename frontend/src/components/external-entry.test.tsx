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

  it("says when an earlier permission ended by itself", () => {
    expect(facts({ ended: { reason: "changed", at: "2027-01-01T00:00:00Z", by: null } })).toContain("自动失效");
    expect(facts({ ended: { reason: "revoked", at: null, by: "ann" } })).toContain("ann");
  });

  it("a reason this page does not know still has a sentence", () => {
    expect(facts({ reasons: ["something_new"] })).toContain("平台判断不了它能做什么");
  });

  it("every reason the backend gives has its own sentence in both languages", async () => {
    const codes = ["shell", "files", "harness_tools_unknown", "old_template", "local_program", "custom_tool", "own_code",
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
