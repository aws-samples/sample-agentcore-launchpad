/** The read-only Greenlight page in its states, in both consoles and both languages: what
 *  it says must hold for every conversation a member can open (`members_read`). */
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import type { GreenlightChange, GreenlightConversation } from "../../../lib/api/greenlight";
import { V3GreenlightReader } from "../../../v3/pages/Greenlight";
import { GreenlightReader } from "./Reader";

const session = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
vi.mock("../../../lib/useGreenlightSession", () => ({ useGreenlightSession: () => session.current }));

const CHANGE: GreenlightChange = {
  id: "c1", conversation_id: "v1", kind: "enforce", label: "Enforce", command: "sh scripts/run x",
  summary: "Enforce it", status: "pending", decided_by: null, decided_at: null, created_at: null,
  expires_at: null, exit_code: null, result: null,
};
const conversation = (over: Partial<GreenlightConversation> = {}): GreenlightConversation => ({
  id: "v1", title: "A rule", owner: "ana", owned: false, status: "awaiting", read_only: true,
  read_only_reason: "view_only", context_lost: false, scope: { kind: "gateway", gateway_id: "gw" },
  created_at: null, last_activity_at: "2026-12-23T00:00:00+00:00", busy: false, transcript: [],
  pending_changes: [], memory_backed: false, ...over,
});
const state = (over: Record<string, unknown> = {}) => ({
  conversationId: "v1", conversation: conversation(), missingId: null, error: null, changes: [CHANGE],
  rows: [{ role: "tool", text: "greenlight_request_change", ok: true }], allChanges: null,
  history: { items: [conversation()], resume: null }, select: () => undefined, loadAllChanges: () => undefined,
  ...over,
});
const render = (over: Record<string, unknown> = {}) => {
  session.current = state(over);
  return {
    v2: renderToStaticMarkup(<MemoryRouter><GreenlightReader gatewayId="gw" refundLab={false} project="p" /></MemoryRouter>),
    v3: renderToStaticMarkup(<MemoryRouter><V3GreenlightReader gatewayId="gw" refundLab={false} project="p" /></MemoryRouter>),
  };
};
const TEXT = {
  en: {
    asked: "asked for confirmation of a change", notAsked: "asked you to confirm", waiting: "Not confirmed yet",
    only: "Members can only view this conversation.", untrue: /administrator/i,
    missing: "This conversation does not exist, or you cannot view it.", none: "No change was proposed",
  },
  "zh-CN": {
    asked: "请求确认一项变更", notAsked: "请你确认", waiting: "尚未确认",
    only: "成员只能查看这段对话。", untrue: /管理员/,
    missing: "这段对话不存在，或者你无权查看。", none: "没有提出过变更",
  },
};

describe.each(["en", "zh-CN"] as const)("the read-only Greenlight page (%s)", (language) => {
  beforeAll(async () => {
    vi.stubGlobal("document", { documentElement: {} });
    await i18n.changeLanguage(language);
  });
  afterAll(async () => { await i18n.changeLanguage("en"); });
  const text = TEXT[language];

  it("says that a confirmation was asked for, not that the reader was asked", () => {
    for (const html of Object.values(render())) {
      expect(html).toContain(text.asked);
      expect(html).not.toContain(text.notAsked);
    }
  });

  it("promises no administrator who continues or decides it, whoever started it", () => {
    for (const over of [{}, { owned: true }, { started_over: true }]) {
      const conv = conversation(over);
      for (const html of Object.values(render({ conversation: conv, history: { items: [conv], resume: null } }))) {
        expect(html).toContain(text.only);
        expect(html).toContain(text.waiting);
        expect(html).not.toMatch(text.untrue);
      }
    }
  });

  it("says that a linked conversation cannot be read, without its id or a claim about changes", () => {
    // an earlier conversation can still be loaded when the URL moves to a missing one
    for (const loaded of [null, conversation()]) {
      const pages = render({ conversationId: "gone-id", missingId: "gone-id", error: "gone-id", conversation: loaded });
      for (const html of Object.values(pages)) {
        expect(html).toContain(text.missing);
        expect(html).not.toContain("gone-id");
        expect(html).not.toContain(text.none);
        expect(html).not.toContain("Enforce it");
      }
    }
  });

  it("claims no change was proposed only for a conversation it has read", () => {
    for (const html of Object.values(render({ changes: [] }))) expect(html).toContain(text.none);
    for (const over of [{ conversationId: null }, { conversation: null }, { conversation: null, error: "offline" }]) {
      for (const html of Object.values(render({ changes: [], ...over }))) expect(html).not.toContain(text.none);
    }
    for (const html of Object.values(render({ conversation: null, error: "offline" }))) expect(html).toContain("offline");
  });
});
