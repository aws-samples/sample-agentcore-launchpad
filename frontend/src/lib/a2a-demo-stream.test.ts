import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../i18n";
import { api, ApiError, errorMessage } from "./api";

/** A `text/event-stream` response whose body arrives in the given chunks. */
function sse(chunks: string[], status = 200): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return new Response(body, { status, headers: { "Content-Type": "text/event-stream" } });
}

const frame = (event: string, data: unknown) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

function answer(res: Response) {
  const fetchMock = vi.fn(async () => res);
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

beforeAll(async () => {
  // i18n's languageChanged handler touches <html lang>; node has no document
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.stubGlobal("document", { documentElement: {} });
});

describe("api.registryA2ADemo reads the demo's SSE stream", () => {
  it("skips heartbeats and resolves with the result frame", async () => {
    const result = {
      answer: "[via faq] 30 days.",
      trace: [{ stage: "discover", query: "refunds", hits: [] }],
      session_id: "s".repeat(40),
      latency_ms: 47000,
    };
    const whole = frame("heartbeat", { elapsed_ms: 15000 }) + frame("heartbeat", { elapsed_ms: 30000 })
      + frame("result", result);
    // split mid-frame: the parser buffers across chunks
    const fetchMock = answer(sse([whole.slice(0, 25), whole.slice(25, 70), whole.slice(70)]));
    await expect(api.registryA2ADemo("agent-1", "refund?")).resolves.toEqual(result);
    const [path, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(path).toBe("/api/registry/a2a-demo");
    expect(init.method).toBe("POST");
    expect(JSON.parse(String(init.body))).toEqual({ agent_id: "agent-1", question: "refund?" });
  });

  it("rejects an error frame with an ApiError carrying its code", async () => {
    answer(sse([
      frame("heartbeat", { elapsed_ms: 15000 }),
      frame("error", { code: "agent.upstream_error", message: "the model failed", detail: { retryable: true } }),
    ]));
    const err = await api.registryA2ADemo("agent-1", "q").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe("agent.upstream_error");
    expect((err as ApiError).detail).toEqual({ retryable: true });
    expect((err as ApiError).rawMessage).toBe("the model failed");
  });

  it("localizes the error frame's code through errorMessage", async () => {
    answer(sse([frame("error", { code: "invoke.timeout", message: "still running", detail: null })]));
    const err = await api.registryA2ADemo("agent-1", "q").catch((e: unknown) => e);
    expect(errorMessage(err)).toBe(i18n.t("apiErrors.invoke.timeout"));
  });

  it("a refusal before the stream opens is the plain JSON error", async () => {
    answer(new Response(JSON.stringify({ code: "registry.a2a_demo_unsupported", message: "no", detail: null }),
      { status: 400, headers: { "Content-Type": "application/json" } }));
    const err = await api.registryA2ADemo("agent-1", "q").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe("registry.a2a_demo_unsupported");
    expect(errorMessage(err)).toBe(i18n.t("apiErrors.registry.a2a_demo_unsupported"));
  });

  it("a stream that ends with heartbeats only rejects by name", async () => {
    answer(sse([frame("heartbeat", { elapsed_ms: 15000 })]));
    const err = await api.registryA2ADemo("agent-1", "q").catch((e: unknown) => e);
    expect((err as ApiError).code).toBe("registry.a2a_demo_stream_ended");
    expect(errorMessage(err)).toBe(i18n.t("apiErrors.registry.a2a_demo_stream_ended"));
  });
});
