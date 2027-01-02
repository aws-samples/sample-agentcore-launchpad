import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { ChannelProblem, ShareLinkInfo } from "../../../lib/api";
import { ChannelProblems } from "./ShareLinks";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: { lang: "" } });
  await i18n.changeLanguage("zh-CN");
});

const link = (problem?: ChannelProblem, over: Partial<ShareLinkInfo> = {}): ShareLinkInfo => ({
  id: "l", kind: "feishu", agent_id: "a", label: "客服群", prefix: "shr_ab…", state: "active", created_by: "river",
  expires_at: null, revoked_at: null, last_used_at: null, use_count: 0, created_at: null,
  channel: { platform: "feishu", config: {}, secrets_set: [], problem }, ...over,
});
const render = (...links: ShareLinkInfo[]) => renderToStaticMarkup(<ChannelProblems links={links} />);

describe("a Feishu connection whose bot is not known", () => {
  it("says that groups get no answer, why, and what to do", () => {
    const out = render(link({ reason: "credentials", code: 10014 }));
    expect(out).toContain("客服群：群里的消息没有回答");
    expect(out).toContain("用正确的凭证和区域重新接入");
    expect(out).toContain("飞书错误码：10014。");
    expect(render(link({ reason: "no_bot" }))).toContain("开启机器人能力");
    expect(render(link({ reason: "unreachable" }))).not.toContain("错误码");
  });

  it("is quiet about the others, and about one that is revoked", () => {
    expect(render(link(), link(undefined, { channel: undefined }))).toBe("");
    expect(render(link({ reason: "no_bot" }, { state: "revoked" }))).toBe("");
  });
});
