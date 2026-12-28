import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { AgentTemplateInfo } from "../../../lib/api";
import { Chooser } from "./NewAgentChooser";
import { scenarioHref } from "./chooser";
import { ScenarioGallery } from "./ScenarioGallery";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

const render = (initial = {}) =>
  renderToStaticMarkup(
    <MemoryRouter>
      <Chooser onSkip={() => {}} initial={initial} />
    </MemoryRouter>,
  );

describe("Chooser", () => {
  it("asks the three questions and waits before recommending", () => {
    const html = render();
    expect(html).toContain("What do you have right now?");
    expect(html).toContain("What is it for?");
    expect(html).toContain("Skip, show all ways");
    expect(html).toContain("v3-chooser-readout pending");
    expect(html).not.toContain("Create with");
    // the marketplace sits below, outside the questions
    expect(html).toContain('href="/v3/fleet?view=market"');
  });

  it("the workshop developer's answers read out Strands with Harness as the alternative and a knowledge base preset", () => {
    const html = render({ have: "nothing", use: "qa", dlc: "full" });
    expect(html).toContain("Create with Strands");
    expect(html).toContain('href="/v2/agents?view=new&amp;method=zip_runtime&amp;kb=1"');
    expect(html).toContain("fastest, no code, but no A/B experiments");
    expect(html).toContain("A knowledge base is preselected");
    // the Strands column of the comparison is lit
    expect(html).toMatch(/<th scope="col" class="lit" aria-current="true">Strands \(zip\)/);
  });

  it("a multi-agent flow reads out the code way: Strands first, own code as the alternative", () => {
    const html = render({ have: "nothing", use: "multi" });
    expect(html).toContain("Create with Strands");
    expect(html).toContain('href="/v2/agents?view=new&amp;method=zip_runtime"');
    expect(html).toContain('href="/v2/agents?view=new&amp;method=byoc"');
    expect(html).toContain("attach deployed agents as tools");
    expect(html).not.toMatch(/studio/i);
  });

  it("an import has no comparison column and says so", () => {
    const html = render({ have: "runtime" });
    expect(html).toContain('href="/agents/import"');
    expect(html).toContain("is not a build method of its own");
    expect(html).not.toContain('class="lit"');
    expect(html).toContain("Does not change the pick");
  });
});

describe("the chooser's ready-made starts", () => {
  it("offer only the template marketplace, without the system presets card, in en and zh-CN", async () => {
    for (const lng of ["en", "zh-CN"] as const) {
      await i18n.changeLanguage(lng);
      const html = render();
      const ready = html.slice(html.indexOf('aria-labelledby="v3-chooser-ready"'));
      expect(ready.match(/class="v3-way"/g)).toHaveLength(1);
      expect(ready).toContain('href="/v3/fleet?view=market"');
      expect(html).not.toContain('href="/agents/new"');
      expect(html).not.toMatch(/System presets|系统预置/);
    }
    await i18n.changeLanguage("en");
  });
});

describe("the launch page's scenarios", () => {
  const row = (over: Partial<AgentTemplateInfo>) =>
    ({ key: "faq", label_key: "templates.blank.label", description_key: "templates.blank.desc", method: "harness",
      knowledge: "none", guardrail: false, delegation: false, ...over }) as AgentTemplateInfo;
  const routing = row({
    key: "routing-agent",
    label_key: "templates.routingAgent.label",
    description_key: "templates.routingAgent.desc",
    method: "zip_runtime",
    delegation: true,
  });

  it("shows the Routing agent card from the catalogue, marked as a Strands agent", () => {
    const html = renderToStaticMarkup(<ScenarioGallery rows={[row({}), routing]} pick="blank" busy={false} onChoose={() => {}} />);
    expect(html).toContain('data-testid="v3-scenario-routing-agent"');
    expect(html).toContain("Routing agent");
    expect(html).toContain("finds the right specialist agent in the Registry");
    expect(html).toMatch(/data-testid="v3-scenario-routing-agent">.*Strands/);
  });

  it("the Routing agent continues in the V2 wizard seeded from the scenario", () => {
    expect(scenarioHref(routing)).toBe("/v2/agents?view=new&scenario=routing-agent");
    expect(scenarioHref(null)).toBe("/v2/agents?view=new&method=harness");
  });
});
