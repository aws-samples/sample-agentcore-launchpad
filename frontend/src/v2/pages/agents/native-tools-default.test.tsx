import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { type AgentForm, type AgentFormCatalogs, buildAgentSpec, emptyAgentForm, formFromStoredSpec } from "../../../lib/agent-spec";
import { proposalDraftFrom } from "../../../lib/assistant";
import { ByocEnvCard, ContainerToolsCard, HarnessToolsCard } from "./MethodSections";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: { lang: "" } });
  await i18n.changeLanguage("zh-CN");
});

const CATALOGS: AgentFormCatalogs = {
  gatewayTargets: [], remoteMcp: [], storedGatewayConfig: {}, kbInfo: (id) => ({ kb_id: id, name: id, description: "" }),
};
const cat = { gatewayTargets: [], gateways: [], remoteMcp: [], kbs: [], skills: [], agents: [] } as never;
const render = (Card: typeof HarnessToolsCard, form: AgentForm) =>
  renderToStaticMarkup(
    <MemoryRouter>
      <Card form={form} set={() => undefined} cat={cat} err={() => undefined} />
    </MemoryRouter>,
  );

describe("Shell and file access start unselected", () => {
  it("for a new Harness, and in the architect's draft that names neither", () => {
    expect(emptyAgentForm("harness").nativeTools).toEqual([]);
    expect(buildAgentSpec({ ...emptyAgentForm("harness"), name: "a-b-c", systemPrompt: "x" }, CATALOGS).native_tools).toEqual([]);
    expect(proposalDraftFrom({}).native_tools).toEqual([]);
  });

  it("an existing Harness keeps what it has", () => {
    const { form } = formFromStoredSpec("harness", "kept", { native_tools: ["shell"] });
    expect(form.nativeTools).toEqual(["shell"]);
    expect(proposalDraftFrom({ native_tools: ["shell"] }).native_tools).toEqual(["shell"]);
  });

  it("selecting one says what it opens", () => {
    const warning = "临时 AWS 凭证";
    expect(render(HarnessToolsCard, emptyAgentForm("harness"))).not.toContain(warning);
    expect(render(HarnessToolsCard, { ...emptyAgentForm("harness"), nativeTools: ["shell"] })).toContain(warning);
  });
});

describe("a Claude Agent SDK agent", () => {
  it("says that scripts of a skill do not run, and what to use instead", () => {
    const out = render(ContainerToolsCard as typeof HarnessToolsCard, { ...emptyAgentForm("container"), skills: ["s3://b/skills/x/"] });
    expect(out).toContain("技能自带的脚本不能运行");
    expect(out).toContain("改用 Harness 并勾选 Shell");
  });

  it("warns about a local program and the secrets next to it, not about a URL", () => {
    const local = render(ContainerToolsCard as typeof HarnessToolsCard, {
      ...emptyAgentForm("container"), mcpServers: '{"docs": {"command": "uvx", "env": {"DOCS_TOKEN": "value-4711"}}}' });
    expect(local).toContain("v2-agent-local-mcp-note");
    expect(local).toContain("docs: DOCS_TOKEN");
    const url = render(ContainerToolsCard as typeof HarnessToolsCard, {
      ...emptyAgentForm("container"), mcpServers: '{"docs": {"url": "https://example.com/mcp"}}' });
    expect(url).not.toContain("v2-agent-local-mcp-note");
  });
});

it("uploaded code: a variable that looks like a secret is named", () => {
  const env = (key: string) => renderToStaticMarkup(
    <ByocEnvCard form={{ ...emptyAgentForm("byoc"), byocEnvRows: [{ key, value: "abc" }] }} set={() => undefined} />);
  expect(env("CRM_API_KEY")).toContain("v2-agent-secrets-note");
  expect(env("LOG_LEVEL")).not.toContain("v2-agent-secrets-note");
});
