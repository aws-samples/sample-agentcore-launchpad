/** A gateway's page for whoever operates Greenlight, when the gateway is not usable: a
 *  conversation in the URL is still read, and a failed read is not taken for a lost gateway. */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { ApiError } from "../../../lib/api";
import {
  greenlightApi,
  readGreenlightGateway,
  type GreenlightChange,
  type GreenlightConversation,
  type GreenlightScopeInfo,
  type GreenlightStatus,
} from "../../../lib/api/greenlight";
import { V3GreenlightGate } from "../../../v3/pages/Greenlight";
import { GreenlightGate } from "../Greenlight";

const load = vi.hoisted(() => ({
  state: { data: null as unknown, error: null as string | null, loading: false },
  fetchers: [] as (() => Promise<unknown>)[],
}));
const canned = vi.hoisted(() => (original: object) => ({
  ...original,
  useLoad: (fetcher: () => Promise<unknown>) => {
    load.fetchers.push(fetcher);
    return { ...load.state, failure: null, reload: () => undefined };
  },
}));
vi.mock("../../hooks", async (original) => canned(await original<object>()));
vi.mock("../../../v3/hooks", async (original) => canned(await original<object>()));
const session = vi.hoisted(() => ({ current: {} as Record<string, unknown>, asked: [] as unknown[] }));
vi.mock("../../../lib/useGreenlightSession", () => ({
  useGreenlightSession: (request: unknown, project: unknown) => {
    session.asked.push([request, project]);
    return session.current;
  },
}));
vi.mock("react", async (original) => ({ ...(await original<object>()), useLayoutEffect: () => undefined }));

const GW = "orders-gw-abcdefghij";
const PREVIEW = {
  region: "us-east-1", regions: ["us-east-1"], region_supported: true, account: "123456789012",
  account_allowlisted: null, access: "unknown" as const, usable: true,
};
const OPERATOR: GreenlightStatus = { enabled: true, installed: true, model_id: "m", preview: PREVIEW, refund_lab: null };
const READER: GreenlightStatus = { enabled: true, read_only: true, refund_lab: false };
const SCOPE = { model_id: "m", preview: PREVIEW, facts: { scope: "gateway" } } as unknown as GreenlightScopeInfo;

const PENDING: GreenlightChange = {
  id: "c1", conversation_id: "v1", kind: "enforce", label: "Enforce", command: "sh scripts/run x",
  summary: "Enforce it", status: "pending", code: "K7P2QD", decided_by: null, decided_at: null, created_at: null,
  expires_at: null, exit_code: null, result: null,
};
const conversation = (over: Partial<GreenlightConversation> = {}): GreenlightConversation => ({
  id: "v1", title: "Cap refunds", owner: "kim", owned: true, status: "awaiting", read_only: false,
  read_only_reason: null, context_lost: false, scope: { kind: "gateway", gateway_id: GW },
  created_at: null, last_activity_at: "2026-12-23T00:00:00+00:00", busy: false, transcript: [],
  pending_changes: [], memory_backed: false, ...over,
});
const theirs = conversation({ id: "v2", title: "Not mine", owner: "lee", owned: false, read_only: true, read_only_reason: "not_owner" });

const consoles = [
  { name: "V2", id: "greenlight", Gate: GreenlightGate },
  { name: "V3", id: "v3-greenlight", Gate: V3GreenlightGate },
];
function open(Gate: typeof GreenlightGate, search: string, status = OPERATOR) {
  return renderToStaticMarkup(
    <MemoryRouter initialEntries={[`/greenlight?gateway=${GW}${search}`]}>
      <Gate status={status} project="p1" gatewayId={GW} />
    </MemoryRouter>,
  );
}
const GONE = { data: { gone: "That gateway was not found in this workspace." }, error: null, loading: false };
/** What only a page that can act offers. */
const operations = (id: string) => new RegExp(
  `data-testid="${id}-(new|input|send|confirm|reject|code-input|change-confirm|change-code)"|<textarea|K7P2QD`);

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});
beforeEach(async () => {
  load.fetchers = [];
  session.asked = [];
  session.current = {
    conversationId: "v1", conversation: conversation(), missingId: null, error: null, changes: [PENDING],
    input: "", setInput: () => undefined, busy: false, acting: null, cardError: null,
    start: () => undefined, send: () => undefined, decide: () => undefined,
    rows: [{ role: "user", text: "Cap refunds at the order" }, { role: "assistant", text: "Proposed two policies." }],
    allChanges: null, history: { items: [conversation(), theirs], resume: "v1" },
    select: () => undefined, loadAllChanges: () => undefined, remove: async () => undefined,
  };
  await i18n.changeLanguage("en");
});

