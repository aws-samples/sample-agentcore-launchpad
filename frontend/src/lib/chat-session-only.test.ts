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

  it("includes an agent converted from a Harness", () => {
    const converted = { method: "zip_runtime", spec: { memory: OFF, code_bundle: { "main.py": "x" } } } as unknown as AgentInfo;
    expect(memoryIsSessionOnly(converted)).toBe(true);
  });

  it("goes by the version that serves, not by an unreleased spec", () => {
    const gated = (serving: object | null, memory: object) =>
      ({ ...agent("harness", memory), serving_memory: serving }) as unknown as AgentInfo;
    const ON = { short_term: true, long_term: true };
    expect(memoryIsSessionOnly(gated(ON, OFF))).toBe(false); // turned off, not signed yet
    expect(memoryIsSessionOnly(gated(OFF, ON))).toBe(true); // turned on, not signed yet
    expect(memoryIsSessionOnly(gated(null, OFF))).toBe(true);
  });

  it("reads when a restored conversation was last written to, a zone-less time as UTC", () => {
    expect(lastMessageAt([{ at: "2026-12-01T00:00:00" }, { at: "2026-12-01T10:00:00" }])).toBe(Date.UTC(2026, 11, 1, 10));
    expect(lastMessageAt([])).toBeNull();
    expect(lastMessageAt([{ at: null }])).toBeNull();
  });
});
