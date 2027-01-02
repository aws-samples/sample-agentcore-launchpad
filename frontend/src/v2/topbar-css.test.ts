import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// "智能体Ops平台" used to fold into a strip two to six lines high that covered the page title
describe("the product label in the top bar", () => {
  const css = readFileSync(join(__dirname, "v2.css"), "utf-8");
  const desktop = css.match(/@media \(min-width: 961px\) \{\n([\s\S]*?)\n\}/)?.[1] ?? "";

  it("never breaks into lines, and gives way before anything else in the bar", () => {
    const tabs = [...desktop.matchAll(/^\s*(\.v2-top-tabs(?:,[^{]*)?) \{([^}]*)\}/gm)].map((m) => m[2]).join(" ");
    expect(tabs).toMatch(/white-space: nowrap/);
    expect(tabs).toMatch(/overflow: hidden/);
    expect(tabs).toMatch(/flex: 0 1000 auto/);
  });
});
