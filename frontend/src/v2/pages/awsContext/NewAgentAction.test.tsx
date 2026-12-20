import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { ContextGateway } from "../../../lib/api/awsContext";
import { NewAgentAction, NewAgentHint } from "./NewAgentAction";

const AC = { id: "ac-0123456789abcdef0123456789abcdef", name: "HR", status: "ACTIVE" };
const gateway = (over: Partial<ContextGateway> = {}): ContextGateway => ({
  revision: 1, gateway_id: "gw-0123456789", target_id: "t", owned: true, disabled: false,
  verified: true, visibility: "all", tools: ["AgenticRetrieveStream"], require_user: false, ...over,
});
const page = (g: ContextGateway | undefined, ac = AC) =>
  renderToStaticMarkup(
    <MemoryRouter>
      <NewAgentAction ac={ac} gateway={g} />
      <NewAgentHint ac={ac} gateway={g} />
    </MemoryRouter>,
  );

describe("Create an agent with a Context (detail page)", () => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage("en");
  });

  it("links to the wizard once Project access is set", () => {
    const html = page(gateway());
    expect(html).toContain('data-testid="aws-context-new-agent"');
    expect(html).toContain(`agent_context=${AC.id}`);
    expect(html).not.toContain("aws-context-new-agent-hint");
  });

  it("shows the button disabled, with 'Set Project access first', while Administrators only", () => {
    const html = page(gateway({ visibility: "admins" }));
    expect(html).toMatch(/<button[^>]*disabled=""[^>]*data-testid="aws-context-new-agent-blocked"/);
    expect(html).not.toContain('data-testid="aws-context-new-agent"');
    expect(html).toContain('data-testid="aws-context-new-agent-hint"');
    expect(html).toContain("Set Project access first");
  });

  it("offers nothing while the Context is not ACTIVE or the Gateway is not usable", () => {
    expect(page(gateway({ visibility: "admins" }), { ...AC, status: "CREATING" })).toBe("");
    expect(page(gateway({ verified: false }))).toBe("");
    expect(page(gateway({ disabled: true, visibility: "admins" }))).toBe("");
  });

  it("says it in Chinese too", async () => {
    await i18n.changeLanguage("zh-CN");
    try {
      expect(page(gateway({ visibility: "admins" }))).toContain("请先设置项目访问范围");
    } finally {
      await i18n.changeLanguage("en");
    }
  });
});
