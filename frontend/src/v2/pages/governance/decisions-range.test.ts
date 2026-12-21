import { describe, expect, it } from "vitest";

import { evidenceRangeOf } from "./Decisions";

describe("evidenceRangeOf", () => {
  it("accepts the Decisions tab's windows, so a link can open one", () => {
    for (const range of ["1h", "6h", "24h", "7d"]) expect(evidenceRangeOf(range)).toBe(range);
  });
  it("ignores anything else", () => {
    expect(evidenceRangeOf(null)).toBeUndefined();
    expect(evidenceRangeOf("30d")).toBeUndefined();
    expect(evidenceRangeOf("")).toBeUndefined();
  });
});
