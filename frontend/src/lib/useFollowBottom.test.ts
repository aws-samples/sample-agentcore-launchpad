import { describe, expect, it } from "vitest";

import { FOLLOW_SLACK, nearBottom } from "./useFollowBottom";

describe("nearBottom", () => {
  it("follows at the bottom and within the slack", () => {
    expect(nearBottom({ scrollHeight: 2000, clientHeight: 560, scrollTop: 1440 })).toBe(true);
    expect(nearBottom({ scrollHeight: 2000, clientHeight: 560, scrollTop: 1440 - FOLLOW_SLACK + 1 }))
      .toBe(true);
  });

  it("stops following once the reader scrolls up", () => {
    expect(nearBottom({ scrollHeight: 2000, clientHeight: 560, scrollTop: 0 })).toBe(false);
    expect(nearBottom({ scrollHeight: 2000, clientHeight: 560, scrollTop: 1440 - FOLLOW_SLACK }))
      .toBe(false);
  });
});
