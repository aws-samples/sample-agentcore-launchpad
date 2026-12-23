/** The page of a gateway that is not usable, mounted for real in both consoles: what stays
 *  from one gateway to the next, and what a refused delete says. */
import { act } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { ApiError } from "../../../lib/api";
import { greenlightApi, type GreenlightScopeInfo, type GreenlightStatus } from "../../../lib/api/greenlight";
import { mount, stubDom } from "../../../lib/mount-for-tests";
import { V3GreenlightGate } from "../../../v3/pages/Greenlight";
import { GreenlightGate } from "../Greenlight";

/** The history list's delete, which the tests call as its confirmed button does. */
const list = vi.hoisted(() => ({ onDelete: undefined as undefined | ((id: string) => Promise<void>) }));
const capture = vi.hoisted(() => (props: { onDelete?: (id: string) => Promise<void> }) => {
  list.onDelete = props.onDelete;
  return null;
});
vi.mock("./History", async (original) => ({ ...(await original<object>()), GreenlightHistoryList: capture }));
vi.mock("../../../v3/pages/greenlight-history", async (original) => ({ ...(await original<object>()), V3GreenlightHistory: capture }));

const OPERATOR = {
  enabled: true, installed: true, model_id: "m", refund_lab: null, preview: { usable: true },
} as unknown as GreenlightStatus;
const MISSING = "This conversation does not exist, or you cannot view it.";
const GONE = "This gateway is not available here";
const gateway = vi.spyOn(greenlightApi, "gateway");
const conversation = vi.spyOn(greenlightApi, "conversation");
const remove = vi.spyOn(greenlightApi, "deleteConversation");
vi.spyOn(greenlightApi, "history").mockResolvedValue({ items: [], resume: null });
const lost = (why = "why") => new ApiError("greenlight_steward.no_policy_engine", why, null);

let page: ReturnType<typeof mount>;
beforeAll(async () => {
  stubDom();
  await i18n.changeLanguage("en");
});
beforeEach(() => {
  gateway.mockReset();
  remove.mockReset();
  conversation.mockReset().mockRejectedValue(new ApiError("greenlight conversation", "raw missing error", null));
  page = mount();
});
afterEach(() => page.unmount());

describe.each([{ name: "V2", Gate: GreenlightGate }, { name: "V3", Gate: V3GreenlightGate }])("$name", ({ Gate }) => {
  const open = (gatewayId: string) => page.render(
    <MemoryRouter initialEntries={["/greenlight?conversation=v1"]}>
      <Gate status={OPERATOR} project="p1" gatewayId={gatewayId} />
    </MemoryRouter>,
  );

  it("does not take the last gateway's answer for the next one's", async () => {
    gateway.mockRejectedValueOnce(lost());
    await open("lost-gw");
    expect(page.text()).toContain(GONE);
    let answer: (scope: GreenlightScopeInfo) => void = () => undefined;
    gateway.mockReturnValueOnce(new Promise((resolve) => { answer = resolve; }));
    await open("next-gw");
    expect(gateway).toHaveBeenLastCalledWith("next-gw", "p1");
    expect(page.text()).not.toContain(GONE);
    await act(async () => answer({ model_id: "m", preview: { usable: true }, facts: {} } as unknown as GreenlightScopeInfo));
    expect(page.text()).not.toContain(GONE);
    expect(page.text()).toContain("New conversation"); // the page that can act
  });

  it("says why a delete was refused, also when the conversation in the URL is missing", async () => {
    gateway.mockRejectedValueOnce(lost());
    await open("lost-gw");
    expect(page.text()).toContain(MISSING);
    expect(page.text()).not.toContain("raw missing error"); // the text above says it
    remove.mockRejectedValueOnce(new ApiError("greenlight_steward.busy", "A turn is running here.", null));
    await act(async () => list.onDelete?.("v2"));
    expect(remove).toHaveBeenCalledWith("v2", "p1");
    expect(page.text()).toContain("A turn is running here.");
    expect(page.text()).toContain(MISSING);
    // gone with the next delete that works
    remove.mockResolvedValueOnce({ deleted: "v2", memory_events: 0 });
    await act(async () => list.onDelete?.("v2"));
    expect(page.text()).not.toContain("A turn is running here.");
  });
});
