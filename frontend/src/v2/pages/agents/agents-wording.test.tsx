/** One word per agent status, on every page that shows one. (What an agent is called: `locales/wording.test.ts`.) */
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import {
  api, type AgentInfo, type AssistantApproval, type AssistantConversationFootprint, type AssistantEvalOperation, environmentApi,
  type EnvironmentComparison,
} from "../../../lib/api";
import { clearAgentList, type DeployedAgent } from "../../../lib/assistant";
import { mount, stubDom } from "../../../lib/mount-for-tests";
import { V2Agents } from "../Agents";
import { NextStepsCard } from "../assistant/NextSteps";
import { Outcome } from "../assistant/Proposal";
import { RecentAgents } from "../home/RecentAgents";
import { V3Environments } from "../../../v3/pages/Environments";
import { agentStatusLabel } from "./statusLabel";

vi.mock("../../../auth/auth-context", async (original) => ({
  ...(await original<object>()), useAuth: () => ({ isAdmin: true, can: () => true }),
}));
vi.mock("../../../workspace/workspace-context", async (original) => ({
  ...(await original<object>()), useWorkspace: () => ({ current: { id: "w", tier: "dev" }, workspaces: [] }),
}));
vi.mock("../../../workspace/project-context", async (original) => ({
  ...(await original<object>()), useProject: () => ({ current: null, projects: [] }),
}));

