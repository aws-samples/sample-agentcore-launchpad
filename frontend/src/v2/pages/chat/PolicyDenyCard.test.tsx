import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { type PolicyDeny } from "../../../lib/policy-deny";
import { PolicyDenyCard } from "./PolicyDenyCard";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

const DENY: PolicyDeny = {
  tool: "shop___refund",
  reason: "Policy evaluation denied due to refund_cap-1",
  policyId: "refund_cap-1",
  gatewayId: "shopgw-abc",
  stage: "input",
  at: Date.now(),
};

const render = (deny: PolicyDeny) =>
  renderToStaticMarkup(
    <MemoryRouter>
      <PolicyDenyCard deny={deny} />
    </MemoryRouter>,
  );

describe("PolicyDenyCard", () => {
  it("links straight to that gateway's decisions tab, over the last hour for a live block", () => {
    const html = render(DENY);
    expect(html).toContain('data-testid="policy-deny-link"');
    expect(html).toContain(
      'href="/v2/governance?view=gateway&amp;gateway=shopgw-abc&amp;section=decisions&amp;range=1h"',
    );
    expect(html).toContain("View this gateway&#x27;s decisions");
  });

  it("keeps the landing page link when the gateway is not known", () => {
    const html = render({ ...DENY, gatewayId: null });
    expect(html).toContain('href="/v2/governance"');
    expect(html).toContain("Open Gateway governance");
  });
});
