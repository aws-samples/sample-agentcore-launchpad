/** Who may not deploy an agent starts a canary with its code as it is: both forms show it read-only. */
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { api, ApiError, type AgentInfo } from "../lib/api";
import { mount, stubDom } from "../lib/mount-for-tests";
import { CanaryStart } from "../v2/pages/canary/CanaryStart";
import { RuntimeCanaryView } from "./EvaluationRuntimeCanary";

vi.mock("../v2/hooks", async (original) => ({ ...(await original<object>()), useV2Toast: () => () => undefined }));

const CODE = "KEY = '‹launchpad:hidden›'\r\nprint(1)\n";
const agent = (details_hidden: boolean) =>
  ({
    id: "s1", name: "old", method: "studio", status: "active", details_hidden,
    spec: { system_prompt: "", code: CODE }, canary_capability: { eligible: true },
  }) as unknown as AgentInfo;

const start = vi.spyOn(api, "createRuntimeCanary");
const FORMS = [
  { name: "V2 and V3", Form: CanaryStart, code: "v2-canary-code", create: "v2-canary-create", url: "/v2/eval/experiments?mode=canary&canary=new" },
  { name: "classic", Form: RuntimeCanaryView, code: "canary-candidate-code", create: "create-runtime-canary", url: "/evaluation?view=experiment&mode=canary&canary=new" },
];

describe.each(FORMS)("the candidate's code, $name", ({ Form, code, create, url }) => {
  let page: ReturnType<typeof mount>;
  beforeAll(() => {
    stubDom();
    Object.assign(window, { setInterval: () => 0, clearInterval: () => undefined });
    vi.stubGlobal("fetch", async () => ({ ok: true, json: async () => ({ datasets: [] }) }));
    vi.spyOn(api, "v2Evaluators").mockResolvedValue({ evaluators: [], builtin_count: 0 });
    vi.spyOn(api, "listRuntimeCanaries").mockResolvedValue({ canaries: [] });
  });
  beforeEach(() => {
    start.mockReset().mockRejectedValue(new ApiError("x", "stop here", null));
    page = mount();
  });
  afterEach(() => page.unmount());
  const show = async (hidden: boolean, lng = "en") => {
    await i18n.changeLanguage(lng);
    vi.spyOn(api, "listAgents").mockResolvedValue({ agents: [agent(hidden)] });
    await page.render(<MemoryRouter initialEntries={[url]}><Form /></MemoryRouter>);
    return page.props(code);
  };

  it("is read-only for who may not deploy, says why and whom to ask, and is sent as it was shown", async () => {
    const field = await show(true);
    expect(field).toMatchObject({ readOnly: true, value: CODE });
    expect(page.text()).toContain("cannot change the code");
    expect(page.text()).toContain("someone who can deploy this agent");
    (page.props(create)?.onClick as () => void)();
    await vi.waitFor(() => expect(start).toHaveBeenCalled());
    expect(start.mock.calls[0][0]).toMatchObject({ candidate: { code: CODE } });
  });

  it("says so in Chinese", async () => {
    expect(await show(true, "zh-CN")).toMatchObject({ readOnly: true });
    expect(page.text()).toContain("不能修改代码");
    expect(page.text()).toContain("有部署权限的人");
  });

  it("can be edited by who may deploy", async () => {
    expect((await show(false))?.readOnly).toBeFalsy();
    expect(page.text()).not.toContain("cannot change the code");
  });
});
