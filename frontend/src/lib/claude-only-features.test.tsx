import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { OtherWays } from "../v3/pages/create/OtherWays";
import { hostedGroups, withoutHidden } from "../v3/nav";
import { CLAUDE_ONLY_ENTRIES, navGroupsFor, withClaudeOnlyHidden } from "../v2/nav";
import { palettePages } from "../v2/palette";
import { api } from "./api";
import {
  claudeOnlyFeaturesOf,
  loadModelDefaults,
  peekClaudeOnlyFeatures,
  resetModelDefaultsForTests,
  STATIC_MODEL_DEFAULTS,
} from "./model-defaults";

// `claude_only_features_enabled` of GET /api/models/defaults: off, the console hides
// the Claude Agent SDK route, Studio AI fix and Skill Lab.

beforeAll(() => {
  vi.stubGlobal("document", { documentElement: {} });
});

afterEach(() => {
  vi.restoreAllMocks();
  resetModelDefaultsForTests();
});

const off = { ...STATIC_MODEL_DEFAULTS, claude_only_features_enabled: false };

describe("the flag", () => {
  it("is on unless the server sends an explicit false", () => {
    expect(claudeOnlyFeaturesOf({ ...STATIC_MODEL_DEFAULTS })).toBe(true);
    expect(claudeOnlyFeaturesOf({ claude_only_features_enabled: true })).toBe(true);
    expect(claudeOnlyFeaturesOf(null)).toBe(true);
    expect(claudeOnlyFeaturesOf({ claude_only_features_enabled: "false" })).toBe(true);
    expect(claudeOnlyFeaturesOf(off)).toBe(false);
  });

  it("is read from the same request as the model defaults", async () => {
    const spy = vi.spyOn(api, "modelDefaults").mockResolvedValue(off);
    expect(peekClaudeOnlyFeatures()).toBe(true);
    const defaults = await loadModelDefaults();
    expect(spy).toHaveBeenCalledTimes(1);
    expect(peekClaudeOnlyFeatures()).toBe(false);
    // the flag does not leak into the model defaults
    expect(defaults).toEqual(STATIC_MODEL_DEFAULTS);
  });

  it("stays on when the read fails", async () => {
    vi.spyOn(api, "modelDefaults").mockRejectedValue(new Error("boom"));
    await loadModelDefaults();
    expect(peekClaudeOnlyFeatures()).toBe(true);
  });
});

describe("Skill Lab leaves both rails and ⌘K", () => {
  const items = (groups: { items: { to: string }[] }[]) => groups.flatMap((g) => g.items.map((i) => i.to));

  it("V2 sidebar and palette", () => {
    expect(CLAUDE_ONLY_ENTRIES).toEqual(["/v2/skill-lab"]);
    const on = withClaudeOnlyHidden(new Set(), true);
    const hidden = withClaudeOnlyHidden(new Set(["/v2/issues"]), false);
    expect(items(navGroupsFor("expert", true, on))).toContain("/v2/skill-lab");
    expect(items(navGroupsFor("expert", true, hidden))).not.toContain("/v2/skill-lab");
    // the stored list still applies next to it
    expect(items(navGroupsFor("expert", true, hidden))).not.toContain("/v2/issues");
    expect(palettePages(true, hidden).map((p) => p.to)).not.toContain("/v2/skill-lab");
  });

  it("V3 rail", () => {
    const rail = (claudeOnly: boolean) =>
      items(withoutHidden(hostedGroups(true), withClaudeOnlyHidden(new Set(), claudeOnly)));
    expect(rail(true)).toContain("/v3/skill-lab");
    expect(rail(false)).not.toContain("/v3/skill-lab");
  });
});

describe("the Claude Agent SDK route", () => {
  const render = () =>
    renderToStaticMarkup(
      <MemoryRouter>
        <OtherWays />
      </MemoryRouter>,
    );

  it("is offered while the flag is on and dropped when it is off", async () => {
    await i18n.changeLanguage("en");
    expect(render()).toContain('href="/v2/agents?view=new&amp;method=container"');
    vi.spyOn(api, "modelDefaults").mockResolvedValue(off);
    await loadModelDefaults();
    const html = render();
    expect(html).not.toContain("method=container");
    expect(html.match(/class="v3-way"/g)).toHaveLength(6);
  });
});
