import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import {
  greenlightApi,
  type GreenlightHistoryItem,
  type GreenlightProjectHistory,
  type GreenlightStatus,
} from "../../../lib/api/greenlight";
import { conversationPath } from "../../../lib/greenlight";
import { V3GreenlightGate } from "../../../v3/pages/Greenlight";
import { GreenlightGate } from "../Greenlight";

// The Greenlight page before a gateway is named, in both consoles: the project's
// conversations on every gateway, for whoever may read or operate.

// Static rendering does not run layout effects, and warns about each.
vi.mock("react", async (original) => ({ ...(await original<object>()), useLayoutEffect: () => undefined }));

/** What the list's `useLoad` holds, and which keys the page loaded. */
const load = vi.hoisted(() => ({
  state: { data: null as unknown, error: null as string | null, loading: true },
  keys: [] as string[],
  fetchers: [] as (() => Promise<unknown>)[],
}));
const canned = vi.hoisted(() => (original: object) => ({
  ...original,
  useLoad: (fetcher: () => Promise<unknown>, key: string) => {
    load.keys.push(key);
    load.fetchers.push(fetcher);
    return { ...load.state, failure: null, reload: () => undefined };
  },
}));
vi.mock("../../hooks", async (original) => canned(await original<object>()));
vi.mock("../../../v3/hooks", async (original) => canned(await original<object>()));

const item = (over: Partial<GreenlightHistoryItem> = {}): GreenlightHistoryItem => ({
  id: "c1", title: "Cap refunds", owner: "lee", owned: false, status: "awaiting", read_only: true,
  read_only_reason: "view_only", started_over: false, context_lost: false,
  scope: { kind: "gateway", gateway_id: "orders-gw-abcdefghij" },
  created_at: "2026-12-20T10:00:00", last_activity_at: "2026-12-20T11:00:00+00:00", ...over,
});
const listed = (items: GreenlightHistoryItem[], capped = false): GreenlightProjectHistory =>
  ({ items, resume: null, capped });

const PREVIEW = {
  region: "us-east-1", regions: ["us-east-1"], region_supported: true, account: "123456789012",
  account_allowlisted: null, access: "unknown" as const, usable: true,
};
const READER: GreenlightStatus = { enabled: true, read_only: true, refund_lab: false };
const OPERATOR: GreenlightStatus = {
  enabled: true, installed: true, model_id: "m", preview: PREVIEW, refund_lab: null,
};

const consoles = [
  { name: "V2", page: "/v2/greenlight" as const, id: "greenlight", Gate: GreenlightGate },
  { name: "V3", page: "/v3/greenlight" as const, id: "v3-greenlight", Gate: V3GreenlightGate },
];
const callers = [{ caller: "a member who may only read", status: READER }, { caller: "whoever may operate", status: OPERATOR }];
const cases = consoles.flatMap((c) => callers.map((who) => ({ ...c, ...who })));

function open(Gate: typeof GreenlightGate, status: GreenlightStatus, gatewayId: string | null = null) {
  return renderToStaticMarkup(<MemoryRouter><Gate status={status} project="p1" gatewayId={gatewayId} /></MemoryRouter>);
}
/** The markup of one listed conversation. */
const row = (html: string, id: string, conv: string) =>
  html.match(new RegExp(`<a [^>]*data-testid="${id}-project-${conv}".*?</a>`))?.[0] ?? "";

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});
beforeEach(async () => {
  load.state = { data: null, error: null, loading: true };
  load.keys = [];
  load.fetchers = [];
  await i18n.changeLanguage("en");
});

describe.each(cases)("$name asks", ({ Gate, status }) => {
  it("for the project the page shows", async () => {
    const ask = vi.spyOn(greenlightApi, "projectHistory").mockResolvedValue(listed([]));
    open(Gate, status);
    expect(load.fetchers).toHaveLength(1);
    await load.fetchers[0]();
    expect(ask.mock.calls).toEqual([["p1"]]);
    ask.mockRestore();
  });
});

describe.each(consoles)("$name tells whoever operates that members can read the page", ({ id, Gate }) => {
  it.each([["without a gateway", null], ["on a gateway", "orders-gw-abcdefghij"]])("%s", (_where, gatewayId) => {
    const note = `data-testid="${id}-members-read"`;
    expect(open(Gate, { ...OPERATOR, admin_only: true, members_read: true } as GreenlightStatus, gatewayId)).toContain(note);
    expect(open(Gate, { ...OPERATOR, admin_only: true, members_read: false } as GreenlightStatus, gatewayId)).not.toContain(note);
  });
});

