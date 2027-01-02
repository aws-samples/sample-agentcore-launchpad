import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { ConsoleUser } from "../../../lib/api";
import { V3Validity } from "../../../v3/pages/users/Validity";
import { listFilterFrom } from "../../../v3/pages/users/forms";
import { renewsAtSignIn, STATUS_FILTERS, USER_FILTERS } from "./common";
import { ValidityCell } from "./tags";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("zh-CN");
});

const user = (over: Partial<ConsoleUser>) =>
  ({ state: "expired", expires_at: "2026-12-30T00:00:00+00:00", days_remaining: 0, source: "local", ...over }) as ConsoleUser;
const RENEWS = "下次单点登录时自动续期";

it("both consoles can show who is about to expire", () => {
  expect(USER_FILTERS).toEqual(["pending", "active", "expiring", "expired", "disabled"]);
  expect(STATUS_FILTERS).toContain("expiring");
  expect(listFilterFrom(new URLSearchParams("status=expiring"), 25).status).toBe("expiring");
  expect(USER_FILTERS.map((v) => i18n.t(`v2.users.state.${v}`))).toEqual(["待审批", "有效", "3 天内到期", "已过期", "已禁用"]);
});

it.each([["V2", ValidityCell], ["V3", V3Validity]])("%s: an SSO account near or past its end says it renews itself", (_, Cell) => {
  const html = (over: Partial<ConsoleUser>) => renderToStaticMarkup(<Cell user={user(over)} />);
  expect(html({ source: "sso" })).toContain(RENEWS);
  expect(html({ source: "sso", state: "active", expires_soon: true })).toContain(RENEWS);
  // a local one has to be extended; a far end needs no word; a disabled one is refused
  expect(html({})).not.toContain(RENEWS);
  expect(html({ source: "sso", state: "active", days_remaining: 20, expires_soon: false })).not.toContain(RENEWS);
  expect(html({ source: "sso", state: "disabled" })).not.toContain(RENEWS);
  // the amber is for whom someone has to extend, and the backend says who that is
  expect(html({ state: "active", days_remaining: 2, expires_soon: true })).toMatch(/v2-users-soon|v3-usr-soon/);
  expect(html({ state: "active", days_remaining: 3, expires_soon: false })).not.toContain("-soon");
  expect(html({ source: "sso", state: "active", days_remaining: 2, expires_soon: true })).not.toContain("-soon");
});

it("an SSO account that never expires has nothing to renew", () => {
  expect(renewsAtSignIn(user({ source: "sso", state: "active", expires_at: null, days_remaining: null }))).toBe(false);
});
