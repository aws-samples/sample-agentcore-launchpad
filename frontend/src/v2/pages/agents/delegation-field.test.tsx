import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { type AgentForm, emptyAgentForm } from "../../../lib/agent-spec";
import type { AgentInfo, AgentTemplateInfo } from "../../../lib/api";
import { MAX_DELEGATION_ALLOW } from "../../../lib/delegation";
import type { Select } from "../../ui";

const { controls } = vi.hoisted(() => ({ controls: new Map<string, Parameters<typeof Select>[0]>() }));
vi.mock("../../ui", async (importOriginal) => {
  const original = await importOriginal<typeof import("../../ui")>();
  return { ...original, Select: (props: Parameters<typeof Select>[0]) => {
    if (props.testId) controls.set(props.testId, props);
    return <original.Select {...props} />;
  } };
});

const { DelegationFieldView } = await import("./DelegationField");
const { WizardReview } = await import("./WizardReview");
const { formFromTemplate } = await import("./templateForms");

const agent = (over: Partial<AgentInfo>): AgentInfo =>
  ({ id: "a1", name: "faq", method: "zip_runtime", status: "active", arn: "arn:rt", spec: {}, ...over }) as AgentInfo;
const set = () => {};

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

describe("DelegationFieldView", () => {
  it("is off by default, with no allow-list", () => {
    const html = renderToStaticMarkup(<DelegationFieldView form={emptyAgentForm("zip_runtime")} set={set} candidates={[]} />);
    expect(html).toContain('data-testid="v2-delegation-toggle"');
    expect(html).toContain(i18n.t("delegation.label"));
    expect(html).not.toContain('data-testid="v2-delegation-allow"');
  });

  it("shows the allow-list and the empty-means-all hint when on", () => {
    const form = { ...emptyAgentForm("zip_runtime"), delegation: { allow: [] } };
    const html = renderToStaticMarkup(<DelegationFieldView form={form} set={set} candidates={[]} />);
    expect(html).toContain('data-testid="v2-delegation-allow"');
    expect(html).toContain(i18n.t("delegation.allowAllHint"));
  });

  it("draws picked agents as removable chips, by their loaded name", () => {
    const form = { ...emptyAgentForm("container"), delegation: { allow: [{ agentId: "a1", label: "a1" }] } };
    const html = renderToStaticMarkup(
      <DelegationFieldView form={form} set={set} candidates={[agent({ display_name: "FAQ desk" })]} />,
    );
    expect(html).toContain('data-testid="v2-delegation-row-a1"');
    expect(html).toContain("FAQ desk");
    expect(html).not.toContain(i18n.t("delegation.allowAllHint"));
  });

  it("lists blocked agents with their reason, and never the agent itself", () => {
    const form = { ...emptyAgentForm("zip_runtime"), name: "router", delegation: { allow: [] } };
    const html = renderToStaticMarkup(
      <DelegationFieldView
        form={form}
        set={set}
        candidates={[agent({})]}
        blocked={[{ agent: agent({ id: "a2", name: "mcp-srv", spec: { protocol: "mcp" } }), block: "protocol" }]}
      />,
    );
    expect(html).toContain('data-testid="v2-delegation-blocked"');
    expect(html).toContain("mcp-srv");
    expect(html).toContain(i18n.t("delegation.block.protocol"));
  });

  it("warns on a picked agent that is no longer eligible, and names the agent on its remove button", () => {
    const form = { ...emptyAgentForm("zip_runtime"), name: "router", delegation: { allow: [{ agentId: "a2", label: "a2" }] } };
    const html = renderToStaticMarkup(
      <DelegationFieldView
        form={form}
        set={set}
        candidates={[]}
        blocked={[{ agent: agent({ id: "a2", name: "billing", status: "deploying" }), block: "not_deployed" }]}
      />,
    );
    expect(html).toMatch(/class="v2-tag orange" title="Not deployed\." data-testid="v2-delegation-row-a2"/);
    expect(html).toContain('aria-label="Remove billing"');
    // a picked agent is not repeated in the blocked list
    expect(html).not.toContain('data-testid="v2-delegation-blocked"');
  });

  it("flags an allow-list over the cap", () => {
    const allow = Array.from({ length: MAX_DELEGATION_ALLOW + 1 }, (_, i) => ({ agentId: `a${i}`, label: `a${i}` }));
    const form = { ...emptyAgentForm("zip_runtime"), delegation: { allow } };
    const html = renderToStaticMarkup(<DelegationFieldView form={form} set={set} candidates={[]} />);
    expect(html).toContain(i18n.t("delegation.tooMany", { max: MAX_DELEGATION_ALLOW }));
  });

  it("disappears where the method or protocol cannot carry it", () => {
    const on = { allow: [] };
    for (const form of [
      { ...emptyAgentForm("zip_runtime"), protocol: "a2a" as const, delegation: on },
      { ...emptyAgentForm("harness"), delegation: on },
      { ...emptyAgentForm("byoc"), delegation: on },
    ]) {
      expect(renderToStaticMarkup(<DelegationFieldView form={form} set={set} candidates={[]} />)).toBe("");
    }
  });

  it("disappears on a converted agent (its exported code never renders the template)", () => {
    const form = { ...emptyAgentForm("zip_runtime"), delegation: null };
    expect(renderToStaticMarkup(<DelegationFieldView form={form} set={set} candidates={[]} locked />)).toBe("");
  });
});

