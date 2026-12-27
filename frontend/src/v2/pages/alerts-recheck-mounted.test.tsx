/** "Re-check now" on the alerts page, mounted for real in both consoles: a check that some
 *  rules failed must not read as a clean one. */
import { act } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../i18n";
import { api } from "../../lib/api";
import { budgetsApi } from "../../lib/api/budgets";
import { mount, stubDom } from "../../lib/mount-for-tests";
import { V3Costs } from "../../v3/pages/Costs";
import { V2Costs } from "./Costs";

/** What the page's buttons do, by label, and the toasts it raised (the stub DOM has no events). */
const seen = vi.hoisted(() => ({ buttons: {} as Record<string, () => void>, toasts: [] as string[][] }));
const captured = vi.hoisted(() => {
  const label = (node: unknown): string =>
    Array.isArray(node) ? node.map(label).join("") : typeof node === "string" ? node : "";
  return {
    button: (props: { children?: unknown; onClick?: () => void }) => {
      if (props.onClick) seen.buttons[label(props.children).trim()] = props.onClick;
      return null;
    },
    toast: () => (...toast: string[]) => { seen.toasts.push(toast); },
  };
});
vi.mock("../ui", async (original) => ({ ...(await original<object>()), Button: captured.button }));
vi.mock("../../v3/ui", async (original) => ({ ...(await original<object>()), Btn: captured.button }));
vi.mock("../hooks", async (original) => ({ ...(await original<object>()), useV2Toast: captured.toast }));
vi.mock("../../v3/hooks", async (original) => ({ ...(await original<object>()), useToast: captured.toast }));
vi.mock("../../auth/auth-context", async (original) => ({
  ...(await original<object>()), useAuth: () => ({ isAdmin: true }),
}));
vi.mock("../../workspace/project-context", async (original) => ({
  ...(await original<object>()), useProject: () => ({ current: null }),
}));
vi.mock("../../workspace/workspace-context", async (original) => ({
  ...(await original<object>()), useWorkspace: () => ({ current: { id: "w" } }),
}));

vi.spyOn(budgetsApi, "me").mockResolvedValue({
  platform: true, departments: [], alerts: [], budget_scope: null, budget_departments: [],
});
const list = vi.spyOn(api, "alertRules").mockResolvedValue({ rules: [], firing: 0, kinds: [] });
const evaluate = vi.spyOn(api, "evaluateAlerts");
const answer = (firing: number, failed: number) =>
  evaluate.mockResolvedValueOnce({ rules: [], firing, unknown: 0, failed, evaluated_at: "" });

let page: ReturnType<typeof mount>;
beforeAll(stubDom);
beforeEach(() => {
  seen.buttons = {};
  seen.toasts.length = 0;
  page = mount();
});
afterEach(() => page.unmount());

describe.each([
  { name: "V2", Page: V2Costs, good: "success" },
  { name: "V3", Page: V3Costs, good: "ok" },
])("$name", ({ Page, good }) => {
  it.each([
    { lng: "en", label: "Re-check now", failed: "2 rule(s) could not be checked", clean: "Re-checked · 1 firing" },
    { lng: "zh-CN", label: "立即重新检查", failed: "2 条规则未能检查", clean: "1" },
  ])("says how many rules could not be checked, until a clean check ($lng)", async ({ lng, label, failed, clean }) => {
    await i18n.changeLanguage(lng);
    await page.render(<MemoryRouter initialEntries={["/costs?view=alerts"]}><Page /></MemoryRouter>);
    const loads = list.mock.calls.length;

    answer(0, 2);
    await act(async () => seen.buttons[label]());
    // V2 raises an error toast, V3 keeps the failure on the page
    expect(JSON.stringify(seen.toasts) + page.text()).toContain(failed);
    expect(seen.toasts.filter(([tone]) => tone === good)).toEqual([]);
    expect(list.mock.calls.length).toBeGreaterThan(loads); // the rules that were checked show

    answer(1, 0);
    await act(async () => seen.buttons[label]());
    expect(page.text()).not.toContain(failed);
    expect(seen.toasts.at(-1)?.[0]).toBe(good);
    expect(seen.toasts.at(-1)?.[1]).toContain(clean);
  });
});
