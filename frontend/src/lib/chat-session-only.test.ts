import { describe, expect, it } from "vitest";

import type { AgentInfo } from "./api";
import { agentMemoryState, lastMessageAt, memoryIsSessionOnly } from "./chat";

const agent = (method: string, memory?: object) => ({ method, spec: { memory } }) as unknown as AgentInfo;
const OFF = { short_term: false, long_term: false };

describe("an agent that knows a conversation only while its session lives", () => {
  it("is a Harness deployed without memory", () => {
    expect(memoryIsSessionOnly(agent("harness", OFF))).toBe(true);
    expect(agentMemoryState(agent("harness", OFF))).toBe("off");
    // deployed before the rule, or with a memory of its own
    expect(memoryIsSessionOnly(agent("harness", { short_term: true, long_term: false }))).toBe(false);
    expect(memoryIsSessionOnly(agent("zip_runtime", OFF))).toBe(false);
    expect(memoryIsSessionOnly(undefined)).toBe(false);
  });

  it("reads when a restored conversation was last written to, a zone-less time as UTC", () => {
    expect(lastMessageAt([{ at: "2026-12-01T00:00:00" }, { at: "2026-12-01T10:00:00" }])).toBe(Date.UTC(2026, 11, 1, 10));
    expect(lastMessageAt([])).toBeNull();
    expect(lastMessageAt([{ at: null }])).toBeNull();
  });
});