describe("an agent's status", () => {
  let page: ReturnType<typeof mount>;
  let opened = 0;
  beforeAll(() => {
    stubDom();
    // a deploying agent makes the page poll
    Object.assign(window, { setInterval: () => 0, clearInterval: () => undefined });
    vi.stubGlobal("fetch", () => new Promise(() => undefined));
  });
  beforeEach(() => {
    page = mount();
  });
  afterEach(() => page.unmount());

  const show = async (over: Partial<AgentInfo>, lng: string) => {
    await i18n.changeLanguage(lng);
    vi.spyOn(api, "getAgent").mockResolvedValue({
      id: "a1", name: "lab-service", display_name: null, method: "zip_runtime", status: "active", error: null, spec: {},
      arn: "arn:aws:bedrock-agentcore:us-west-2:111122223333:runtime/lab", system: null, version: "1", revision: 1,
      invoke_capability: { eligible: false }, deployments: [], created_at: "2026-07-01T00:00:00", updated_at: "2026-07-10T00:00:00",
      ...over,
    } as unknown as AgentInfo);
    vi.spyOn(api, "agentVersions").mockResolvedValue({
      latest_version: "3", ledger_version: "3",
      versions: [{ version: "3", status: "READY" }, { version: "2", status: "UPDATE_FAILED" }, { version: "1", status: "SOMETHING_NEW" }],
      endpoints: [{ name: "DEFAULT", live_version: "3", target_version: "3", status: "UPDATING" }],
    } as unknown as Awaited<ReturnType<typeof api.agentVersions>>);
    await page.render(<MemoryRouter key={++opened} initialEntries={["/v2/agents?view=detail&id=a1"]}><V2Agents /></MemoryRouter>);
    return page.text();
  };

  it("has the list's words on the home page and in the architect too", async () => {
    await i18n.changeLanguage("en");
    for (const [status, word] of [["active", "Running"], ["deploying", "Deploying"], ["failed", "Failed"], ["something_new", "something_new"]]) {
      const agent = { id: "a1", name: "lab-service", display_name: null, method: "harness", status, created_at: null, deployments: [] } as unknown as AgentInfo;
      await page.render(<MemoryRouter><RecentAgents agents={[agent]} loading={false} error={null} onRetry={() => undefined} /></MemoryRouter>);
      expect(page.text()).toContain(word);
      expect(page.text()).not.toContain(status.toUpperCase());
      const approval = { agent_name: "lab-service", agent_status: status, job_id: "j1", job_status: null } as unknown as AssistantApproval;
      await page.render(<MemoryRouter><Outcome revision={1} approval={approval} job={null} agent={null} /></MemoryRouter>);
      expect(page.text()).toContain(`lab-service${word}`);
    }
  });

  it("has the list's words in the architect's next steps", async () => {
    vi.spyOn(api, "listEvaluationRuns").mockReturnValue(new Promise(() => undefined));
    const operation = { resources: [] } as unknown as AssistantEvalOperation;
    const says = async (deployed: Partial<DeployedAgent>, lng: string) => {
      await i18n.changeLanguage(lng);
      await page.render(<MemoryRouter><NextStepsCard operation={operation} proposal={null} deployed={{ agentId: null, agentName: "lab", agentStatus: null, jobStatus: null, ...deployed }} /></MemoryRouter>);
      return page.text();
    };
    expect(await says({ agentStatus: "deploying", jobStatus: "running" }, "en")).toContain("(Deploying)");
    expect(await says({ agentStatus: "deploying", jobStatus: "running" }, "zh-CN")).toContain("（部署中）");
    expect(await says({ agentStatus: "something_new" }, "zh-CN")).toContain("（something_new）");
    // no agent yet: the deployment's own status
    expect(await says({ jobStatus: "queued" }, "en")).toContain("(Queued)");
    expect(await says({ jobStatus: "queued" }, "zh-CN")).toContain("（排队中）");
    expect(await says({ jobStatus: "something_new" }, "en")).toContain("(something_new)");
  });

  it("is in words on the architect's deployment and in what clearing a conversation deletes", async () => {
    for (const [lng, job, agent] of [["en", "Succeeded", "Running"], ["zh-CN", "成功", "运行中"]]) {
      await i18n.changeLanguage(lng);
      const approval = { agent_name: "lab", agent_status: "active", job_id: "j1", job_status: "succeeded" } as unknown as AssistantApproval;
      await page.render(<MemoryRouter><Outcome revision={1} approval={approval} job={null} agent={null} /></MemoryRouter>);
      expect(page.text()).toContain(`j1${job}`);
      expect(page.text()).not.toMatch(/SUCCEEDED|ACTIVE/);
      const footprint = { agents: [{ name: "lab", method: "harness", status: "active" }] } as unknown as AssistantConversationFootprint;
      expect(clearAgentList(footprint, () => "Harness", (status) => agentStatusLabel(status, i18n.t))).toBe(`lab (Harness · ${agent})`);
    }
  });

  it("is in words on V3's environments", async () => {
    vi.spyOn(api, "listAgents").mockResolvedValue({ agents: [] } as unknown as Awaited<ReturnType<typeof api.listAgents>>);
    const at = (id: string, status: string, deploy: string) => ({
      workspace: { id, name: id, tier: "dev", region: "us-west-2", status: "READY" }, current: false, present: true, vs_reference: "same",
      agent: { id, status, method: "harness", version: "1", spec_digest: "abc", image_digest: null, last_deploy: { status: deploy, started_at: null, ended_at: null, image_digest: null }, updated_at: null },
    });
    vi.spyOn(environmentApi, "compare").mockResolvedValue({
      agent: "lab", reference_workspace: null, summary: { present: 2, distinct_spec_digests: 1, aligned: true },
      environments: [at("one", "active", "succeeded"), at("two", "something_new", "failed")],
    } as unknown as EnvironmentComparison);
    for (const [lng, running, done, failed] of [["en", "Running", "Succeeded", "Failed"], ["zh-CN", "运行中", "成功", "失败"]]) {
      await i18n.changeLanguage(lng);
      await page.render(<MemoryRouter key={++opened} initialEntries={["/v3/environments?agent=lab"]}><V3Environments /></MemoryRouter>);
      for (const text of [running, `${done} · `, "something_new", `${failed} · `]) expect(page.text()).toContain(text);
    }
  });

  it("has the list's words for a status, not the stored value", async () => {
    for (const [status, en, cn] of [["active", "Running", "运行中"], ["deploying", "Deploying", "部署中"], ["failed", "Failed", "失败"], ["deleted", "Deleted", "已删除"]] as const) {
      const text = await show({ status }, "en");
      expect(text).toContain(`lab-service${en}`);
      expect(text).not.toContain(status.toUpperCase());
      expect(await show({ status }, "zh-CN")).toContain(`lab-service${cn}`);
    }
  });

  it("says what AWS reports for a version in those words too, and a value it does not know as it is", async () => {
    const en = await show({}, "en");
    for (const word of ["Ready", "Failed", "Deploying", "SOMETHING_NEW"]) expect(en).toContain(word);
    expect(en).not.toMatch(/READY|UPDATE_FAILED|UPDATING/);
    const cn = await show({}, "zh-CN");
    for (const word of ["就绪", "失败", "部署中", "SOMETHING_NEW"]) expect(cn).toContain(word);
  });
});
