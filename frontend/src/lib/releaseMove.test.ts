import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { ApiError, dlcApi } from "./api";
import { MOVE_POLL_MS, type ReleaseMove, answerLost, settleMove } from "./releaseMove";

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const gatewayTimeout = () => new Response("<html>504 Gateway Timeout</html>", { status: 504 });

/** What the backend says of the move, one answer per read; the last one stays. */
function backend(first: () => Promise<Response>, moves: (Partial<ReleaseMove> | null | "down")[]) {
  let sent: { request_id?: string; expect_version?: string | null } = {};
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (_path: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      sent = JSON.parse(String(init.body)) as typeof sent;
      return first();
    }
    const move = moves[Math.min(reads++, moves.length - 1)];
    if (move === "down") return gatewayTimeout();
    return json(200, { operation: move && { action: "rollback", version: "3", request_id: sent.request_id, error: null, ...move } });
  }));
  return { sent: () => sent, reads: () => reads };
}

const rollBack = () => settleMove("a1", (id) => dlcApi.rollback("a1", "", { request_id: id, expect_version: "4" }));

/** The outcome, with every wait in between passed over. */
async function outcome(run: Promise<void>): Promise<unknown> {
  const done = run.then(() => "done", (err: unknown) => err);
  await vi.runAllTimersAsync();
  return done;
}

beforeEach(async () => {
  vi.useFakeTimers();
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});
afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe("a move of the live endpoint", () => {
  it("is over when its request is answered", async () => {
    const b = backend(async () => json(200, {}), [null]);
    expect(await outcome(rollBack())).toBe("done");
    expect(b.reads()).toBe(0);
    expect(b.sent().expect_version).toBe("4");
  });

  it("is refused at once when the backend says why", async () => {
    const b = backend(async () => json(409, { code: "release.in_progress", message: "x" }), [null]);
    expect(((await outcome(rollBack())) as ApiError).code).toBe("release.in_progress");
    expect(b.reads()).toBe(0);
  });

  it.each([
    ["a gateway timeout", async () => gatewayTimeout()],
    ["a dropped connection", async () => Promise.reject(new TypeError("Failed to fetch"))],
  ])("is followed to its end after %s", async (_name, first) => {
    const b = backend(first as () => Promise<Response>, [{ status: "running" }, "down", { status: "running" }, { status: "succeeded" }]);
    const started = Date.now();
    expect(await outcome(rollBack())).toBe("done");
    expect(b.reads()).toBe(4);
    expect(Date.now() - started).toBe(3 * MOVE_POLL_MS);
  });

  it("says why it failed although the answer was lost", async () => {
    backend(async () => gatewayTimeout(), [{ status: "running" }, {
      status: "failed", error: { code: "release.endpoint_failed", message: "entered UPDATE_FAILED" } }]);
    const err = (await outcome(rollBack())) as ApiError;
    expect(err.code).toBe("release.endpoint_failed");
    expect(err.message).toContain("could not be moved");
    expect(err.message).toContain("UPDATE_FAILED");
  });

  it.each([
    ["nothing", null],
    ["another request", { status: "succeeded" as const, request_id: "someone-else" }],
  ])("keeps the error when the backend knows of %s", async (_name, move) => {
    backend(async () => gatewayTimeout(), [move]);
    expect(((await outcome(rollBack())) as ApiError).code).toBe("http.504");
  });

  it("stops asking in the end", async () => {
    const b = backend(async () => gatewayTimeout(), [{ status: "running" }]);
    expect(((await outcome(rollBack())) as ApiError).code).toBe("http.504");
    expect(b.reads()).toBeLessThan(200);
  });
});

it("tells a lost answer from one of the backend", () => {
  expect(answerLost(new TypeError("Failed to fetch"))).toBe(true);
  expect(answerLost(new ApiError("http.504", "", null))).toBe(true);
  // the backend's own timeout has its own code
  expect(answerLost(new ApiError("release.endpoint_slow", "", null))).toBe(false);
  expect(answerLost(new ApiError("http.500", "", null))).toBe(false);
});
