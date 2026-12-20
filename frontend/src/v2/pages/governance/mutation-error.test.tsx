import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { ApiError, localizedMessage, messageWithRaw } from "../../../lib/api";
import { governanceError } from "../../../lib/governance";
import { MutationError } from "./widgets";

const CODE = "auth.infra_admin_required";
const RAW = "this workspace is bound to several projects: shared infrastructure is admin-only";

/** What `envelopeError` builds for the 403 a member gets on a policy save / promote / rollback. */
const refusal = () =>
  new ApiError(CODE, messageWithRaw(CODE, RAW), null, {
    rawMessage: RAW,
    title: localizedMessage(CODE, RAW),
    requestId: "0123456789abcdef",
  });

beforeAll(() => {
  vi.stubGlobal("document", { documentElement: {} });
});
afterAll(async () => {
  await i18n.changeLanguage("en");
});

describe("governance failures read as the console copy, without a code prefix", () => {
  it("governanceError is the localized message in English and Chinese", async () => {
    await i18n.changeLanguage("en");
    const en = governanceError(refusal());
    expect(en).toBe(i18n.t(`apiErrors.${CODE}`));
    expect(en).not.toContain(CODE);
    await i18n.changeLanguage("zh-CN");
    // re-read in the current language, not frozen at the language it arrived in
    const zh = governanceError(refusal());
    expect(zh).toContain("只能由管理员修改");
    expect(zh).not.toContain(CODE);
    expect(zh).not.toMatch(/^auth\./);
  });

  it("an error without console copy keeps the backend's text; a plain Error its message", async () => {
    await i18n.changeLanguage("en");
    expect(governanceError(new ApiError("not.a.known.code", "backend said so", null))).toBe("backend said so");
    expect(governanceError(new Error("boom"))).toBe("boom");
    expect(governanceError("plain")).toBe("plain");
  });
});

describe("MutationError — the refusal that stays on the editor and the audit drawer", () => {
  it("renders nothing without an error", () => {
    expect(renderToStaticMarkup(<MutationError error={null} testId="x" />)).toBe("");
  });

  it.each([
    ["en", "can be changed by an administrator only"],
    ["zh-CN", "只能由管理员修改"],
  ])("shows the localized 403 copy in an alert, with no raw code prefix (%s)", async (lng, phrase) => {
    await i18n.changeLanguage(lng);
    const html = renderToStaticMarkup(<MutationError error={refusal()} testId="v2-governance-policy-error" />);
    expect(html).toContain('role="alert"');
    expect(html).toContain('data-testid="v2-governance-policy-error"');
    expect(html).toContain(phrase);
    expect(html).not.toContain(`${CODE}:`);
  });

  it("shows a page-written Error as plain text", async () => {
    await i18n.changeLanguage("en");
    const html = renderToStaticMarkup(<MutationError error={new Error("policy gone")} testId="x" />);
    expect(html).toContain("policy gone");
  });
});
