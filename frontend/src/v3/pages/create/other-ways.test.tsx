import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { OtherWays } from "./OtherWays";

beforeAll(() => {
  vi.stubGlobal("document", { documentElement: {} });
});

const render = async (lng: "en" | "zh-CN") => {
  await i18n.changeLanguage(lng);
  return renderToStaticMarkup(
    <MemoryRouter>
      <OtherWays />
    </MemoryRouter>,
  );
};

describe("the launch page's other ways to build", () => {
  it("lists the seven remaining routes, each a link", async () => {
    const html = await render("en");
    expect(html).toContain("Other ways to build");
    expect(html.match(/class="v3-way"/g)).toHaveLength(7);
    for (const href of [
      "/v2/agents?view=new&amp;method=zip_runtime",
      "/v2/agents?view=new&amp;method=container",
      "/v2/agents?view=new&amp;method=byoc",
      "/v2/agents?view=new&amp;method=byoc&amp;protocol=mcp",
      "/v3/assistant",
      "/v2/coding",
      "/agents/import",
    ]) {
      expect(html).toContain(`href="${href}"`);
    }
    for (const title of ["Strands", "Other Agent SDK", "Bring your own code", "MCP server",
      "Design with the assistant", "Build in Agent IDE", "Import a runtime"]) {
      expect(html).toContain(title);
    }
  });

  it("no longer offers the Strands Studio canvas or the system presets", async () => {
    for (const lng of ["en", "zh-CN"] as const) {
      const html = await render(lng);
      expect(html).not.toContain('href="/create/studio"');
      expect(html).not.toContain('href="/agents/new"');
      expect(html).not.toMatch(/Studio|系统预置|System presets/);
    }
  });

  it("renders in zh-CN with the same seven routes", async () => {
    const html = await render("zh-CN");
    expect(html.match(/class="v3-way"/g)).toHaveLength(7);
    expect(html).toContain("自带代码");
  });
});
