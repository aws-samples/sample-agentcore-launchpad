/** Who may not deploy the agents that use a Skill cannot change its files: every page says so, and whom to ask. */
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../i18n";
import { api, ApiError, type RegistryRecordOut, type SkillContentLock, type SkillLabJobInfo } from "../../lib/api";
import { mount, stubDom } from "../../lib/mount-for-tests";
import { skillLockReason } from "../../lib/skill-lock";
import { RecordDetail } from "../../v2/pages/registry/RecordDetail";
import { RecordEdit } from "../../v2/pages/registry/RecordEdit";
import { TrainDetail } from "../../v2/pages/skilllab/TrainDetail";
import { V3Registry } from "../../v3/pages/Registry";
import { EditView } from "./EditView";

vi.mock("../../v2/hooks", async (original) => ({ ...(await original<object>()), useV2Toast: () => () => undefined }));
vi.mock("../../v3/hooks", async (original) => ({ ...(await original<object>()), useToast: () => () => undefined }));
vi.mock("../../components", async (original) => ({ ...(await original<object>()), useToast: () => () => undefined }));
vi.mock("../../v2/pages/skilllab/ArtifactBrowser", () => ({ ArtifactBrowser: () => null }));
vi.mock("../../v2/pages/skilllab/JobLog", () => ({ JobLog: () => null }));

const LOCK: SkillContentLock = { agents: ["reader", "writer"], others: true, ask: "deployer" };
const record = (content_lock: SkillContentLock | null) =>
  ({
    system: null, content_lock, record_id: "rec-1", name: "reports", description: "d", type: "AGENT_SKILLS",
    status: "APPROVED", version: "1.0.0", created_at: null, updated_at: null,
    descriptors: { agentSkills: {
      skillMd: { inlineContent: "# body" },
      skillDefinition: { inlineContent: JSON.stringify({ path: "s3://b/skills/reports/", files: ["SKILL.md"], source: { kind: "url", url: "https://x.test/SKILL.md" } }) },
    } },
  }) as unknown as RegistryRecordOut;

const t = (key: string, opts?: Record<string, unknown>) => i18n.t(key, opts ?? {});

describe("the reason", () => {
  beforeAll(stubDom);
  it("names the agents the caller sees, says that there are others, and whom to ask", async () => {
    await i18n.changeLanguage("en");
    expect(skillLockReason(t, record(null))).toBeUndefined();
    expect(skillLockReason(t, record(LOCK))).toContain("reader, writer and agents that you cannot see");
    expect(skillLockReason(t, record(LOCK))).toContain("someone who can deploy all of these agents");
    expect(skillLockReason(t, record({ agents: [], others: true, ask: "admin" }))).toMatch(/used by agents that you cannot see.*Ask an administrator\.$/);
    await i18n.changeLanguage("zh-CN");
    expect(skillLockReason(t, record(LOCK))).toContain("reader、writer 和你看不到的其他智能体");
    expect(skillLockReason(t, record({ ...LOCK, others: false, ask: "admin" }))).toMatch(/reader、writer。.*请联系管理员。$/);
  });

  it.each(["en", "zh-CN"])("is also what a refused request says, %s", async (lng) => {
    await i18n.changeLanguage(lng);
    for (const code of ["registry.skill_in_use", "agent.skill_changing"]) {
      const said = i18n.t(`apiErrors.${code}`, { skill: "reports" });
      expect(said).not.toContain("apiErrors");
      expect(said).not.toContain("{{");
    }
  });
});

const PAGES = [
  { name: "V2 detail", url: "/v2/registry", page: <RecordDetail id="rec-1" />, off: ["v2-registry-delete", "v2-registry-reimport"] },
  { name: "V2 edit", url: "/v2/registry", page: <RecordEdit id="rec-1" />, off: ["v2-registry-edit-mode-zip"], readOnly: "v2-registry-edit-md" },
  { name: "V3 detail", url: "/v3/registry?id=rec-1", page: <V3Registry />, off: ["v3-registry-delete", "v3-registry-reimport"] },
  { name: "classic edit", url: "/registry", page: <EditView recordId="rec-1" onDone={() => undefined} onBack={() => undefined} />, off: ["edit-mode-zip"], readOnly: "edit-md-textarea" },
  { name: "Skill Lab training", url: "/v2/skill-lab", page: <TrainDetail id="job-1" />, off: ["v2-train-publish-btn"] },
];

describe.each(PAGES)("$name", ({ url, page: tree, off, readOnly }) => {
  let page: ReturnType<typeof mount>;
  beforeAll(() => {
    stubDom();
    Object.assign(window, { setInterval: () => 0, clearInterval: () => undefined });
  });
  beforeEach(() => { page = mount(); });
  afterEach(() => page.unmount());
  const show = async (lock: SkillContentLock | null, lng = "en") => {
    await i18n.changeLanguage(lng);
    const found = record(lock);
    vi.stubGlobal("fetch", async () => ({ ok: true, json: async () => found }));
    vi.spyOn(api, "registryRecord").mockResolvedValue(found);
    vi.spyOn(api, "v2SkillLabRecord").mockResolvedValue(found);
    vi.spyOn(api, "registryDiscoverable").mockResolvedValue({ records: [], count: 0 });
    vi.spyOn(api, "skillLabJobGet").mockResolvedValue({
      id: "job-1", type: "train", status: "succeeded", params: {}, skill_source: { kind: "registry", record_id: "rec-1", name: "reports" },
    } as unknown as SkillLabJobInfo);
    vi.spyOn(api, "skillLabJobDiff").mockResolvedValue({ seed: "a", best: "b", changed: true, diff: "" });
    vi.spyOn(api, "skillLabJobTrainSummary").mockRejectedValue(new ApiError("x", "none", null));
    await page.render(<MemoryRouter initialEntries={[url]}>{tree}</MemoryRouter>);
    await vi.waitFor(() => expect(page.find(off[0])).not.toBeNull());
  };
  const isOff = (id: string) => {
    const props = page.props(id);
    return Boolean(props?.disabled || props?.["aria-disabled"]);
  };

  it("is greyed out with the reason", async () => {
    await show(LOCK);
    await vi.waitFor(() => expect(page.find("skill-lock")).not.toBeNull());
    expect(page.find("skill-lock")?.textContent).toContain("reader, writer and agents that you cannot see");
    for (const id of off) expect([id, isOff(id)]).toEqual([id, true]);
    if (readOnly) expect(page.props(readOnly)).toMatchObject({ readOnly: true, value: "# body" });
  });

  it("says so in Chinese", async () => {
    await show(LOCK, "zh-CN");
    await vi.waitFor(() => expect(page.find("skill-lock")?.textContent).toContain("请联系能部署所有这些智能体的人"));
  });

  it("is as before for who may change them", async () => {
    await show(null);
    expect(page.find("skill-lock")).toBeNull();
    for (const id of off) expect([id, isOff(id)]).toEqual([id, false]);
    if (readOnly) expect(page.props(readOnly)?.readOnly).toBeFalsy();
  });
});
