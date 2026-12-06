import { describe, expect, it } from "vitest";

import { isWorking } from "./orders";

describe("isWorking", () => {
  it("is true for orders that can still fill", () => {
    expect(isWorking({ status: "OPEN" })).toBe(true);
    expect(isWorking({ status: "PARTIALLY_FILLED" })).toBe(true);
  });

  it("is false for finished orders", () => {
    for (const status of ["PENDING", "FILLED", "CANCELLED", "REJECTED"]) {
      expect(isWorking({ status })).toBe(false);
    }
  });
});
