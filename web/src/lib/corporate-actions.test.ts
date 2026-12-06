import { describe, expect, it } from "vitest";

import { describeCorporateAction } from "./corporate-actions";

describe("describeCorporateAction", () => {
  it("states a dividend per share in the instrument's currency", () => {
    const text = describeCorporateAction({ kind: "DIVIDEND", value: "0.2700000000", currency_code: "USD" });
    expect(text).toBe("$0.27 a share");
  });

  it("states splits and reverse splits as ratios", () => {
    expect(describeCorporateAction({ kind: "SPLIT", value: "4.0000000000", currency_code: "USD" })).toBe(
      "4-for-1 split",
    );
    expect(describeCorporateAction({ kind: "SPLIT", value: "1.5", currency_code: "INR" })).toBe(
      "1.5-for-1 split",
    );
    expect(describeCorporateAction({ kind: "SPLIT", value: "0.1", currency_code: "USD" })).toBe(
      "1-for-10 reverse split",
    );
  });
});
