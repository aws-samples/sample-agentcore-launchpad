import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { AuthContext, type AuthContextValue } from "../auth/auth-context";
import { ProjectContext, type ProjectContextValue } from "../workspace/project-context";
import { WorkspaceContext, type WorkspaceContextValue } from "../workspace/workspace-context";
import { greenlightApi, type GreenlightStatus } from "./api/greenlight";
import { forgetGreenlightOffer, useGreenlightListed } from "./greenlight-nav";

// `greenlight-nav.test.tsx` renders the shells statically, which runs no effect: here React
// mounts the hook for real, so that it does ask, and asks again when it should. What is
// mounted renders nothing, so a stand-in for the few DOM calls React makes is enough.

const listen = { addEventListener: () => undefined, removeEventListener: () => undefined };
function container(): Element {
  return {
    ...listen, nodeType: 1, nodeName: "DIV", tagName: "DIV", namespaceURI: "http://www.w3.org/1999/xhtml",
    ownerDocument: globalThis.document, textContent: "",
  } as unknown as Element;
}

const READABLE: GreenlightStatus = { enabled: true, read_only: true, refund_lab: false };
const RESTRICTED: GreenlightStatus = { enabled: true, restricted: true };
const status = vi.spyOn(greenlightApi, "status");

interface Caller { username?: string; isAdmin?: boolean; workspace?: string; project?: string; permissions?: string[] }
let root: Root;
/** What the hook answered on each render, and the last of them. */
let seen: boolean[];
const listed = () => seen[seen.length - 1];

function Probe() {
  seen.push(useGreenlightListed());
  return null;
}

async function show({ username = "kim", isAdmin = false, workspace = "w1", project = "p1", permissions = ["project.use"] }: Caller = {}) {
  await act(async () => root.render(
    <AuthContext.Provider value={{ username, isAdmin } as AuthContextValue}>
      <WorkspaceContext.Provider value={{ current: { id: workspace } } as WorkspaceContextValue}>
        <ProjectContext.Provider value={{ current: { id: project, permissions } } as ProjectContextValue}>
          <Probe />
        </ProjectContext.Provider>
      </WorkspaceContext.Provider>
    </AuthContext.Provider>,
  ));
}
/** As the console does when it swaps one shell for another. */
async function mountAgain(caller: Caller = {}) {
  await act(async () => root.unmount());
  root = createRoot(container());
  seen = [];
  await show(caller);
}
/** An answer the test gives when it likes. */
function held() {
  let give: (value: GreenlightStatus) => void = () => undefined;
  let fail: (err: Error) => void = () => undefined;
  status.mockReturnValueOnce(new Promise((resolve, reject) => { give = resolve; fail = reject; }));
  return { give: (v: GreenlightStatus) => act(async () => give(v)), fail: () => act(async () => fail(new Error("boom"))) };
}

beforeAll(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("document", { ...listen, nodeType: 9, activeElement: null });
  vi.stubGlobal("window", { ...listen, document: globalThis.document, event: undefined, HTMLIFrameElement: class {} });
});
beforeEach(() => {
  status.mockReset();
  forgetGreenlightOffer();
  root = createRoot(container());
  seen = [];
});
afterEach(async () => { await act(async () => root.unmount()); });

describe("useGreenlightListed asks", () => {
  it("once on mount, and lists the entry when the answer is there", async () => {
    const answer = held();
    await show();
    expect(status.mock.calls).toEqual([["p1"]]);
    expect(listed()).toBe(false);
    await answer.give(READABLE);
    expect(listed()).toBe(true);
    await show(); // rendered again, nothing changed
    expect(status).toHaveBeenCalledTimes(1);
  });

  it.each<[string, Caller, string]>([
    ["project", { project: "p2" }, "p2"],
    ["workspace", { workspace: "w2" }, "p1"],
    ["user", { username: "lee" }, "p1"],
  ])("again for another %s, and the earlier answer is not carried over", async (_what, next, asked) => {
    status.mockResolvedValueOnce(READABLE);
    await show();
    expect(listed()).toBe(true);
    seen = [];
    const answer = held();
    await show(next);
    expect(status.mock.calls).toEqual([["p1"], [asked]]);
    expect(seen).not.toContain(true); // not for a single render
    await answer.give(READABLE);
    expect(listed()).toBe(true);
    // nor carried back
    seen = [];
    const back = held();
    await show();
    expect(status).toHaveBeenCalledTimes(3);
    expect(seen).not.toContain(true);
    await back.give(RESTRICTED);
    expect(listed()).toBe(false);
  });

  it("not where it may not, and forgets what it knew", async () => {
    status.mockResolvedValueOnce(READABLE);
    await show();
    await show({ project: "p2", permissions: [] });
    expect(listed()).toBe(false);
    expect(status).toHaveBeenCalledTimes(1);
    seen = [];
    const back = held();
    await show();
    expect(status).toHaveBeenCalledTimes(2);
    expect(seen).not.toContain(true);
    await back.give(READABLE);
    expect(listed()).toBe(true);
  });

  it("not for an administrator, who sees the entry anyway", async () => {
    await show({ isAdmin: true });
    expect(listed()).toBe(true);
    expect(status).not.toHaveBeenCalled();
  });
});

describe("a shell mounted again", () => {
  it("asks again and keeps the entry meanwhile", async () => {
    status.mockResolvedValueOnce(READABLE);
    await show();
    const answer = held();
    await mountAgain();
    expect(status).toHaveBeenCalledTimes(2);
    expect(listed()).toBe(true);
    await answer.give(READABLE);
    expect(seen).not.toContain(false); // it never blinked
  });

  it("drops the entry when the new answer says no, or does not come", async () => {
    status.mockResolvedValueOnce(READABLE);
    await show();
    const no = held();
    await mountAgain();
    await no.give(RESTRICTED);
    expect(listed()).toBe(false);
    status.mockResolvedValueOnce(READABLE);
    await mountAgain();
    expect(listed()).toBe(true);
    const failed = held();
    await mountAgain();
    expect(listed()).toBe(true);
    await failed.fail();
    expect(listed()).toBe(false);
  });

  it.each<[string, Caller]>([["project", { project: "p2" }], ["workspace", { workspace: "w2" }], ["user", { username: "lee" }]])(
    "for another %s starts without it", async (_what, next) => {
      status.mockResolvedValueOnce(READABLE);
      await show();
      const answer = held();
      await mountAgain(next);
      expect(seen).not.toContain(true);
      await answer.give(READABLE);
      expect(listed()).toBe(true);
    });
});