describe("adding an agent", () => {
  it("offers the eligible agents not yet picked, and appends the pick", () => {
    controls.clear();
    const form = { ...emptyAgentForm("zip_runtime"), name: "router", delegation: { allow: [{ agentId: "a1", label: "FAQ" }] } };
    const set = vi.fn();
    renderToStaticMarkup(
      <DelegationFieldView form={form} set={set} candidates={[agent({}), agent({ id: "a2", name: "hr", method: "harness" })]} />,
    );
    const select = controls.get("v2-delegation-add")!;
    expect(select.options).toEqual([{ value: "a2", label: "hr · harness" }]);
    select.onChange("a2");
    const patch = set.mock.calls[0][0] as (prev: AgentForm) => Partial<AgentForm>;
    expect(patch(form)).toEqual({ delegation: { allow: [{ agentId: "a1", label: "FAQ" }, { agentId: "a2", label: "hr" }] } });
  });

  it("stops at the cap", () => {
    controls.clear();
    const allow = Array.from({ length: MAX_DELEGATION_ALLOW }, (_, i) => ({ agentId: `x${i}`, label: `x${i}` }));
    const form = { ...emptyAgentForm("container"), delegation: { allow } };
    renderToStaticMarkup(<DelegationFieldView form={form} set={() => {}} candidates={[agent({})]} />);
    expect(controls.get("v2-delegation-add")!.disabled).toBe(true);
  });
});

describe("Delegation in the review", () => {
  const review = (draft: AgentForm) => renderToStaticMarkup(<WizardReview form={draft}
    cat={{ loading: false, gatewayTargets: [], remoteMcp: [], skills: [], kbCatalog: [], memories: [] }}
    ui={{ customModel: false, customSkills: [], byocUpload: null, byocUploading: false }} />);
  const base = (method: "zip_runtime" | "container"): AgentForm => ({ ...emptyAgentForm(method), name: "router", systemPrompt: "Route." });

  it("shows a row only when it is on", () => {
    expect(review(base("zip_runtime"))).not.toContain('data-testid="v2-agent-review-delegation"');
    const any = review({ ...base("zip_runtime"), delegation: { allow: [] } });
    expect(any).toContain('data-testid="v2-agent-review-delegation"');
    expect(any).toContain(i18n.t("delegation.reviewAll"));
    const listed = review({ ...base("container"), delegation: { allow: [{ agentId: "a1", label: "FAQ" }, { agentId: "a2", label: "HR" }] } });
    expect(listed).toContain("FAQ · HR");
    // a protocol switch drops it with the field
    expect(review({ ...base("zip_runtime"), protocol: "a2a", delegation: { allow: [] } }))
      .not.toContain('data-testid="v2-agent-review-delegation"');
  });
});

describe("the Routing agent template", () => {
  const template = (over: Partial<AgentTemplateInfo>) =>
    ({
      key: "routing-agent",
      method: "zip_runtime",
      system_prompt: "Route.",
      toolkits: [],
      memory_long_term: false,
      guardrail: false,
      delegation: true,
      ...over,
    }) as AgentTemplateInfo;

  it("switches Delegation on with no allow-list; any other template leaves it off", () => {
    expect(formFromTemplate(template({})).delegation).toEqual({ allow: [] });
    expect(formFromTemplate(template({ key: "faq", delegation: false })).delegation).toBeNull();
  });
});
