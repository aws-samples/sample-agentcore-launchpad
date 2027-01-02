import { beforeAll, describe, expect, it } from "vitest";

import i18n from "../../../i18n";
import type { SkillLabStatus } from "../../../lib/api";
import { mount, stubDom } from "../../../lib/mount-for-tests";
import { ProvisionAlert } from "./common";

const ready = { provisioned: true, missing: [] as string[], venv_ready: true } as SkillLabStatus;
const text = async (status: SkillLabStatus) => {
  const page = mount();
  await page.render(<ProvisionAlert status={status} />);
  return page.text();
};

describe("ProvisionAlert", () => {
  beforeAll(async () => {
    stubDom();
    await i18n.changeLanguage("en");
  });

  it("shows an administrator the packages that differ from the lock file", async () => {
    const shown = await text({
      ...ready,
      venv: {
        state: "differs",
        differences: [{ package: "pyjwt", installed: "2.13.0", locked: "2.15.0" }],
      },
    });
    expect(shown).toContain("pyjwt 2.13.0 → 2.15.0");
    expect(shown).toContain("skill_lab_env.py update");
  });

  it("names the programs that the checks cannot run", async () => {
    const shown = await text({ ...ready, unreachable_programs: ["/opt/x/pdfinfo"] });
    expect(shown).toContain("/opt/x/pdfinfo");
  });

  it("is absent when they match, and for a member", async () => {
    expect(await text({ ...ready, venv: { state: "matches", differences: [] } })).toBe("");
    expect(await text({ ...ready, venv: null })).toBe("");
  });
});
