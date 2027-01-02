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

  it("then the search box, then the two switches and a long user name, never the sign-out button", () => {
    const rule = (selector: string) => desktop.split("\n").map((l) => l.trim()).find((l) => l.startsWith(`${selector} {`)) ?? "";
    expect(rule(".v2-top-right > *")).toMatch(/flex: none/);
    // so much more than the switches that they do not lose a pixel, and show "…", before it is at its least
    expect(rule(".v2-top .v2-cmdk-trigger")).toMatch(/flex: 0 99999 200px/);
    expect(rule(".v2-top-right > .v2-top-scope")).toMatch(/flex: 0 1 auto; min-width: \d+px/);
    expect(rule(".v2-top-scope :is(b, .v2-tag), .v2-user-name")).toMatch(/overflow: hidden; text-overflow: ellipsis/);
    expect(rule(".v2-user-name")).toMatch(/max-width: clamp\(160px/);
  });
});
