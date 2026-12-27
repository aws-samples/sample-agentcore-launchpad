/** Studio's local chat with AI Fix turned off on the server, mounted for real: no button,
 *  and a line that says so once a reply failed, where the button would have helped. */
import { act } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { mount, stubDom } from "../lib/mount-for-tests";
import { ChatDrawer } from "./ChatDrawer";
import * as debug from "./lib/debug-client";

/** The drawer's buttons, by label (the stub DOM has no events). */
const buttons = vi.hoisted(() => ({}) as Record<string, () => void>);
vi.mock("../components", async (original) => ({
  ...(await original<object>()),
  useToast: () => () => undefined,
  Btn: (props: { children?: unknown; onClick?: () => void }) => {
    const label = [props.children].flat().filter((c) => typeof c === "string").join("").trim();
    if (props.onClick) buttons[label] = props.onClick;
    return label;
  },
}));
vi.mock("../lib/useStickToBottom", () => ({
  useStickToBottom: () => ({ ref: () => undefined, atBottom: true, toBottom: () => undefined }),
}));

const status = vi.spyOn(debug, "getCodegenStatus");
vi.spyOn(debug, "createConversationSession").mockResolvedValue({ session_id: "session-1" } as debug.ConversationSession);
vi.spyOn(debug, "sendChatMessageStream").mockImplementation(async (_id, _text, on) => on.onError("boom", ""));
const fix = vi.spyOn(debug, "fixCodeStream");

let input: Record<string, unknown>;
let page: ReturnType<typeof mount>;
beforeAll(() => {
  stubDom();
  const create = document.createElement.bind(document);
  document.createElement = ((name: string) => {
    const node = create(name);
    if (name === "input") input = node as unknown as Record<string, unknown>;
    return node;
  }) as typeof document.createElement;
});
beforeEach(() => {
  for (const label of Object.keys(buttons)) delete buttons[label];
  page = mount();
});
afterEach(() => page.unmount());

const open = () => page.render(
  <ChatDrawer active code="print(1)" flowData={{ nodes: [], edges: [] }} graphMode={false} apiKeys={{}} onApplyFixedCode={() => true} />,
);
async function failOneReply(send: string) {
  const props = input[Object.keys(input).find((k) => k.startsWith("__reactProps$"))!] as {
    onChange: (e: { target: { value: string } }) => void;
  };
  await act(async () => props.onChange({ target: { value: "hi" } }));
  await act(async () => buttons[send]());
}

describe.each([
  { lng: "en", button: "AI Fix", note: "AI Fix is turned off on this console." },
  { lng: "zh-CN", button: "AI 修复", note: "本控制台已关闭 AI 修复。" },
])("$lng", ({ lng, button, note }) => {
  const sendLabel = () => i18n.t("studio.chat.send");
  beforeEach(() => i18n.changeLanguage(lng));

  it("offers no AI Fix while it is off, and says so after a failed reply", async () => {
    status.mockResolvedValue({ available: false, disabled: true, reason: "off" });
    await open();
    expect(page.text()).not.toContain(button);
    await failOneReply(sendLabel());
    expect(page.text()).toContain("boom");
    expect(page.text()).toContain(note);
    expect(Object.keys(buttons)).not.toContain(button);
    expect(fix).not.toHaveBeenCalled();
  });

  it("offers it as before while it is on", async () => {
    status.mockResolvedValue({ available: true });
    await open();
    await failOneReply(sendLabel());
    expect(Object.keys(buttons)).toContain(button);
    expect(page.text()).not.toContain(note);
  });
});