describe.each(consoles)("$name, the gateway is not usable any more", ({ id, Gate }) => {
  it("reads the conversation in the URL, its history and its changes, and says why only that", () => {
    load.state = GONE;
    const html = open(Gate, "&conversation=v1");
    expect(html).toContain(`data-testid="${id}-gateway-gone"`);
    // and which of the reasons it is, as the backend's answer reads
    expect(html).toContain(
      "This gateway is not available here, so this conversation can only be read. That gateway was not found in this workspace.");
    for (const text of ["Cap refunds at the order", "Proposed two policies.", "Not mine", "Enforce it", "sh scripts/run x"]) {
      expect(html).toContain(text);
    }
    expect(session.asked).toEqual([[{ kind: "gateway", gateway_id: GW }, "p1"]]);
    // nothing can be confirmed here: neither the history nor a card says it waits for that
    expect(html).toContain("Not confirmed yet");
    expect(html).not.toContain("Awaiting confirmation");
    // it speaks to whoever operates, not to a member who may only view
    expect(html).not.toContain("Members can only view");
    expect(html).not.toContain(`${id}-scope-error`);
    expect(html).toContain(`/v2/governance?view=gateway&amp;gateway=${GW}`);
  });

  it("offers nothing to do but delete one's own conversation", () => {
    load.state = GONE;
    const html = open(Gate, "&conversation=v1");
    expect(html).not.toMatch(operations(id));
    expect(html).toContain(`data-testid="${id}-history-delete-v1"`);
    expect(html).not.toContain(`data-testid="${id}-history-delete-v2"`);
  });

  it("keeps its message when the URL names no conversation", () => {
    load.state = GONE;
    const html = open(Gate, "");
    expect(html).toContain("That gateway was not found in this workspace.");
    expect(html).toContain(`data-testid="${id}-scope-error"`);
    expect(html).not.toMatch(new RegExp(`${id}-(gateway-gone|scope-retry|history)`));
    expect(session.asked).toEqual([]);
  });

  it("says so in Chinese", async () => {
    await i18n.changeLanguage("zh-CN");
    load.state = { ...GONE, data: { gone: "请先在网关治理页面为该网关关联策略引擎。" } };
    expect(open(Gate, "&conversation=v1")).toContain(
      "这个网关在这里不可用，因此这段对话只能查看。 请先在网关治理页面为该网关关联策略引擎。");
  });

  it.each([["", "without a conversation"], ["&conversation=v1", "with one"]])(
    "a failed read says what failed and offers retry, %s %s", (search) => {
      load.state = { data: null, error: "AWS is throttling this request", loading: false };
      const html = open(Gate, search);
      expect(html).toContain("AWS is throttling this request");
      expect(html).toContain(`data-testid="${id}-scope-retry"`);
      expect(html).not.toContain("not available here");
      expect(html).not.toContain(`${id}-history`);
      expect(session.asked).toEqual([]);
    });

  it("a usable gateway's page still starts, continues and confirms", () => {
    load.state = { data: { scope: SCOPE }, error: null, loading: false };
    const html = open(Gate, "&conversation=v1");
    for (const what of ["new", "input", "send", "confirm", "reject"]) expect(html).toContain(`data-testid="${id}-${what}"`);
    expect(html).not.toContain(`${id}-gateway-gone`);
  });

  it("a member who may only view reads as before, without delete, and the gateway is not asked for", () => {
    session.current = { ...session.current, conversation: conversation({ read_only: true, read_only_reason: "view_only" }) };
    const html = open(Gate, "&conversation=v1", READER);
    expect(load.fetchers).toEqual([]);
    expect(html).toContain("Members can only view this conversation.");
    expect(html).not.toContain("-history-delete-");
    expect(html).not.toContain(`${id}-gateway-gone`);
  });

  it("asks for the page's gateway in the page's project", async () => {
    const ask = vi.spyOn(greenlightApi, "gateway").mockResolvedValue(SCOPE);
    open(Gate, "&conversation=v1");
    await expect(load.fetchers[0]()).resolves.toEqual({ scope: SCOPE });
    expect(ask.mock.calls).toEqual([[GW, "p1"]]);
    ask.mockRestore();
  });
});

describe("which answers mean that the gateway is not usable", () => {
  const read = (err: unknown) => {
    vi.spyOn(greenlightApi, "gateway").mockRejectedValueOnce(err);
    return readGreenlightGateway(GW, "p1");
  };
  it.each(["gateway_not_found", "gateway_not_managed", "no_policy_engine", "engine_shared", "gateway_unsupported"])(
    "%s does", async (code) => {
      await expect(read(new ApiError(`greenlight_steward.${code}`, "why", null))).resolves.toEqual({ gone: "why" });
    });
  it.each([
    "aws.throttled", "aws.access_denied", "aws.not_found", "aws.error", "greenlight_steward.no_results_bucket",
    "greenlight_steward.admin_only", "greenlight_steward.unavailable", "http_502", "auth.permission_required",
  ])("%s does not", async (code) => {
    const err = new ApiError(code, "why", null);
    await expect(read(err)).rejects.toBe(err);
  });
  it("nor does a request that never arrived", async () => {
    await expect(read(new TypeError("Failed to fetch"))).rejects.toThrow("Failed to fetch");
  });
});
