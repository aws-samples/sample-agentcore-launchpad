import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import type { Workspace } from "../lib/api";
import { WorkspaceContext, type WorkspaceContextValue } from "../workspace/workspace-context";
import { KnowledgeBases } from "./KnowledgeBases";

const workspace = (region: string): Workspace =>
  ({ id: `ws-${region}`, name: region, account_id: "111122223333", region }) as Workspace;

const render = (current: Workspace | null) => {
  const value: WorkspaceContextValue = {
    workspaces: current ? [current] : [],
    current,
    allWorkspaces: false,
    select: () => undefined,
    refresh: async () => undefined,
  };
  return renderToStaticMarkup(
    <WorkspaceContext.Provider value={value}>
      <MemoryRouter>
        <KnowledgeBases />
      </MemoryRouter>
    </WorkspaceContext.Provider>,
  );
};

beforeAll(() => {
  vi.stubGlobal("document", { documentElement: {} });
});
afterAll(async () => {
  await i18n.changeLanguage("en");
});

describe("Knowledge Bases page header region", () => {
  it.each(["us-east-1", "us-west-2"])("names the workspace region %s (en)", async (region) => {
    await i18n.changeLanguage("en");
    const html = render(workspace(region));
    expect(html).toContain(`AMAZON BEDROCK · MANAGED RAG · ${region}`);
    if (region === "us-east-1") expect(html).not.toContain("us-west-2");
  });

  it.each(["us-east-1", "us-west-2"])("names the workspace region %s (zh-CN)", async (region) => {
    await i18n.changeLanguage("zh-CN");
    const html = render(workspace(region));
    expect(html).toContain(`AMAZON BEDROCK · 全托管 RAG · ${region}`);
    if (region === "us-east-1") expect(html).not.toContain("us-west-2");
  });

  it("falls back to a neutral label, never us-west-2, when no region is known", async () => {
    await i18n.changeLanguage("en");
    const en = render(null);
    expect(en).toContain("AMAZON BEDROCK · MANAGED RAG · CURRENT WORKSPACE REGION");
    expect(en).not.toContain("us-west-2");
    await i18n.changeLanguage("zh-CN");
    const zh = render(null);
    expect(zh).toContain("AMAZON BEDROCK · 全托管 RAG · 当前工作区区域");
    expect(zh).not.toContain("us-west-2");
  });
});