describe.each(cases)("$name without a gateway, for $caller", ({ page, id, Gate, status }) => {
  const reader = status === READER;

  it("lists each conversation with its gateway, who started it, when, and its status", () => {
    load.state = { loading: false, error: null, data: listed([
      item({ id: "c2", title: "Approve claims", status: "completed", owned: true, scope: { kind: "gateway", gateway_id: "claims-gw-klmnopqrst" } }),
      item({ started_over: true, read_only_reason: reader ? "view_only" : "not_owner" }),
      item({ id: "c3", title: "" }),
    ]) };
    const html = open(Gate, status);
    // in the order the backend gave
    expect([...html.matchAll(new RegExp(`data-testid="${id}-project-(c\\d)"`, "g"))].map((m) => m[1])).toEqual(["c2", "c1", "c3"]);
    const first = row(html, id, "c2");
    for (const text of ["Approve claims", "claims-gw-klmnopqrst", "You", "Completed", "Dec 20"]) expect(first).toContain(text);
    expect(first).not.toContain("Gateway started over");
    const second = row(html, id, "c1");
    for (const text of ["Cap refunds", "orders-gw-abcdefghij", "started by lee", "Gateway started over",
      reader ? "Not confirmed yet" : "Awaiting confirmation"]) expect(second).toContain(text);
    expect(row(html, id, "c3")).toContain("(no question yet)");
    expect(html).not.toContain(`${id}-project-capped`);
    expect(load.keys).toEqual(["greenlight-project:p1"]);
  });

  it("opens an entry on its gateway's page, at that conversation", () => {
    load.state = { loading: false, error: null, data: listed([item()]) };
    expect(row(open(Gate, status), id, "c1")).toContain(
      `href="${page}?gateway=orders-gw-abcdefghij&amp;conversation=c1"`);
  });

  it("says when there is none, when older ones are left out, and that it loads", () => {
    expect(open(Gate, status)).not.toMatch(new RegExp(`${id}-project-(list|empty|error|capped)`));
    load.state = { loading: false, error: null, data: listed([]) };
    const none = open(Gate, status);
    expect(none).toContain(`data-testid="${id}-project-empty"`);
    expect(none).toContain("This project has no Greenlight conversations yet.");
    expect(none).not.toContain(`${id}-project-list`);
    load.state = { loading: false, error: null, data: listed(
      Array.from({ length: 100 }, (_, n) => item({ id: `c${n}` })), true) };
    expect(open(Gate, status)).toContain("Only the 100 most recently active conversations are shown.");
  });

  it("shows why it could not be read, with a retry, and no empty list", () => {
    load.state = { loading: false, error: "boom", data: null };
    const html = open(Gate, status);
    expect(html).toContain(`data-testid="${id}-project-error"`);
    expect(html).toContain("boom");
    expect(html).toContain("Retry");
    expect(html).not.toContain(`${id}-project-empty`);
  });

  it("keeps the way into governance: above the list to start one, below it to read", () => {
    load.state = { loading: false, error: null, data: listed([item()]) };
    const html = open(Gate, status);
    const hint = html.indexOf(`${id}-pick-gateway`), list = html.indexOf(`${id}-project-list`);
    expect(html).toContain(`href="/${page.slice(1, 3)}/governance"`);
    expect(html.includes("To start a new conversation, open a gateway in Gateway governance")).toBe(!reader);
    expect(hint < list).toBe(!reader);
    // nothing on this page starts, deletes or decides
    expect(html).not.toMatch(/-delete-|New chat|-confirm-/);
  });

  it("reads in Chinese", async () => {
    await i18n.changeLanguage("zh-CN");
    load.state = { loading: false, error: null, data: listed([item({ started_over: true })], true) };
    const html = open(Gate, status);
    for (const text of ["本项目的对话", "由 lee 发起", "网关已重新开始", "只显示最近活动的 1 段对话。"]) expect(html).toContain(text);
    expect(html.includes("要开始新对话，请在网关治理中打开一个网关")).toBe(!reader);
    load.state = { loading: false, error: null, data: listed([]) };
    expect(open(Gate, status)).toContain("本项目还没有 Greenlight 对话。");
  });
});

describe.each(consoles)("$name where the project's list does not show", ({ id, Gate }) => {
  const LAB = { model_id: "m", facts: {}, preview: PREVIEW } as unknown as NonNullable<Extract<GreenlightStatus, { model_id: string }>["refund_lab"]>;

  it.each([
    ["the refund lab's project, read only", { ...READER, refund_lab: true } as GreenlightStatus, null],
    ["the refund lab's project", { ...OPERATOR, refund_lab: LAB } as GreenlightStatus, null],
    ["a gateway in the URL, read only", READER, "orders-gw-abcdefghij"],
    ["Greenlight off", { enabled: false } as GreenlightStatus, null],
    ["administrators only", { enabled: true, restricted: true } as GreenlightStatus, null],
    ["the preset is not installed", { ...OPERATOR, installed: false } as GreenlightStatus, null],
  ])("%s", (_name, status, gatewayId) => {
    load.state = { loading: false, error: null, data: listed([item()]) };
    const html = open(Gate, status, gatewayId);
    expect(load.keys).not.toContain("greenlight-project:p1");
    expect(html).not.toContain(`${id}-project-`);
    expect(html).not.toContain(`${id}-pick-gateway`);
  });
});

describe("the request and the link", () => {
  it("asks the existing list for the whole project, pinned to the page's project", async () => {
    const fetch = vi.fn(async () => new Response(JSON.stringify(listed([])), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    await greenlightApi.projectHistory("p1");
    const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/greenlight-steward/conversations?kind=project");
    expect(new Headers(init.headers).get("X-Project")).toBe("p1");
    vi.unstubAllGlobals();
    vi.stubGlobal("document", { documentElement: {} });
  });

  it("escapes what it puts into the URL", () => {
    expect(conversationPath("/v3/greenlight", { id: "a&b", scope: { kind: "gateway", gateway_id: "g w" } }))
      .toBe("/v3/greenlight?gateway=g+w&conversation=a%26b");
  });
});
