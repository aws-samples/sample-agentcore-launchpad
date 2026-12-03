import { describe, expect, it } from "vitest";

import { asTraceStatus, costHint, costLabel } from "./common";

describe("asTraceStatus", () => {
  it("accepts the two trace statuses", () => {
    expect(asTraceStatus("error")).toBe("error");
    expect(asTraceStatus("ok")).toBe("ok");
  });

  it("reads anything else as all", () => {
    for (const value of [null, "", "ERROR", "timeout", "all"]) expect(asTraceStatus(value)).toBe("");
  });
});

describe("costLabel", () => {
  const t = (key: string) => `[${key.split(".").slice(-2).join(".")}]`;

  it("names where a figure came from", () => {
    expect(costLabel(t, 0.0123, { cost_source: "aws" })).toBe("≈$0.012 · [costSource.aws]");
    expect(costLabel(t, 0.0123, { cost_source: "mixed", cost_partial: true })).toBe(
      "≈$0.012 · [costSource.mixed] · [costSource.partial]",
    );
  });

  it("stays a plain estimate without a source, and a dash without a figure", () => {
    expect(costLabel(t, 0.0123)).toBe("≈$0.012");
    expect(costLabel(t, null, { cost_source: "aws" })).toBe("—");
  });

  it("explains the source in the hint", () => {
    expect(costHint(t, { cost_source: "estimate" })).toBe("[hint.estimate]");
    expect(costHint(t, { cost_source: "aws", cost_partial: true })).toBe("[hint.aws] [hint.partial]");
    expect(costHint(t, {})).toBeUndefined();
  });
});
